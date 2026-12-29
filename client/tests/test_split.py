"""`--split N`: units per adapter, the partition, and the combined result of a group."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, estimate, group, model, retention, server, store
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutmut import MutmutAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.adapters.stryker_net import StrykerNetAdapter
from progon.cli import _parse_run_args
from progon.config import IDENTITY_VARIABLES
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, EXIT_USAGE, ProgonError, UsageError
from tests.test_auto_update import FakeVms, assert_warned_once, hello, stop_at_prepare
from tests.test_mutation_modes import ModeCase, git

# the real ones, before ModeCase replaces them for every test
AUTO_UPDATE, LOCAL_TRANSPORT, CREATE = cli.auto_update, server.local_transport, group.create


class Profile:
    def __init__(self, workdir="."):
        self.workdir = workdir
        self.options = {}


def temp_dir(test):
    path = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, path)
    return path


def write_files(root, contents):
    """{relative path: text} → {relative path: local path}, the shape of snapshot_files."""
    files = {}
    for name, text in contents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        files[name] = path
    return files


class PartitionTest(unittest.TestCase):
    def test_equal_units_alternate_between_parts_in_order(self):
        units = [("u%d" % i, 1) for i in range(5)]
        self.assertEqual(group.partition(units, 2), [["u0", "u2", "u4"], ["u1", "u3"]])

    def test_weights_are_balanced_and_every_unit_is_placed_once(self):
        units = [("a", 10), ("b", 1), ("c", 6), ("d", 5), ("e", 1), ("f", 1)]
        parts = group.partition(units, 2)
        weights = dict(units)
        self.assertEqual(sorted(t for part in parts for t in part), sorted(weights))
        loads = sorted(sum(weights[t] for t in part) for part in parts)
        self.assertEqual(loads, [12, 12])
        # Units keep their given order within a part.
        order = [t for t, _ in units]
        for part in parts:
            self.assertEqual(part, sorted(part, key=order.index))

    def test_fewer_units_than_parts_is_refused(self):
        with self.assertRaises(UsageError):
            group.partition([("./a", 1), ("./b", 1)], 3)

    def test_zero_weight_units_still_fill_the_requested_parts(self):
        units = [("covered", 5), ("uncovered-a", 0), ("uncovered-b", 0)]

        parts = group.partition(units, 3)

        self.assertEqual(len(parts), 3)
        self.assertTrue(all(parts))
        self.assertCountEqual([target for part in parts for target in part],
                              ["covered", "uncovered-a", "uncovered-b"])

    def test_split_option_takes_a_number(self):
        self.assertEqual(_parse_run_args(["--split", "3", "./a"]), ({"split": 3}, ["./a"]))
        with self.assertRaises(UsageError):
            _parse_run_args(["--split", "two"])


GO_TREE = {
    "go.mod": "module example.com/m\n",
    "root.go": "package m\n\nfunc A() {}\n",
    "calc/calc.go": "package calc\n" + "\n" * 9,
    "calc/calc_test.go": "package calc\n",
    "calc/deep/deep.go": "package deep\n",
    "util/util.go": "package util\n\n",
    "onlytests/x_test.go": "package onlytests\n",
    "calc/testdata/fixture.go": "package fixture\n",
    "vendor/example.com/v/v.go": "package v\n",
    "_tools/t.go": "package tools\n",
    ".hidden/h.go": "package h\n",
    "util/_ignored.go": "package util\n",
    "nested/go.mod": "module example.com/nested\n",
    "nested/n.go": "package nested\n",
    "README.md": "text\n",
}


class GomutantsUnitsTest(unittest.TestCase):
    def units(self, targets, workdir=".", tree=GO_TREE, prefix=""):
        files = write_files(temp_dir(self), {prefix + k: v for k, v in tree.items()})
        return GomutantsAdapter().split_units({"targets": targets, "since": None}, Profile(workdir), False, None, files)

    def test_packages_as_the_go_tool_lists_them_weighted_by_lines(self):
        self.assertEqual(self.units(["./..."]), [(".", 3), ("./calc", 10), ("./calc/deep", 1), ("./util", 2)])

    def test_subtree_and_single_package_targets(self):
        self.assertEqual(self.units(["./calc/...", "./util"]), [("./calc", 10), ("./calc/deep", 1), ("./util", 2)])

    def test_packages_are_relative_to_workdir(self):
        self.assertEqual([t for t, _ in self.units(["./..."], workdir="svc", prefix="svc/")],
                         [".", "./calc", "./calc/deep", "./util"])

    def test_targets_that_name_no_package_are_refused(self):
        for targets in (["./onlytests"], ["./missing/..."], ["example.com/m/..."]):
            with self.subTest(targets=targets), self.assertRaises(UsageError):
                self.units(targets)

    def test_named_patterns_are_the_units_weighed_by_the_lines_of_their_packages(self):
        # one large pattern and a small one weigh their own source lines, not 1 each; a run counts a package two
        # patterns take once; an import path only the go tool resolves is not known
        files = write_files(temp_dir(self), GO_TREE)
        selection = {"targets": ["./calc/...", "./util", "./calc/...", "./calc", "example.com/m/calc"], "since": None}
        units, unknown, covers = estimate.known(GomutantsAdapter().split_units(selection, Profile(), True, None, files))
        self.assertEqual(units, [("./calc/...", 11), ("./util", 2), ("./calc", 10), ("example.com/m/calc", 1)])
        self.assertEqual(unknown, {"example.com/m/calc"})
        self.assertEqual(estimate.work_of(units[:3], "package-lines", unknown, covers),
                         {"weight": 13, "basis": "package-lines"})
        self.assertEqual(estimate.work_of(units, "package-lines", unknown, covers)["comparable"], False)

    def test_named_patterns_of_a_diff_run_weigh_the_changed_lines_of_their_packages(self):
        since = {"ref": "main", "base": "abc", "changes": {"calc/calc.go": [[3, 5], [9, 9]], "util/util.go": [[2, 2]],
                                                          "calc/calc_test.go": [[1, 40]]}}
        selection = {"targets": ["./calc/...", "./util"], "since": {"ref": "main", "base": "abc", "needs_patch": True}}
        units = GomutantsAdapter().split_units(selection, Profile(), True, since, {})
        self.assertEqual([unit[:2] for unit in units], [("./calc/...", 4), ("./util", 1)])

    def test_since_units_are_packages_with_changed_source_lines(self):
        since = {"ref": "main", "base": "abc", "changes": {"calc/calc.go": [[3, 5], [9, 9]], "calc/calc_test.go": [[1, 40]],
                                                          "util/util.go": [[2, 2]], "README.md": [[1, 1]]}}
        selection = {"targets": ["./..."], "since": {"ref": "main", "base": "abc", "needs_patch": True}}
        units = GomutantsAdapter().split_units(selection, Profile(), False, since, {})
        self.assertEqual(units, [("./calc", 4), ("./util", 1)])
        part = GomutantsAdapter().part_selection(selection, ["./util"])
        self.assertEqual(part["targets"], ["./util"])
        self.assertTrue(part["since"]["needs_patch"])

    def test_since_without_changed_go_source_is_refused(self):
        since = {"ref": "main", "base": "abc", "changes": {"calc/calc_test.go": [[1, 4]]}}
        with self.assertRaises(UsageError):
            GomutantsAdapter().split_units({"targets": ["./..."], "since": {}}, Profile(), False, since, {})


class OtherAdaptersUnitsTest(unittest.TestCase):
    def test_without_targets_the_split_is_refused(self):
        for adapter in (StrykerJsAdapter(), StrykerNetAdapter(), MutmutAdapter()):
            with self.subTest(adapter=adapter.name), self.assertRaises(UsageError):
                adapter.split_units({"targets": [], "since": None}, Profile(), False, None, {})

    def test_exclusion_patterns_go_to_every_part(self):
        for adapter in (StrykerJsAdapter(), StrykerNetAdapter()):
            selection = {"targets": ["src/a/**", "!src/**/gen.ts", "src/b/**"], "since": None}
            units = estimate.known(adapter.split_units(selection, Profile(), True, None, {}))[0]
            self.assertEqual([t for t, _ in units], ["src/a/**", "src/b/**"])
            parts = [adapter.part_selection(selection, targets)["targets"] for targets in group.partition(units, 2)]
            expected_second = (["!src/**/gen.ts", "src/b/**"] if adapter.name == "stryker-js"
                               else ["src/b/**", "!src/**/gen.ts"])
            self.assertEqual(parts, [["src/a/**", "!src/**/gen.ts"], expected_second])

    def test_stryker_js_include_after_exclusion_can_select_the_file_again(self):
        files = write_files(temp_dir(self), {"src/app.ts": "a\n" * 4, "src/gen.ts": "g\n" * 5})
        adapter = StrykerJsAdapter()
        profile = Profile()
        selection, _ = adapter.check_targets(
            {"targets": ["src/gen.ts", "!src/gen.ts", "src/**"], "since": None}, profile, files, {})
        units, unknown, covers = estimate.known(adapter.split_units(selection, profile, True, None, files))
        self.assertEqual(estimate.work_of(units, "file-lines", unknown, covers)["weight"], 9)
        self.assertFalse(unknown)
        self.assertEqual(adapter.part_selection(selection, ["src/**"]),
                         dict(selection, targets=["!src/gen.ts", "src/**"]))

    def test_stryker_js_requires_a_source_after_ordered_exclusions(self):
        from progon.errors import UsageError

        files = write_files(temp_dir(self), {"src/a.ts": "a\n", "src/b.ts": "b\n"})
        adapter = StrykerJsAdapter()
        for targets in (["!src/a.ts", "src/a.ts"], ["src/a.ts", "src/b.ts", "!src/b.ts"]):
            with self.subTest(targets=targets):
                selected, _ = adapter.check_targets({"targets": targets}, Profile(), files, {})
                self.assertEqual(selected["targets"], targets)
        with self.assertRaises(UsageError):
            adapter.check_targets({"targets": ["src/a.ts", "!src/a.ts"]}, Profile(), files, {})

        duplicates = {"targets": ["src/a.ts", "!src/b.ts", "src/a.ts", "src/b.ts"]}
        units, _, _ = estimate.known(adapter.split_units(duplicates, Profile(), True, None, files))
        self.assertEqual(units, [("src/a.ts", 1), ("src/b.ts", 1)])

    def test_stryker_net_character_span_on_a_glob_is_applied_to_each_product_file(self):
        files = write_files(temp_dir(self), {"src/App/App.csproj": "<Project/>", "src/App/A.cs": "x;\n" * 5,
                                           "src/App/B.cs": "x;\n" * 4, "src/App/obj/C.cs": "x;\n" * 5})
        adapter = StrykerNetAdapter()
        profile = Profile()
        selection, _ = adapter.check_targets(
            {"targets": ["src/**/*.cs{3..8}"], "since": None}, profile, files, {})
        units, unknown, covers = estimate.known(adapter.split_units(selection, profile, True, None, files))
        self.assertEqual(estimate.work_of(units, "file-lines", unknown, covers)["weight"], 4)
        self.assertFalse(unknown)
        self.assertEqual(list(covers.values()), [{"src/App/A.cs": [[2, 3]], "src/App/B.cs": [[2, 3]]}])
        for glob, expected in (("src/App/*.cs", 9), ("src/App/B*.cs", 4)):
            with self.subTest(glob=glob):
                whole, _ = adapter.check_targets({"targets": [glob], "since": None}, profile, files, {})
                self.assertEqual(adapter.split_units(whole, profile, True, None, files)[0][1], expected)

    def test_stryker_js_since_ranges_are_weighted_by_lines(self):
        selection = {"targets": ["src/a.ts:3-7", "src/b.ts:20-20"], "since": {"ref": "main", "base": "abc"}}
        units = StrykerJsAdapter().split_units(selection, Profile(), False, {"changes": {}}, {})
        self.assertEqual(units, [("src/a.ts:3-7", 5), ("src/b.ts:20-20", 1)])

    def test_mutmut_names_weigh_the_lines_of_the_functions_they_take(self):
        files = write_files(temp_dir(self), {
            "src/calc/core.py": "def sign(x):\n    if x > 0:\n        return 1\n    return -1\n\n\n"
                                "def double(x):\n    return 2 * x\n",
            "src/calc/meter.py": "class Meter:\n    @property\n    def over(self):\n        return True\n",
            "src/calc/broken.py": "def (:\n",
            "README.md": "def not_python(): pass\n"})
        expected = (("calc.core.*", 6),  # sign 4 lines, double 2
                    ("calc.meter.*", 3),  # the method from its decorator
                    ("calc.core.x_sign__mutmut_3", 4),  # one mutant named: its function
                    ("calc.core.x_*__mutmut_[2-9]", 6),  # a numbered suffix glob: every function it reaches
                    ("calc.core.x_double__mutmut_1?", 2),  # mutants 10-19 of double
                    ("calc.core.*x_s*", 4),  # a wildcard before the trailing `*` that cannot reach the number
                    # not known (None): a file that could not be parsed, which `calc.*` may reach too; a pattern that
                    # takes no function; ones whose match may depend on the mutant's number (`x_*2*` takes a later
                    # mutant of a function whose first it does not take)
                    ("calc.broken.*", None), ("calc.*", None), ("calc.core.x_nothing*", None),
                    ("calc.core.x_*[0-9]", None), ("calc.core.x_*2*", None), ("calc.core.x_?ign*", None))
        for pattern, weight in expected:
            with self.subTest(pattern=pattern):
                units = MutmutAdapter().split_units({"targets": [pattern], "since": None}, Profile(), True, None,
                                                    files)
                self.assertEqual([unit[:2] for unit in units], [(pattern, weight)])

    def mutmut_weights(self, tree, patterns, workdir="."):
        prefix = "" if workdir == "." else workdir + "/"
        files = write_files(temp_dir(self), {prefix + name: text for name, text in tree.items()})
        units = MutmutAdapter().split_units({"targets": patterns, "since": None}, Profile(workdir), True, None, files)
        return [unit[:2] for unit in units]

    CORE = "def sign(x):\n    if x > 0:\n        return 1\n    return -1\n"  # 4 lines
    RETIRED = "def old(x):\n" + "    x += 1\n" * 30 + "    return x\n"  # 32 lines

    def test_mutmut_names_weigh_only_the_files_mutmut_s_config_mutates(self):
        # mutmut walks its source paths and keeps a .py file that only_mutate takes and do_not_mutate does not: the
        # functions of the files it leaves out have no mutant, so `pkg.*` and `pkg.core.*` select, and weigh, the same
        tree = {"src/pkg/__init__.py": "", "src/pkg/core.py": self.CORE, "src/pkg/retired.py": self.RETIRED,
                "tools/gen.py": self.RETIRED}
        cases = {
            "only_mutate (pyproject.toml)": {"pyproject.toml": '[tool.mutmut]\nsource_paths = ["src"]\n'
                                                               'only_mutate = ["src/pkg/core.py"]\n'},
            "do_not_mutate (setup.cfg, a list over lines)": {"setup.cfg": "[mutmut]\nsource_paths = src/\n"
                                                                          "do_not_mutate =\n    *retired*\n"
                                                                          "    *nothing*\n"},
            "pyproject.toml without the table: setup.cfg": {
                "pyproject.toml": "[tool.other]\nx = 1\n",
                "setup.cfg": "[mutmut]\npaths_to_mutate = ./src/pkg/core.py\n"},
        }
        for name, config in cases.items():
            with self.subTest(config=name):
                self.assertEqual(self.mutmut_weights(dict(tree, **config), ["pkg.*", "pkg.core.*"]),
                                 [("pkg.*", 4), ("pkg.core.*", 4)])
        # without a config: mutmut's guess, `src` here (not tools/)
        self.assertEqual(self.mutmut_weights(tree, ["pkg.*", "*"]), [("pkg.*", 36), ("*", 36)])

    def test_mutmut_s_guess_follows_the_run_directory_s_name(self):
        # no lib/ or src/: mutmut takes the directory named like the one it runs in (/work/repo/<workdir>)
        tree = {"svc/core.py": self.CORE, "scripts/tool.py": self.RETIRED}
        self.assertEqual(self.mutmut_weights(tree, ["svc.*", "*"], workdir="svc"), [("svc.*", 4), ("*", 4)])

    def test_mutmut_names_are_not_known_when_mutmut_s_files_cannot_be_told(self):
        tree = {"src/pkg/core.py": self.CORE}
        for name, config in {"TOML mutmut cannot read": {"pyproject.toml": "[tool.mutmut\n"},
                             "a path that is no list": {"pyproject.toml": '[tool.mutmut]\nsource_paths = "src"\n'},
                             "a path outside workdir": {"setup.cfg": "[mutmut]\nsource_paths = ../shared\n"},
                             "no source path to guess": {"app/core.py": self.CORE},
                             }.items():
            with self.subTest(case=name):
                files = tree if name != "no source path to guess" else {}
                self.assertEqual(self.mutmut_weights(dict(files, **config), ["pkg.core.*"]), [("pkg.core.*", None)])

    def test_a_run_weighs_each_function_its_mutmut_patterns_take_once(self):
        # mutmut filters its mutants once against all the patterns of a run: a run (or a part) counts each function
        # once, a glob and the list of its mutants weigh alike, and each pattern keeps its own whole weight for
        # the split (a part of one pattern runs all of it)
        files = write_files(temp_dir(self), {
            "src/calc/core.py": "def sign(x):\n    if x > 0:\n        return 1\n    return -1\n\n\n"
                                "def double(x):\n    return 2 * x\n\n\n"
                                "def big(x):\n" + "    x += 1\n" * 20 + "    return x\n"})
        weigh = lambda targets: estimate.known(MutmutAdapter().split_units({"targets": targets, "since": None},
                                                                           Profile(), True, None, files))
        listed = ["calc.core.x_sign__mutmut_%d" % n for n in range(1, 21)]
        units, unknown, covers = weigh(listed)
        # numbered mutants weigh their whole function for the split, but are no speed of it: out of the history
        self.assertEqual((units[0], unknown), (("calc.core.x_sign__mutmut_1", 4), set(listed)))
        self.assertEqual(estimate.work_of(units, "function-lines", unknown, covers),
                         {"weight": 4, "basis": "function-lines", "comparable": False})
        glob, unknown, glob_covers = weigh(["calc.core.x_sign__mutmut_*"])
        self.assertEqual(estimate.work_of(glob, "function-lines", unknown, glob_covers),
                         {"weight": 4, "basis": "function-lines"})
        self.assertEqual(weigh(["calc.core.x_sign__mutmut_[2-9]", "calc.core.x_sign__mutmut_1?"])[1],
                         {"calc.core.x_sign__mutmut_[2-9]", "calc.core.x_sign__mutmut_1?"})
        # a narrow pattern, then a broad one that adds a large function: the run weighs all three functions
        units, unknown, covers = weigh(["calc.core.x_sign*", "calc.core.*"])
        self.assertEqual(units, [("calc.core.x_sign*", 4), ("calc.core.*", 28)])
        self.assertEqual(estimate.work_of(units, "function-lines", unknown, covers),
                         {"weight": 28, "basis": "function-lines"})
        # the split counts the parts' own work: each part runs its patterns apart, what they share in each
        self.assertEqual(estimate.parts_for(units, 2.0, 60)[0], 2)  # 64 s: parts of 8 s and 56 s
        self.assertIn("the largest part about 1m", estimate.parts_for(units, 2.0, 60, covers)[1])
        # parts of their own each weigh what they run
        self.assertEqual([estimate.work_of([unit], "function-lines", unknown, covers)["weight"] for unit in units],
                         [4, 28])

    def test_auto_counts_the_parts_by_the_work_they_run(self):
        # two units covering the same function and a small one: the union (120) is one run's weight, but the parts
        # run their units apart, so the count follows their own weights (220): three parts of 100, 100 and 20
        units, unknown, covers = estimate.known([("a", 100, {"f": 100}), ("b", 100, {"f": 100}), ("c", 20, {"g": 20})])
        self.assertEqual(estimate.work_of(units, "function-lines", unknown, covers)["weight"], 120)
        count, text = estimate.parts_for(units, 1.0, 100, covers)
        self.assertEqual(count, 3)
        self.assertNotIn("do not fit", text)
        from progon.group import partition
        self.assertEqual(sorted(estimate.work_of([(u, dict(units)[u]) for u in part], "function-lines", unknown,
                                                 covers)["weight"] for part in partition(units, count)), [20, 100, 100])

    def test_auto_says_the_estimate_of_the_parts_it_plans(self):
        # six patterns of the same functions (60 s): the count is capped at 4 parts, each runs the 60 s once; the line
        # says their estimate, and nothing of not fitting (each part fits into 100 s)
        units, unknown, covers = estimate.known([("p%d" % n, 60, {"f": 60}) for n in range(6)])
        count, text = estimate.parts_for(units, 1.0, 100, covers)
        self.assertEqual(count, 4)
        self.assertIn("estimated 4m in total, the largest part about 1m", text)
        self.assertNotIn("do not fit", text)

    def test_a_weight_not_known_counts_as_1_and_keeps_the_run_out_of_the_history(self):
        units, unknown, covers = estimate.known([("a", 6), ("b", None)])
        self.assertEqual((units, unknown, covers), ([("a", 6), ("b", 1)], {"b"}, {}))
        self.assertEqual(estimate.work_of(units, "function-lines", unknown),
                         {"weight": 7, "basis": "function-lines", "comparable": False})
        self.assertEqual(estimate.work_of([("a", 6)], "function-lines", unknown),
                         {"weight": 6, "basis": "function-lines"})
        # a unit that says what its weight covers: the items two units share count once, the rest as given
        units, unknown, covers = estimate.known([("a", 6, {"f": 4, "g": 2}), ("b", 4, {"f": 4}), ("c", None)])
        self.assertEqual(estimate.work_of(units, "function-lines", unknown, covers),
                         {"weight": 7, "basis": "function-lines", "comparable": False})

    def test_stryker_net_globs_weigh_the_lines_of_the_product_files_they_take(self):
        # Stryker.NET runs in the test project (workdir): its files, obj/ and the `!` exclusions weigh nothing
        files = write_files(temp_dir(self), {
            "src/App/App.csproj": "<Project/>\n", "src/App/Calc.cs": "x;\n" * 10, "src/App/Gen/G.cs": "x;\n" * 3,
            "src/App/obj/O.cs": "x;\n" * 50, "src/App/notes.txt": "x\n" * 7,
            "src/App.Tests/App.Tests.csproj": "<Project/>\n", "src/App.Tests/T.cs": "x;\n" * 5})
        selection = {"targets": ["src/**/*.cs", "!src/App/Gen/**", "src/App/Calc.cs", "src/App/Calc.cs{0..5}",
                                 "src/App/Calc.cs{3..8}",
                                 "src/App.Tests/*.cs"], "since": None}
        units, unknown, covers = estimate.known(
            StrykerNetAdapter().split_units(selection, Profile("src/App.Tests"), True, None, files))
        # the span covers lines 1 and 2 of 3-character lines; only test files: not known
        self.assertEqual(units, [("src/**/*.cs", 10), ("src/App/Calc.cs", 10), ("src/App/Calc.cs{0..5}", 2),
                                 ("src/App/Calc.cs{3..8}", 2),
                                 ("src/App.Tests/*.cs", 1)])
        self.assertEqual(unknown, {"src/App.Tests/*.cs"})
        self.assertEqual(estimate.work_of(units[:-1], "file-lines", unknown, covers)["weight"], 10)
        self.assertEqual(estimate.work_of(units[2:4], "file-lines", unknown, covers)["weight"], 3)

    def test_stryker_js_patterns_weigh_the_lines_of_the_source_files_they_take(self):
        files = write_files(temp_dir(self), {
            "web/src/a.ts": "a\n" * 4, "web/src/b.ts": "b\n" * 2, "web/src/gen.ts": "g\n" * 5,
            "web/src/notes.md": "n\n" * 9, "web/package.json": "{}\n"})
        selection = {"targets": ["src/**", "!src/gen.ts", "src/a.ts", "src/b.ts:1-1",
                                 "src/b.ts:1-2"], "since": None}
        units, unknown, covers = estimate.known(
            StrykerJsAdapter().split_units(selection, Profile("web"), True, None, files))
        self.assertEqual((units, unknown), ([("src/**", 6), ("src/a.ts", 4), ("src/b.ts:1-1", 1),
                                            ("src/b.ts:1-2", 2)], set()))
        self.assertEqual(estimate.work_of(units, "file-lines", unknown, covers)["weight"], 6)
        self.assertEqual(estimate.work_of(units[2:], "file-lines", unknown, covers)["weight"], 2)

    def test_named_targets_have_a_basis_of_their_own(self):
        # weights of lines are not comparable with the 1 per target earlier runs recorded as `explicit`
        for adapter in (MutmutAdapter, GomutantsAdapter, StrykerNetAdapter, StrykerJsAdapter):
            with self.subTest(adapter=adapter.name):
                self.assertNotEqual(adapter.explicit_basis, "explicit")
                self.assertNotEqual(estimate.basis_of(True, None, False, adapter.explicit_basis), "explicit")


def mutant(status, line):
    return model.new_mutant("m%d" % line, "calc/calc.go", "BOUNDARY", status, line)


class GroupResultTest(unittest.TestCase):
    """Part runs on disk as the supervisor leaves them: state.json and, when finished, report.json."""

    def setUp(self):
        self.runs = temp_dir(self)
        self.info = {"group_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "parts": []}

    def add_part(self, state, stages=(), mutants=None, notes=None, warnings=None, image=None, tool=None, files=None,
                 image_build=None):
        number = len(self.info["parts"]) + 1
        run_id = "demo-mutation-1-p%d" % number
        run_dir = self.runs / run_id
        run_dir.mkdir()
        store.write_json(run_dir / "state.json", state)
        if state.get("status") == "finished":
            report = model.new_report({"run_id": run_id, "project": "demo", "kind": "mutation", "selection": "./x"})
            report["stages"] = list(stages)
            if warnings:
                report["meta"]["warnings"] = list(warnings)
            if image:
                report["meta"]["image"] = dict(image)
            if tool:
                report["meta"]["tool"] = {"name": "gomutants", "version": tool}
            if image_build:
                report["meta"]["image_build"] = image_build
            if files:
                report["meta"]["files"] = files
            report["mutation"] = None if mutants is None else {"tool": "gomutants", "mutants": mutants}
            if notes:
                report["mutation"]["notes"] = list(notes)
            model.write_report(run_dir / "report.json", report)
        self.info["parts"].append({"part": number, "run_id": run_id, "selection_text": "./p%d" % number})

    def summary(self):
        class Config:
            runs_dir = self.runs
        return group.summary_lines(self.info, group.parts_of(Config, self.info))

    def test_green_parts_merge_their_mutants(self):
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1), mutant("Survived", 2)])
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 3), mutant("Killed", 4)])
        lines, code = self.summary()
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("mutation: score 75.0%, 3 killed, 1 survived, 0 timeout, 0 no coverage", lines)

    def test_a_part_with_null_metadata_keeps_its_mutation_results(self):
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)])
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 2)])
        path = self.runs / self.info["parts"][0]["run_id"] / "report.json"
        report = model.read_report(path)
        store.write_json(path, dict(report, meta=None))
        lines, code = self.summary()
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("mutation: score 100.0%, 2 killed, 0 survived, 0 timeout, 0 no coverage", lines)

    def test_a_failed_part_is_named_and_decides_the_exit_code(self):
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)])
        self.add_part({"status": "finished", "exit": 2}, stages=[model.new_stage("quota", "fail", "refused: busy")])
        lines, code = self.summary()
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("infrastructure failure: part=2 stage=quota reason=refused: busy", lines)
        self.assertTrue(any(line.startswith("mutation (1 of 2 parts):") for line in lines))

    def test_a_parts_warning_and_another_parts_oom_kill_reach_the_group_summary(self):
        warning = "older container records were dropped; an OOM kill among them is not visible: update progon-server"
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], warnings=[warning])
        oom = model.new_stage("test", "fail", "container mutant-worker was OOM-killed (exit 1)")
        self.add_part({"status": "finished", "exit": 2}, stages=[oom], mutants=[mutant("Killed", 2)])
        lines, code = self.summary()
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("WARNING: part 1: " + warning, lines)
        self.assertIn("infrastructure failure: part=2 stage=test reason=container mutant-worker was OOM-killed (exit 1)",
                      lines)

    def test_the_tool_version_the_parts_ran(self):
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], tool="v0.7.4")
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 2)], tool="v0.7.4")
        self.assertEqual([l for l in self.summary()[0] if "tool: " in l], ["tool: gomutants v0.7.4"])
        # a part that installed another release: each part's own line
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 3)], tool="v0.7.5")
        self.assertEqual([l for l in self.summary()[0] if "tool: " in l],
                         ["part 1: tool: gomutants v0.7.4", "part 2: tool: gomutants v0.7.4",
                          "part 3: tool: gomutants v0.7.5"])

    def test_each_part_s_declared_files(self):
        from progon import files
        placed = dict(files.new_meta(["logs/*.log"]), total=1, dir="/runs/p1/results/gomutants/files",
                      files=[{"path": "logs/a.log", "bytes": 2, "snapshot": False}])
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], files=placed)
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 2)],
                      files=dict(files.new_meta(["logs/*.log"]), unmatched=["logs/*.log"]))
        lines = self.summary()[0]
        self.assertIn("part 1: files: 1 in /runs/p1/results/gomutants/files: logs/a.log", lines)
        self.assertIn("part 2: files: 1 pattern(s) matched nothing: logs/*.log", lines)

    def image_build_part(self, key):
        image_build = model.new_image_build("ci", {"state": "succeeded", "images": [
            {"folder": "ci", "key": key * 64, "result": "present", "registry_checked": True}]}, [])
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], image_build=image_build)

    def test_the_image_stage_lines_once_when_every_part_has_the_same(self):
        self.image_build_part("a")
        self.image_build_part("a")
        lines = self.summary()[0]
        self.assertEqual([l for l in lines if "image ci" in l], ["image ci: present aaaaaaaaaaaa"])
        # the image's line joins the group's other lines: the heading and each part's line stay
        self.assertTrue(lines[0].startswith("progon demo mutation group "), lines[0])
        self.assertEqual([l.split(":")[0] for l in lines if l.startswith("  part ")],
                         ["  part 1 demo-mutation-1-p1", "  part 2 demo-mutation-1-p2"])
        self.image_build_part("b")
        self.assertEqual([l for l in self.summary()[0] if "image ci" in l],
                         ["part 1: image ci: present aaaaaaaaaaaa", "part 2: image ci: present aaaaaaaaaaaa",
                          "part 3: image ci: present bbbbbbbbbbbb"])

    def test_the_build_log_of_a_group_is_per_part_with_its_name(self):
        self.image_build_part("a")
        self.image_build_part("b")
        group_dir = temp_dir(self) / "group"
        group_dir.mkdir()
        store.write_json(group_dir / group.GROUP_FILE, self.info)

        class Config:
            runs_dir = self.runs
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli._show_group(Config, group_dir, cli._Selector.parse(["--build-log"]), False), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual([l for l in lines if l.startswith("part ")],
                         ["part 1 demo-mutation-1-p1:", "part 2 demo-mutation-1-p2:"])
        self.assertIn("a" * 64, lines[1])
        self.assertIn("b" * 64, lines[3])

    def show_build_log(self, as_json=False):
        group_dir = temp_dir(self) / "group"
        group_dir.mkdir()
        store.write_json(group_dir / group.GROUP_FILE, self.info)

        class Config:
            runs_dir = self.runs
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli._show_group(Config, group_dir, cli._Selector.parse(["--build-log"]), as_json)
        return code, out.getvalue().splitlines()

    def test_a_part_without_a_report_is_named_and_the_next_part_s_log_follows(self):
        self.image_build_part("a")
        (self.runs / "demo-mutation-1-p1" / "report.json").unlink()  # finished, its report gone
        image_build = model.new_image_build("ci", {"state": "succeeded", "images": [
            {"folder": "ci", "key": "b" * 64, "result": "built", "seconds": 3, "registry_checked": True}]},
            [{"folder": "ci", "size": 12, "kept": 12, "complete": True, "error": None}])
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], image_build=image_build)
        (self.runs / "demo-mutation-1-p2" / "image").mkdir()
        (self.runs / "demo-mutation-1-p2" / "image" / "ci.log").write_bytes(b"#1 RUN make\n")
        code, lines = self.show_build_log()
        self.assertEqual(code, 0)
        self.assertEqual([l for l in lines if l.startswith("part ")],
                         ["part 1 demo-mutation-1-p1: no report (finished)", "part 2 demo-mutation-1-p2:"])
        self.assertIn("  #1 RUN make", lines[lines.index("part 2 demo-mutation-1-p2:"):])

    def test_the_build_log_of_a_group_is_text_only(self):
        self.image_build_part("a")
        with self.assertRaises(UsageError) as caught:  # exit 64
            self.show_build_log(as_json=True)
        self.assertIn("--build-log", str(caught.exception))

    def test_a_part_with_malformed_build_log_metadata_leaves_the_next_log_visible(self):
        self.image_build_part("a")
        self.image_build_part("b")
        first, second = [part["run_id"] for part in self.info["parts"]]
        damaged = self.runs / first / "report.json"
        report = model.read_report(damaged)
        build = report["meta"]["image_build"]
        for fields in ({"logs": "log"}, {"logs": {}}, {"logs": ["log"]}, {"logs": [{"size": 20}]},
                       {"logs": [{"folder": "ci", "size": 20}], "log_incomplete": ["ci"]},
                       {"logs": [{"folder": "invalid folder", "kept": 3, "size": 10}]},
                       {"logs": [{"folder": "ci", "kept": False, "size": 10}]},
                       {"logs": [{"folder": "ci", "kept": 0, "size": False}]},
                       {"logs": [{"folder": "ci", "kept": 11, "size": 10}]},
                       {"log_incomplete": 3}, {"log_incomplete": [None]}, {"final": []},
                       {"error": {"folder": []}}, {"error": {"folder": "invalid folder"}}):
            with self.subTest(fields=fields):
                model.write_report(damaged, dict(report, meta=dict(report["meta"], image_build=dict(build, **fields))))

                code, lines = self.show_build_log()

                self.assertEqual(code, 0)
                self.assertTrue(any(line.startswith("part 1 " + first + ": no report") for line in lines))
                self.assertTrue(any(line.startswith("part 2 " + second + ":") for line in lines))
                self.assertTrue(any("b" * 64 in line for line in lines))

        failed_build = {"error": {"code": "image_build_failed", "folder": "ci", "tail": ["Step 1 failed"]}}
        model.write_report(damaged, dict(report, meta=dict(report["meta"], image_build=failed_build)))
        code, lines = self.show_build_log()
        self.assertEqual(code, 0)
        self.assertTrue(any(line.endswith("Step 1 failed") for line in lines))

    def test_the_image_the_parts_ran_on(self):
        image = {"reference": "golang:1.27", "id": "sha256:" + "a" * 64, "digest": "golang@sha256:" + "b" * 64,
                 "checked_at": "2026-11-29T10:00:00+00:00", "refreshed": False}
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 1)], image=image)
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 2)], image=image)
        lines = [l for l in self.summary()[0] if "image: " in l]
        self.assertEqual(len(lines), 1)  # every part on the same image: one line
        self.assertIn("sha256:bbbbbbbbbbbb", lines[0])
        # a part on another VM that could not ask its registry: each part's own line, the failure named
        self.add_part({"status": "finished", "exit": 0}, mutants=[mutant("Killed", 3)],
                      image=dict(image, digest="golang@sha256:" + "c" * 64, check_failed="registry_unreachable"))
        lines = [l for l in self.summary()[0] if "image: " in l]
        self.assertEqual([l.split(":")[0] for l in lines], ["part 1", "part 2", "part 3"])
        self.assertIn("registry_unreachable", lines[2])
        self.assertIn("sha256:cccccccccccc", lines[2])

    def test_precedence_infrastructure_then_timeout_then_not_green(self):
        timeout = model.new_stage("test", "fail", "run exceeded timeout_seconds=60")
        timeout["timeout"] = True
        self.add_part({"status": "finished"}, mutants=[])  # no mutant measured: not green
        self.add_part({"status": "finished"}, stages=[timeout])
        self.assertEqual(self.summary()[1], EXIT_TIMEOUT)
        self.add_part({"status": "finished"}, stages=[model.new_stage("image", "fail", "missing image")])
        self.assertEqual(self.summary()[1], EXIT_INFRASTRUCTURE)

    def test_a_part_without_mutants_is_not_green(self):
        self.add_part({"status": "finished"}, mutants=[mutant("Killed", 1)])
        self.add_part({"status": "finished"}, mutants=[])
        self.assertEqual(self.summary()[1], EXIT_TESTS_FAILED)

    def test_a_parts_adapter_note_is_named_with_the_part(self):
        self.add_part({"status": "finished"}, mutants=[mutant("Killed", 1)])
        self.add_part({"status": "finished"}, mutants=[mutant("Ignored", 2)], notes=["patterns matched no file"])
        self.assertIn("part 2: patterns matched no file", self.summary()[0])

    def test_a_part_whose_supervisor_is_gone_is_an_infrastructure_failure(self):
        self.add_part({"status": "finished"}, mutants=[mutant("Killed", 1)])
        self.add_part({"status": "running", "pid": None})
        lines, code = self.summary()
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(any(line.startswith("infrastructure failure: part=2 stage=collection") for line in lines))


class GroupCountsTest(unittest.TestCase):
    """The group's counts from its parts: incomplete when a part is, sums over the parts that know them."""

    def setUp(self):
        self.runs = temp_dir(self)
        self.groups = temp_dir(self)
        self.info = {"group_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "adapter": "t",
                     "parts": [], "created": 1}

    def add_part(self, mutation=None, finished=True, runner_memory=None, runner_cpu=None, timed_out=False):
        number = len(self.info["parts"]) + 1
        run_id = "demo-mutation-1-p%d" % number
        run_dir = self.runs / run_id
        run_dir.mkdir()
        store.write_json(run_dir / "plan.json", {"run_id": run_id, "project": "demo", "kind": "mutation"})
        import os
        state = ({"status": "finished"} if finished else  # a part still going: its supervisor is this process
                 {"status": "running", "pid": os.getpid(), "pid_identity": store.process_identity(os.getpid())})
        store.write_json(run_dir / "state.json", state)
        if finished:
            report = model.new_report({"run_id": run_id, "project": "demo", "kind": "mutation"})
            report["mutation"] = mutation
            if runner_memory:
                report["meta"]["runner_memory"] = runner_memory
            if runner_cpu:
                report["meta"]["runner_cpu"] = runner_cpu
            if timed_out:
                stage = model.new_stage("test", "fail", "run exceeded timeout_seconds=600")
                stage["timeout"] = True
                report["stages"].append(stage)
            model.write_report(run_dir / "report.json", report)
        self.info["parts"].append({"part": number, "run_id": run_id, "selection_text": "./p%d" % number})

    def counts(self):
        class Config:
            runs_dir = self.runs
        return group.counts(group.parts_of(Config, self.info))

    def per_mutant(self, statuses, plan_size, completeness=model.PARTIAL):
        mutants = [model.new_mutant("m%d" % n, "a.go", "X", status, n,
                                    pending_reason="not reached" if status == "Pending" else None)
                   for n, status in enumerate(statuses)]
        return model.new_mutation("t", mutants, completeness, "per-mutant", plan_size=plan_size)

    def test_an_incomplete_part_makes_the_group_incomplete_and_known_numbers_add_up(self):
        self.add_part(self.per_mutant(["Killed", "Survived", "Pending"], 3))
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        counts = self.counts()
        self.assertEqual((counts["completeness"], counts["measured"], counts["not_measured"], counts["plan_size"]),
                         ("partial", 3, 1, 4))

    def test_a_part_with_only_a_counter_leaves_n_unknown(self):
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        self.add_part(model.new_mutation("t", [], model.COUNTER, "counter", plan_size=6, done=2))
        counts = self.counts()
        self.assertEqual((counts["completeness"], counts["measured"], counts["done"], counts["plan_size"]),
                         ("partial", None, 2, 7))

    def test_a_part_without_a_report_leaves_m_unknown(self):
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        self.add_part(finished=False)
        counts = self.counts()
        self.assertEqual((counts["completeness"], counts["plan_size"]), ("partial", None))

    def test_every_part_complete_is_complete(self):
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        self.assertEqual((self.counts()["completeness"], self.counts()["measured"]), ("complete", 2))

    def test_the_group_summary_says_an_incomplete_group_with_n_of_m(self):
        self.add_part(self.per_mutant(["Killed", "Pending"], 2))
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))

        class Config:
            runs_dir = self.runs
        lines, _ = group.summary_lines(self.info, group.parts_of(Config, self.info))
        line = next(l for l in lines if l.startswith("mutation"))
        self.assertIn("measured 2 of 3", line)
        self.assertIn("data partial", line)

    def show(self, *args):
        import contextlib
        import io
        import json
        from progon.cli import cmd_show
        directory = self.groups / "demo-mutation-1"
        directory.mkdir(exist_ok=True)
        (directory / "group.json").write_text(json.dumps(self.info))

        class Config:
            runs_dir = self.runs
            groups_dir = self.groups
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_show(Config, ["demo-mutation-1", *args])
        return out.getvalue()

    def test_the_group_summary_names_each_part_s_death_and_memory(self):
        import json
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        dead = self.per_mutant(["Killed", "Survived"], 2, model.COMPLETE)
        self.add_part(dead, runner_memory=model.new_runner_memory("final", 100 * 1024 * 1024, 512 * 1024 * 1024, 1, 1))
        report_path = self.runs / "demo-mutation-1-p2" / "report.json"
        report = json.loads(report_path.read_text())
        report["meta"]["death"] = model.new_death("tool killed by signal 9")
        report["meta"]["unbound_oom"] = True
        report["mutation"]["unbound_oom"] = True
        report_path.write_text(json.dumps(report))

        class Config:
            runs_dir = self.runs
        lines, _ = group.summary_lines(self.info, group.parts_of(Config, self.info))
        part2 = [l for l in lines if l.startswith("part 2: ")]
        self.assertTrue(any("cause of death: tool killed by signal 9" in l for l in part2), lines)
        self.assertTrue(any("runner memory" in l and "memory kills" in l for l in part2), lines)
        self.assertFalse([l for l in lines if l.startswith("part 1: ") and ("cause of death" in l or "memory" in l)])

    def cpu_parts(self):
        """Three parts: one timed out at its own CPU limit, one timed out on a saturated VM, a green one with high
        shares."""
        def cpu(throttled, pressure, host):
            return model.new_runner_cpu("measured", scope="test", seconds=600, periods=6000,
                                        throttled=int(6000 * throttled), throttled_share=throttled,
                                        throttled_seconds=1.5, pressure=pressure, host_pressure=host)
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE), runner_cpu=cpu(0.6, 0.7, 0.5), timed_out=True)
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE), runner_cpu=cpu(0.05, 0.4, 0.45),
                      timed_out=True)
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE), runner_cpu=cpu(0.9, 0.9, 0.9))

    def test_the_group_summary_names_each_part_s_cpu(self):
        self.cpu_parts()

        class Config:
            runs_dir = self.runs
        lines, _ = group.summary_lines(self.info, group.parts_of(Config, self.info))
        from tests.test_cpu import LIMIT, VM, hints
        self.assertEqual(hints(lines), [(1, LIMIT, [60]), (2, VM, [40, 45])])

    def test_infra_shows_each_part_s_cpu(self):
        import json
        self.cpu_parts()
        text = [line for line in self.show("--infra").splitlines() if "runner cpu" in line]
        self.assertEqual(len(text), 3)
        for line, throttled in zip(text, ("60%", "5%", "90%")):
            self.assertIn("throttled in %s of CPU periods" % throttled, line)
        document = json.loads(self.show("--infra", "--json"))
        self.assertEqual([(part["infra"]["runner_cpu"]["throttled_share"], part["infra"]["runner_cpu"]["pressure"])
                          for part in document["parts"]], [(0.6, 0.7), (0.05, 0.4), (0.9, 0.9)])

    def test_the_same_id_in_two_parts_is_two_mutants_in_every_view(self):
        import json
        for number, file in ((1, "a.go"), (2, "b.go")):
            mutants = [model.new_mutant("1", file, "X", "Survived", 3), model.new_mutant("2", file, "X", "Timeout", 4),
                       model.new_mutant("3", file, "X", "RuntimeError", 5)]
            self.add_part(model.new_mutation("t", mutants, model.COMPLETE, "final", plan_size=3))
        for view, wanted in (("--survived", "1"), ("--timeouts", "2"), ("--errors", "3")):
            with self.subTest(view=view):
                rows = json.loads(self.show(view, "--json"))["mutants"]
                self.assertEqual(sorted((m["file"], m["id"]) for m in rows), [("a.go", wanted), ("b.go", wanted)])
                text = self.show(view)
                self.assertIn("a.go", text)
                self.assertIn("b.go", text)

    def test_bad_test_or_mutation_details_leave_the_siblings_survivor_available(self):
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        damaged = self.runs / self.info["parts"][0]["run_id"] / "report.json"
        mutations = (
            {"completeness": "complete", "mutants": [{"id": "bad", "status": "Survived"}]},
            {"completeness": "complete", "mutants": [{"id": None, "file": "a.go", "status": "Survived"}]},
            {"completeness": "partial", "mutants": [
                dict(model.new_mutant("bad", "a.go", "X", "Survived", 1), part=[])]},
            {"completeness": "partial", "mutants": [
                dict(model.new_mutant("bad", "a.go", "X", "Pending", 1), pendingReason=[])]},
            dict(self.per_mutant(["Survived"], 1, model.COMPLETE), unlisted="unknown"),
            dict(self.per_mutant(["Survived"], 1), unlisted="unknown"),
            dict(self.per_mutant(["Survived"], 1), unreadable="unknown"),
            dict(self.per_mutant(["Survived"], 1), completeness=["unknown"]),
            dict(self.per_mutant(["Survived"], 1), plan_size="unknown"),
            dict(self.per_mutant(["Survived"], 1), reused="unknown"),
            dict(model.new_mutation("t", [], model.COUNTER, "counter", plan_size=1, done=0), done="unknown"),
        )
        valid_test = model.new_test("ran", model.PASSED, ["suite"])
        tests = (None, dict(valid_test, name=None), dict(valid_test, status="unknown"),
                 dict(valid_test, extra=["unknown"]), dict(valid_test, suite="suite"), dict(valid_test, suite=[None]))
        # A failed runner stage can skip the test counters when deciding the verdict, but cannot make the cached
        # test records readable for the group's detail views.
        cases = [{"results": {"tests": [None]}}]
        cases.extend({"stages": [model.new_stage("test", "fail")], "results": {"tests": [test]}} for test in tests)
        cases.extend({"mutation": mutation} for mutation in mutations)
        for damage in cases:
            with self.subTest(damage=damage):
                model.write_report(damaged, dict(model.new_report({}), **damage))
                failures = json.loads(self.show("--failed", "--json"))
                failure, = failures["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["status"]), (1, "collection", "fail"))
                view = json.loads(self.show("--survived", "a.go", "--json"))
                self.assertEqual([(part["part"], part["exit"]) for part in view["parts"]], [(1, 2), (2, 0)])
                self.assertEqual([(m["part"], m["file"]) for m in view["mutants"]], [(2, "a.go")])

    def test_malformed_display_fields_leave_healthy_group_results_visible(self):
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        damaged = self.runs / self.info["parts"][0]["run_id"] / "report.json"
        mutant = model.new_mutant("bad", "bad.go", "X", "Survived", 1)
        failed = model.new_test("failed", model.FAILED, [])
        cases = []
        for field in ("mutatorName", "location"):
            record = dict(mutant)
            record.pop(field)
            cases.append({"mutation": model.new_mutation("t", [record], model.COMPLETE, "final")})
        invalid_line = dict(mutant, location={"start": {"line": "unknown"}})
        cases.append({"mutation": model.new_mutation("t", [invalid_line], model.COMPLETE, "final")})
        for fields in ({"message": 42}, {"trace": ["trace"]}, {"extra": {"output": ["output"]}}):
            cases.append({"results": {"tests": [dict(failed, **fields)]}})
        cases.extend({"meta": {"seconds": seconds}} for seconds in ("unknown", float("inf")))
        for field in ("sourceLine", "replacement", "diff", "statusReason"):
            record = dict(mutant, **{field: ["not text"]})
            if field == "statusReason":
                record["status"] = "RuntimeError"
            cases.append({"mutation": model.new_mutation("t", [record], model.COMPLETE, "final")})
        cases.append({"mutation": dict(self.per_mutant(["Survived"], 1), notes=42)})
        for fields in ({"duration": "unknown"}, {"duration": float("inf")}, {"filePath": []},
                       {"extra": {"attachments": "file.txt"}}, {"extra": {"attachments": [42]}}):
            cases.append({"results": {"tests": [dict(failed, **fields)]}})
        cases.extend({"meta": {"tool": tool}} for tool in ("unknown", {"name": "mutmut"}, {"name": [], "version": "1"}))
        cases.append({"stages": [dict(model.new_stage("test", "fail"), log=["progress.log"])]})
        documents = [json.dumps(dict(model.new_report({}), **damage)) for damage in cases]
        valid = json.dumps(model.new_report({}))
        documents.append(valid[:-1] + ', "extra": ' + "[" * 10000 + "0" + "]" * 10000 + "}")
        for document in documents:
            with self.subTest(document=document[:300]):
                damaged.write_text(document)
                self.assertTrue(self.show("--failed"))
                self.assertTrue(self.show())
                self.assertTrue(self.show("--errors"))
                failure, = json.loads(self.show("--failed", "--json"))["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["reason_code"]),
                                 (1, "collection", "unreadable_report"))
                summary = json.loads(self.show("--json"))
                self.assertEqual(summary["exit"], EXIT_INFRASTRUCTURE)
                self.assertEqual(summary["parts"][1]["report"]["mutation"]["mutants"][0]["status"], "Survived")
                self.assertIn("a.go", self.show("--survived"))

    def test_bad_cached_diagnostics_do_not_hide_a_healthy_group_part(self):
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE), timed_out=True)
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        damaged = self.runs / self.info["parts"][0]["run_id"] / "report.json"
        report = model.read_report(damaged)
        measured_cpu = model.new_runner_cpu("measured", scope="test", seconds=10, periods=100,
                                            throttled=50, throttled_share=0.5, pressure=0, host_pressure=1)
        cases = (
            ("seconds", "10"), ("tool", {"name": "mutmut", "version": []}),
            ("image", "busybox"), ("image", {"reference": "busybox", "id": 12}),
            ("image", {"reference": "busybox", "digest": []}),
            ("image", {"reference": "busybox", "check_failed": []}),
            ("image_build", {"images": ["base"]}),
            ("image_build", {"images": [{}]}),
            ("image_build", {"images": [{"folder": "base", "key": []}]}),
            ("image_build", {"images": [{"folder": "base", "result": []}]}),
            ("image_build", {"images": [{"folder": "base", "seconds": "10"}]}),
            ("image_build", {"error": ["failed"]}),
            ("image_build", {"error": {"tail": [None]}}),
            ("warnings", 123), ("warnings", [123]), ("memory_advice", []),
            ("death", {"cause": "killed", "observations": [None]}),
            ("files", "logs"), ("files", {"total": 1, "files": [{}]}),
            ("files", {"dir": []}), ("files", {"incomplete": []}), ("files", {"not_placed": []}),
            ("files", {"total": True}), ("files", {"unmatched": [None]}),
            ("files", {"incomplete": "truncated", "skipped": [{"path": "a"}]}),
            ("vm", {"name": "VM"}), ("vm_host", ["host"]),
            ("runner_memory", {"state": "final", "peak": 1, "limit": "max", "oom_kills": "one"}),
            ("runner_memory", {"state": "final", "peak": 1, "limit": "max"}),
            ("runner_memory", {"state": "last_known", "limit": "max"}),
            ("runner_memory", {"state": "last_known", "peak": 1}),
            ("runner_memory", {"state": "final", "peak": 1, "limit": "max", "oom_kills": 0, "oom_kills_test": "one"}),
            ("runner_memory", {"state": "last_known", "peak": 1, "limit": "unknown"}),
            ("runner_cpu", dict(measured_cpu, throttled_share="half")),
            ("runner_cpu", dict(measured_cpu, throttled_share=-0.1)),
            ("runner_cpu", dict(measured_cpu, throttled_share=1.1)),
            ("runner_cpu", dict(measured_cpu, pressure=-0.1)),
            ("runner_cpu", dict(measured_cpu, pressure=1.1)),
            ("runner_cpu", dict(measured_cpu, host_pressure=-0.1)),
            ("runner_cpu", dict(measured_cpu, host_pressure=1.1)),
            ("runner_cpu", dict(measured_cpu, seconds=None)),
            ("runner_cpu", dict(measured_cpu, scope=[])),
            ("runner_cpu", dict(measured_cpu, periods=None)),
        )
        cases += tuple(("runner_cpu", {key: value for key, value in measured_cpu.items() if key != missing})
                       for missing in ("scope", "seconds", "throttled_share", "pressure", "host_pressure",
                                       "throttled_seconds"))
        for field, value in cases:
            with self.subTest(field=field, value=value):
                model.write_report(damaged, dict(report, meta=dict(report["meta"], **{field: value})))
                self.assertIn(self.info["parts"][1]["run_id"], self.show())
                self.assertIn(self.info["parts"][1]["run_id"], self.show("--infra"))
                failure, = json.loads(self.show("--failed", "--json"))["stages"]
                self.assertEqual((failure["part"], failure["reason_code"]), (1, "unreadable_report"))
                rows = json.loads(self.show("--survived", "--json"))["mutants"]
                self.assertEqual([row["part"] for row in rows], [2])

        legacy = dict(report["meta"], image={"reference": "busybox", "id": "image-id"},
                      image_build={"images": [{"folder": "base"}]}, runner_cpu={"state": "none"},
                      runner_memory={"state": "unavailable"}, files={"declared": ["log"], "server_unsupported": True})
        model.write_report(damaged, dict(report, meta=legacy))
        rows = json.loads(self.show("--survived", "--json"))["mutants"]
        self.assertEqual([row["part"] for row in rows], [1, 2])

        model.write_report(damaged, dict(report, meta=dict(legacy, runner_cpu=measured_cpu)))
        rows = json.loads(self.show("--survived", "--json"))["mutants"]
        self.assertEqual([row["part"] for row in rows], [1, 2])

    def test_group_infra_keeps_healthy_siblings_when_optional_diagnostics_are_damaged(self):
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        first, second = [part["run_id"] for part in self.info["parts"]]
        damaged = self.runs / first / "report.json"
        report = model.read_report(damaged)
        cases = (
            ("run_id", []),
            ("export", "export"), ("export", {"declared": 1}),
            ("export", {"marker": "partial"}), ("export", {"marker": {"unmatched": [1]}}),
            ("export", {"marker": {"skipped": {}}}),
            ("export", {"marker": {"changed": [{}]}}), ("export", {"marker": {"changed": [[]]}}),
            ("export", {"marker": {"skipped_total": "5"}}), ("export", {"marker": {"skipped_total": -1}}),
            ("broker", "broker"), ("broker", {"refused": "one"}), ("broker", {"refused": 1, "dropped": False}),
            ("broker", {"refused": 1, "by": [], "dropped": "no"}),
            ("broker", {"refused": 1, "by": [["budget_exceeded", 403]], "dropped": False}),
            ("broker", {"refused": 1, "by": [], "dropped": False, "relay": {"events": 1}}),
            ("broker", {"refused": 0, "benign": [[1, 404, 3]]}),
            ("broker", {"refused": 0, "benign": [["not_found", 404, -3]]}),
            ("broker", {"refused": 0, "latest": [1]}), ("broker", {"refused": 0, "containers": [1]}),
            ("runner_cpu", {"state": "corrupt"}),
        )
        cases += tuple((field, []) for field in ("image", "image_build", "death", "files", "runner_memory",
                                                 "runner_cpu", "export", "broker"))
        for field, value in cases:
            with self.subTest(field=field, value=value):
                model.write_report(damaged, dict(report, meta=dict(report["meta"], **{field: value})))

                self.assertIn("run " + second, self.show("--infra"))
                view = json.loads(self.show("--infra", "--json"))
                self.assertIsNone(view["parts"][0]["infra"])
                self.assertIsNotNone(view["parts"][1]["infra"])
                failure, = json.loads(self.show("--failed", "--json"))["stages"]
                self.assertEqual((failure["part"], failure["reason_code"]), (1, "unreadable_report"))

        # Older cached parts may omit their own identifier and optional fields inside the diagnostics.
        broker = {"refused": 4, "by": [["budget_exceeded", 403, 4]], "dropped": False,
                  "benign": [["not_found", 404, 3]]}
        with_relay = dict(broker, by=[["budget_exceeded", 403, 3], ["relay_busy", None, 1]],
                          relay={"events": 1, "connections": 7})
        for state, digest, shown, changed in (
                ("none", broker, "budget_exceeded 403 ×4", ["repo/result"]),
                ("unavailable", with_relay, "7 relay connection(s)", [{"path": "repo/result"}])):
            with self.subTest(state=state):
                legacy = {"export": {"marker": {"changed": changed}}, "broker": digest,
                          "runner_cpu": {"state": state}}
                model.write_report(damaged, dict(report, meta=legacy))
                view = self.show("--infra")
                self.assertIn("run " + first, view)
                self.assertIn("run " + second, view)
                self.assertIn("not_found 404 ×3", view)
                self.assertIn(shown, view)
                part = json.loads(self.show("--infra", "--json"))["parts"][0]
                self.assertEqual(part["infra"]["runner_cpu"]["state"], state)

        missing_files = {"marker": {"skipped_total": 2}}
        model.write_report(damaged, dict(report, meta=dict(report["meta"], export=missing_files)))
        view = self.show("--infra")
        self.assertIn("2 declared file(s) skipped", view)
        self.assertIn("run " + second, view)

    def test_a_group_of_counters_makes_up_no_reason_why_none_ran(self):
        self.add_part(model.new_mutation("t", [], model.COUNTER, "counter", plan_size=4, done=2))
        self.add_part(model.new_mutation("t", [], model.NONE, "final"))

        class Config:
            runs_dir = self.runs
        lines, _ = group.summary_lines(self.info, group.parts_of(Config, self.info))
        self.assertFalse([l for l in lines if l.startswith("no mutant measured:")], lines)

    def test_bad_stage_log_tails_or_reasons_leave_the_split_summary_and_sibling_available(self):
        self.add_part(self.per_mutant(["Survived"], 1, model.COMPLETE))
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        damaged = self.runs / self.info["parts"][0]["run_id"] / "report.json"
        report = model.read_report(damaged)
        cases = ({"name": None}, {"status": "unknown"},
                 {"tail": [None]}, {"tail": 42}, {"tail": "not a list of lines"},
                 {"reason": 42, "tail": ["test output"]})
        for fields in cases:
            with self.subTest(fields=fields):
                report["stages"] = [dict(model.new_stage("test", "fail"), **fields)]
                model.write_report(damaged, report)
                summary = json.loads(self.show("--json"))
                self.assertEqual(summary["exit"], EXIT_INFRASTRUCTURE)
                first, second = summary["parts"]
                self.assertIsNone(first["report"])
                self.assertEqual(second["report"]["mutation"]["mutants"][0]["status"], "Killed")
                failure, = json.loads(self.show("--failed", "--json"))["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["status"]), (1, "collection", "fail"))

        report["stages"] = [dict(model.new_stage("test", "fail"), tail=["fixture output"])]
        model.write_report(damaged, report)
        failure, = json.loads(self.show("--failed", "--json"))["stages"]
        self.assertEqual((failure["part"], failure["name"], failure["tail"]), (1, "test", ["fixture output"]))

    def test_a_group_still_going_never_says_no_survivors(self):
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE))
        self.add_part(finished=False)
        out = self.show("--survived")
        self.assertNotIn("no survivors", out)
        self.assertIn("partial", out)

    def test_a_group_without_a_mutation_result_says_its_data_is_none(self):
        self.add_part(None)
        for view in ("--timeouts", "--errors"):
            out = self.show(view)
            self.assertNotIn("no mutation results", out)
            self.assertIn("none", out)
        self.assertIn("none", self.show("--survived", "--new"))
        # data that is not complete says so first, and an empty list then is never "no survivors"
        out = self.show("--survived")
        self.assertIn("data incomplete: none", out.splitlines())
        self.assertNotIn("no survivors", out)

    def test_infra_json_of_a_group_is_an_object_per_part(self):
        import json
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE),
                      runner_memory=model.new_runner_memory("final", 100 * 1024 * 1024, 512 * 1024 * 1024, 0, 0))
        self.add_part(finished=False)
        document = json.loads(self.show("--infra", "--json"))
        self.assertEqual(document["group_id"], "demo-mutation-1")
        self.assertEqual(document["parts"][0]["infra"]["runner_memory"]["peak"], 100 * 1024 * 1024)
        self.assertIsNone(document["parts"][1]["infra"])

    def test_infra_shows_each_part_s_memory_and_no_sum(self):
        import contextlib
        import io
        import json
        from progon.cli import cmd_show
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE),
                      runner_memory=model.new_runner_memory("final", 100 * 1024 * 1024, 512 * 1024 * 1024, 1, 1))
        self.add_part(self.per_mutant(["Killed"], 1, model.COMPLETE),
                      runner_memory=model.new_runner_memory("final", 300 * 1024 * 1024, 512 * 1024 * 1024, 2, 2))
        (self.groups / "demo-mutation-1").mkdir()
        (self.groups / "demo-mutation-1" / "group.json").write_text(json.dumps(self.info))

        class Config:
            runs_dir = self.runs
            groups_dir = self.groups
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_show(Config, ["demo-mutation-1", "--infra"])
        memory = [l for l in out.getvalue().splitlines() if "runner memory" in l]
        self.assertEqual(len(memory), 2)
        self.assertIn("100 MiB", memory[0])
        self.assertIn("300 MiB", memory[1])
        self.assertFalse([l for l in memory if "400 MiB" in l or "3 process" in l])


class GroupIdTest(unittest.TestCase):
    """A split group's id is one no run or group has: runs/ and groups/ share one space of ids (store.resolve)."""

    ID = "demo-unit-20251205-020000-%s"

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_group_that_draws_a_taken_id_takes_another_for_itself_and_its_parts(self):
        import subprocess
        import time
        from unittest import mock
        from progon import orchestrate
        from progon.adapters.go import GoAdapter
        from progon.config import Config
        from progon.profile import load_profile
        for taken_in in ("groups", "runs"):
            with self.subTest(taken_in=taken_in):
                home = temp_dir(self)
                project = home / "proj"
                project.mkdir()
                (project / "a.go").write_text("package p\n")
                for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
                    subprocess.run(["git", "-C", str(project), "-c", "user.name=t",
                                    "-c", "user.email=t@example.invalid", *args], check=True, capture_output=True)
                (home / "demo.toml").write_text('schema = 1\nroot = "proj"\n[defaults]\nadapter = "go"\n'
                                                'image = "golang:1.24"\n[kind.unit]\n')
                profile = load_profile(home / "demo.toml", "unit")
                adapter = GoAdapter()
                config = Config(["u@h1"], "/srv/progon", None, "agent", home, [], None, "environment")
                taken = home / taken_in / (self.ID % "d0d6")
                taken.mkdir(parents=True)
                document = "group.json" if taken_in == "groups" else "plan.json"
                (taken / document).write_text('{"id": "the other"}')
                selection = adapter.parse_narrowing([], profile)
                started = []
                gmtime = time.gmtime
                second = time.gmtime(1764900000)
                with mock.patch("progon.store.secrets.token_hex", side_effect=["d0d6", "beef"]), \
                        mock.patch("progon.store.time.gmtime", side_effect=lambda *a: gmtime(*a) if a else second), \
                        mock.patch.object(orchestrate, "start_background",
                                          side_effect=lambda config, run_dir: started.append(run_dir.name)), \
                        mock.patch.object(retention, "ensure_room") as room:
                    group_dir = group.create(config, profile, adapter, [dict(selection), dict(selection)], {})
                new = self.ID % "beef"
                self.assertEqual(group_dir, config.groups_dir / new)
                # (progon-264) one free-space check for the group: every part's snapshot together, two parts
                self.assertEqual(room.call_count, 1)
                self.assertEqual((room.call_args.args[1:3], room.call_args.kwargs["parts"]), (("demo", "unit"), 2))
                self.assertEqual(room.call_args.args[3], sum(retention.dir_bytes(config.runs_dir / name / "src")
                                                             for name in (new + "-p1", new + "-p2")))
                self.assertEqual(group.load(group_dir)["group_id"], new)
                self.assertEqual(started, [new + "-p1", new + "-p2"])
                for name in started:
                    self.assertEqual(store.read_json(config.runs_dir / name / "plan.json")["group"]["id"], new)
                self.assertEqual((taken / document).read_text(), '{"id": "the other"}')
                self.assertEqual([p.name for p in taken.iterdir()], [document])
                if taken_in == "runs":
                    self.assertFalse((config.groups_dir / (self.ID % "d0d6")).exists())
                # (progon-264) a refusal before any part starts leaves no part and no group
                before = (sorted(p.name for p in config.runs_dir.iterdir()),
                          sorted(p.name for p in config.groups_dir.iterdir()))
                with mock.patch.object(orchestrate, "start_background") as start, \
                        mock.patch.object(retention, "ensure_room",
                                          side_effect=ProgonError("snapshot", "estimated: only 1 MiB free")), \
                        self.assertRaises(ProgonError):
                    group.create(config, profile, adapter, [dict(selection), dict(selection)], {})
                start.assert_not_called()
                self.assertEqual((sorted(p.name for p in config.runs_dir.iterdir()),
                                  sorted(p.name for p in config.groups_dir.iterdir())), before)


class ResolveTest(unittest.TestCase):
    def setUp(self):
        home = temp_dir(self)
        self.runs, self.groups = home / "runs", home / "groups"
        for run_id in ("p-mutation-1-ab12", "p-mutation-1-cd34-p1", "p-mutation-1-cd34-p2"):
            (self.runs / run_id).mkdir(parents=True)
            (self.runs / run_id / "plan.json").write_text("{}")
        (self.groups / "p-mutation-1-cd34").mkdir(parents=True)
        (self.groups / "p-mutation-1-cd34" / "group.json").write_text("{}")

    def test_a_prefix_of_a_group_and_its_parts_names_the_group(self):
        self.assertEqual(store.resolve(self.runs, self.groups, "p-mutation-1-cd"),
                         ("group", self.groups / "p-mutation-1-cd34"))

    def test_a_part_is_a_run(self):
        self.assertEqual(store.resolve(self.runs, self.groups, "p-mutation-1-cd34-p2"),
                         ("run", self.runs / "p-mutation-1-cd34-p2"))

    def test_a_prefix_of_a_run_and_a_group_is_ambiguous(self):
        with self.assertRaises(UsageError):
            store.resolve(self.runs, self.groups, "p-mutation-1-")


class SplitOwnerTest(ModeCase):
    """The owner of a split run (docs/configuration.md "The run owner"): worked out once for the command, before any
    VM; every part carries it, and each identity variable it leaves out is one line for the whole command."""

    HOST = "tester@vm.invalid"  # ModeCase's one VM
    SPLIT = ("--split", "2", "./calc", "./shape")

    def setUp(self):
        super().setUp()
        for name in (cli.AUTO_UPDATED, cli.OWNER_WARNED, "PROGON_ENV_SCRIPT") + \
                tuple(name for _, name in IDENTITY_VARIABLES):
            os.environ.pop(name, None)
        self.sample("gomutants")
        (self.repo / "shape").mkdir()
        (self.repo / "shape" / "shape.go").write_text("package shape\n\nfunc Area(w, h int) int {\n\treturn w * h\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "a second package")
        self.config = Path(os.environ["PROGON_CONFIG"])

    def run_table(self, run):
        """The config file with `run` as the body of its [run] table; PROGON_OWNER unset."""
        self.config.write_text("[run]\n" + run)
        os.environ.pop("PROGON_OWNER", None)

    def test_wait_ends_for_the_failed_launch_and_the_part_that_never_started(self):
        import errno
        from progon import orchestrate

        self.run_table('owner = "team"\n')
        start = orchestrate.start_background

        def fail_spawn(config, run_dir):
            with mock.patch("progon.orchestrate.subprocess.Popen", side_effect=OSError(errno.EAGAIN, "fork")):
                start(config, run_dir)

        with mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()), \
                mock.patch("progon.group.create", side_effect=CREATE), \
                mock.patch("progon.orchestrate.start_background", side_effect=fail_spawn):
            code, out, err = self.run_("--background", *self.SPLIT)
        self.assertEqual(code, EXIT_INFRASTRUCTURE, out + err)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["status", "last", "--json"]), 0)
        status = json.loads(out.getvalue())
        self.assertEqual(status["exit"], EXIT_INFRASTRUCTURE)
        self.assertEqual([p["status"] for p in status["parts"]], ["lost", "lost"])
        with mock.patch("time.sleep", side_effect=AssertionError("waited for an abandoned part")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.cmd_wait(cli.load_config(), ["last"]), EXIT_INFRASTRUCTURE)

    def test_an_unusable_owner_source_stops_a_split_run_before_any_vm(self):
        # a split run stops at an unusable source before any VM; the auto-update is on, as for an installed pyz
        fake = FakeVms({self.HOST: hello("99.0.0+aaa1111")}, {self.HOST: "scp exit 1: denied"})
        pyz = self.root / "progon"
        pyz.write_bytes(b"old pyz")
        os.environ["CLAUDE_CODE_SESSION_ID"] = "my_session/bad"
        cases = ((("PROGON_OWNER",), {"PROGON_OWNER": "-1"}, None, "me"),
                 (("run.owner in", self.config.name), {}, 'owner = "-"\n', "me"),
                 (("<user>@<hostname>",), {}, "", "-x"))
        with mock.patch("progon.server.SshTransport", return_value=fake), \
                mock.patch("progon.cli.auto_update", AUTO_UPDATE), \
                mock.patch("progon.server.local_transport", LOCAL_TRANSPORT), \
                mock.patch("progon.cli.running_pyz", return_value=pyz):
            for named, env, run, user in cases:
                with self.subTest(source=named[0]):
                    self.config.unlink(missing_ok=True)
                    with mock.patch.dict(os.environ, env), mock.patch("getpass.getuser", return_value=user), \
                            mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
                        if run is not None:
                            self.run_table(run)
                        code, out, err = self.run_(*self.SPLIT)
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertEqual(fake.commands, [])  # not even the hello of the auto-update
                    last = out.splitlines()[-1]
                    self.assertTrue(last.startswith("configuration error: stage=config "), out)
                    for part in named:
                        self.assertIn(part, last)
                    self.assertNotIn("CLAUDE_CODE_SESSION_ID", err)
            # the control on the same doubles: a usable source asks the VM, and the parts go on to their preparation
            self.run_table('owner = "team"\n')
            with mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare) as prepare:
                self.run_(*self.SPLIT)
            self.assertEqual(fake.commands, [(self.HOST, "hello")])
            prepare.assert_called()

    def test_the_parts_carry_the_owner_of_the_command_and_its_lines_come_once(self):
        # the owner is worked out once per command and kept for every part; a new command works it out again
        started = []
        with mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()), \
                mock.patch("progon.orchestrate.start_background",
                           side_effect=lambda config, run_dir: started.append(run_dir)):
            self.run_table('owner = "team"\nowner_env = ["MY_A", "MY_GOOD"]\n')
            os.environ.update({"MY_A": "my_a/bad", "MY_GOOD": "g1"})

            def run_parts():
                started.clear()
                code, out, err = self.run_("--background", *self.SPLIT)
                self.assertEqual(code, 0, out + err)
                self.assertEqual(len(started), 2)
                assert_warned_once(self, out, err, "MY_A", "my_a/bad")
                return [json.loads((run_dir / "run.json").read_text())["owner"] for run_dir in started]

            # (a) the parts of one command: one owner
            owners = run_parts()
            self.assertEqual(len(set(owners)), 1, owners)
            self.assertIn("MY_GOOD=g1", owners[0])

            # (b) a value that changes after the command worked its owner out, before the parts are prepared
            def create(*args, **kwargs):
                os.environ["MY_GOOD"] = "g2"
                return CREATE(*args, **kwargs)

            with mock.patch("progon.group.create", side_effect=create):
                owners = run_parts()
            self.assertEqual(["MY_GOOD=g1" in owner for owner in owners], [True, True], owners)

            # (c) a new command takes the value it finds
            self.assertEqual(os.environ["MY_GOOD"], "g2")
            owners = run_parts()
            self.assertEqual(["MY_GOOD=g2" in owner for owner in owners], [True, True], owners)


if __name__ == "__main__":
    unittest.main()
