"""mutmut `--since`: the mutants of the changed functions, through mutmut's own name patterns.

Fixtures are real mutmut 3.8.1 runs over tests/samples/python-mutation (pytest 8.3, Python 3.12):
- `mutmut-since/`: `--since HEAD~1` after `return 0` in `sign` became `return 0 * v`;
- `mutmut-since-nothing/`: `--since HEAD~1` after a commit that only added a test (its patterns match no mutant).
"""

import fnmatch
import json
import os
import select
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from progon.adapters.base import TestContext
from progon.adapters.mutmut import MutmutAdapter, function_spans, mutant_module
from progon.live import ProgressPrinter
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
    def test_only_a_confirmed_source_set_can_train_the_estimate(self):
        from types import SimpleNamespace
        from progon import estimate, model, store

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "core.py"
            source.write_text("def f():\n    return True\n")
            selection = {"targets": ["core.*"], "since": None}
            adapter = MutmutAdapter()
            units, unknown, covers = estimate.known(
                adapter.split_units(selection, SimpleNamespace(workdir="."), True, None, {"src/core.py": source}))
            work = estimate.work_of(units, "function-lines", unknown, covers)
            cases = [(["src/core.py"], (12, 1)), (["src/other.py"], (None, 0)), (None, (None, 0))]
            for index, (recorded, expected) in enumerate(cases):
                with self.subTest(recorded=recorded):
                    run = root / str(index) / "run"
                    results = run / "results" / "mutmut"
                    results.mkdir(parents=True)
                    (results / "results.txt").write_text("core.x_f__mutmut_1: killed\n")
                    if recorded is not None:
                        (results / "mutmut-sources.json").write_text(json.dumps(recorded))
                    _, _, mutation = adapter.collect(results, {}, selection)
                    store.write_json(run / "plan.json", {"project": "demo", "kind": "mutation", "work": work})
                    report = model.new_report({"seconds": 24})
                    report["mutation"] = mutation
                    model.write_report(run / "report.json", report)
                    self.assertEqual(estimate.speed(run.parent, "demo", "mutation", "function-lines"), expected)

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


def counter_line(done, total, survived):
    """A counter line as mutmut 3.8.1 to 3.10.0 prints it (`print_stats`; real ones in mutmut-since/stream.log)."""
    return ("⠸ %d/%d  \U0001f389 0 \U0001fae5 0  ⏰ 0  \U0001f914 0  \U0001f641 %d  \U0001f507 0  "
            "\U0001f9d9 0" % (done, total, survived))


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "sh or awk is not installed here")
class CounterFilterTest(unittest.TestCase):
    """mutmut_progress.awk with a stand-in for mutmut_selected.py in PROGON_MUTMUT_SELECTED that answers
    `<selected> <done outside> <survived outside>`: mutants.tsv after each counter line, read while the filter runs."""

    MARKER_SECONDS = 30  # how long a marker may take to come back before the filter counts as stuck (it is killed)

    def states(self, answer, counters, exit_code=0):
        """mutants.tsv after each of `counters` ((done, total, survived) lines), and the arguments of each run of the
        stand-in; `answer` None: no PROGON_MUTMUT_SELECTED."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        env = dict(os.environ)
        env.pop("PROGON_MUTMUT_SELECTED", None)
        if answer is not None:
            (directory / "selected.sh").write_text("printf '%%s\\n' \"$*\" >> '%s'\nprintf '%%s\\n' '%s'\nexit %d\n"
                                                   % (directory / "calls", answer, exit_code))
            env["PROGON_MUTMUT_SELECTED"] = str(directory / "selected.sh")
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(MutmutAdapter()) + ["progon_progress"])
        process = subprocess.Popen(["sh", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        self.addCleanup(process.kill)
        states = []
        for number, (done, total, survived) in enumerate(counters):
            # a line after the counter, echoed only once the filter is done with the counter line
            marker = ("sync %d\n" % number).encode()
            process.stdin.write(counter_line(done, total, survived).encode() + b"\n" + marker)
            process.stdin.flush()
            self.wait_for(process, marker)
            states.append((directory / "mutants.tsv").read_text())
        process.stdin.close()
        process.wait(timeout=60)
        calls = directory / "calls"
        return states, calls.read_text().splitlines() if calls.exists() else []

    def wait_for(self, process, marker):
        """Read the filter's output up to the line `marker`; a filter that holds it back past MARKER_SECONDS (its
        output buffered) or ends first fails the test, killed."""
        deadline, seen = time.monotonic() + self.MARKER_SECONDS, b""
        descriptor = process.stdout.fileno()
        while not (seen.startswith(marker) or b"\n" + marker in seen):
            left = deadline - time.monotonic()
            ready = select.select([descriptor], [], [], max(0, left))[0] if left > 0 else []
            chunk = os.read(descriptor, 4096) if ready else b""
            if not chunk:
                process.kill()
                self.fail("the filter %s before it echoed %r" % ("ended" if ready else "held its output back", marker))
            seen += chunk

    def test_a_filter_that_holds_its_output_back_fails_in_time_and_is_killed(self):
        process = subprocess.Popen(["sh", "-c", "cat > /dev/null"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(process.stdin.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        self.MARKER_SECONDS = 0.5
        started = time.monotonic()
        with self.assertRaises(self.failureException):
            self.wait_for(process, b"sync 0\n")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(process.wait(timeout=10), -9)

    def test_every_counter_line_counts_the_selected_mutants(self):
        states, calls = self.states("9 0 0", [(1, 13, 0), (4, 13, 1)])
        self.assertEqual(states, ["1\t9\t0\n", "4\t9\t1\n"])
        self.assertEqual(calls, ["13"])  # once, at the first counter line, with mutmut's total
        lines = []
        printer = ProgressPrinter(lines.append, interval=0)
        printer.update({"progon/mutants.tsv": states[0]}, now=100)
        printer.update({"progon/mutants.tsv": states[1]}, now=160)
        # 3 mutants in 60 s, 5 of the 9 left: 100 s
        self.assertEqual(lines[-1], "mutation: 4/9 mutants, 1 survived, ~2m left")

    def test_done_and_survived_outside_the_selection_are_left_out(self):
        # 4 mutants outside the patterns had an exit code before the run (1 of them survived): mutmut counts them
        states, _ = self.states("9 4 1", [(6, 13, 2)])
        self.assertEqual(states, ["2\t9\t1\n"])

    def test_without_a_count_the_counter_stays_mutmut_s(self):
        cases = {"no command (a wrapper)": (None, 0), "the command fails": ("", 1), "a selection of none": ("0 0 0", 0),
                 "not three numbers": ("9", 0)}
        for name, (answer, code) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.states(answer, [(1, 13, 0)], code)[0], ["1\t13\t0\n"])

    def test_a_count_the_counter_passes_gives_way_to_mutmut_s_for_the_rest(self):
        states, _ = self.states("2 0 0", [(1, 13, 0), (3, 13, 0), (2, 13, 0)])
        self.assertEqual(states, ["1\t2\t0\n", "3\t13\t0\n", "2\t13\t0\n"])


class FakeData:
    def __init__(self, path, codes):
        self.path, self.exit_code_by_key = path, codes


class FakeMutmut:
    """mutmut's functions for `counts`: patterns are the arguments as given; `collect` selects as mutmut does (equality
    or fnmatch). A file read while mutmut rewrites it: `unreadable` times first a decoding error (mutmut 3.8.1), or
    `torn` times first its data loaded without mutants and no error (3.9.0, 3.10.0: `SourceFileMutationData.load`)."""

    def __init__(self, by_path, unreadable=0, torn=0):
        self.by_path, self.unreadable, self.torn, self.collected = by_path, unreadable, torn, 0

    def patterns(self, arguments):
        return list(arguments)

    def collect(self, patterns):
        self.collected += 1
        if self.unreadable:
            self.unreadable -= 1
            raise json.JSONDecodeError("Expecting value", "", 0)
        by_path = dict(self.by_path)
        if self.torn:
            self.torn -= 1
            first = next(iter(by_path))
            by_path[first] = FakeData(first, {})
        return ([(data, key, code) for data in by_path.values() if isinstance(data.exit_code_by_key, dict)
                 for key, code in data.exit_code_by_key.items()
                 if key in patterns or any(fnmatch.fnmatch(key, p) for p in patterns)], by_path)

    def survived(self, code):
        return int(code == 0)


class SelectedCountsTest(unittest.TestCase):
    """mutmut_selected.counts: the selection's size and what mutmut's counter counts outside it. by_path() holds 6
    mutants, the total mutmut's counter shows for it."""

    TOTAL = 6

    def by_path(self):
        return {"calc/core.py": FakeData("calc/core.py", {"calc.core.x_sign__mutmut_1": None,
                                                          "calc.core.x_sign__mutmut_2": 1,
                                                          "calc.core.x_clamp__mutmut_1": 0,
                                                          "calc.core.x_clamp__mutmut_2": None}),
                "calc/sub/deep.py": FakeData("calc/sub/deep.py", {"calc.sub.deep.x_f__mutmut_1": 0,
                                                                  "calc.sub.deep.x_g__mutmut_1": 1})}

    def test_two_files_and_overlapping_patterns(self):
        from progon.adapters.mutmut_selected import counts
        patterns = ["calc.core.x_sign*", "calc.sub.deep.x_f*", "calc.*.x_f*"]
        # selected: both x_sign and x_f (named twice); outside with a code: x_clamp 1 (survived), x_g 1
        self.assertEqual(counts(patterns, self.TOTAL, FakeMutmut(self.by_path())), (3, 2, 1))

    def test_what_cannot_be_counted(self):
        from progon.adapters.mutmut_selected import NoCount, counts
        wrong = dict(self.by_path(), **{"calc/bad.py": FakeData("calc/bad.py", [])})
        cases = {"no patterns": ([], self.by_path(), self.TOTAL),
                 "patterns selecting nothing": (["other.*"], self.by_path(), self.TOTAL),
                 "exit_code_by_key that is no mapping": (["calc.core.x_sign*"], wrong, self.TOTAL),
                 "data that never holds mutmut's total": (["calc.core.x_sign*"], self.by_path(), self.TOTAL + 1)}
        for name, (patterns, by_path, total) in cases.items():
            with self.subTest(name):
                with self.assertRaises(NoCount):
                    counts(patterns, total, FakeMutmut(by_path), sleep=lambda seconds: None)

    def test_data_read_while_mutmut_rewrites_it_is_read_again(self):
        from progon.adapters.mutmut_selected import ATTEMPTS, NoCount, PAUSE, counts
        # mutmut 3.8.1 fails on such a file; 3.9.0 and 3.10.0 load it without mutants, which only the total tells
        for name, kind in {"a decoding error": "unreadable", "data loaded without mutants": "torn"}.items():
            with self.subTest(name):
                pauses = []
                fake = FakeMutmut(self.by_path(), **{kind: 2})
                self.assertEqual(counts(["calc.core.x_sign*"], self.TOTAL, fake, sleep=pauses.append), (2, 3, 2))
                self.assertEqual((pauses, fake.collected), ([PAUSE, PAUSE], 3))
                never = FakeMutmut(self.by_path(), **{kind: ATTEMPTS + 1})
                with self.assertRaises(NoCount):
                    counts(["calc.core.x_sign*"], self.TOTAL, never, sleep=lambda seconds: None)
                self.assertEqual(never.collected, ATTEMPTS)


# A `mutmut` package with what mutmut_selected.py uses of mutmut 3.8.1 to 3.10.0: `run.make_context(...).params`
# (click's parse: `--max-children` takes a value, every other argument is a name pattern),
# `collect_source_file_mutation_data` over mutants/**/*.meta (with its assertion when nothing matches) and
# `stats.status_by_exit_code`.
FAKE_MUTMUT_MAIN = '''
import fnmatch, json
from pathlib import Path

class _Context:
    def __init__(self, params):
        self.params = params

class _Run:
    def make_context(self, name, args):
        args, names = list(args), []
        while args:
            argument = args.pop(0)
            if argument == "--max-children":
                args.pop(0)
            else:
                names.append(argument)
        return _Context({"mutant_names": tuple(names), "max_children": None})

run = _Run()

class _Data:
    pass

def collect_source_file_mutation_data(*, mutant_names):
    by_path = {}
    for meta in sorted(Path("mutants").rglob("*.meta")):
        data = _Data()
        data.path = str(meta)
        data.exit_code_by_key = json.loads(meta.read_text())["exit_code_by_key"]
        by_path[data.path] = data
    mutants = [(d, k, v) for d in by_path.values() for k, v in d.exit_code_by_key.items()]
    if mutant_names:
        mutants = [(d, k, v) for d, k, v in mutants
                   if k in mutant_names or any(fnmatch.fnmatch(k, n) for n in mutant_names)]
        assert mutants, "Filtered for specific mutants, but nothing matches"
    return mutants, by_path
'''
FAKE_MUTMUT_STATS = '''
from collections import defaultdict
status_by_exit_code = defaultdict(lambda: "suspicious", {1: "killed", 0: "survived", None: "not checked"})
'''
# The `mutmut` launcher as an installer writes it, a Python script: `run` prints $STUB_OUTPUT and exits $STUB_EXIT.
PYTHON_STUB = """#!/usr/bin/env python3
import os, sys
if sys.argv[1:2] == ["run"]:
    print(os.environ["STUB_OUTPUT"])
    sys.exit(int(os.environ["STUB_EXIT"]))
"""
# An interpreter that does not see the `mutmut` package of the launcher's (-I: PYTHONPATH ignored).
OTHER_PYTHON = '#!/bin/sh\nexec python3 -I "$@"\n'


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk") and shutil.which("python3"),
                     "sh, awk or python3 is not installed here")
class SelectedCounterRunTest(unittest.TestCase):
    """The generated fragment in sh, with a stub `mutmut` that prints the real `mutmut-since` run's output and a
    `mutmut` package (FAKE_MUTMUT_MAIN) over a mutants/ whose .meta holds the keys of that run's `mutmut results --all
    true`: it selected `calc.core.x_sign__mutmut_*`, measured its 9 mutants (6 survived), and its counter ends at
    `9/13`, the 4 other mutants of calc/core.py not checked. The launcher's interpreter (python3 on PATH) sees that
    package; the profile's `python` is OTHER_PYTHON, which does not."""

    PATTERNS = ["calc.core.x_sign__mutmut_*"]

    def counter(self, targets, args=(), wrapper=False, launcher=PYTHON_STUB):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("W", "P", "report", "bin", "lib/mutmut"):
            (directory / name).mkdir(parents=True)
        (directory / "bin" / "mutmut").write_text(launcher)
        os.chmod(directory / "bin" / "mutmut", 0o755)
        (directory / "other-python").write_text(OTHER_PYTHON)
        os.chmod(directory / "other-python", 0o755)
        (directory / "lib" / "mutmut" / "__init__.py").write_text("")
        (directory / "lib" / "mutmut" / "__main__.py").write_text(FAKE_MUTMUT_MAIN)
        (directory / "lib" / "mutmut" / "stats.py").write_text(FAKE_MUTMUT_STATS)
        names = [line.strip().rpartition(": ")[0]
                 for line in (FIXTURES / "mutmut-since" / "results.txt").read_text().splitlines()]
        (directory / "mutants" / "calc").mkdir(parents=True)
        (directory / "mutants" / "calc" / "core.py.meta").write_text(
            json.dumps({"exit_code_by_key": dict.fromkeys(names)}))
        options = ['args = %s' % json.dumps(list(args)), 'python = %s' % json.dumps(str(directory / "other-python"))]
        if wrapper:
            options.append('wrapper = ["sh", "-c", "shift; \\"$@\\"", "guard"]')
        path = directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % ("broker = true" if wrapper else "", "")) +
                        "[kind.mutation.options]\n" + "\n".join(options) + "\n")
        profile = load_profile(path, "mutation")
        ctx = TestContext(str(directory), str(directory / "report"), str(directory / "exit"), str(directory / "W"),
                          str(directory), 1, repo_dir=str(directory))
        script = "\n".join(["set -u", "W=%s" % (directory / "W"), "P=%s" % (directory / "P")]
                           + _progress_function(MutmutAdapter()) + PROGON_TOOL
                           + [MutmutAdapter().test_fragment(profile, {"targets": targets}, ctx)])
        output = (FIXTURES / "mutmut-since" / "stream.log").read_text()
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), STUB_OUTPUT=output,
                   STUB_EXIT="0", HOME=str(directory), PYTHONPATH=str(directory / "lib"))
        subprocess.run(["sh", "-c", script], env=env, cwd=directory, capture_output=True, check=True, timeout=60)
        return (directory / "P" / "mutants.tsv").read_text()

    def test_the_total_is_the_selected_mutants(self):
        cases = {"patterns as targets": (self.PATTERNS, ()),
                 "a pattern in the profile's args": ([], self.PATTERNS)}
        for name, (targets, args) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.counter(targets, args), "9\t9\t6\n")

    def test_mutmut_s_total_stays_where_the_selection_is_not_counted(self):
        cases = {"no patterns: mutmut measures every mutant it made": ([], False, PYTHON_STUB),
                 "patterns that select nothing": (["calc.other.*"], False, PYTHON_STUB),
                 "a wrapper, which may start mutmut in another directory": (self.PATTERNS, True, PYTHON_STUB),
                 "a launcher whose interpreter is not known": (self.PATTERNS, False, STUB)}
        for name, (targets, wrapper, launcher) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.counter(targets, wrapper=wrapper, launcher=launcher), "9\t13\t6\n")


if __name__ == "__main__":
    unittest.main()
