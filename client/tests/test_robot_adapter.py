"""Robot Framework adapter: real output of tests/samples/robot-basic (Python 3.12).

- `rf7/`: Robot Framework 7.5.1, `--exclude hang tests`; `rf6/`: the same with 6.1.1 (output.xml schema 4,
  start and end times instead of elapsed seconds).
- `hang/`: 7.5.1, `--include hang tests` with `test_timeout_seconds = 20`: the watchdog stopped Robot (`timed-out`).
- `child/`: `teardown/child.robot` with `test_timeout_seconds = 15`: the test starts a child that inherits Robot's
  stdout; the watchdog stopped both.
- `teardown/`: `teardown/cleanup.robot` with `args = ["--nostatusrc"]`: a passing and a skipping test, then the
  suite teardown fails (exit 0).
- `no-match/`: 7.5.1, `--test Nope`: exit 252, no output.xml.

Each file holds the listener's lines (`stream.log`), the exit code and `output.xml`. What each sample test does
is written in its name: `Add Fails` and `Nested Keyword Fails` fail an assertion, `Divide By Zero` raises in the
library, `Not Today` skips, `Own Timeout` exceeds its own `[Timeout]`.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from progon import model
from progon.adapters.base import TestContext
from progon.adapters.robot import RobotAdapter, parse_output
from progon.errors import UsageError
from progon.profile import load_profile
from progon.script import PROGON_BOUNDED, _progress_function

FIXTURES = Path(__file__).parent / "fixtures" / "robot"

PROFILE = """
schema = 1
[defaults]
adapter = "robot"
image = "python:3.12"
timeout_seconds = 900
test_timeout_seconds = 300
[kind.unit]
%s
"""

EXPECTED = {
    ("Tests.Calc", "Add Works"): model.PASSED,
    ("Tests.Calc", "Add Fails"): model.FAILED,
    ("Tests.Calc", "Divide By Zero"): model.FAILED,
    ("Tests.Calc", "Not Today"): model.SKIPPED,
    ("Tests.Calc", "Own Timeout"): model.FAILED,
    ("Tests.Strings", "Upper Works"): model.PASSED,
    ("Tests.Strings", "Nested Keyword Fails"): model.FAILED,
}


def by_name(tests):
    return {(t["suite"][0], t["name"]): t for t in tests}


class OutputTest(unittest.TestCase):
    def test_every_test_of_both_schemas(self):
        for version in ("rf7", "rf6"):
            with self.subTest(version=version):
                tests, _, _ = RobotAdapter().collect(FIXTURES / version, {}, {})
                self.assertEqual({key: t["status"] for key, t in by_name(tests).items()}, EXPECTED)

    def test_a_failure_has_its_file_line_message_and_failed_keywords(self):
        for version in ("rf7", "rf6"):
            with self.subTest(version=version):
                tests = by_name(parse_output(FIXTURES / version / "output.xml"))
                failed = tests[("Tests.Calc", "Add Fails")]
                self.assertEqual((failed["filePath"], failed["line"]), ("tests/calc.robot", 10))
                self.assertIn("two and two is not five", failed["message"])
                nested = tests[("Tests.Strings", "Nested Keyword Fails")]
                self.assertEqual(nested["trace"].splitlines(), ["Check Lengths", "BuiltIn.Should Be Equal As Integers"])
                self.assertEqual(tests[("Tests.Calc", "Not Today")]["message"], "not today")
                self.assertGreaterEqual(tests[("Tests.Calc", "Own Timeout")]["duration"], 1000)

    def test_the_test_running_when_the_run_timed_out_is_a_timeout(self):
        tests, _, _ = RobotAdapter().collect(FIXTURES / "hang", {}, {})
        self.assertEqual([(t["name"], t["status"], t.get("rawStatus")) for t in tests],
                         [("Hangs Forever", model.FAILED, "timeout")])

    def test_a_selection_that_matches_nothing_is_no_test(self):
        self.assertEqual(RobotAdapter().collect(FIXTURES / "no-match", {}, {}), ([], [], None))

    def test_an_empty_task_selection_is_no_test_and_invalid_data_is_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "exit-code").write_text("252\n")
            (Path(directory) / "stream.log").write_text("[ ERROR ] Suite 'Tasks' contains no tasks matching tag 'x'.\n")
            self.assertEqual(RobotAdapter().collect(directory, {}, {}), ([], [], None))
            (Path(directory) / "stream.log").write_text("[ ERROR ] Parsing 'nope.robot' failed: File or directory "
                                                        "to execute does not exist.\n")
            tests, _, _ = RobotAdapter().collect(directory, {}, {})
        self.assertEqual([(t["name"], t["status"]) for t in tests], [("(robot)", model.FAILED)])

    def test_a_watchdog_stop_with_a_child_holding_the_output_names_the_test(self):
        tests, _, _ = RobotAdapter().collect(FIXTURES / "child", {}, {})
        self.assertEqual([(t["name"], t.get("rawStatus")) for t in tests], [("Child Holds Output", "timeout")])

    def test_exit_124_is_124_failed_tests_not_a_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copyfile(FIXTURES / "rf7" / "output.xml", Path(directory) / "output.xml")
            (Path(directory) / "exit-code").write_text("124\n")
            tests, _, _ = RobotAdapter().collect(directory, {}, {})
        self.assertNotIn("timeout", {t.get("rawStatus") for t in tests})
        self.assertNotIn("(robot)", {t["name"] for t in tests})

    def test_a_failed_suite_teardown_fails_its_passed_tests_also_with_nostatusrc(self):
        tests = by_name(RobotAdapter().collect(FIXTURES / "teardown", {}, {})[0])
        passed = tests[("Cleanup", "Passes Before Teardown")]
        self.assertEqual(passed["status"], model.FAILED)
        self.assertIn("cleanup broke", passed["message"])
        self.assertEqual(tests[("Cleanup", "Skips Before Teardown")]["status"], model.SKIPPED)

    def test_a_timeout_without_a_named_running_test_is_a_run_timeout(self):
        # rf7 has no test failed by the signal: the deadline came in a setup, a teardown or between tests.
        tests = parse_output(FIXTURES / "rf7" / "output.xml", timed_out=True)
        self.assertEqual([(t["name"], t["rawStatus"]) for t in tests if t.get("rawStatus") == "timeout"],
                         [("(robot)", "timeout")])

    def test_a_run_without_output_xml_is_a_failure_with_its_console(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "exit-code").write_text("255\n")
            (Path(directory) / "stream.log").write_text("[ ERROR ] Unexpected error: boom\n")
            tests, _, _ = RobotAdapter().collect(directory, {}, {})
        self.assertEqual([(t["name"], t["status"], t["rawStatus"]) for t in tests],
                         [("(robot)", model.FAILED, "crashed")])
        self.assertIn("Unexpected error: boom", tests[0]["trace"])


class NarrowingTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def profile(self, kind=""):
        path = self.directory / "demo.toml"
        path.write_text(textwrap.dedent(PROFILE % kind))
        return load_profile(path, "unit")

    def test_robot_options_and_paths(self):
        selection = RobotAdapter().parse_narrowing(["-t", "Add*", "--include=fast", "--suite", "Calc",
                                                    "tests/calc.robot"], self.profile())
        self.assertEqual(selection, {"options": ["--test", "Add*", "--include", "fast", "--suite", "Calc"],
                                     "paths": ["tests/calc.robot"]})
        self.assertEqual(RobotAdapter().parse_narrowing([], self.profile())["paths"], ["."])

    def test_refused_narrowing(self):
        profile = self.profile('[kind.unit.selection]\nallow = ["paths"]\ndefault = ["tests"]')
        for args in (["--test", "X"], ["--variable", "A:1"], ["/abs"], ["../up"], ["-t"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                RobotAdapter().parse_narrowing(args, profile)


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class ProgressTest(unittest.TestCase):
    def test_counts_and_failures_per_suite_from_the_listener_lines(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        data = (FIXTURES / "rf7" / "stream.log").read_bytes()
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(RobotAdapter()) + ["progon_progress"])
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        counts = [line.split("\t") for line in (directory / "counts.tsv").read_text().splitlines()]
        self.assertEqual(counts, [["Tests.Calc", "1", "3", "1", "1"], ["Tests.Strings", "1", "1", "0", "1"]])
        failures = [line.split("\t") for line in (directory / "failures.tsv").read_text().splitlines()]
        self.assertEqual(failures, [["Tests.Calc", "Add Fails"], ["Tests.Calc", "Divide By Zero"],
                                    ["Tests.Calc", "Own Timeout"], ["Tests.Strings", "Nested Keyword Fails"]])


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class RunnerTest(unittest.TestCase):
    """The generated fragment in sh, with a stub in place of `python3 -m robot` (option `python`)."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        for name in ("W", "P", "report", "work"):
            (self.directory / name).mkdir()

    def run_fragment(self, stub, narrowing=(), seconds=300):
        path = self.directory / "robot-stub"
        path.write_text("#!/bin/sh\n" + stub)
        os.chmod(path, 0o755)
        profile_path = self.directory / "demo.toml"
        profile_path.write_text(textwrap.dedent(PROFILE % ("test_timeout_seconds = %d\n[kind.unit.options]\n"
                                                           "python = \"%s\"" % (seconds, path)))
                                .replace("test_timeout_seconds = 300\n", ""))
        profile = load_profile(profile_path, "unit")
        selection = RobotAdapter().parse_narrowing(list(narrowing), profile)
        ctx = TestContext(str(self.directory / "work"), str(self.directory / "report"), str(self.directory / "exit"),
                          str(self.directory / "W"), str(self.directory), 1, repo_dir=str(self.directory / "work"))
        script = "\n".join(["set -u", "W=%s" % (self.directory / "W"), "P=%s" % (self.directory / "P")]
                           + PROGON_BOUNDED + _progress_function(RobotAdapter())
                           + ["cd %s" % (self.directory / "work"), RobotAdapter().test_fragment(profile, selection, ctx)])
        started = time.monotonic()
        subprocess.run(["sh", "-c", script], capture_output=True, check=True, timeout=60)
        return time.monotonic() - started

    def test_narrowing_values_reach_robot_as_literal_arguments(self):
        record = self.directory / "argv"
        self.run_fragment('for a in "$@"; do printf \'%%s\\n\' "$a"; done > %s\n' % record,
                          ["--test", "$(touch pwned)", "-i", "a;b `id`", "dir with space/x.robot"])
        argv = record.read_text().splitlines()
        self.assertIn("$(touch pwned)", argv)
        self.assertIn("a;b `id`", argv)
        self.assertEqual(argv[-1], "dir with space/x.robot")
        self.assertTrue(argv[argv.index("--listener") + 1].endswith("/W/robot_listener.py"))
        self.assertFalse((self.directory / "work" / "pwned").exists())

    def test_a_run_that_ignores_term_is_killed_soon_after_the_deadline(self):
        elapsed = self.run_fragment("trap '' TERM\nexec sleep 30\n", seconds=1)
        self.assertLess(elapsed, 15)
        self.assertTrue((self.directory / "report" / "timed-out").is_file())
        tests, _, _ = RobotAdapter().collect(self.directory / "report", {}, {})
        self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("(robot)", "timeout")])

    def test_a_child_that_holds_the_output_is_stopped_with_robot(self):
        elapsed = self.run_fragment("sleep 60 &\ntrap 'exit 253' TERM\nsleep 60 >/dev/null 2>&1 &\nwait\n", seconds=1)
        self.assertLess(elapsed, 15)
        self.assertTrue((self.directory / "report" / "timed-out").is_file())

    def test_a_run_that_ends_in_time_is_no_timeout(self):
        self.run_fragment("exit 124\n", seconds=30)
        self.assertEqual((self.directory / "exit").read_text().strip(), "124")
        self.assertFalse((self.directory / "report" / "timed-out").exists())

    def test_an_empty_selection_exit_reads_as_no_failure_of_the_command(self):
        self.run_fragment("echo \"[ ERROR ] Suite 'Tests' contains no tests matching name 'Nope'.\"\nexit 252\n")
        self.assertEqual((self.directory / "exit").read_text().strip(), "0")
        self.run_fragment("echo '[ ERROR ] Invalid value for option --loglevel'\nexit 252\n")
        self.assertEqual((self.directory / "exit").read_text().strip(), "252")


if __name__ == "__main__":
    unittest.main()
