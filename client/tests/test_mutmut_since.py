"""mutmut `--since`: the mutants of the changed functions, through mutmut's own name patterns.

Fixtures are real mutmut 3.8.1 runs over tests/samples/python-mutation (pytest 8.3, Python 3.12):
- `mutmut-since/`: `--since HEAD~1` after `return 0` in `sign` became `return 0 * v`;
- `mutmut-since-nothing/`: `--since HEAD~1` after a commit that only added a test (its patterns match no mutant).
"""

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

from progon.adapters.base import TestContext
from progon.adapters.mutmut import MutmutAdapter, function_spans, mutant_module
from progon.script import PROGON_TOOL, _progress_function
from progon.since import compute
from progon.errors import NothingToMutate, ProgonError, UsageError
from progon.profile import load_profile

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
SAMPLE = Path(__file__).parent / "samples" / "python-mutation"

PROFILE = """
schema = 1
root = "repo"
[defaults]
adapter = "mutmut"
image = "python:3.12"
timeout_seconds = 900
test_timeout_seconds = 300
%s
[kind.mutation]
%s
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


class NamesTest(unittest.TestCase):
    def test_module_names_as_mutmut_makes_them(self):
        cases = {"calc/core.py": "calc.core", "src/pkg/mod.py": "pkg.mod", "src/pkg/__init__.py": "pkg",
                 "lib/src/a.py": "lib.src.a", "tool.py": "tool"}
        for path, module in cases.items():
            with self.subTest(path=path):
                self.assertEqual(mutant_module(path), module)

    def test_functions_and_methods_with_their_lines(self):
        source = textwrap.dedent("""\
            import functools

            X = 1


            @functools.cache
            def top(a):
                def inner():
                    return a
                return inner()


            class Box:
                size = 2

                def grow(self):
                    return self.size + 1

                async def fetch(self):
                    return 1

                class Inner:
                    def hidden(self):
                        return 0
            """)
        self.assertEqual(function_spans(source),
                         {"x_top": (6, 10), "xǁBoxǁgrow": (16, 17), "xǁBoxǁfetch": (19, 20)})


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class ApplySinceTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.repo = self.directory / "repo"
        shutil.copytree(SAMPLE, self.repo, ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "calc" / "broken.py").write_text("def f(:\n    pass\n")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "sample")

    def profile(self, defaults="", kind=""):
        path = self.directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % (defaults, kind)))
        return load_profile(path, "mutation")

    def since(self, changes):
        return {"ref": "main", "base": "abc", "changes": changes}

    def test_changed_lines_select_the_functions_they_are_in(self):
        # core.py: sign is lines 9-14, Meter.over lines 21-22, the blank lines between them belong to nothing.
        changes = {"calc/core.py": [[14, 14], [15, 16], [22, 22]], "tests/test_core.py": [[1, 1]]}
        selection = MutmutAdapter().apply_since({"targets": [], "since": None}, self.since(changes), self.profile())
        # The changed import line of the test file is in no function either.
        self.assertEqual(selection["targets"], ["calc.core.x_sign__mutmut_*", "calc.core.xǁMeterǁover__mutmut_*"])
        self.assertEqual(selection["since"]["granularity"], "function")

    def test_file_granularity_selects_every_function_of_a_changed_file(self):
        profile = self.profile(kind='[kind.mutation.options]\nsince_granularity = "file"')
        selection = MutmutAdapter().apply_since({"targets": []}, self.since({"calc/core.py": [[14, 14]]}), profile)
        self.assertEqual(selection["targets"], ["calc.core.x_*", "calc.core.xǁ*"])

    def test_a_file_the_client_cannot_parse_is_selected_whole_with_a_note(self):
        selection = MutmutAdapter().apply_since({"targets": []}, self.since({"calc/broken.py": [[1, 1]]}),
                                                self.profile())
        self.assertEqual(selection["targets"], ["calc.broken.x_*", "calc.broken.xǁ*"])
        self.assertIn("calc/broken.py or its base cannot be parsed", selection["since"]["notes"][0])

    def test_a_change_outside_every_function_is_refused(self):
        (self.repo / "calc" / "core.py").write_text("LIMIT = 3\n" + (self.repo / "calc" / "core.py").read_text())
        with self.assertRaises(NothingToMutate):
            MutmutAdapter().apply_since({"targets": []}, self.since({"calc/core.py": [[1, 1]]}), self.profile())

    def test_named_targets_are_refused_with_since(self):
        with self.assertRaises(UsageError):
            MutmutAdapter().apply_since({"targets": ["calc.core.x_sign*"]}, self.since({"calc/core.py": [[14, 14]]}),
                                        self.profile())

    def test_lines_only_removed_belong_to_the_function_around_them(self):
        core = self.repo / "calc" / "core.py"
        lines = core.read_text().splitlines(keepends=True)
        # Lines 12-13 are `if v < 0:` / `return -1` of sign; lines 1-8 are clamp and the blank lines after it.
        core.write_text("".join(lines[8:11] + lines[13:]))
        since = compute(self.profile(), "HEAD")
        self.assertEqual(since["changes"], {})
        self.assertEqual(since["deletions"], {"calc/core.py": [0, 3]})
        selection = MutmutAdapter().apply_since({"targets": []}, since, self.profile())
        self.assertEqual(selection["targets"], ["calc.core.x_sign__mutmut_*"])
        profile = self.profile(kind='[kind.mutation.options]\nsince_granularity = "file"')
        self.assertEqual(MutmutAdapter().apply_since({"targets": []}, since, profile)["targets"],
                         ["calc.core.x_*", "calc.core.xǁ*"])

    def commit(self, name, text):
        (self.repo / name).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", name)

    def test_a_removed_first_decorator_selects_its_method(self):
        self.commit("calc/box.py", "class Box:\n    @staticmethod\n    def make():\n        return 1\n")
        (self.repo / "calc/box.py").write_text("class Box:\n    def make():\n        return 1\n")
        selection = MutmutAdapter().apply_since({"targets": []}, compute(self.profile(), "HEAD"), self.profile())
        self.assertEqual(selection["targets"], ["calc.box.xǁBoxǁmake__mutmut_*"])

    def test_the_base_of_a_source_below_the_top_of_its_git_tree_is_read(self):
        # The profile's source is a subdirectory of the git tree (root = "../client" in a monorepo): the removed
        # lines are mapped through the base's text at the same source-relative path, with no note.
        outer = self.directory / "outer"
        shutil.copytree(SAMPLE, outer / "repo", ignore=shutil.ignore_patterns("__pycache__"))
        (outer / "repo" / "calc" / "box.py").write_text(
            "class Box:\n    @staticmethod\n    def make():\n        return 1\n")
        git(outer, "init", "-q")
        git(outer, "add", "-A")
        git(outer, "commit", "-qm", "sample")
        (outer / "repo" / "calc" / "box.py").write_text("class Box:\n    def make():\n        return 1\n")
        (outer / "sample.toml").write_text(textwrap.dedent(PROFILE % ("", "")))
        profile = load_profile(outer / "sample.toml", "mutation")
        selection = MutmutAdapter().apply_since({"targets": []}, compute(profile, "HEAD"), profile)
        self.assertEqual(selection["targets"], ["calc.box.xǁBoxǁmake__mutmut_*"])
        self.assertEqual(selection["since"]["notes"], [])

    def test_a_function_removed_right_after_another_selects_neither(self):
        self.commit("calc/pair.py", "def a():\n    return 1\ndef b():\n    return 2\n")
        (self.repo / "calc/pair.py").write_text("def a():\n    return 1\n")
        with self.assertRaises(NothingToMutate):
            MutmutAdapter().apply_since({"targets": []}, compute(self.profile(), "HEAD"), self.profile())

    def test_paths_git_writes_with_a_tab_or_quotes_keep_their_names(self):
        names = ("calc/my mod.py", "calc/\u00fcber.py")
        for name in names:
            self.commit(name, "def f():\n    return 1\n")
        for name in names:
            (self.repo / name).write_text("def f():\n    return 2\n")
        (self.repo / "calc/core.py").write_text((self.repo / "calc/core.py").read_text() + "\n\ndef g():\n    return 3\n")
        since = compute(self.profile(), "HEAD")
        self.assertEqual(sorted(since["changes"]), ["calc/core.py", "calc/my mod.py", "calc/\u00fcber.py"])
        self.assertEqual(since["changes"]["calc/my mod.py"], [[2, 2]])

    def test_a_removed_function_alone_selects_nothing(self):
        core = self.repo / "calc" / "core.py"
        core.write_text("".join(core.read_text().splitlines(keepends=True)[8:]))
        since = compute(self.profile(), "HEAD")
        with self.assertRaises(NothingToMutate):
            MutmutAdapter().apply_since({"targets": []}, since, self.profile())

    def test_each_changed_function_is_a_split_unit(self):
        changes = {"calc/core.py": [[14, 14], [22, 22]]}
        selection = MutmutAdapter().apply_since({"targets": []}, self.since(changes), self.profile())
        units = MutmutAdapter().split_units(selection, self.profile(), False, self.since(changes), {})
        self.assertEqual(units, [("calc.core.x_sign__mutmut_*", 1), ("calc.core.xǁMeterǁover__mutmut_*", 1)])
        part = MutmutAdapter().part_selection(selection, ["calc.core.xǁMeterǁover__mutmut_*"])
        self.assertEqual((part["targets"], part["since"]["ref"]), (["calc.core.xǁMeterǁover__mutmut_*"], "main"))

    def test_an_unknown_granularity_is_refused(self):
        with self.assertRaises(ProgonError):
            self.profile(kind='[kind.mutation.options]\nsince_granularity = "line"')


class CollectTest(unittest.TestCase):
    def test_only_the_changed_function_is_reported(self):
        selection = {"targets": ["calc.core.x_sign__mutmut_*"],
                     "since": {"ref": "HEAD~1", "granularity": "function", "notes": []}}
        _, _, mutation = MutmutAdapter().collect(FIXTURES / "mutmut-since", {}, selection)
        self.assertEqual({m["id"].split("__mutmut_")[0] for m in mutation["mutants"]}, {"calc.core.x_sign"})
        # sign(0) is never checked, so mutants of its zero branch survive.
        self.assertIn(14, {m["location"]["start"]["line"] for m in mutation["mutants"] if m["status"] == "Survived"})
        self.assertIn("--since HEAD~1", mutation["notes"][0])

    def test_patterns_that_match_no_mutant_are_no_mutant_measured_with_the_reason(self):
        selection = {"targets": ["tests.test_core.x_test_extra__mutmut_*"],
                     "since": {"ref": "HEAD~1", "granularity": "function", "notes": []}}
        _, _, mutation = MutmutAdapter().collect(FIXTURES / "mutmut-since-nothing", {}, selection)
        self.assertEqual(mutation["mutants"], [])
        self.assertIn("no mutant matches the changed functions", mutation["notes"][-1])


# `mutmut`: `run` prints $STUB_OUTPUT and exits $STUB_EXIT; `results` and `show` print nothing.
STUB = """#!/bin/sh
case "$1" in
  run) printf '%s\\n' "$STUB_OUTPUT"; exit "$STUB_EXIT" ;;
esac
exit 0
"""
NOTHING = ("Traceback (most recent call last):\n    assert filtered_mutants, f\"Filtered for specific mutants, but "
           "nothing matches\\n\\nFilter: {mutant_names}\"\nAssertionError: Filtered for specific mutants, but nothing "
           "matches")


@unittest.skipUnless(shutil.which("sh") and shutil.which("python3"), "sh or python3 is not installed here")
class RunnerExitTest(unittest.TestCase):
    """The generated fragment in sh with a stub `mutmut`: which exit the run keeps."""

    def exit_of(self, output, code, since=True, wrapper=False):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("W", "P", "report", "bin"):
            (directory / name).mkdir()
        (directory / "bin" / "mutmut").write_text(STUB)
        os.chmod(directory / "bin" / "mutmut", 0o755)
        kind = '[kind.mutation.options]\nwrapper = ["sh", "-c", "shift; \\"$@\\"", "guard"]' if wrapper else ""
        path = directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % ("broker = true" if wrapper else "", kind)))
        profile = load_profile(path, "mutation")
        selection = {"targets": ["calc.core.x_sign__mutmut_*"]}
        if since:
            selection["since"] = {"ref": "main", "base": "abc", "granularity": "function", "notes": []}
        ctx = TestContext(str(directory), str(directory / "report"), str(directory / "exit"), str(directory / "W"),
                          str(directory), 1, repo_dir=str(directory))
        script = "\n".join(["set -u", "W=%s" % (directory / "W"), "P=%s" % (directory / "P")]
                           + _progress_function(MutmutAdapter()) + PROGON_TOOL
                           + [MutmutAdapter().test_fragment(profile, selection, ctx)])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), STUB_OUTPUT=output,
                   STUB_EXIT=str(code), HOME=str(directory))
        subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=True, timeout=60)
        return (directory / "exit").read_text().strip()

    def test_no_match_of_since_patterns_is_no_failure_of_the_command(self):
        self.assertEqual(self.exit_of(NOTHING, 1), "0")

    def test_other_exits_stay(self):
        cases = {"the wrapper's final verification failed after a no-match": (NOTHING, 71, True, True),
                 "the wrapper's guard stopped the tool": (NOTHING, 70, True, True),
                 "another failure of mutmut": ("Traceback\nValueError: broken config", 1, True, False),
                 "a no-match without --since": (NOTHING, 1, False, False)}
        for name, (output, code, since, wrapper) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.exit_of(output, code, since, wrapper), str(code))


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk") and shutil.which("python3"),
                     "sh, awk or python3 is not installed here")
class SelectedCounterTest(unittest.TestCase):
    """The live counter of a run with patterns counts the mutants the patterns select, not every mutant mutmut made.

    The real `mutmut-since` run selected `calc.core.x_sign__mutmut_*`: mutmut's counter ends at `9/13` (13 mutants of
    calc/core.py), and `mutmut results --all true` lists 9 x_sign mutants measured and the 4 others not checked. The
    stub `mutmut` prints that run's output over a mutants/ whose .meta holds the keys that listing names."""

    PATTERNS = ["calc.core.x_sign__mutmut_*"]

    def counter(self, targets, meta=True):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("W", "P", "report", "bin"):
            (directory / name).mkdir()
        (directory / "bin" / "mutmut").write_text(STUB)
        os.chmod(directory / "bin" / "mutmut", 0o755)
        if meta:
            names = [line.strip().rpartition(": ")[0]
                     for line in (FIXTURES / "mutmut-since" / "results.txt").read_text().splitlines()]
            (directory / "mutants" / "calc").mkdir(parents=True)
            (directory / "mutants" / "calc" / "core.py.meta").write_text(
                json.dumps({"exit_code_by_key": dict.fromkeys(names)}))
        path = directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % ("", "")))
        profile = load_profile(path, "mutation")
        selection = {"targets": targets}
        ctx = TestContext(str(directory), str(directory / "report"), str(directory / "exit"), str(directory / "W"),
                          str(directory), 1, repo_dir=str(directory))
        script = "\n".join(["set -u", "W=%s" % (directory / "W"), "P=%s" % (directory / "P")]
                           + _progress_function(MutmutAdapter()) + PROGON_TOOL
                           + [MutmutAdapter().test_fragment(profile, selection, ctx)])
        output = (FIXTURES / "mutmut-since" / "stream.log").read_text()
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), STUB_OUTPUT=output,
                   STUB_EXIT="0", HOME=str(directory))
        subprocess.run(["sh", "-c", script], env=env, cwd=directory, capture_output=True, check=True, timeout=60)
        return (directory / "P" / "mutants.tsv").read_text()

    def test_the_total_is_the_selected_mutants(self):
        self.assertEqual(self.counter(self.PATTERNS), "9\t9\t6\n")

    def test_mutmut_total_stays_without_patterns_or_a_count(self):
        cases = {"no patterns: mutmut measures every mutant it made": ([], True),
                 "the selected mutants cannot be counted (no .meta)": (self.PATTERNS, False)}
        for name, (targets, meta) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.counter(targets, meta), "9\t13\t6\n")

    def test_a_meta_file_read_while_mutmut_rewrites_it_is_read_again(self):
        from progon.adapters.mutmut_selected import selected
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        meta = directory / "core.py.meta"
        whole = json.dumps({"exit_code_by_key": {"calc.core.x_sign__mutmut_1": None, "calc.core.x_clamp__mutmut_1": 1}})
        meta.write_text(whole[:len(whole) // 2])  # cut, as mutmut leaves it mid-write
        writer = threading.Timer(0.5, meta.write_text, [whole])
        writer.start()
        self.addCleanup(writer.cancel)
        self.assertEqual(selected(self.PATTERNS, directory), 1)


if __name__ == "__main__":
    unittest.main()
