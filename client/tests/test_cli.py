"""Command-line parsing of run options and narrowing arguments, and the `show --skipped` view."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import model
from progon.cli import _parse_run_args, _show_skipped, cmd_list, cmd_wait, main
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_USAGE, UsageError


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
        for selector in (["--skipped", "a", "b"], ["--skipped", "--new"], ["--skipped", "--bogus"]):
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


TRACEBACK_ENV = "PROGON_TRACEBACK"  # documented in docs/configuration.md


class MainExitCodeTest(unittest.TestCase):
    """Exit 1 means only "tests failed": a bad argument is 64, anything unexpected 2, as one line."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        environment = mock.patch.dict(os.environ, {"PROGON_CONFIG": str(root / "none.toml"),
                                                   "PROGON_HOME": str(root / "home"), "PROGON_OWNER": "agent"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(TRACEBACK_ENV, None)

    def main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = main(argv)
        return code, err.getvalue()

    def test_a_bad_list_limit_is_a_usage_error(self):
        for value in ("x", "0", "-1", "2.5"):
            with self.subTest(value=value):
                code, err = self.main(["list", "--limit", value])
                self.assertEqual(code, EXIT_USAGE)
                self.assertEqual(err, "progon: list --limit takes a positive integer, not %r\n" % value)

    def test_a_limit_with_more_digits_than_int_converts_is_a_usage_error(self):
        code, err = self.main(["list", "--limit", "1" + "0" * 5000])
        self.assertEqual(code, EXIT_USAGE)
        self.assertTrue(err.startswith("progon: list --limit takes a positive integer, not '1000"))

    def test_an_unknown_home_directory_is_a_configuration_error(self):
        # A uid without a passwd entry and no HOME: pathlib cannot find a home for the default paths.
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "PROGON_CONFIG", "PROGON_HOME"):
            os.environ.pop(name, None)
        out = io.StringIO()
        with mock.patch("pathlib.Path.home", side_effect=RuntimeError("Could not determine home directory.")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["list"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertEqual(out.getvalue(), "configuration error: stage=config reason=cannot determine the home directory "
                                         "(no HOME, and the uid has no passwd entry): set HOME, or set PROGON_CONFIG "
                                         "and PROGON_HOME to absolute paths\n")

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_an_unknown_user_without_an_owner_refuses_a_run_before_any_vm(self):
        root = Path(os.environ["PROGON_HOME"]).parent
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / "go.mod").write_text("module example.com/demo\n")
        profile = root / "demo.toml"
        profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                           '[kind.unit]\n')
        os.environ.pop("PROGON_OWNER")
        os.environ.update({"PROGON_VM_HOSTS": "tester@vm.invalid", "PROGON_VM_ROOT": "/srv/progon",
                           "PROGON_NO_AUTO_UPDATE": "1"})
        out = io.StringIO()
        with mock.patch("getpass.getuser", side_effect=KeyError("getpwuid(): uid not found: 1000")), \
                mock.patch("progon.server.SshTransport", side_effect=AssertionError("no VM may be contacted")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["demo", "unit", "--profile", str(profile)])
        self.assertEqual(code, EXIT_USAGE)
        self.assertEqual(out.getvalue().splitlines()[-1], "configuration error: stage=config reason=cannot determine "
                                                          "the run owner: set PROGON_OWNER or run.owner")

    def test_a_cpu_that_is_not_a_finite_number_is_a_usage_error(self):
        root = Path(os.environ["PROGON_HOME"]).parent
        (root / "repo").mkdir()
        profile = root / "demo.toml"
        profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                           '[kind.unit]\n')
        for value in ("nan", "inf", "-1", "0.0001"):  # 0.0001 would be sent rounded to 0
            with self.subTest(value=value):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = main(["check", "demo", "unit", "--profile", str(profile), "--cpu", value])
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("reason=--cpu: must be a positive number", out.getvalue())

    def test_an_unexpected_exception_is_one_line_and_exit_two(self):
        with mock.patch("progon.cli.cmd_list", side_effect=RuntimeError("disk\nfull")):
            code, err = self.main(["list"])
            self.assertEqual(code, EXIT_INFRASTRUCTURE)
            self.assertEqual(err, "progon: internal error: RuntimeError: disk full (%s=1 prints the traceback)\n"
                             % TRACEBACK_ENV)
            with mock.patch.dict(os.environ, {TRACEBACK_ENV: "1"}):
                code, err = self.main(["list"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(err.startswith("Traceback (most recent call last):"))
        self.assertTrue(err.endswith("progon: internal error: RuntimeError: disk full (%s=1 prints the traceback)\n"
                                     % TRACEBACK_ENV))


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
