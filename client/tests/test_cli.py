"""Command-line parsing of run options and narrowing arguments, and the `show --skipped` view."""

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.cli import _parse_run_args, _show_skipped, cmd_list, cmd_wait
from progon.errors import UsageError


class RunArgsTest(unittest.TestCase):
    def test_options_then_narrowing_with_single_dash_flags(self):
        options, narrowing = _parse_run_args(["--keep", "--timeout", "600", "-run", "TestSearch", "./internal/search/"])
        self.assertEqual(options, {"keep": True, "timeout_seconds": 600})
        self.assertEqual(narrowing, ["-run", "TestSearch", "./internal/search/"])

    def test_double_dash_ends_options(self):
        options, narrowing = _parse_run_args(["--background", "--", "--keep"])
        self.assertEqual(options, {"background": True})
        self.assertEqual(narrowing, ["--keep"])

    def test_inline_value(self):
        options, _ = _parse_run_args(["--baseline-without=fix.patch", "--cpu=2.5"])
        self.assertEqual(options, {"baseline_without": "fix.patch", "cpu": 2.5})

    def test_unknown_long_option_is_refused(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--kep"])

    def test_missing_value(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--timeout"])

    def test_invalid_number(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--memory-mib", "lots"])


class ShowSkippedTest(unittest.TestCase):
    def report(self):
        data = model.new_report({"run_id": "demo-unit-1"})
        data["results"]["tests"] = [
            model.new_test("TestA", model.SKIPPED, ["pkg/a"], message="a_test.go:4: no db"),
            model.new_test("TestB", model.SKIPPED, ["pkg/b"]),
            model.new_test("TestC", model.PASSED, ["pkg/a"]),
        ]
        return data

    def show(self, selector, as_json):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(_show_skipped(self.report(), selector, as_json), 0)
        return out.getvalue()

    def test_json_carries_the_reason_and_honours_the_suite_filter(self):
        rows = json.loads(self.show(["--skipped", "pkg/a"], True))["tests"]
        self.assertEqual([(t["name"], t["reason"]) for t in rows], [("TestA", "a_test.go:4: no db")])
        rows = json.loads(self.show(["--skipped"], True))["tests"]
        self.assertEqual([t["reason"] for t in rows], ["a_test.go:4: no db", "no reason recorded"])

    def test_text(self):
        self.assertEqual(self.show(["--skipped", "pkg/b"], False),
                         "1 skipped test(s) in 1 suite(s)\npkg/b TestB  no reason recorded\n")

    def test_one_filter_at_most(self):
        for selector in (["--skipped", "a", "b"], ["--skipped", "--new"]):
            with self.assertRaises(UsageError):
                _show_skipped(self.report(), selector, False)


class Config:
    def __init__(self, root):
        self.runs_dir = root / "runs"
        self.groups_dir = root / "groups"
        self.runs_dir.mkdir()
        self.groups_dir.mkdir()


def finished_run(config, run_id, kind, code, label_tests, seconds, vm):
    run_dir = config.runs_dir / run_id
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "kind": kind}))
    (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": code, "vm": vm}))
    report = model.new_report({"run_id": run_id, "project": "demo", "kind": kind, "seconds": seconds})
    report["results"]["tests"] = label_tests
    model.write_report(run_dir / "report.json", report)
    (run_dir / "summary.txt").write_text("progon demo %s: summary of %s\n" % (kind, run_id))
    return run_dir


class ListAndWaitTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)
        green = [model.new_test("TestA", model.PASSED, ["p"])]
        red = [model.new_test("TestB", model.FAILED, ["p"])]
        import os, time
        for index, (run_id, kind, code, tests) in enumerate([("demo-unit-1", "unit", 0, green),
                                                             ("demo-integ-2", "integ", 1, red),
                                                             ("demo-unit-3", "unit", 0, green)]):
            run_dir = finished_run(self.config, run_id, kind, code, tests, 10 + index, "vm%d" % (index % 2 + 1))
            os.utime(run_dir / "plan.json", (time.time() - 100 + index, time.time() - 100 + index))

    def output(self, command, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = command(self.config, args)
        return code, out.getvalue().splitlines()

    def test_list_is_newest_first_with_kind_verdict_duration_and_vm(self):
        _, lines = self.output(cmd_list, ["--limit", "2"])
        self.assertEqual(lines, ["demo-unit-3  unit  exit=0 GREEN  12s  vm1",
                                 "demo-integ-2  integ  exit=1 FAILED  11s  vm2"])

    def test_wait_for_several_prints_each_summary_and_returns_the_worst_exit(self):
        code, lines = self.output(cmd_wait, ["demo-unit-1", "demo-integ-2"])
        self.assertEqual(code, 1)
        self.assertIn("progon demo unit: summary of demo-unit-1", lines)
        self.assertIn("progon demo integ: summary of demo-integ-2", lines)
        self.assertEqual(lines[-1], "all 2 ended: demo-unit-1 exit=0, demo-integ-2 exit=1")

    def test_wait_all_with_nothing_going(self):
        self.assertEqual(self.output(cmd_wait, ["--all"]), (0, ["no run is going"]))


class QuotaWaitTest(unittest.TestCase):
    def test_option(self):
        options, _ = _parse_run_args(["--quota-wait", "120"])
        self.assertEqual(options["quota_wait_seconds"], 120)


class ClosedOutputTest(unittest.TestCase):
    def test_a_reader_that_goes_away_does_not_stop_the_command(self):
        # `progon ... | head` closes the pipe early; the run must still reach its end (state, cleanup).
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        marker = directory / "reached-the-end"
        program = ("import sys; sys.path.insert(0, %r)\nfrom progon.cli import _emit\n"
                   "for n in range(20000): _emit('line %%d' %% n)\nopen(%r, 'w').write('yes')\n"
                   % (str(Path(__file__).resolve().parents[1]), str(marker)))
        process = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(process.stdout.readline(), b"line 0\n")
        process.stdout.close()
        _, stderr = process.communicate(timeout=60)
        self.assertEqual((process.returncode, stderr), (0, b""))
        self.assertEqual(marker.read_text(), "yes")


if __name__ == "__main__":
    unittest.main()
