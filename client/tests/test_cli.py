"""Command-line parsing of run options and narrowing arguments, the `show --skipped` view, and `progon accept`.

`AcceptCase` is the shared fixture of the commands over accepted survivors: a home of runs and groups (each run with
`plan.json` and its context, `state.json`, `report.json`, `snapshot-files.json`), a profile in a git repository with
its registry beside it, and the command run as `progon <command>` in that repository.
"""

import calendar
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon import model, store
from progon.cli import _parse_run_args, _show_skipped, cmd_list, cmd_show, cmd_wait, main
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_USAGE, ProgonError, UsageError
from tests.prepared_runner import HANG_GUARD_SECONDS, OBSERVE_STEP, runner_in, seen_in_prepare
from tests.test_auto_update import assert_warned, assert_warned_once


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
        self.home = root  # the run cache's kept evidence (acceptance.history)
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

    def test_list_shows_unknown_elapsed_time_for_absent_or_null_legacy_data(self):
        path = self.config.runs_dir / "demo-unit-3" / "report.json"
        report = model.read_report(path)
        del report["meta"]["seconds"]
        cases = (({}, r"\?"), ({"seconds": None}, r"\?"), ({"seconds": 0}, r"^0s$"))
        for duration, elapsed in cases:
            with self.subTest(duration=duration):
                model.write_report(path, dict(report, meta=dict(report["meta"], **duration)))
                code, lines = self.output(cmd_list, ["--limit", "1"])

                self.assertEqual(code, 0)
                fields = lines[0].split("  ")
                self.assertEqual(fields[:3], ["demo-unit-3", "unit", "exit=0 GREEN"])
                self.assertRegex(fields[3], elapsed)
                self.assertEqual(fields[4:], ["vm1"])

    def test_list_leaves_out_a_run_the_run_cache_cleanup_removed_meanwhile(self):
        from progon import cli
        real = cli._run_line

        def removed(run_dir):
            if run_dir.name == "demo-integ-2":
                shutil.rmtree(run_dir)
            return real(run_dir)

        with mock.patch.object(cli, "_run_line", side_effect=removed):
            code, lines = self.output(cmd_list, [])
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["demo-unit-3  unit  exit=0 GREEN  12s  vm1",
                                 "demo-unit-1  unit  exit=0 GREEN  10s  vm1"])

    def test_list_keeps_the_recorded_state_and_other_runs_when_a_legacy_report_overflows(self):
        run = mutation_run(self.config, "demo-mutation-damaged", None)
        path = run / "report.json"
        report = model.read_report(path)
        path.rename(run / "old-report.json")
        code, lines = self.output(cmd_list, [])
        self.assertEqual(code, 0)
        without_report = lines[-1].split("  ")
        self.assertEqual(without_report, [run.name, "mutation", "finished exit=0"])

        for field in ("unlisted", "unreadable"):
            with self.subTest(field=field):
                damaged = dict(report, mutation={"mutants": [], field: 1e99})
                path.write_text(json.dumps(damaged).replace("1e+99", "1e999"))

                code, lines = self.output(cmd_list, [])

                self.assertEqual(code, 0)
                self.assertEqual(len(lines), 4)
                with_damaged_report = lines[-1].split("  ")
                self.assertEqual(with_damaged_report[:3], without_report)
                self.assertEqual(len(with_damaged_report), 4)  # includes the report diagnostic
                self.assertEqual(lines[0].split()[:4], ["demo-unit-3", "unit", "exit=0", "GREEN"])

    def test_list_leaves_out_a_run_removed_during_its_report_read(self):
        retiring = self.config.runs_dir / "demo-integ-2"
        read_report = model.read_report

        def read(path):
            if path.parent == retiring:
                retiring.rename(self.config.home / "retired-run")
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=read):
            code, lines = self.output(cmd_list, [])
        self.assertEqual(code, 0)
        self.assertEqual([line.split()[0] for line in lines], ["demo-unit-3", "demo-unit-1"])

    def test_list_leaves_out_a_run_retired_between_its_plan_and_report(self):
        retiring = self.config.runs_dir / "demo-integ-2"
        kept = self.config.runs_dir / "demo-unit-1"
        (kept / "report.json").rename(kept / "old-report.json")
        read_json = store.read_json

        def read(path):
            value = read_json(path)
            if path == retiring / "plan.json":
                retiring.rename(self.config.home / "retired-run")
            return value

        with mock.patch.object(store, "read_json", side_effect=read):
            code, lines = self.output(cmd_list, [])

        self.assertEqual(code, 0)
        self.assertEqual([line.split()[0] for line in lines], ["demo-unit-3", "demo-unit-1"])
        self.assertEqual(lines[-1].split("  "), [kept.name, "unit", "finished exit=0", "vm1"])

    def test_wait_for_several_prints_each_summary_and_returns_the_worst_exit(self):
        code, lines = self.output(cmd_wait, ["demo-unit-1", "demo-integ-2"])
        self.assertEqual(code, 1)
        self.assertIn("progon demo unit: summary of demo-unit-1", lines)
        self.assertIn("progon demo integ: summary of demo-integ-2", lines)
        self.assertEqual(lines[-1], "all 2 ended: demo-unit-1 exit=0, demo-integ-2 exit=1")

    def test_wait_all_with_nothing_going(self):
        self.assertEqual(self.output(cmd_wait, ["--all"]), (0, ["no run is going"]))

    def test_wait_ends_for_an_abandoned_preparation_even_without_state(self):
        run_dir = self.config.runs_dir / "demo-unit-abandoned"
        run_dir.mkdir()
        plan = run_dir / "plan.json"
        store.write_json(plan, {"run_id": run_dir.name, "kind": "unit"})
        old = time.time() - 3600
        os.utime(plan, (old, old))
        with mock.patch("time.sleep", side_effect=AssertionError("waited for an abandoned launch")):
            with self.assertRaises(ProgonError) as failure:
                cmd_wait(self.config, [run_dir.name])
            self.assertEqual(failure.exception.stage, "collection")
            code, lines = self.output(cmd_wait, [run_dir.name, "demo-unit-1"])
            self.assertEqual(code, EXIT_INFRASTRUCTURE)
            self.assertIn("all 2 ended: demo-unit-abandoned exit=2, demo-unit-1 exit=0", lines)
            self.assertEqual(self.output(cmd_wait, ["--all"]), (0, ["no run is going"]))

    def test_wait_for_several_says_which_the_run_cache_cleanup_removed_meanwhile(self):
        from progon import cli
        real = cli._resolve_ref

        def resolved_then_removed(config, ref):
            found = real(config, ref)
            if ref == "demo-integ-2":
                shutil.rmtree(found[1])
            return found

        with mock.patch.object(cli, "_resolve_ref", side_effect=resolved_then_removed), \
                mock.patch("time.sleep", side_effect=AssertionError("waited for a run that is gone")):
            code, lines = self.output(cmd_wait, ["demo-unit-1", "demo-integ-2"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("run demo-integ-2 is no longer in the run cache", lines)
        self.assertEqual(lines[-1], "1 ended: demo-unit-1 exit=0; no longer in the run cache: demo-integ-2")

    def test_wait_for_several_does_not_take_a_run_removed_while_it_was_read_for_ended(self):
        from progon import cli
        real = cli._ended

        def read_then_removed(config, kind, path):
            code = real(config, kind, path)
            if path.name == "demo-integ-2":
                shutil.rmtree(path)
            return code

        with mock.patch.object(cli, "_ended", side_effect=read_then_removed):
            code, lines = self.output(cmd_wait, ["demo-unit-1", "demo-integ-2"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("run demo-integ-2 is no longer in the run cache", lines)
        self.assertNotIn("progon demo integ: summary of demo-integ-2", lines)

    def test_wait_for_a_group_removed_while_its_parts_are_read_gives_no_verdict(self):
        from progon import cli, group
        group_dir = self.config.groups_dir / "demo-g"
        group_dir.mkdir()
        (group_dir / group.GROUP_FILE).write_text("{}")

        def read_then_removed(config, info):
            shutil.rmtree(group_dir)
            return []

        with mock.patch.object(group, "load", return_value={"group_id": "demo-g", "parts": []}), \
                mock.patch.object(group, "parts_of", side_effect=read_then_removed):
            with self.assertRaisesRegex(ProgonError, "group demo-g is no longer in the run cache"):
                cli._wait_group(self.config, group_dir)

    def removed_while_parts_are_read(self):
        from progon import group
        group_dir = self.config.groups_dir / "demo-g"
        group_dir.mkdir()
        (group_dir / group.GROUP_FILE).write_text("{}")

        def read_then_removed(config, info):
            shutil.rmtree(group_dir)
            return []

        return group_dir, mock.patch.object(group, "load", return_value={"group_id": "demo-g", "parts": []}), \
            mock.patch.object(group, "parts_of", side_effect=read_then_removed)

    def test_status_and_show_of_a_group_removed_while_its_parts_are_read_give_no_verdict(self):
        from progon import cli
        for command in (cli._group_status, lambda config, path, as_json: cli._show_group(
                config, path, cli._Selector.parse([]), as_json)):
            group_dir, load, parts = self.removed_while_parts_are_read()
            with load, parts, self.assertRaisesRegex(ProgonError, "group demo-g is no longer in the run cache"):
                command(self.config, group_dir, False)

    def test_list_leaves_out_a_group_removed_while_its_parts_are_read(self):
        _, load, parts = self.removed_while_parts_are_read()
        with load, parts:
            code, lines = self.output(cmd_list, [])
        self.assertEqual(code, 0)
        self.assertFalse([line for line in lines if line.startswith("demo-g")])

    def test_the_state_of_a_run_removed_meanwhile_is_none(self):
        self.assertEqual(store.read_state(self.config.runs_dir / "gone"), {})

    def test_last_is_the_newest_run_whatever_else_is_in_the_runs_directory(self):
        (self.config.runs_dir / "not-a-run").mkdir()
        (self.config.runs_dir / "stray.txt").write_text("")
        self.assertEqual(store.resolve_run(self.config.runs_dir, "last").name, "demo-unit-3")

    def test_a_summary_written_at_the_end_marks_a_log_the_raw_cleanup_removed(self):
        from progon import cli
        run_dir = self.config.runs_dir / "demo-integ-2"
        log = run_dir / "results" / "fixture.log"
        report = model.read_report(run_dir / "report.json")
        report["stages"].append(model.new_stage("fixture", "fail", "exit 1", str(log)))
        model.write_report(run_dir / "report.json", report)
        (run_dir / "summary.txt").write_text("infrastructure failure: stage=fixture reason=exit 1 log=%s\n" % log)
        self.assertEqual(cli._run_summary_text(self.config, run_dir),
                         "infrastructure failure: stage=fixture reason=exit 1 log=%s (not on disk)" % log)
        log.parent.mkdir()
        log.write_text("pg\n")
        self.assertEqual(cli._run_summary_text(self.config, run_dir),
                         "infrastructure failure: stage=fixture reason=exit 1 log=%s" % log)

    def test_wait_for_a_run_the_run_cache_cleanup_removed_meanwhile_ends(self):
        from progon import cli
        from progon.errors import ProgonError
        run_dir = self.config.runs_dir / "demo-unit-1"
        shutil.rmtree(run_dir)
        with mock.patch("time.sleep", side_effect=AssertionError("waited for a run that is gone")):
            with self.assertRaises(ProgonError) as caught:
                cli._wait_run(self.config, run_dir)
        self.assertEqual(caught.exception.reason, "run demo-unit-1 is no longer in the run cache")


class ShowPathsNotOnDiskTest(unittest.TestCase):
    """`show` names where a stage's log and a test's attachments are; one the run directory no longer holds (removed
    with the raw results) is marked so, not given as if it could be opened."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)
        test = model.new_test("TestA", model.FAILED, ["p"])
        test["extra"] = {"attachments": ["go/trace.zip", "go/shot.png"]}
        self.run_dir = finished_run(self.config, "demo-unit-1", "unit", 1, [test], 10, "vm1")
        self.results = self.run_dir / "results"
        (self.results / "go").mkdir(parents=True)
        (self.results / "go" / "trace.zip").write_text("zip")
        report = model.read_report(self.run_dir / "report.json")
        report["stages"] = [model.new_stage("test", "fail", "exit 1", self.results / "go" / "stream.log")]
        model.write_report(self.run_dir / "report.json", report)

    def test_failed_marks_what_is_not_on_disk_and_only_that(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_show(self.config, ["demo-unit-1", "--failed"]), 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0], "stage test failed: exit 1 (log %s (not on disk))" % (self.results / "go" / "stream.log"))
        self.assertIn("  %s" % (self.results / "go" / "trace.zip"), lines)
        self.assertIn("  %s (not on disk)" % (self.results / "go" / "shot.png"), lines)


class LastOfASplitRunTest(unittest.TestCase):
    """`last` after a run split into parts (by `--split` or by its estimate): the group, not its last part."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)
        green = [model.new_test("TestA", model.PASSED, ["p"])]
        red = [model.new_test("TestB", model.FAILED, ["p"])]
        older = finished_run(self.config, "demo-unit-0", "unit", 0, green, 5, "vm1")
        os.utime(older / "plan.json", (time.time() - 300, time.time() - 300))
        rows = []
        # part 1 failed, part 2 (made last) green
        for number, (code, tests) in enumerate(((1, red), (0, green)), 1):
            run_id = "demo-unit-g1-p%d" % number
            run_dir = finished_run(self.config, run_id, "unit", code, tests, 10, "vm1")
            plan = json.loads((run_dir / "plan.json").read_text())
            plan.update(project="demo", group={"id": "demo-unit-g1", "part": number, "parts": 2})
            (run_dir / "plan.json").write_text(json.dumps(plan))
            os.utime(run_dir / "plan.json", (time.time() - 100 + number, time.time() - 100 + number))
            rows.append({"part": number, "run_id": run_id, "selection_text": "part %d" % number})
        self.group = self.config.groups_dir / "demo-unit-g1"
        self.group.mkdir()
        (self.group / "group.json").write_text(json.dumps({"group_id": "demo-unit-g1", "project": "demo",
                                                           "kind": "unit", "adapter": "go", "parts": rows,
                                                           "created": time.time() - 100}))

    def test_last_names_the_group_and_its_wait_is_the_worst_part(self):
        self.assertEqual(store.resolve(self.config.runs_dir, self.config.groups_dir, "last"), ("group", self.group))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_wait(self.config, ["last"]), 1)  # the failed part 1, though part 2 is green
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cmd_wait(self.config, ["demo-unit-g1-p2"]), 0)  # a part named is the part alone

    def test_last_without_its_group_is_the_run(self):
        shutil.rmtree(self.group)
        self.assertEqual(store.resolve(self.config.runs_dir, self.config.groups_dir, "last"),
                         ("run", self.config.runs_dir / "demo-unit-g1-p2"))


class Stopped(Exception):
    """The signal of a test reached a handler of the test's own: the code under test had none."""


class StopOfASplitRunTest(unittest.TestCase):
    """A run split by its estimate is the one run the user asked for: SIGINT or SIGTERM, from before its first part
    starts to the end of its wait, cancels every part started, and a part not started yet ends cancelled without
    starting; the wait of an explicit --split leaves the parts running."""

    PARTS = 3

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)
        self.config.require_vm = lambda: None  # the VMs and the owner: configured
        self.config.owner = "owner"
        self.config.owner_warnings = []  # no identity variable left out of the owner
        self.started, self.supervised, self.cancelled = [], [], []
        # the test's own handlers: a signal the code under test does not handle ends the test, not its process
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.signal(sig, self.stopped))

    @staticmethod
    def stopped(signum, frame):
        raise Stopped(signum)

    def run_split(self, auto, sig, at):
        """cmd_run of a plan of PARTS parts, split by its estimate (`auto`) or by --split; `sig` is sent as the first
        part starts (`at` "start") or in the first pause of the wait ("wait")."""
        from types import SimpleNamespace
        from progon import cli
        profile = mock.Mock(project="demo", kind="mutation", netrc=False)
        adapter = mock.Mock(kind="mutation", describe_selection=lambda selection: selection["targets"][0])
        adapter.name = "t"
        selections = [{"targets": ["./p%d" % n]} for n in range(1, self.PARTS + 1)]
        plan = cli._Plan(selections, [None] * self.PARTS, True, [], auto=auto)
        signalled = []

        def send(when):
            if when == at and not signalled:
                signalled.append(sig)
                os.kill(os.getpid(), sig)

        def prepare(config, profile, adapter, selection, options, run_id=None, group=None, room=None):
            run_dir = config.runs_dir / run_id
            run_dir.mkdir()
            return run_dir

        def start_background(config, run_dir):
            self.started.append(run_dir.name)
            send("start")

        def supervise(config, run_dir, emit, cancelled=False):
            self.supervised.append((run_dir.name, cancelled))
            return 2

        def cancel(run_dir):
            self.cancelled.append(run_dir.name)
            return "sent" if run_dir.name in self.started else "gone"

        def parts(config, info):
            done = bool(self.cancelled)
            return [SimpleNamespace(number=row["part"], run_id=row["run_id"], status="finished" if done else "running",
                                    done=done, label="cancelled") for row in info["parts"]]

        def sleep(seconds):
            if not signalled:
                send("wait")
            elif not self.cancelled:
                raise AssertionError("the parts were not cancelled after the signal")

        before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        with mock.patch.object(cli, "_resolve", return_value=(profile, adapter, {"targets": []}, None)), \
                mock.patch.object(cli, "_plan", return_value=plan), \
                mock.patch.object(cli, "auto_update"), \
                mock.patch.object(cli, "_clean_cache"), \
                mock.patch("progon.retention.ensure_room"), \
                mock.patch("progon.server.local_transport"), \
                mock.patch("progon.orchestrate.prepare", side_effect=prepare), \
                mock.patch("progon.orchestrate.start_background", side_effect=start_background), \
                mock.patch("progon.orchestrate.supervise", side_effect=supervise), \
                mock.patch("progon.orchestrate.cancel", side_effect=cancel), \
                mock.patch("progon.group.parts_of", side_effect=parts), \
                mock.patch("progon.group.summary_with_tail", return_value=(["summary"], 2)), \
                mock.patch.object(cli.time, "sleep", side_effect=sleep), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                return cli.cmd_run(self.config, "demo", "mutation", [])
            finally:
                self.assertEqual({s: signal.getsignal(s) for s in before}, before)  # the handlers given back

    def test_a_stop_as_the_first_part_starts_cancels_it_and_starts_no_other(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                self.started, self.supervised, self.cancelled = [], [], []
                self.assertEqual(self.run_split(True, sig, "start"), 2)
                first = self.started[0]
                self.assertEqual(len(self.started), 1)
                self.assertEqual([cancelled for _, cancelled in self.supervised], [True] * (self.PARTS - 1))
                self.assertNotIn(first, [name for name, _ in self.supervised])
                self.assertIn(first, self.cancelled)

    def test_a_stop_of_the_wait_cancels_every_part(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                self.started, self.supervised, self.cancelled = [], [], []
                self.assertEqual(self.run_split(True, sig, "wait"), 2)
                self.assertEqual((len(self.started), self.supervised), (self.PARTS, []))
                self.assertEqual(sorted(self.cancelled), sorted(self.started))

    def test_a_stop_of_an_explicit_split_leaves_the_parts_running(self):
        # Python's own SIGINT handler: Ctrl-C of the wait is a KeyboardInterrupt
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with self.assertRaises(KeyboardInterrupt):
            self.run_split(False, signal.SIGINT, "wait")
        self.assertEqual((len(self.started), self.supervised, self.cancelled), (self.PARTS, [], []))


GOMUTANTS_SIGTERM = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"


def mutant(mutant_id, status, reason=None, source=None, file="a.go"):
    return model.new_mutant(mutant_id, file, "M", status, 1, replacement="r", source_line=source or mutant_id,
                            pending_reason=reason)


def mutation_run(config, run_id, mutation, kind="mutation", age=0):
    """A finished run of project demo with `mutation` as its mutation part; `age` seconds older than now."""
    import time
    run_dir = config.runs_dir / run_id
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "project": "demo", "kind": kind}))
    (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": 0}))
    report = model.new_report({"run_id": run_id, "project": "demo", "kind": kind, "seconds": 1})
    report["mutation"] = mutation
    model.write_report(run_dir / "report.json", report)
    (run_dir / "summary.txt").write_text("summary\n")
    stamp = time.time() - 1000 + age * -1
    os.utime(run_dir / "plan.json", (stamp, stamp))
    return run_dir


class ShowMutationCase(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)

    def show(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_show(self.config, list(args)), 0)
        return out.getvalue()


def gomutants_after_sigterm():
    """The final report gomutants wrote when it was stopped: Pending mutants it never ran (an old-style mutation part,
    without completeness)."""
    from progon.adapters.gomutants import GomutantsAdapter
    _, _, mutation = GomutantsAdapter().collect(GOMUTANTS_SIGTERM, {}, {})
    return mutation


class ShowIncompleteDataTest(ShowMutationCase):
    """SC-008: --survived, --timeouts, --errors never say "none" for data that is not complete."""

    VIEWS = ("--survived", "--timeouts", "--errors")

    def inputs(self):
        return {
            "partial, empty": model.new_mutation("t", [mutant("p", "Pending", "not reached")], model.PARTIAL,
                                                 "per-mutant", plan_size=1),
            "counter": model.new_mutation("t", [], model.COUNTER, "counter", plan_size=8, done=3),
            "none": model.new_mutation("t", [], model.NONE, "final"),
            "old partial": {"tool": "t", "mutants": [mutant("k", "Killed"), mutant("p", "Pending")]},
        }

    def complete_empty(self, view):
        mutation_run(self.config, "demo-mutation-0", model.new_mutation("t", [mutant("k", "Killed")], model.COMPLETE,
                                                                        "final", plan_size=1))
        return self.show("demo-mutation-0", view)

    def test_text_of_incomplete_data_differs_from_a_complete_empty_list_and_names_the_completeness(self):
        for view in self.VIEWS:
            empty = self.complete_empty(view)
            for number, (name, mutation) in enumerate(self.inputs().items(), 1):
                with self.subTest(view=view, input=name):
                    run_id = "demo-mutation-%d%s" % (number, view.strip("-"))
                    mutation_run(self.config, run_id, mutation)
                    out = self.show(run_id, view)
                    self.assertNotEqual(out, empty)
                    self.assertIn(model.completeness(mutation) if "completeness" in mutation else "partial", out)
            shutil.rmtree(self.config.runs_dir)
            self.config.runs_dir.mkdir()

    def test_a_partial_result_lists_what_it_has(self):
        mutation = model.new_mutation("t", [mutant("s", "Survived"), mutant("t", "Timeout"),
                                            mutant("e", "RuntimeError"), mutant("m", "Pending", "memory")],
                                      model.PARTIAL, "per-mutant", plan_size=4)
        mutation_run(self.config, "demo-mutation-1", mutation)
        rows = {view: [m["id"] for m in json.loads(self.show("demo-mutation-1", view, "--json"))["mutants"]]
                for view in self.VIEWS}
        self.assertEqual(rows, {"--survived": ["s"], "--timeouts": ["t"], "--errors": ["e", "m"]})
        self.assertIn("partial", self.show("demo-mutation-1", "--survived"))

    def test_the_final_report_of_a_stopped_gomutants_run_is_partial(self):
        mutation = gomutants_after_sigterm()
        self.assertTrue(any(m["status"] == "Pending" for m in mutation["mutants"]))
        mutation_run(self.config, "demo-mutation-1", mutation)
        out = self.show("demo-mutation-1", "--survived")
        self.assertIn("partial", out)
        survivors = json.loads(self.show("demo-mutation-1", "--survived", "--json"))
        self.assertEqual(survivors["completeness"], "partial")
        self.assertTrue(survivors["mutants"])

    def test_survivors_of_a_run_still_going_are_the_view_object_of_partial_data(self):
        run_dir = self.config.runs_dir / "demo-mutation-1"
        run_dir.mkdir()
        (run_dir / "plan.json").write_text(json.dumps({"run_id": "demo-mutation-1", "project": "demo",
                                                       "kind": "mutation"}))
        (run_dir / "state.json").write_text(json.dumps({"status": "running"}))
        (run_dir / "live-state.json").write_text(json.dumps({
            "updated": "10:00:00", "mutants": {"done": 3, "total": 8, "survived": 1},
            "survivors": [{"file": "a.go", "line": 3, "mutator": "M", "replacement": "r"}]}))
        document = json.loads(self.show("demo-mutation-1", "--survived", "--json"))
        self.assertEqual((document["completeness"], document["done"], document["plan_size"]), ("partial", 3, 8))
        self.assertEqual([m["file"] for m in document["mutants"]], ["a.go"])

    def test_an_old_complete_report_is_shown_as_before(self):
        # row 51: a run of a client before accepting has no context: its survivors are not matched, and it says so
        mutation_run(self.config, "demo-mutation-1", {"tool": "t", "mutants": [mutant("k", "Killed")]})
        lines = self.show("demo-mutation-1", "--survived").splitlines()
        self.assertEqual(lines[0], "no survivors")
        self.assertIn("demo-mutation-1 has no run context", lines[1])
        self.assertIn("accepted survivors are not hidden", lines[1])
        self.assertEqual(self.show("demo-mutation-1", "--timeouts"), "no mutant timed out\n")

    def test_json_is_an_object_that_tells_the_kinds_of_empty_apart(self):
        cases = dict(self.inputs(), **{"complete, empty": model.new_mutation(
            "t", [mutant("k", "Killed")], model.COMPLETE, "final", plan_size=1)})
        seen = {}
        for number, (name, mutation) in enumerate(cases.items(), 1):
            run_id = "demo-mutation-%d" % number
            mutation_run(self.config, run_id, mutation)
            for view in self.VIEWS:
                document = json.loads(self.show(run_id, view, "--json"))
                self.assertLessEqual({"completeness", "done", "plan_size", "mutants"}, set(document), (name, view))
                seen[(name, view)] = (document["completeness"], document["done"], document["plan_size"])
        for view in self.VIEWS:
            kinds = {seen[(name, view)] for name in ("partial, empty", "counter", "none", "complete, empty")}
            self.assertEqual(len(kinds), 4, view)
        self.assertEqual(seen[("counter", "--survived")], ("counter", 3, 8))


class ShowOrphanedPartTest(ShowMutationCase):
    def test_a_part_whose_group_is_gone_keeps_its_filtered_survivors(self):
        survivors = [mutant("x", "Survived", file="left.go"), mutant("y", "Survived", file="right.go")]
        mutation = model.new_mutation("t", survivors, model.COMPLETE, "final")
        part = mutation_run(self.config, "demo-gone-p1", mutation)
        path = part / "plan.json"
        store.write_json(path, dict(store.read_json(path), group={"id": "demo-gone", "part": 1}))

        payload = json.loads(self.show(part.name, "--survived", "left.go", "--json"))
        self.assertEqual(payload["completeness"], "complete")
        self.assertEqual([row["id"] for row in payload["mutants"]], ["x"])

        text = self.show(part.name, "--survived", "left.go")
        self.assertIn("left.go", text)
        self.assertNotIn("right.go", text)


class ShowNewSurvivorsTest(ShowMutationCase):
    """--new: each survivor new, known, or with nothing to compare against the previous finished run."""

    def classify(self, previous, current):
        if previous is not None:
            mutation_run(self.config, "demo-mutation-1", previous, age=10)
        mutation_run(self.config, "demo-mutation-2", current)
        document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))
        return {key: sorted(m["id"] for m in document[key]) for key in ("mutants", "known", "nothing_to_compare")}

    def test_each_case_of_the_previous_run(self):
        now = model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE, "final", plan_size=1)
        complete = lambda *mutants: model.new_mutation("t", list(mutants), model.COMPLETE, "final")
        partial = lambda *mutants: model.new_mutation("t", list(mutants), model.PARTIAL, "per-mutant")
        cases = {
            "killed then": (complete(mutant("x", "Killed", source="x")), "mutants"),
            "absent from complete data": (complete(mutant("y", "Killed", source="y")), "mutants"),
            "a survivor then": (complete(mutant("x", "Survived", source="x")), "known"),
            "absent from incomplete data": (partial(mutant("y", "Killed", source="y")), "nothing_to_compare"),
            "pending then": (partial(mutant("x", "Pending", "not reached", source="x")), "nothing_to_compare"),
            "an error then": (complete(mutant("x", "RuntimeError", source="x")), "nothing_to_compare"),
            "no mutation then": (None, "nothing_to_compare"),
        }
        for name, (previous, expected) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                if name == "no mutation then":
                    mutation_run(self.config, "demo-mutation-1", None, age=10)
                    previous_given = None
                else:
                    previous_given = previous
                result = self.classify(previous_given, now)
                self.assertEqual(result[expected], ["x"], result)

    def test_no_earlier_run_is_nothing_to_compare_not_an_error(self):
        now = model.new_mutation("t", [mutant("x", "Survived")], model.COMPLETE, "final")
        self.assertEqual(self.classify(None, now)["nothing_to_compare"], ["x"])
        self.assertIn("x", self.show("demo-mutation-2", "--survived", "--new"))
        # a run without a mutation part: `none`, not an error, in the text and the JSON
        mutation_run(self.config, "demo-mutation-3", None)
        document = json.loads(self.show("demo-mutation-3", "--survived", "--new", "--json"))
        self.assertEqual((document["completeness"], document["mutants"]), ("none", []))
        self.assertTrue(self.show("demo-mutation-3", "--survived", "--new"))

    def test_an_earlier_report_this_client_cannot_read_leaves_the_comparison_unavailable(self):
        previous = mutation_run(self.config, "demo-mutation-1", model.new_mutation(
            "t", [mutant("x", "Killed")], model.COMPLETE, "final"), age=10)
        document = json.loads((previous / "report.json").read_text())
        document["schema"] = "progon/99"
        (previous / "report.json").write_text(json.dumps(document))
        mutation_run(self.config, "demo-mutation-2", model.new_mutation("t", [mutant("x", "Survived")],
                                                                        model.COMPLETE, "final"))
        document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))
        self.assertEqual([m["id"] for m in document["nothing_to_compare"]], ["x"])
        self.assertTrue(document["comparison_unavailable"])
        self.assertIn("x", self.show("demo-mutation-2", "--survived", "--new"))

    def test_a_damaged_report_leaves_current_survivors_uncompared(self):
        mutation = model.new_mutation("t", [mutant("x", "Survived")], model.COMPLETE, "final")
        mutation_run(self.config, "demo-mutation-2", mutation)
        path = mutation_run(self.config, "demo-mutation-1", None, age=10) / "report.json"
        report = model.read_report(path)
        cases = {
            "legacy missing id and status": {"mutants": [{}]},
            "legacy missing file": {"mutants": [{"id": "x", "status": "Killed"}]},
            "declared completeness": {"completeness": "complete", "mutants": [{}]},
            "missing mutator name": {"mutants": [{"id": "x", "status": "Killed", "file": "a.py"}]},
            "non-text source": {"mutants": [dict(mutant("x", "Killed"), sourceLine=42)]},
            "unhashable replacement": {"mutants": [dict(mutant("x", "Killed"), replacement=[])]},
        }
        documents = {case: json.dumps(dict(report, mutation=previous)) for case, previous in cases.items()}
        valid = json.dumps(report)
        documents["excessive nesting"] = valid[:-1] + ', "extra": ' + "[" * 10000 + "0" + "]" * 10000 + "}"
        for case, encoded in documents.items():
            with self.subTest(case=case):
                path.write_text(encoded)
                document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))

                self.assertEqual(document["compared_with"], "demo-mutation-1")
                self.assertIn(str(path), document["comparison_unavailable"])
                self.assertEqual([row["id"] for row in document["nothing_to_compare"]], ["x"])

    def test_an_earlier_record_without_its_source_line_is_no_proof_the_survivor_is_new(self):
        # an earlier report kept no source line of a Pending or failed mutant: the same file, mutator and
        # replacement may be the survivor now
        for status in ("Pending", "RuntimeError"):
            with self.subTest(status=status):
                self.setUp()
                old = model.new_mutant("x", "a.go", "M", status, 1, replacement="r")
                previous = {"tool": "t", "mutants": [old, mutant("k", "Killed", source="k")]}
                now = model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE, "final")
                result = self.classify(previous, now)
                self.assertEqual((result["mutants"], result["nothing_to_compare"]), ([], ["x"]))

    def test_an_identity_two_mutants_share_is_nothing_to_compare(self):
        twins = [mutant("x1", "Survived", source="same"), mutant("x2", "Survived", source="same")]
        previous = model.new_mutation("t", [mutant("x", "Killed", source="same")], model.COMPLETE, "final")
        result = self.classify(previous, model.new_mutation("t", twins, model.COMPLETE, "final"))
        self.assertEqual(result["nothing_to_compare"], ["x1", "x2"])


class ShowFilteredAndComparedTest(ShowMutationCase):
    """`--timeouts <file>` keeps the mutants of that file in the text and the JSON; `--survived --new` lists the
    survivors with nothing to compare, not only their count."""

    def test_timeouts_of_one_file(self):
        mutation = model.new_mutation("t", [mutant("t1", "Timeout", file="pkg/a.go"),
                                            mutant("t2", "Timeout", file="lib/b.go"),
                                            mutant("k1", "Killed", file="pkg/a.go")], model.COMPLETE, "final")
        mutation_run(self.config, "demo-mutation-1", mutation)
        document = json.loads(self.show("demo-mutation-1", "--timeouts", "pkg/", "--json"))
        self.assertEqual([m["id"] for m in document["mutants"]], ["t1"])
        text = self.show("demo-mutation-1", "--timeouts", "pkg/")
        self.assertEqual([name for name in ("t1", "t2", "k1", "lib/b.go") if name in text], ["t1"])
        self.assertEqual(sorted(name for name in ("t1", "t2") if name in self.show("demo-mutation-1", "--timeouts")),
                         ["t1", "t2"])

    def test_survivors_with_nothing_to_compare_are_listed_in_the_text(self):
        # the previous run's data is partial: x, absent from it, has nothing to compare; n was killed then: new
        previous = model.new_mutation("t", [mutant("n", "Killed", source="src-n")], model.PARTIAL, "per-mutant")
        mutation_run(self.config, "demo-mutation-1", previous, age=10)
        current = model.new_mutation("t", [mutant("n", "Survived", source="src-n"),
                                           mutant("x", "Survived", source="src-x")], model.COMPLETE, "final")
        mutation_run(self.config, "demo-mutation-2", current)
        document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))
        self.assertEqual(([m["id"] for m in document["mutants"]], [m["id"] for m in document["nothing_to_compare"]]),
                         (["n"], ["x"]))
        rows = [line for line in self.show("demo-mutation-2", "--survived", "--new").splitlines()
                if "src-" in line]
        self.assertEqual([("src-n" in row, "src-x" in row) for row in rows], [(True, False), (False, True)])


class ShowControlCharactersTest(ShowMutationCase):
    """The text views show a mutant's source line, replacement and diff with their control characters escaped; the
    JSON keeps them as they are."""

    def test_no_raw_control_character_reaches_the_text(self):
        source = "    s = '\x1b[31m\u2028'"
        mutants = []
        for ident, status in (("s", "Survived"), ("t", "Timeout")):
            found = model.new_mutant(ident, "calc/core.py", "mutmut", status, 4, replacement="'\x1b[32m'",
                                     source_line=source)
            found["diff"] = ("--- calc/core.py\n+++ calc/core.py\n@@ -4,1 +4,2 @@\n-%s\n+    s = '\x1b[32m'\n"
                             "+    t = 1\n" % source)
            mutants.append(found)
        mutation_run(self.config, "demo-mutation-1", model.new_mutation("mutmut", mutants, model.COMPLETE, "final"))
        for view, ident in (("--survived", "s"), ("--timeouts", "t")):
            with self.subTest(view=view):
                text = self.show("demo-mutation-1", view)
                self.assertFalse([c for c in text if c != "\n" and c != "\t" and
                                  (ord(c) < 32 or 127 <= ord(c) < 160 or c in "\u2028\u2029")], text)
                self.assertGreaterEqual(text.count("\\x1b"), 3)  # the source, the replacement, the diff
                [kept] = json.loads(self.show("demo-mutation-1", view, "--json"))["mutants"]
                self.assertEqual((kept["id"], kept["sourceLine"], kept["replacement"]), (ident, source, "'\x1b[32m'"))


def group_dir(config, group_id, kind, parts, created):
    """A split group of project demo whose parts are finished runs ({run_id: mutation})."""
    directory = config.groups_dir / group_id
    directory.mkdir()
    rows = []
    for number, (run_id, mutation) in enumerate(parts.items(), 1):
        mutation_run(config, run_id, mutation, kind=kind)
        rows.append({"part": number, "run_id": run_id, "selection_text": "part %d" % number})
    (directory / "group.json").write_text(json.dumps({"group_id": group_id, "project": "demo", "kind": kind,
                                                      "adapter": "t", "parts": rows, "created": created}))
    return directory


class ShowGroupTest(ShowMutationCase):
    def test_json_of_a_group_is_the_same_object_with_its_parts(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("s", "Survived")], model.COMPLETE, "final",
                                                      plan_size=1),
            "demo-mutation-g1-p2": model.new_mutation("t", [], model.COUNTER, "counter", plan_size=4, done=2)}, 100)
        document = json.loads(self.show("demo-mutation-g1", "--survived", "--json"))
        self.assertEqual((document["completeness"], document["done"], document["plan_size"]), ("partial", 2, 5))
        self.assertEqual([m["id"] for m in document["mutants"]], ["s"])
        self.assertEqual(len(document["parts"]), 2)

    def test_new_compares_with_the_previous_group_of_the_same_kind(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("x", "Killed", source="x")], model.COMPLETE,
                                                      "final")}, 100)
        # a newer group of another kind, whose x was a survivor: not the one to compare with
        group_dir(self.config, "demo-other-g2", "other", {
            "demo-other-g2-p1": model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE,
                                                   "final")}, 200)
        group_dir(self.config, "demo-mutation-g3", "mutation", {
            "demo-mutation-g3-p1": model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE,
                                                      "final")}, 300)
        document = json.loads(self.show("demo-mutation-g3", "--survived", "--new", "--json"))
        self.assertEqual((document["compared_with"], [m["id"] for m in document["mutants"]]),
                         ("demo-mutation-g1", ["x"]))

    def test_new_without_a_previous_group_is_nothing_to_compare(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("x", "Survived")], model.COMPLETE, "final")}, 100)
        document = json.loads(self.show("demo-mutation-g1", "--survived", "--new", "--json"))
        self.assertEqual(([m["id"] for m in document["nothing_to_compare"]], document["compared_with"]), (["x"], None))
        # the previous group is one created before: neither one created at the same time nor a newer one
        group_dir(self.config, "demo-mutation-g2", "mutation", {
            "demo-mutation-g2-p1": model.new_mutation("t", [mutant("x", "Killed")], model.COMPLETE, "final")}, 100)
        group_dir(self.config, "demo-mutation-g3", "mutation", {
            "demo-mutation-g3-p1": model.new_mutation("t", [mutant("x", "Killed")], model.COMPLETE, "final")}, 200)
        document = json.loads(self.show("demo-mutation-g1", "--survived", "--new", "--json"))
        self.assertEqual(([m["id"] for m in document["nothing_to_compare"]], document["compared_with"]), (["x"], None))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class OwnerLinesTest(unittest.TestCase):
    """The identity variables a run's owner leaves out (docs/configuration.md "The run owner"): one line each on
    stderr, with the name and the reason and never the value, once per command, also with a background run."""

    def setUp(self):
        from progon import cli, install
        from progon.config import IDENTITY_VARIABLES
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "config.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": "/srv/progon"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("PROGON_OWNER", "PROGON_ENV_SCRIPT", cli.AUTO_UPDATED, cli.OWNER_WARNED) + \
                tuple(name for _, name in IDENTITY_VARIABLES):
            os.environ.pop(name, None)
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "go.mod").write_text("module example.com/demo\n")
        (repo / "a.go").write_text("package demo\n")
        for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "A"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True)
        self.profile = self.root / "demo.toml"
        self.profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                                '[kind.unit]\n')
        self.started = []
        checkout = install.Installation(install.CHECKOUT, "/src/progon")  # no auto-update
        for patcher in (mock.patch("progon.cli.installation", return_value=checkout),
                        mock.patch("progon.server.local_transport", return_value=object()),
                        mock.patch("progon.orchestrate.start_background",
                                   side_effect=lambda config, run_dir: self.started.append(run_dir))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def background(self, owner_env, environment):
        """`progon demo unit --background` with the owner's base `team`, `owner_env` and `environment`."""
        (self.root / "config.toml").write_text('[run]\nowner = "team"\nowner_env = %s\n' % json.dumps(owner_env))
        os.environ.update(environment)
        code, out, err = self.main(["demo", "unit", "--background", "--profile", str(self.profile)])
        self.assertEqual((code, len(self.started)), (0, 1), out + err)
        return out, err

    @staticmethod
    def naming(text, name):
        return [line for line in text.splitlines() if name in line]

    def test_each_variable_left_out_is_one_line_with_its_reason_and_never_its_value(self):
        # several variables left out, one taken and one empty: a line for each left out, the taken one in the owner
        values = {"MY_LONG": "my_long" + "L" * 58, "MY_SLASH": "my_slash/value", "MY_GOOD": "my_good",
                  "MY_EMPTY": ""}
        self.assertEqual(len(values["MY_LONG"]), 65)
        out, err = self.background(["MY_LONG", "MY_SLASH", "MY_GOOD", "MY_EMPTY", "MY_SLASH"], values)
        # MY_SLASH twice in the list: one line; nothing names the variable taken or the empty one
        assert_warned(self, out, err, {name: values[name] for name in ("MY_LONG", "MY_SLASH")},
                      absent=["MY_GOOD", "MY_EMPTY"])
        for value in (values["MY_LONG"], values["MY_SLASH"], values["MY_GOOD"]):
            self.assertNotIn(value, out + err)
        owner = json.loads((self.started[0] / "run.json").read_text())["owner"]
        self.assertIn("MY_GOOD=my_good", owner)
        for name in ("MY_LONG", "MY_SLASH", "MY_EMPTY"):
            self.assertNotIn(name, owner)

    def test_a_background_run_says_its_lines_and_its_supervisor_none(self):
        # the command that starts the background run says the lines; its supervisor, run later, says none
        from tests.test_run_flow import Clock, FakeServer, default_replies, fail, ok
        out, err = self.background(["MY_A"], {"MY_A": "my_a/bad"})
        assert_warned_once(self, out, err, "MY_A", "my_a/bad")
        replies = dict(default_replies(), hello=ok(server_version="0.4.6", protocol=1),
                       acquire=fail("invalid_arguments", 2))
        fake = FakeServer(Clock(), replies)
        with mock.patch("progon.server.SshTransport", return_value=fake):
            _, out, err = self.main(["_supervise", str(self.started[0])])
        self.assertIn("status", fake.commands())  # the supervisor went as far as its requests
        self.assertIn("acquire", fake.commands())
        self.assertEqual(self.naming(out + err, "MY_A"), [])


class OwnerAfterTheRunTest(unittest.TestCase):
    """The owner a run was prepared with, as `status --json` shows it once the run is over (docs/configuration.md
    "Where to see a run's owner"): kept in the run's state, also after the cleanup of a green run, for each part of a
    group and for a part cancelled before any VM; null for a run an earlier client prepared."""

    OWNER = "team/claude=sess1"  # the owner of run.owner `team` with CLAUDE_CODE_SESSION_ID `sess1`
    OTHER = "someone-else"  # PROGON_OWNER once the run is prepared: neither its run nor `status` may take it

    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed in this environment")
        from progon import cli
        from progon.config import IDENTITY_VARIABLES
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "config.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": "/srv/progon"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("PROGON_OWNER", "PROGON_ENV_SCRIPT", cli.AUTO_UPDATED, cli.OWNER_WARNED) + \
                tuple(name for _, name in IDENTITY_VARIABLES):
            os.environ.pop(name, None)
        (self.root / "config.toml").write_text('[run]\nowner = "team"\n')
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sess1"
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "go.mod").write_text("module example.com/demo\n")
        (repo / "a.go").write_text("package demo\n")
        for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "A"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True)
        self.profile_file = self.root / "demo.toml"
        self.profile_file.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                                     '[kind.unit]\n')

    @staticmethod
    def config():
        from progon.config import load_config
        return load_config()

    def unit(self):
        """The profile, the adapter and the selection of `demo unit`."""
        from progon.adapters import get_adapter
        from progon.profile import load_profile
        profile = load_profile(self.profile_file, "unit")
        adapter = get_adapter(profile.adapter)
        return profile, adapter, adapter.parse_narrowing([], profile)

    def finish_green(self, run_dir):
        """The real supervisor of the prepared run, against a VM that runs it green; then the run is finished, exit
        0, and the cleanup has removed its run.json."""
        from progon import orchestrate
        from tests.test_run_flow import Clock, FakeServer, default_replies
        fake = FakeServer(Clock(), default_replies())
        code = orchestrate.supervise(self.config(), run_dir, lambda line, final=False: None, transport=fake,
                                     clock=fake.clock)
        self.assertEqual(code, 0)
        state = store.read_json(run_dir / "state.json")
        self.assertEqual((state["status"], state["exit"]), ("finished", 0))
        self.assertFalse((run_dir / "run.json").exists())

    def status(self, ref):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["status", ref, "--json"]), 0)
        return json.loads(out.getvalue())

    def test_a_green_run_without_keep_shows_the_owner_it_was_prepared_with_after_its_cleanup(self):
        from progon import orchestrate
        run_dir = orchestrate.prepare(self.config(), *self.unit(), {})
        self.assertEqual(store.read_json(run_dir / "run.json")["owner"], self.OWNER)
        prepared = store.read_json(run_dir / "state.json")  # written when prepared
        self.assertEqual((prepared["status"], prepared["owner"]), ("prepared", self.OWNER))
        os.environ["PROGON_OWNER"] = self.OTHER  # the run and `status` see another owner than the one prepared
        self.finish_green(run_dir)
        document = self.status(run_dir.name)
        self.assertEqual(document["owner"], self.OWNER)
        self.assertEqual((document["status"], document["exit"], document["run_id"]), ("finished", 0, run_dir.name))

    def test_the_status_of_a_run_whose_supervisor_is_gone_is_the_one_progon_works_out(self):
        # client/README.md: a run that says running without its supervisor is `lost`; the state keeps what it wrote
        from progon import orchestrate
        run_dir = orchestrate.prepare(self.config(), *self.unit(), {})
        store.update_state(run_dir, status="running")  # no supervisor pid: none is alive
        document = self.status(run_dir.name)
        self.assertEqual(document["status"].split(" ")[0], "lost")
        self.assertEqual((document["owner"], document["run_id"]), (self.OWNER, run_dir.name))
        self.assertEqual(store.read_json(run_dir / "state.json")["status"], "running")

    def test_each_part_of_a_group_shows_the_owner_of_its_own_state(self):
        from progon import group
        profile, adapter, selection = self.unit()
        with mock.patch("progon.orchestrate.start_background") as start:
            group_dir = group.create(self.config(), profile, adapter, [selection, selection], {})
        parts = [Path(self.config().runs_dir) / ("%s-p%d" % (group_dir.name, number)) for number in (1, 2)]
        self.assertEqual([call.args[1] for call in start.call_args_list], parts)
        for run_dir in parts:
            self.assertEqual(store.read_json(run_dir / "run.json")["owner"], self.OWNER)
            self.assertEqual(store.read_json(run_dir / "state.json")["owner"], self.OWNER)  # written when prepared
        os.environ["PROGON_OWNER"] = self.OTHER
        for run_dir in parts:
            self.finish_green(run_dir)
        # both parts over and cleaned up: each shows its owner, by its id and in its row of the group's status
        for run_dir in parts:
            self.assertEqual(self.status(run_dir.name)["owner"], self.OWNER)
        self.assertEqual([(row["run_id"], row["owner"]) for row in self.status(group_dir.name)["parts"]],
                         [(parts[0].name, self.OWNER), (parts[1].name, self.OWNER)])
        # the second part as an earlier client left it: no owner in its state
        state = store.read_json(parts[1] / "state.json")
        del state["owner"]
        store.write_json(parts[1] / "state.json", state)
        self.assertEqual(self.status(parts[0].name)["owner"], self.OWNER)
        second = self.status(parts[1].name)
        self.assertIn("owner", second)
        self.assertIsNone(second["owner"])
        for ref in (group_dir.name, "last"):  # `last` is the second part, which names its group
            with self.subTest(ref=ref):
                document = self.status(ref)
                self.assertEqual(set(document), {"group_id", "status", "exit", "parts"})
                self.assertEqual(document["group_id"], group_dir.name)
                self.assertEqual([(row["run_id"], row["owner"]) for row in document["parts"]],
                                 [(parts[0].name, self.OWNER), (parts[1].name, None)])

    def test_a_part_cancelled_before_any_vm_shows_the_owner_it_was_prepared_with(self):
        from progon import group
        from progon.summary import verdict
        from tests.test_run_flow import Clock, FakeServer, default_replies
        fake = FakeServer(Clock(), default_replies())
        profile, adapter, selection = self.unit()
        with mock.patch("progon.server.SshTransport", return_value=fake) as ssh, \
                mock.patch("progon.orchestrate.start_background", side_effect=AssertionError("started")):
            group_dir = group.create(self.config(), profile, adapter, [selection], {}, stopped=lambda: True)
        self.assertEqual(fake.calls, [])
        ssh.assert_not_called()
        run_dir = Path(self.config().runs_dir) / ("%s-p1" % group_dir.name)
        self.assertEqual(store.read_json(run_dir / "state.json")["status"], "finished")
        self.assertEqual(verdict(model.read_report(run_dir / "report.json"))[1], "CANCELLED")
        os.environ["PROGON_OWNER"] = self.OTHER
        self.assertEqual(self.status(run_dir.name)["owner"], self.OWNER)
        [row] = self.status(group_dir.name)["parts"]
        self.assertEqual((row["run_id"], row["owner"]), (run_dir.name, self.OWNER))

    def test_a_run_an_earlier_client_prepared_shows_a_null_owner(self):
        # a state without an owner, while the configuration would give one: nothing is worked out for it
        run_dir = Path(self.config().runs_dir) / "demo-unit-1"
        run_dir.mkdir(parents=True)
        store.write_json(run_dir / "plan.json", {"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        store.write_json(run_dir / "state.json", {"status": "finished", "exit": 0})
        (run_dir / "summary.txt").write_text("progon demo unit: summary of demo-unit-1\n")
        os.environ["PROGON_OWNER"] = self.OTHER
        document = self.status("demo-unit-1")
        self.assertIn("owner", document)
        self.assertIsNone(document["owner"])


class SourceLineTest(unittest.TestCase):
    """The `source:` line of a run (client/README.md, "Output contract", progon-267): the commit each source's
    repository was at when the command started and `+ uncommitted changes` when its directory had changes, in the
    summary, in `progon show <run>` and in `progon status <run>` while the run is going; a group says it once when
    every part names the same commits with the same marks, else per part. Real git repositories, the real snapshot,
    a fake VM."""

    def setUp(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed in this environment")
        from progon import cli
        from progon.config import IDENTITY_VARIABLES
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "none.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_OWNER": "agent", "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": "/srv/progon"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("PROGON_ENV_SCRIPT", cli.AUTO_UPDATED, cli.OWNER_WARNED) + \
                tuple(name for _, name in IDENTITY_VARIABLES):
            os.environ.pop(name, None)
        self.repo = self.repository("repo", {"go.mod": "module example.com/demo\n", "a.go": "package demo\n"})
        self.profile_file = self.root / "demo.toml"
        self.profile_file.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                                     '[kind.unit]\n')

    def repository(self, name, files, commit=True):
        """A git repository under the test root holding `files`, committed unless `commit` is false."""
        repo = self.root / name
        repo.mkdir()
        for path, text in files.items():
            (repo / path).write_text(text)
        self.git(repo, "init", "-q")
        if commit:
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-qm", "A")
        return repo

    @staticmethod
    def git(repo, *args):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD")[:12]

    @staticmethod
    def config():
        from progon.config import load_config
        return load_config()

    def unit(self):
        from progon.adapters import get_adapter
        from progon.profile import load_profile
        profile = load_profile(self.profile_file, "unit")
        adapter = get_adapter(profile.adapter)
        return profile, adapter, adapter.parse_narrowing([], profile)

    def prepare(self):
        from progon import orchestrate
        return orchestrate.prepare(self.config(), *self.unit(), {})

    def finish_green(self, run_dir):
        from progon import orchestrate
        from tests.test_run_flow import Clock, FakeServer, default_replies
        fake = FakeServer(Clock(), default_replies())
        self.assertEqual(orchestrate.supervise(self.config(), run_dir, lambda line, final=False: None,
                                               transport=fake, clock=fake.clock), 0)

    def command(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            main(list(argv))
        return out.getvalue().splitlines()

    def source_lines(self, lines):
        return [line for line in lines if "source:" in line]

    def assert_everywhere(self, run_dir, expected):
        """The summary, `show` and `status` of the finished run each have `expected` as their one source line,
        right after the summary's first line."""
        summary = (run_dir / "summary.txt").read_text().splitlines()
        self.assertEqual(summary[1], expected)
        for argv in (["show", run_dir.name], ["status", run_dir.name]):
            with self.subTest(argv=argv):
                self.assertEqual(self.source_lines(self.command(*argv)), [expected])

    def test_a_clean_tree_names_its_commit(self):
        run_dir = self.prepare()
        self.finish_green(run_dir)
        self.assert_everywhere(run_dir, "source: %s" % self.head(self.repo))

    def test_a_dirty_tree_names_its_commit_and_the_uncommitted_changes(self):
        (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")  # a tracked file changed
        run_dir = self.prepare()
        self.finish_green(run_dir)
        self.assert_everywhere(run_dir, "source: %s + uncommitted changes" % self.head(self.repo))

    def test_an_untracked_file_is_an_uncommitted_change(self):
        (self.repo / "b.go").write_text("package demo\n")  # untracked, not ignored: it goes into the snapshot
        run_dir = self.prepare()
        self.finish_green(run_dir)
        self.assert_everywhere(run_dir, "source: %s + uncommitted changes" % self.head(self.repo))

    def test_the_state_is_the_one_when_the_command_started(self):
        # the snapshot is taken before any VM is asked: an edit and a commit while the run waits do not go into it
        tested = self.head(self.repo)
        run_dir = self.prepare()
        (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")
        self.assertEqual(self.source_lines(self.command("status", run_dir.name)), ["source: %s" % tested])
        self.git(self.repo, "commit", "-qam", "B")
        self.finish_green(run_dir)
        self.assertNotEqual(self.head(self.repo), tested)
        self.assert_everywhere(run_dir, "source: %s" % tested)

    def copying(self, change):
        """orchestrate.prepare with `change` made in the source while its first file is copied (a real git command
        or edit between the state read before the copy and the one after)."""
        from progon import snapshot
        real = snapshot.copy_checked
        done = []

        def copy(*args, **kwargs):
            if not done:
                done.append(True)
                change()
            return real(*args, **kwargs)

        with mock.patch.object(snapshot, "copy_checked", side_effect=copy):
            return self.prepare()

    def test_a_head_moved_while_the_files_are_copied_stops_the_run(self):
        # the copied tree may be of neither commit: no line could name it
        def commit():
            (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")
            self.git(self.repo, "commit", "-qam", "B")

        before = self.head(self.repo)
        with self.assertRaises(ProgonError) as caught:
            self.copying(commit)
        self.assertEqual(caught.exception.stage, "snapshot")
        self.assertIn("HEAD moved from %s" % before, caught.exception.reason)

    def test_a_tree_changed_while_the_files_are_copied_is_marked(self):
        run_dir = self.copying(lambda: (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n"))
        self.finish_green(run_dir)
        self.assert_everywhere(run_dir, "source: %s + uncommitted changes" % self.head(self.repo))

    def test_status_of_a_run_still_going_names_the_source(self):
        (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")
        run_dir = self.prepare()
        store.update_state(run_dir, status="running", pid=os.getpid(), pid_identity=store.process_identity(os.getpid()))
        lines = self.command("status", run_dir.name)
        self.assertTrue(lines[0].startswith("run %s: running" % run_dir.name), lines)
        self.assertEqual(lines[1], "source: %s + uncommitted changes" % self.head(self.repo))

    def test_status_of_a_run_whose_live_state_is_being_written_in_place_shows_its_progress_lines(self):
        # (progon-343) on a full disk the supervisor writes the live state over itself: a read may find it half-way
        run_dir = self.prepare()
        store.update_state(run_dir, status="running", pid=os.getpid(), pid_identity=store.process_identity(os.getpid()))
        (run_dir / "live-state.json").write_text('{"updated": "13:24:54", "phase": "te')
        (run_dir / "progress.log").write_text("stage: test\nrunning: test, 60s\n")
        lines = self.command("status", run_dir.name)
        self.assertEqual(lines[-2:], ["  stage: test", "  running: test, 60s"])

    def test_status_of_a_run_still_going_without_a_readable_plan_shows_the_rest(self):
        run_dir = self.prepare()
        store.update_state(run_dir, status="running", pid=os.getpid(), pid_identity=store.process_identity(os.getpid()))
        store.write_json(run_dir / "live-state.json", {"updated": "13:24:54", "phase": "test"})
        expected = self.command("status", run_dir.name)
        plan = store.read_json(run_dir / "plan.json")
        repo = plan["snapshot"]["repositories"][0]

        def with_repositories(repositories):
            return json.dumps(dict(plan, snapshot=dict(plan["snapshot"], repositories=repositories)))

        no_head = {key: value for key, value in repo.items() if key != "head"}
        for name, text in (("not JSON", "{not json"),
                           ("nested deeper than the decoder goes", "[" * 100000),
                           ("a repository that is not an object", with_repositories([None])),
                           ("a head that is not text", with_repositories([dict(repo, head=7)])),
                           ("no head", with_repositories([no_head])),
                           ("a head with a line break", with_repositories([dict(repo, head=repo["head"] + "\nx")])),
                           ("a head that is not a full commit id",
                            with_repositories([dict(repo, head=repo["head"][:12])]))):
            with self.subTest(plan=name):
                (run_dir / "plan.json").write_text(text)
                self.assertEqual(self.command("status", run_dir.name),
                                 [line for line in expected if "source:" not in line])

    def test_show_of_a_run_an_earlier_client_finished_adds_the_line_once(self):
        run_dir = self.prepare()
        self.finish_green(run_dir)
        summary = (run_dir / "summary.txt").read_text().splitlines()
        # the summary.txt an earlier client wrote: no source line; its report has the snapshot meta. Its verdict may be
        # one this client would not give (an earlier client's GREEN for what is now NOT GREEN): the line goes in
        # all the same
        for first in (summary[0], summary[0].replace("GREEN", "NOT GREEN (incomplete mutants)")):
            (run_dir / "summary.txt").write_text("\n".join([first] + summary[2:]) + "\n")
            for argv in (["show", run_dir.name], ["status", run_dir.name]):
                with self.subTest(first=first, argv=argv):
                    lines = self.command(*argv)
                    self.assertEqual(self.source_lines(lines), ["source: %s" % self.head(self.repo)])
                    self.assertEqual(lines[lines.index(first) + 1], "source: %s" % self.head(self.repo))

    def test_show_of_a_run_whose_report_is_damaged_elsewhere_prints_its_summary(self):
        # the line is the only thing taken from the report: damage the summary does not need changes nothing
        run_dir = self.prepare()
        self.finish_green(run_dir)
        expected = {argv: self.command(*argv) for argv in (("show", run_dir.name), ("status", run_dir.name))}
        report = store.read_json(run_dir / "report.json")
        for name, damaged in (("an image that is not an object",
                               json.dumps(dict(report, meta=dict(report["meta"], image=1)))),
                              ("a meta that is not an object", json.dumps(dict(report, meta=None)))):
            (run_dir / "report.json").write_text(damaged)
            for argv, lines in expected.items():
                with self.subTest(report=name, argv=argv):
                    self.assertEqual(self.command(*argv), lines)

    def test_a_group_part_whose_report_records_no_source_state_names_its_plan(self):
        from progon import group
        group_dir, parts = self.group()
        for run_dir in parts:
            self.finish_green(run_dir)
        report = store.read_json(parts[1] / "report.json")
        for name, damaged in (("a meta that is not an object", dict(report, meta=None)),
                              ("an empty snapshot", dict(report, meta=dict(report["meta"], snapshot={})))):
            with self.subTest(report=name):
                store.write_json(parts[1] / "report.json", damaged)
                info = group.load(group_dir)
                self.assertEqual(group.source_lines(group.parts_of(self.config(), info)),
                                 ["source: %s" % self.head(self.repo)])

    def test_two_sources_each_with_its_own_mark(self):
        lib = self.repository("lib", {"lib.go": "package lib\n"})
        self.profile_file.write_text('schema = 1\n[[source]]\nrepo = "repo"\n[[source]]\nrepo = "lib"\ndest = "lib"\n'
                                     '[defaults]\nadapter = "go"\nimage = "golang:1.27"\n[kind.unit]\n')
        for dirty in ("repo", "lib"):
            with self.subTest(dirty=dirty):
                changed = self.root / dirty / ("a.go" if dirty == "repo" else "lib.go")
                original = changed.read_text()
                changed.write_text(original + "\nconst C = 3\n")
                self.addCleanup(changed.write_text, original)
                run_dir = self.prepare()
                changed.write_text(original)
                self.finish_green(run_dir)
                marks = {name: " + uncommitted changes" if name == dirty else "" for name in ("repo", "lib")}
                self.assert_everywhere(run_dir, "source: . %s%s, lib %s%s" % (
                    self.head(self.repo), marks["repo"], self.head(lib), marks["lib"]))

    def test_a_destination_that_is_not_one_token_is_quoted(self):
        # a space or a comma would run into the next source; a quote or a backslash would look like a quoted label
        lib = self.repository("lib", {"lib.go": "package lib\n"})
        # a character that is not ASCII is escaped: the line stays ASCII, whatever stdout can encode
        for dest, label in (("my lib, v2", '"my lib, v2"'), ('a"b\\c', '"a\\"b\\\\c"'), ("lib\u00e9", '"lib\\u00e9"')):
            with self.subTest(dest=dest):
                self.profile_file.write_text('schema = 1\n[[source]]\nrepo = "repo"\n[[source]]\nrepo = "lib"\n'
                                             "dest = '%s'\n[defaults]\nadapter = \"go\"\nimage = \"golang:1.27\"\n"
                                             "[kind.unit]\n" % dest)
                run_dir = self.prepare()
                self.finish_green(run_dir)
                self.assert_everywhere(run_dir, "source: . %s, %s %s" % (self.head(self.repo), label, self.head(lib)))

    def test_a_selection_with_a_line_break_keeps_one_source_line_under_the_verdict(self):
        # the verdict line carries the selection as given; a line break in it spreads that line over two
        # (a CRLF one too: the report keeps it, summary.txt read in text mode turns it into one line break)
        from progon import orchestrate
        profile, adapter, _ = self.unit()
        source = "source: %s" % self.head(self.repo)
        for brk in ("\n", "\r\n"):
            selection = adapter.parse_narrowing(["-run", "TestA|%sTestB" % brk], profile)
            run_dir = orchestrate.prepare(self.config(), profile, adapter, selection, {})
            self.finish_green(run_dir)
            summary = (run_dir / "summary.txt").read_text().splitlines()
            with self.subTest(brk=brk):
                self.assertEqual(summary.index(source), 2, summary)  # under both lines of the verdict
                self.assertEqual(self.source_lines(self.command("show", run_dir.name)), [source])
            # an earlier client's summary.txt of that run: the line goes under the whole verdict line, once
            (run_dir / "summary.txt").write_text("\n".join(summary[:2] + summary[3:]) + "\n")
            for argv in (["show", run_dir.name], ["status", run_dir.name]):
                with self.subTest(brk=brk, argv=argv):
                    lines = self.command(*argv)
                    self.assertEqual(self.source_lines(lines), [source])
                    self.assertEqual(lines[lines.index(summary[0]):][:3], summary[:3])

    def test_a_repository_without_a_commit(self):
        shutil.rmtree(self.repo)
        self.repo = self.repository("repo", {"go.mod": "module example.com/demo\n", "a.go": "package demo\n"},
                                    commit=False)
        run_dir = self.prepare()
        self.finish_green(run_dir)
        self.assert_everywhere(run_dir, "source: no commit + uncommitted changes")

    def group(self, after_first=None):
        """A group of two parts of `demo unit`, not started; `after_first` runs once the first part is prepared (an
        edit or a commit made while the parts are snapshotted one after another)."""
        from progon import group, orchestrate
        real = orchestrate.prepare
        prepared = []

        def prepare(*args, **kwargs):
            run_dir = real(*args, **kwargs)
            prepared.append(run_dir)
            if after_first and len(prepared) == 1:
                after_first()
            return run_dir

        profile, adapter, selection = self.unit()
        with mock.patch("progon.orchestrate.prepare", side_effect=prepare), \
                mock.patch("progon.orchestrate.start_background"):
            group_dir = group.create(self.config(), profile, adapter, [selection, selection], {})
        self.assertEqual(len(prepared), 2)
        return group_dir, prepared

    def test_a_group_whose_parts_tested_one_state_says_it_once(self):
        from progon import group
        group_dir, parts = self.group()
        info = group.load(group_dir)
        # while the parts are going (their plans): the group's line under its first line
        lines = group.status_lines(info, group.parts_of(self.config(), info))
        self.assertEqual(self.source_lines(lines), ["source: %s" % self.head(self.repo)])
        self.assertEqual(lines[1], "source: %s" % self.head(self.repo))
        for run_dir in parts:
            self.finish_green(run_dir)
        lines = self.command("status", group_dir.name)
        self.assertEqual(self.source_lines(lines), ["source: %s" % self.head(self.repo)])

    def test_group_status_names_the_host_of_each_running_part(self):
        group_dir, parts = self.group()
        pid = os.getpid()
        for index, run_dir in enumerate(parts, 1):
            store.update_state(run_dir, status="running", pid=pid, pid_identity=store.process_identity(pid),
                               vm="vm%d" % index, vm_host="host%d" % index)
        lines = self.command("status", group_dir.name)
        for index, run_dir in enumerate(parts, 1):
            status = "part %s %s: running" % (index, run_dir.name)
            host = "vm%d (host%d)" % (index, index)
            self.assertTrue(any(status in line and host in line for line in lines), lines)
        document = json.loads("\n".join(self.command("status", group_dir.name, "--json")))
        self.assertEqual([(row["vm"], row["vm_host"]) for row in document["parts"]],
                         [("vm1", "host1"), ("vm2", "host2")])

    def test_completed_group_summary_names_the_hosts_of_its_parts(self):
        group_dir, parts = self.group()
        for path in parts:
            self.finish_green(path)
        lines = self.command("show", group_dir.name)
        for path in parts:
            self.assertTrue(any(path.name in line and "vm1 (h1)" in line for line in lines), lines)

    def test_a_group_whose_parts_differ_says_each(self):
        from progon import group
        first = self.head(self.repo)

        def dirty():
            (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")

        def commit():
            dirty()
            self.git(self.repo, "commit", "-qam", "B")

        for change, second in ((dirty, "%s + uncommitted changes" % first), (commit, None)):
            with self.subTest(change=change.__name__):
                self.git(self.repo, "reset", "-q", "--hard", first)
                group_dir, parts = self.group(after_first=change)
                info = group.load(group_dir)
                expected = ["part 1: source: %s" % first, "part 2: source: %s" % (second or self.head(self.repo))]
                self.assertEqual(self.source_lines(group.status_lines(info, group.parts_of(self.config(), info))),
                                 expected)
                for run_dir in parts:
                    self.finish_green(run_dir)
                self.assertEqual(self.source_lines(self.command("status", group_dir.name)), expected)

    def test_a_group_whose_parts_name_the_same_commits_and_marks_says_it_once(self):
        # two dirty parts with different edits: the mark says that each tree had changes, not which (README)
        (self.repo / "a.go").write_text("package demo\n\nconst A = 1\n")
        group_dir, parts = self.group(after_first=lambda: (self.repo / "a.go").write_text("package demo\n\nconst A = 2\n"))
        for run_dir in parts:
            self.finish_green(run_dir)
        self.assertEqual(self.source_lines(self.command("status", group_dir.name)),
                         ["source: %s + uncommitted changes" % self.head(self.repo)])

    def test_a_group_part_without_a_readable_plan_leaves_the_others(self):
        from progon import group
        group_dir, parts = self.group()
        (parts[1] / "plan.json").write_text("{not json")
        info = group.load(group_dir)
        lines = group.status_lines(info, group.parts_of(self.config(), info))
        self.assertEqual(self.source_lines(lines), ["part 1: source: %s" % self.head(self.repo)])


TRACEBACK_ENV = "PROGON_TRACEBACK"  # documented in docs/configuration.md


class StatsCommandTest(unittest.TestCase):
    """`progon stats` through the command line (INV-5, US-6, FR-009): 0 with an answer, 2 with none, 64 before any VM
    for a wrong argument; a profile named `stats` leaves the command as it is."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "profiles").mkdir()
        (root / "profiles" / "stats.toml").write_text("schema = 1\n")
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(root / "none.toml"), "PROGON_HOME": str(root / "home"), "PROGON_OWNER": "agent",
            "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": "/srv/progon",
            "PROGON_PROFILE_PATH": str(root / "profiles")})
        environment.start()
        self.addCleanup(environment.stop)

    def main(self, argv, replies):
        from tests.test_stats import Transport
        transport = Transport(replies)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("progon.server.local_transport", return_value=transport) as local, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        for call in local.call_args_list:  # the transport of the configured VMs
            self.assertEqual(call.args[0].hosts, ["u@h1", "u@h2"])
        return code, out.getvalue(), err.getvalue(), transport.calls

    def test_exit_0_while_a_vm_answers_2_when_none_does_and_64_for_a_wrong_since(self):
        from tests.test_stats import SILENT, fail, ok, vm_document
        code, out, err, calls = self.main(["stats"], {("u@h1", "stats"): ok(**vm_document()),
                                                      ("u@h2", "stats"): SILENT})
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), ["pool 7d: 0 runs", "wait: -", "verdicts: -", "you (agent): -",
                                            "vm2 unreachable"])
        self.assertEqual([argv[argv.index("--base") + 1] for _, _, argv, _ in calls], ["agent", "agent"])
        code, out, err, _ = self.main(["stats"], {("u@h1", "stats"): SILENT, ("u@h2", "stats"): fail("state_corrupt")})
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "progon stats: no VM answered: vm1 unreachable; vm2: state corrupt, admission closed\n")
        code, out, err, _ = self.main(["stats", "--json"], {("u@h1", "stats"): SILENT, ("u@h2", "stats"): SILENT})
        self.assertEqual(code, 2)
        self.assertEqual([vm["outcome"] for vm in json.loads(out)["vms"]], ["unreachable", "unreachable"])
        for since in ("HEAD", "0d", "2026-13-01"):
            with self.subTest(since=since):
                code, out, err, calls = self.main(["stats", "--since", since], {})
                self.assertEqual((code, out, calls), (EXIT_USAGE, "", []))
                self.assertTrue(err.startswith("progon: --since "), err)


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


def literal_handle(part, mutant_id):
    """A mutant's handle as the spec writes it, apart from progon's code: the first 6 hex digits of
    sha256(part NUL id), the part empty for a run that is no part (longer only where two would share them, which the
    tests that use this check)."""
    return hashlib.sha256(("%s\0%s" % ("" if part is None else part, mutant_id)).encode()).hexdigest()[:6]


def why_of(err, what):
    """The why of the one refusal of `what` in the stderr `err` of a refused accept: `  <what>: <code>: <why>`."""
    [found] = [line.split(": ", 2)[2] for line in err.splitlines() if line.startswith("  %s: " % what)]
    return found


def literal_digest(number):
    """The digest of AcceptCase.mutant(number) in AcceptCase.context(), written out from the spec's canonical form:
    the run's kind, tool and working directory, the file, its source (snapshot-files.json: source 0, dest "", repo
    "..") and the adapter's part, as sorted compact JSON under sha256."""
    from tests.test_acceptance import AREA_DIGEST
    form = {"format": 1, "kind": "mutation", "tool": "mutmut", "workdir": "app", "file": "calc/core.py",
            "source": {"dest": "", "repo": "..", "name": "app/calc/core.py"},
            "place": {"format": 1, "scope": "calc.core", "mutator": "Boundary",
                      "area": {"kind": "function", "digest": AREA_DIGEST, "path": [["class", "Calc"]]},
                      "position": {"line": number, "start": 8, "end": 14}, "fragment": "v > hi", "gaps": [],
                      "replacement": "v >= hi", "tree": "app/calc/core.py"}}
    text = json.dumps(form, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class AcceptCase(unittest.TestCase):
    """Runs and groups of the project `demo` whose context names the profile `.progon/demo.toml` of a git
    repository; its registry holds one entry (`seed`) from the start, so an unchanged registry is its bytes."""

    def setUp(self):
        from tests.test_acceptance import Runs
        self.runs = Runs(self)
        self.repo, self.profile = self.runs.repository()
        self.registry = self.repo / ".progon" / "accepted" / "demo.json"
        environment = mock.patch.dict(os.environ, {"PROGON_CONFIG": str(self.runs.root / "none.toml"),
                                                   "PROGON_HOME": str(self.runs.home), "PROGON_OWNER": "agent"})
        environment.start()
        self.addCleanup(environment.stop)
        from progon import acceptance, registry
        form = acceptance.canonical(self.mutant(99), self.context(), self.origins())
        digest = acceptance.digest_of(form)
        self.seed = {"id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
                     "readable": {"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                                  "mutator": "Boundary"},
                     "reason": "accepted before", "run": "demo-old", "date": "2026-12-01T09:00:00Z"}
        registry.apply(self.profile, "demo", add=[self.seed], cwd=self.repo)
        self.before = self.registry.read_bytes()

    def context(self, **changes):
        from tests.test_acceptance import context
        return context(**dict({"profile": str(self.profile)}, **changes))

    @staticmethod
    def origins():
        from tests.test_acceptance import ORIGINS
        return ORIGINS

    @staticmethod
    def mutant(number, status="Survived", **changes):
        """A mutant whose fingerprint is its own: its position's line is `number`."""
        from tests.test_acceptance import mutant
        return mutant(number, status, **dict({"position": {"line": number}}, **changes))

    def add_run(self, run_id, mutants=(), status="finished", **changes):
        return self.runs.run(run_id, status, mutants, self.context(**changes))

    def group(self, group_id, parts):
        """A group of `parts`, each (status, mutants): its parts are runs `<group_id>-p<n>`."""
        infos = []
        for number, (status, mutants) in enumerate(parts, 1):
            run_id = "%s-p%d" % (group_id, number)
            self.runs.run(run_id, status, mutants, self.context(group=group_id),
                          group={"id": group_id, "part": number, "parts": len(parts)})
            infos.append({"part": number, "run_id": run_id, "selection_text": "part %d" % number})
        directory = self.runs.config.groups_dir / group_id
        directory.mkdir()
        store.write_json(directory / "group.json", {"group_id": group_id, "project": "demo", "kind": "mutation",
                                                    "adapter": "mutmut", "parts": infos, "created": time.time()})
        return directory

    def handle(self, ref, run_id, mutant_id):
        """The handle of the mutant `mutant_id` of the run `run_id` (a part's run for a group), as `ref` names it."""
        from progon import acceptance
        from progon.cli import _accept_candidates
        decision = acceptance.resolve(self.runs.config, ref)
        candidates, _ = _accept_candidates(decision, acceptance.observe(decision))
        [found] = [h for h, (run_dir, mutant, _) in candidates.items()
                   if run_dir.name == run_id and mutant["id"] == str(mutant_id)]
        return found

    def digest(self, number, **changes):
        from progon import acceptance
        return acceptance.digest(self.mutant(number, **changes), self.context(), self.origins())

    def accept(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.chdir(cwd or self.repo), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["accept", *argv])
        return code, out.getvalue(), err.getvalue()

    def entries(self):
        return json.loads(self.registry.read_text())["entries"]

    def refused(self, argv, problems, cwd=None):
        """`accept argv` is refused with exit 64 and each (what, code) of `problems` named; the registry keeps its
        bytes. The refusal's text."""
        code, out, err = self.accept(*argv, cwd=cwd)
        self.assertEqual((code, out), (EXIT_USAGE, ""), err)
        for what, reason in problems:
            self.assertIn("\n  %s: %s: " % (what, reason), err)
        named = re.findall(r"^  ([^:]+): ([a-z-]+): ", err, re.M)
        self.assertEqual(sorted(named), sorted(problems), err)  # nothing else refused
        self.assertEqual(self.registry.read_bytes(), self.before)
        return err


class ShowSurvivedCase(AcceptCase):
    """`progon show <run> --survived` on the runs of AcceptCase, typed as a user does."""

    HINT = 'to accept a survivor: progon accept %s <handle>... --reason "..."'

    @staticmethod
    def mutant(number, status="Survived", **changes):
        """AcceptCase.mutant with the mutator's name a report holds, which the text of the view shows."""
        return dict(AcceptCase.mutant(number, status, **changes), mutatorName="Boundary")

    def show(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["show", *args])
        return code, out.getvalue(), err.getvalue()

    def lines(self, *args):
        code, out, err = self.show(*args)
        self.assertEqual((code, err), (0, ""))
        return out.splitlines()

    def document(self, *args):
        code, out, err = self.show(*args, "--json")
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)  # nothing but the JSON on stdout

    def finish_at(self, run_dir, at):
        store.write_json(run_dir / "state.json", {"status": "finished", "started": at - 60, "finished": at})
        return run_dir

    def entry_of(self, number, date="2020-01-01T00:00:00Z", **changes):
        """A registry entry for `mutant(number, **changes)`, as `accept` writes one."""
        from progon import acceptance
        form = acceptance.canonical(self.mutant(number, **changes), self.context(), self.origins())
        digest = acceptance.digest_of(form)
        return dict(self.seed, id=acceptance.entry_id(digest), digest=digest, fingerprint=form, date=date)

    def write(self, *entries, profile=None, cwd=None):
        from progon import registry
        registry.apply(profile or self.profile, "demo", add=list(entries), cwd=cwd or self.repo)

    @staticmethod
    def line_of(lines, handle):
        [found] = [line for line in lines if line.startswith("  %s " % handle)]
        return found


class ShowSurvivedTest(ShowSurvivedCase):
    """Rows 44 and 45: the text of `show --survived` on a directory of finished runs with their contexts, a registry
    and the snapshot's files."""

    def setUp(self):
        super().setUp()
        self.add_run("demo-a", [self.mutant(1), self.mutant(3)])
        code, _, err = self.accept("demo-a", literal_handle(None, 1), literal_handle(None, 3), "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        self.write(self.entry_of(5))  # the fingerprint two mutants of the next run share
        later = time.time() + 3600  # after the date of every entry
        self.finish_at(self.add_run("demo-k", [self.mutant(3, "Killed"),
                                               self.mutant(1, "Killed", position={"line": 1, "start": 9})]), later)
        self.add_run("demo-b", [self.mutant(1), self.mutant(2, file="calc/io.py"), self.mutant(3),
                                self.mutant(4, "NoCoverage"), self.mutant(5), dict(self.mutant(5), id="6"),
                                self.mutant(7, "Killed")])

    def test_handles_marks_hidden_and_the_tail(self):
        lines = self.lines("demo-b", "--survived")
        h = {n: literal_handle(None, n) for n in range(1, 8)}
        self.assertFalse([line for line in lines if h[1] in line])  # accepted: not listed (its kill differs)
        self.assertEqual(self.line_of(lines, h[3]), "  %s 3 Boundary [killed demo-k]" % h[3])
        self.assertTrue(self.line_of(lines, h[2]).endswith("3 Boundary"))
        for number in (5, 6):
            self.assertTrue(self.line_of(lines, h[number]).endswith(" [ambiguous]"))
        self.assertTrue(self.line_of(lines, h[4]).endswith("(no coverage)"))
        self.assertIn("calc/core.py: 3 survived, 1 no coverage", lines)
        self.assertIn("calc/io.py: 1 survived", lines)
        self.assertEqual(lines[-3:], ["survived 5: to review 2 · accepted 1 · ambiguous 2 · no coverage 1",
                                      "1 accepted — reasons: progon show demo-b --accepted", self.HINT % "demo-b"])
        # a later run with a mutant of calc/core.py without a fingerprint: the accepted one is marked, so listed; a
        # kill still wins over it
        self.finish_at(self.add_run("demo-u", [{key: value for key, value in self.mutant(9).items()
                                                if key != "fingerprint"}]), time.time() + 3600)
        lines = self.lines("demo-b", "--survived")
        self.assertEqual(self.line_of(lines, h[1]), "  %s 3 Boundary [history unverifiable]" % h[1])
        self.assertEqual(self.line_of(lines, h[3]), "  %s 3 Boundary [killed demo-k]" % h[3])
        # data that is not complete says so first, with why (client/README.md)
        run_dir = self.add_run("demo-p")
        report = model.new_report({"run_id": "demo-p"})
        report["mutation"] = model.new_mutation("mutmut", [self.mutant(2, file="calc/io.py")], model.PARTIAL,
                                                "final", incomplete_reason="the run was stopped")
        model.write_report(run_dir / "report.json", report)
        self.assertEqual(self.lines("demo-p", "--survived")[0], "data incomplete: partial (the run was stopped)")

    def test_the_file_filter_narrows_the_list_and_the_counters(self):
        lines = self.lines("demo-b", "--survived", "io.py")
        self.assertEqual(lines, ["calc/io.py: 1 survived", "  %s 3 Boundary" % literal_handle(None, 2),
                                 "survived 1: to review 1 · accepted 0 · ambiguous 0",
                                 "0 accepted — reasons: progon show demo-b --accepted", self.HINT % "demo-b"])
        # a filter no survivor matches: exit 0, the complete empty list said as such
        self.assertEqual(self.lines("demo-b", "--survived", "nomatch")[0], "no survivors in files matching 'nomatch'")

    def test_every_survivor_accepted_is_three_lines(self):
        # row 45, SC-004: the counters saying the queue is empty, then the two hints
        self.add_run("demo-c", [self.mutant(1), self.mutant(7, "Killed")])
        self.assertEqual(self.lines("demo-c", "--survived"),
                         ["survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review",
                          "1 accepted — reasons: progon show demo-c --accepted", self.HINT % "demo-c"])


class ShowSurvivedAcceptTest(ShowSurvivedCase):
    """Row 46, SC-007: the handle and the command come from the output; accepting by them takes exactly that
    mutant, and the next `show` hides it."""

    def test_accept_what_the_output_names(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)])
        lines = self.lines("demo-a", "--survived")
        template = lines[-1]
        self.assertTrue(template.startswith("to accept a survivor: "))
        handle = lines[1].split()[0]  # the first survivor's line, under its file
        argv = template.split(": ", 1)[1].replace("<handle>...", handle).replace('"..."', "REASON").split()
        self.assertEqual(argv[:2], ["progon", "accept"])
        argv = [word if word != "REASON" else "equivalent: never reached" for word in argv[2:]]
        code, _, err = self.accept(*argv)
        self.assertEqual((code, err), (0, ""))
        after = self.lines("demo-a", "--survived")
        self.assertFalse([line for line in after if line.startswith("  %s " % handle)])
        [other] = [h for h in (literal_handle(None, 1), literal_handle(None, 2)) if h != handle]
        self.line_of(after, other)  # the other survivor stays in the queue
        self.assertEqual(after[-3], "survived 2: to review 1 · accepted 1 · ambiguous 0")


class IndependentAcceptTest(AcceptCase):
    def test_accept_writes_only_the_selected_parts_registry(self):
        other_profile = self.profile.with_name("other.toml")
        other_profile.write_text("schema = 1\n")
        group_id = "group-run"
        parts = []
        for number, (project, profile) in enumerate((("demo", self.profile), ("other", other_profile)), 1):
            run_id = "%s-p%d" % (group_id, number)
            self.runs.run(run_id, mutants=[self.mutant(1)],
                          run_context=self.context(project=project, profile=str(profile)),
                          group={"id": group_id, "part": number, "parts": 2, "independent": True})
            parts.append({"part": number, "run_id": run_id, "project": project, "kind": "mutation"})
        group_dir = self.runs.config.groups_dir / group_id
        group_dir.mkdir()
        store.write_json(group_dir / "group.json", {"group_id": group_id, "project": "group", "kind": "run",
                                                    "independent": True, "parts": parts})

        selected = parts[1]["run_id"]
        code, out, err = self.accept(selected, literal_handle(None, 1), "--reason", "equivalent")

        self.assertEqual((code, err), (0, ""), out + err)
        registry = other_profile.parent / "accepted" / "other.json"
        entry, = json.loads(registry.read_text())["entries"]
        self.assertEqual((entry["run"], entry["reason"]), (selected, "equivalent"))
        self.assertEqual(self.registry.read_bytes(), self.before)


class TemporaryProfileTest(ShowSurvivedCase):
    """(progon-344) A run made with a profile outside the repository it snapshotted (a temporary copy with other
    limits, maybe removed since): its registry is the repository's `.progon/accepted/<project>.json`, and its mutants
    match the entries of runs of the repository's own profile, either way."""

    def temporary(self, repo_of=None, prepared=True):
        """The context changes of a run made with `<root>/tmp/demo.toml` (not there) over the sources of the
        repository's profile; `repo_of` replaces the tree of source 0. `prepared`: the registry's profile as this
        client records it when it prepares the run; False: a plan of an older client, which has none."""
        directory = self.runs.root / "tmp"
        sources = []
        for source in self.context()["sources"]:
            tree = os.path.normpath(os.path.join(self.profile.parent, source["repo"]))
            if repo_of is not None and source["index"] == 0:
                tree = str(repo_of)
            sources.append(dict(source, repo=Path(os.path.relpath(tree, directory)).as_posix()))
        changes = {"profile": str(directory / "demo.toml"), "sources": sources}
        if prepared:
            changes["registry_profile"] = str(Path(repo_of or self.repo) / ".progon" / "demo.toml")
        return changes

    def test_accept_writes_the_repository_s_registry_with_the_digest_of_the_repository_s_profile(self):
        self.add_run("demo-t", [self.mutant(1), self.mutant(2)], **self.temporary())
        code, out, err = self.accept("demo-t", literal_handle(None, 1), "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("registry: %s" % self.registry, out.splitlines())
        ids = {entry["id"] for entry in self.entries()}
        self.assertEqual(ids, {self.seed["id"], "r" + literal_digest(1).split(":")[1]})
        self.assertFalse((self.runs.root / "tmp").exists())  # nothing written where the profile was

    def test_an_entry_accepted_from_either_kind_of_run_hides_the_mutant_in_the_other(self):
        self.add_run("demo-t", [self.mutant(1), self.mutant(99), self.mutant(2)], **self.temporary())
        self.add_run("demo-r", [self.mutant(1), self.mutant(2)])
        h = {n: literal_handle(None, n) for n in (1, 2, 99)}
        # the repository's entry (the seed, mutant 99) is hidden in the temporary profile's run
        lines = self.lines("demo-t", "--survived")
        self.assertFalse([line for line in lines if h[99] in line], lines)
        # accepted from the temporary profile's run: hidden in the run of the repository's profile
        code, _, err = self.accept("demo-t", h[1], "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        lines = self.lines("demo-r", "--survived")
        self.assertFalse([line for line in lines if h[1] in line], lines)
        self.line_of(lines, h[2])
        # accepted from the run of the repository's profile: hidden in the temporary profile's run
        code, _, err = self.accept("demo-r", h[2], "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        lines = self.lines("demo-t", "--survived")
        self.assertEqual(lines[-3], "survived 3: to review 0 · accepted 3 · ambiguous 0 · nothing to review")

    def test_a_later_kill_in_a_run_of_the_temporary_profile_shows_the_accepted_survivor_again(self):
        # the history reads the temporary profile's run as the survivors view does: the kill disproves the entry
        self.add_run("demo-r", [self.mutant(1)])
        code, _, err = self.accept("demo-r", literal_handle(None, 1), "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        later = time.time() + 3600  # after the entry's date
        self.finish_at(self.add_run("demo-k", [self.mutant(1, "Killed")], **self.temporary()), later)
        self.finish_at(self.add_run("demo-b", [self.mutant(1)]), later + 60)
        handle = literal_handle(None, 1)
        self.assertEqual(self.line_of(self.lines("demo-b", "--survived"), handle),
                         "  %s 3 Boundary [killed demo-k]" % handle)
        used = Path(self.temporary()["profile"])
        used.parent.mkdir()
        used.symlink_to(self.profile)
        self.assertIn("[killed demo-k]", self.line_of(self.lines("demo-b", "--survived"), handle))

    def test_an_older_cleanup_preserves_a_new_temporary_profile_runs_kill(self):
        from progon import registry, retention
        from progon.orchestrate import run_context

        used = Path(self.temporary()["profile"])
        profile = SimpleNamespace(
            file=used, registry_profile=self.profile, project="demo", kind="mutation", workdir_as_written="app",
            sources=[dict(source, repo=self.profile.parent / source["repo"]) for source in self.context()["sources"]],
        )
        self.write(self.entry_of(1))
        captured = run_context(profile, SimpleNamespace(name="mutmut"), {"mode": "full"})
        killed = self.finish_at(self.add_run("demo-k", [self.mutant(1, "Killed")], **captured), time.time())
        later = time.time() + 3600
        for number in range(5):
            self.finish_at(self.add_run("demo-new-%d" % number, [self.mutant(1)]), later + number)
        # Older cleanup reads the format-1 context as written, without rebasing it using registry_profile.
        with mock.patch.object(registry, "owned", side_effect=lambda context, *_: context):
            retention.run(self.runs.config, now=later + 2 * 86400, keep_days=1, keep_results_days=1)
        self.assertFalse(killed.exists())
        self.assertIn("[killed demo-k]", self.line_of(self.lines("demo-new-4", "--survived"), literal_handle(None, 1)))

    def test_the_first_accept_in_a_repository_without_its_progon_directory_makes_it(self):
        # a project run only by temporary profiles: no `.progon/` in its repository yet
        bare = self.runs.root / "bare"
        bare.mkdir()
        subprocess.run(["git", "init", "-q", str(bare)], check=True)
        self.add_run("demo-t", [self.mutant(1)], **self.temporary(repo_of=bare))
        code, out, err = self.accept("demo-t", literal_handle(None, 1), "--reason", "equivalent", cwd=bare)
        self.assertEqual((code, err), (0, ""))
        written = bare / ".progon" / "accepted" / "demo.json"
        self.assertIn("registry: %s" % written, out.splitlines())
        self.assertEqual(len(json.loads(written.read_text())["entries"]), 1)
        self.assertFalse((bare / ".progon" / "demo.toml").exists())  # no profile is made, only the registry's place

    def test_a_profile_in_a_working_tree_keeps_its_registry_whatever_became_of_its_sources(self):
        # a workspace's profile over a sibling checkout that is gone since: still the workspace's own registry
        from progon import registry
        gone = self.runs.root / "sibling"
        sources = [dict(s, repo=Path(os.path.relpath(gone, self.profile.parent)).as_posix()) if s["index"] == 0 else s
                   for s in self.context()["sources"]]
        context = self.context(sources=sources)
        self.assertEqual(registry.owner(context), (str(self.profile), None))
        self.assertIs(registry.owned(context), context)

    def test_a_workspace_profile_whose_directory_is_gone_never_writes_its_sibling_s_registry(self):
        # a plan of an older client: the profile's directory removed or renamed since, the sibling still there; as
        # likely a workspace's as a temporary one, so its own (gone) profile: refused, and no registry changes
        sibling = self.runs.root / "sibling"
        sibling.mkdir()
        subprocess.run(["git", "init", "-q", str(sibling)], check=True)
        before = self.registry.read_bytes()
        self.add_run("demo-w", [self.mutant(1)], **self.temporary(repo_of=sibling, prepared=False))
        for cwd in (sibling, None):
            with self.subTest(cwd=cwd):
                self.refused(["demo-w", literal_handle(None, 1), "--reason", "x"], [("profile", "no-profile")],
                             cwd=cwd)
        self.assertFalse((sibling / ".progon").exists())
        self.assertEqual(self.registry.read_bytes(), before)

    def test_the_owner_recorded_when_the_run_was_prepared_is_kept_whatever_became_of_the_directories(self):
        from progon import registry
        recorded = str(self.runs.root / "elsewhere" / ".progon" / "demo.toml")
        context = self.context(profile=str(self.runs.root / "tmp" / "demo.toml"), registry_profile=recorded)
        self.assertEqual(registry.owner(context), (recorded, None))

    def test_a_repository_that_is_no_git_working_tree_now_is_refused_with_the_fix(self):
        gone = self.runs.root / "gone"
        (self.runs.root / "tmp").mkdir()  # an older plan whose temporary profile's directory is still there
        self.add_run("demo-g", [self.mutant(1)], **self.temporary(repo_of=gone, prepared=False))
        err = self.refused(["demo-g", literal_handle(None, 1), "--reason", "x"], [("profile", "outside-repository")])
        why = why_of(err, "profile")
        self.assertIn(str(gone), why)
        self.assertIn("run the kind again from the repository and accept from that run", why)

    def test_from_another_repository_the_refusal_names_the_repository_s_profile(self):
        other = self.runs.root / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.add_run("demo-t", [self.mutant(1)], **self.temporary())
        err = self.refused(["demo-t", literal_handle(None, 1), "--reason", "x"], [("profile", "outside-repository")],
                           cwd=other)
        self.assertIn("the profile %s is not in the repository" % (self.repo / ".progon" / "demo.toml"),
                      why_of(err, "profile"))

    def test_removing_a_nested_repository_refuses_accept_and_drop_for_its_recorded_owner(self):
        nested = self.repo / "nested"
        nested.mkdir()
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        self.add_run("demo-n", [self.mutant(1), self.mutant(2)], **self.temporary(repo_of=nested))
        refused = self.refused(["demo-n", literal_handle(None, 1), "--reason", "equivalent"],
                               [("profile", "outside-repository")], cwd=self.repo)
        self.assertIn("run progon accept from the repository of %s" % nested, why_of(refused, "profile"))
        code, _, err = self.accept("demo-n", literal_handle(None, 1), "--reason", "equivalent", cwd=nested)
        self.assertEqual((code, err), (0, ""))
        path = nested / ".progon/accepted/demo.json"
        before = path.read_bytes()
        [accepted] = json.loads(before)["entries"]
        (nested / ".git").rename(nested / "former-git")
        for args in ((literal_handle(None, 2), "--reason", "equivalent"), ("--drop", accepted["id"])):
            with self.subTest(args=args):
                refused = self.refused(["demo-n", *args], [("profile", "outside-repository")], cwd=nested)
                self.assertIn("run the kind again", why_of(refused, "profile"))
                self.assertEqual(path.read_bytes(), before)

    def test_old_temporary_profile_plans_with_two_root_sources_have_no_registry_owner(self):
        other = self.runs.root / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        directory = self.runs.root / "tmp"
        directory.mkdir()
        for number, (prepared, reversed_order) in enumerate(((False, False), (False, True), (True, False),
                                                              (True, True))):
            with self.subTest(prepared=prepared, reversed_order=reversed_order):
                changes = self.temporary(prepared=prepared)
                sources = [dict(changes["sources"][0], dest="."),
                           dict(changes["sources"][1], repo=os.path.relpath(other, directory), dest="./")]
                if reversed_order:
                    sources.reverse()
                changes["sources"] = [dict(source, index=i) for i, source in enumerate(sources)]
                run = "demo-roots-%d" % number
                self.add_run(run, [self.mutant(1)], **changes)
                self.refused([run, literal_handle(None, 1), "--reason", "equivalent"],
                             [("profile", "outside-repository")])


class ShowAndAcceptOnePopulationTest(ShowSurvivedCase):
    """`show` and `accept` stand on one population, every mutant of the run Ignored included: the same handles and
    the same count of a fingerprint; only then is a status filtered."""

    def test_a_handle_sharing_its_prefix_with_an_ignored_mutant_is_the_one_accept_takes(self):
        # sha256("\0" "2082") and sha256("\0" "2644") begin with the same 6 hex digits, 0676ef, then a and 6
        self.add_run("demo-p", [self.mutant(2082), self.mutant(2644, "Ignored")])
        lines = self.lines("demo-p", "--survived")
        self.line_of(lines, "0676efa")
        self.assertFalse([line for line in lines if line.startswith("  0676ef ")])
        code, out, err = self.accept("demo-p", "0676efa", "--reason", "equivalent: never reached")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0], "accepted 1 survivor(s) of demo-p: 0676efa")
        self.assertEqual(self.lines("demo-p", "--survived")[-3],
                         "survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review")

    def test_a_fingerprint_shared_with_an_ignored_mutant_is_ambiguous_in_both(self):
        self.add_run("demo-i", [self.mutant(1), dict(self.mutant(1), id="9", status="Ignored")])
        handle = literal_handle(None, 1)
        self.refused(["demo-i", handle, "--reason", "equivalent"], [(handle, "ambiguous")])
        self.write(self.entry_of(1))
        lines = self.lines("demo-i", "--survived")
        self.assertTrue(self.line_of(lines, handle).endswith(" [ambiguous]"))
        self.assertEqual(lines[-3], "survived 1: to review 0 · accepted 0 · ambiguous 1")


class ShowSurvivedHistoryReadErrorsTest(ShowSurvivedCase):
    """A run in the history whose plan cannot be read, broken or removed meanwhile, is passed over: `show --survived`
    of another run still hides what it accepts, and `--new` and `--accepted` answer."""

    def test_a_broken_or_vanished_plan_of_another_run(self):
        self.write(self.entry_of(1))
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)])
        (self.add_run("demo-x", [self.mutant(1, "Killed")]) / "plan.json").write_text("{")
        gone = self.add_run("demo-y", [self.mutant(1, "Killed")]) / "plan.json"
        real = store.read_json

        def read_json(path):
            if Path(path) == gone:
                raise FileNotFoundError(path)  # removed between the listing and the read
            return real(path)
        with mock.patch("progon.store.read_json", side_effect=read_json):
            lines = self.lines("demo-a", "--survived")
            self.assertEqual(lines[-3], "survived 2: to review 1 · accepted 1 · ambiguous 0")
            self.assertFalse([line for line in lines if line.startswith("  %s " % literal_handle(None, 1))])
            for view in (["--survived", "--new"], ["--accepted"]):
                with self.subTest(view=view):
                    code, _, err = self.show("demo-a", *view)
                    self.assertEqual((code, err), (0, ""))


class ActualPlaceThroughShowTest(ShowSurvivedCase):
    """Row 38 through the view: the run that accepts records targets (`--targets` of one file), the run shown a diff
    against `main`, both in their saved plans; the survivor of each snapshot (the real `place` fingerprint) is
    accepted by `progon accept` in the first and read by `show --survived` in the second, which reads both plans."""

    def survivor(self, text, needle, occurrence=0):
        from progon.adapters import place
        from tests.test_place import span_of
        root = self.runs.root / ("snapshot-%d" % len(list(self.runs.root.glob("snapshot-*"))))
        (root / "app" / "calc").mkdir(parents=True)
        (root / "app" / "calc" / "core.py").write_text(text, encoding="utf-8")
        found = place.fingerprint(place.Snapshot(str(root), "app"), "calc/core.py", span_of(text, needle, occurrence),
                                  "X", "M", python=True)
        return {"id": "1", "status": "Survived", "file": "calc/core.py", "location": {"start": {"line": 1}},
                "mutatorName": "M", "fingerprint": found}

    def run_with(self, run_id, mutant, selection):
        run_dir = self.add_run(run_id, [mutant], mode=selection["mode"])
        plan = store.read_json(run_dir / "plan.json")
        store.write_json(run_dir / "plan.json", dict(plan, selection=selection))

    def counters(self, run_id):
        [line] = [line for line in self.lines(run_id, "--survived") if line.startswith("survived ")]
        return line

    def test_a_never_hides_b_but_an_unchanged_definition_is_hidden(self):
        from tests.test_acceptance import ActualPlaceTest
        control = ("the control: an unchanged definition moved by an edit above it",
                   "def f(x):\n    return x + 1\n", ("x + 1",),
                   "import os\n\nLIMIT = 3\n\n\ndef f(x):\n    return x + 1\n", ("x + 1",))
        for number, (name, before, at_before, after, at_after) in enumerate(ActualPlaceTest.CASES + [control]):
            with self.subTest(name):
                accepting, shown = "demo-a%d" % number, "demo-b%d" % number
                self.run_with(accepting, self.survivor(before, *at_before),
                              {"mode": "targets", "targets": ["calc/core.py"]})
                code, _, err = self.accept(accepting, literal_handle(None, 1), "--reason", "equivalent")
                self.assertEqual((code, err), (0, ""))
                self.run_with(shown, self.survivor(after, *at_after), {"mode": "diff", "since": {"ref": "main"}})
                expected = ("survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review"
                            if name is control[0] else "survived 1: to review 1 · accepted 0 · ambiguous 0")
                self.assertEqual(self.counters(shown), expected)


class ShowSurvivedAllAndJsonTest(ShowSurvivedCase):
    """Rows 47 and 48: `--all` lists the accepted ones too, with their state; the JSON keeps its keys and every
    mutant, accepted ones included, with the new fields beside them."""

    def setUp(self):
        super().setUp()
        self.write(self.entry_of(1), self.entry_of(2, file="calc/io.py"))
        self.add_run("demo-a", [self.mutant(1), self.mutant(2, file="calc/io.py"), self.mutant(3),
                                self.mutant(4, "NoCoverage"), self.mutant(5, "Killed")])

    def test_all_lists_the_accepted_with_their_state_and_the_filter_narrows_it(self):
        h = {n: literal_handle(None, n) for n in range(1, 5)}
        lines = self.lines("demo-a", "--survived", "--all")
        self.assertTrue(self.line_of(lines, h[1]).endswith(" [accepted]"))
        self.assertTrue(self.line_of(lines, h[2]).endswith(" [accepted]"))
        self.assertTrue(self.line_of(lines, h[3]).endswith(" [to review]"))
        self.assertTrue(self.line_of(lines, h[4]).endswith("(no coverage)"))
        narrowed = self.lines("demo-a", "--survived", "--all", "io.py")
        self.assertEqual(narrowed[:2], ["calc/io.py: 1 survived", "  %s 3 Boundary [accepted]" % h[2]])
        self.assertEqual(narrowed[2], "survived 1: to review 0 · accepted 1 · ambiguous 0 · nothing to review")
        document = self.document("demo-a", "--survived", "--all", "io.py")
        self.assertEqual([(m["id"], m["acceptance"]["state"]) for m in document["mutants"]], [("2", "accepted")])
        # the JSON's counters are those of the text, narrowed by the file as well
        self.assertEqual(document["acceptance"], {"survived": 1, "review": 0, "accepted": 1, "ambiguous": 0,
                                                  "no_coverage": 0, "stale": 0, "registry": str(self.registry)})
        # a later run killed the accepted mutant 1: with --all its class and its mark, each named on its own
        self.finish_at(self.add_run("demo-k", [self.mutant(1, "Killed")]), time.time() + 3600)
        lines = self.lines("demo-a", "--survived", "--all")
        self.assertTrue(self.line_of(lines, h[1]).endswith(" [to review, killed demo-k]"), lines)

    def test_the_json_of_a_finished_run(self):
        document = self.document("demo-a", "--survived")
        self.assertEqual([m["id"] for m in document["mutants"]], ["1", "2", "3", "4"])  # the accepted ones too
        self.assertLessEqual({"completeness", "done", "plan_size", "mutants"}, set(document))  # the keys of before
        self.assertEqual(document["completeness"], "complete")
        rows = {m["id"]: m for m in document["mutants"]}
        self.assertEqual(rows["1"]["acceptance"], {"handle": literal_handle(None, 1), "state": "accepted",
                                                   "entry": "r" + literal_digest(1).split(":")[1], "mark": None})
        self.assertEqual(rows["3"]["acceptance"], {"handle": literal_handle(None, 3), "state": "review",
                                                   "entry": None, "mark": None})
        self.assertEqual(rows["4"]["acceptance"]["state"], None)
        self.assertEqual((rows["3"]["status"], rows["3"]["file"], rows["3"]["mutatorName"]),
                         ("Survived", "calc/core.py", "Boundary"))  # the fields of before, as they were
        self.assertFalse([m for m in document["mutants"] if "part" in m])  # only a group's mutants have their part
        self.assertEqual(document["acceptance"], {"survived": 3, "review": 1, "accepted": 2, "ambiguous": 0,
                                                  "no_coverage": 1, "stale": 0, "registry": str(self.registry)})
        self.assertEqual(document["warnings"], [])
        # a later run with a mutant of calc/core.py without a fingerprint: the mark without a run
        self.add_run("demo-u", [{key: value for key, value in self.mutant(9).items() if key != "fingerprint"}])
        rows = {m["id"]: m for m in self.document("demo-a", "--survived")["mutants"]}
        self.assertEqual(rows["1"]["acceptance"], {"handle": literal_handle(None, 1), "state": "review",
                                                   "entry": "r" + literal_digest(1).split(":")[1],
                                                   "mark": {"status": "history unverifiable", "run": None}})

    def test_all_goes_only_with_survived_and_not_with_new(self):
        for args in (("--all",), ("--failed", "--all"), ("--survived", "--new", "--all")):
            with self.subTest(args=args):
                code, out, err = self.show("demo-a", *args)
                self.assertEqual((code, out), (EXIT_USAGE, ""))


class ShowSurvivedWithoutFilterTest(ShowSurvivedCase):
    """Row 49: a run without a context, a registry that cannot be used, a profile that is gone: every survivor shown,
    a warning with the path (in JSON, `warnings`). The control: the profile of another worktree is there, and its
    registry hides."""

    def setUp(self):
        super().setUp()
        self.write(self.entry_of(1))

    def assert_unfiltered(self, run_id, *named):
        lines = self.lines(run_id, "--survived")
        self.line_of(lines, literal_handle(None, 1))  # the accepted one listed
        warning = [line for line in lines if "accepted survivors are not hidden" in line]
        self.assertEqual(len(warning), 1, lines)
        for text in named:
            self.assertIn(text, warning[0])
        self.assertIn("survived 2: to review 2 · accepted 0", "\n".join(lines))
        # `--new` ends the same way: the one warning, then the counters
        new = self.lines(run_id, "--survived", "--new")
        warning = [line for line in new if "accepted survivors are not hidden" in line]
        self.assertEqual(len(warning), 1, new)
        for text in named:
            self.assertIn(text, warning[0])
        self.assertLess(new.index(warning[0]), new.index(next(line for line in new if line.startswith("survived "))))
        document = self.document(run_id, "--survived")
        self.assertEqual([m["acceptance"]["state"] for m in document["mutants"]], ["review", "review"])
        self.assertEqual(len(document["warnings"]), 1)
        for text in named:
            self.assertIn(text, document["warnings"][0])

    def test_no_context(self):
        self.runs.run("demo-n", "finished", [self.mutant(1), self.mutant(2)], with_context=False)
        self.assert_unfiltered("demo-n", "demo-n has no run context")
        # a context whose project is no file name names no registry either (INV-11)
        self.add_run("demo-p", [self.mutant(1), self.mutant(2)], project="../escape")
        self.assert_unfiltered("demo-p", "names no usable profile and project")

    def test_parts_with_other_profiles(self):
        # the parts of a group agree on the project, not on the profile: no registry is theirs, nothing is hidden
        other = self.repo / ".progon" / "other.toml"
        other.write_text("schema = 1\n")
        self.group("demo-gp", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        plan_file = self.runs.config.runs_dir / "demo-gp-p2" / "plan.json"
        plan = store.read_json(plan_file)
        plan["context"]["profile"] = str(other)
        store.write_json(plan_file, plan)
        lines = self.lines("demo-gp", "--survived")
        self.line_of(lines, literal_handle(1, 1))  # the accepted one listed
        warning = [line for line in lines if "accepted survivors are not hidden" in line]
        self.assertEqual(len(warning), 1, lines)
        self.assertIn("other profiles", warning[0])
        document = self.document("demo-gp", "--survived")
        self.assertEqual([m["acceptance"]["state"] for m in document["mutants"]], ["review"] * 3)

    def test_a_registry_that_cannot_be_used(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)])
        for name, data in (("invalid", b"{broken"), ("unknown format", b'{"format": 9, "entries": []}'),
                           ("unreadable", None)):
            with self.subTest(name):
                if data is None:
                    self.registry.unlink()
                    self.registry.mkdir()  # no regular file in its place
                else:
                    self.registry.write_bytes(data)
                self.assert_unfiltered("demo-a", str(self.registry), name)
        with self.subTest("an entry whose digest is another mutant's, not its fingerprint's"):
            from progon import registry
            self.registry.rmdir()
            self.registry.write_bytes(registry.dump([dict(self.entry_of(1), digest=self.entry_of(2)["digest"])]))
            self.assert_unfiltered("demo-a", str(self.registry), "invalid")  # mutant 2 is not hidden by it

    def test_a_profile_that_is_gone(self):
        gone = self.runs.root / "gone" / ".progon" / "demo.toml"
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)], profile=str(gone))
        self.assert_unfiltered("demo-a", str(gone))

    def test_the_control_the_profile_of_another_worktree_filters_by_its_registry(self):
        other = self.runs.root / "other"
        (other / ".progon").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        profile = other / ".progon" / "demo.toml"
        profile.write_text("schema = 1\n")
        self.write(self.entry_of(2), profile=profile, cwd=other)
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)], profile=str(profile))
        lines = self.lines("demo-a", "--survived")
        self.line_of(lines, literal_handle(None, 1))  # this worktree's entry is not the run's registry's
        self.assertFalse([line for line in lines if literal_handle(None, 2) in line])
        self.assertFalse([line for line in lines if "not hidden" in line])


class ShowSurvivedGroupTest(ShowSurvivedCase):
    """Row 52 (INV-12, edge 16, 17): `--survived` by a group's id and a part's id hides accepted survivors only when
    every part is finished; a part running, lost or unknown leaves the output as it was, with one line naming it, and
    the group's JSON keeps its keys."""

    HIDDEN = "accepted survivors are hidden once the run is finished"

    def test_an_independent_group_exposes_mutation_details_only_by_part(self):
        group_id = "demo-group"
        directory = self.group(group_id, [("finished", [self.mutant(1), self.mutant(2, "Timeout")]),
                                          ("finished", [self.mutant(3, "RuntimeError")])])
        path = directory / "group.json"
        store.write_json(path, dict(store.read_json(path), independent=True))

        for view, part, mutant in (("--survived", 1, "1"), ("--timeouts", 1, "2"), ("--errors", 2, "3")):
            with self.subTest(view=view):
                code, out, err = self.show(group_id, view, "--json")
                self.assertEqual((code, out), (EXIT_USAGE, ""), err)
                self.assertEqual([row["id"] for row in self.document(f"{group_id}-p{part}", view)["mutants"]], [mutant])

    def setUp(self):
        super().setUp()
        self.write(self.entry_of(1))

    def test_a_finished_group_hides_by_the_group_and_by_a_part(self):
        self.group("demo-g", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        hidden, shown = literal_handle(1, 1), literal_handle(1, 2)
        for ref in ("demo-g", "demo-g-p1"):
            with self.subTest(ref=ref):
                lines = self.lines(ref, "--survived")
                self.assertFalse([line for line in lines if hidden in line or self.HIDDEN in line])
                self.line_of(lines, shown)
                self.assertEqual(lines[-1], self.HINT % ref)
        document = self.document("demo-g", "--survived")
        self.assertEqual((document["group_id"], [row["run_id"] for row in document["parts"]]),
                         ("demo-g", ["demo-g-p1", "demo-g-p2"]))
        self.assertEqual([(m["part"], m["id"]) for m in document["mutants"]], [(1, "1"), (1, "2"), (2, "3")])
        self.assertEqual(document["acceptance"]["accepted"], 1)
        # every part has its mutation result: none is named as without one
        self.assertFalse([line for line in self.lines("demo-g", "--survived") if "no mutation result" in line])
        # a finished part without a mutation result is named by its number and id; the other part's rows stand
        self.group("demo-e", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        report_file = self.runs.config.runs_dir / "demo-e-p2" / "report.json"
        report = model.read_report(report_file)
        del report["mutation"]
        model.write_report(report_file, report)
        lines = self.lines("demo-e", "--survived")
        self.assertTrue([line for line in lines if line.startswith("part 2 demo-e-p2: no mutation result")], lines)
        self.line_of(lines, literal_handle(1, 2))
        # `--survived [<file>]` narrows a group's list and JSON to that file; `--all` lists the accepted one too
        self.group("demo-f", [("finished", [self.mutant(1), self.mutant(2, file="calc/io.py")]),
                              ("finished", [self.mutant(3)])])
        narrowed = self.lines("demo-f", "--survived", "io.py")
        self.line_of(narrowed, literal_handle(1, 2))
        self.assertFalse([line for line in narrowed if "calc/core.py" in line], narrowed)
        document = self.document("demo-f", "--survived", "io.py")
        self.assertEqual([(m["part"], m["id"]) for m in document["mutants"]], [(1, "2")])
        everything = self.lines("demo-f", "--survived", "--all")
        self.assertTrue(self.line_of(everything, literal_handle(1, 1)).endswith(" [accepted]"), everything)
        # the group shown is no history of itself: its own mutant of the file without a fingerprint marks nothing
        bare = {key: value for key, value in self.mutant(9).items() if key != "fingerprint"}
        self.group("demo-h", [("finished", [self.mutant(1), bare]), ("finished", [self.mutant(3)])])
        for ref, counters in (("demo-h", "survived 3: to review 2 · accepted 1 · ambiguous 0"),
                              ("demo-h-p1", "survived 2: to review 1 · accepted 1 · ambiguous 0")):
            with self.subTest(ref=ref, history="own"):
                lines = self.lines(ref, "--survived")
                self.assertFalse([line for line in lines if literal_handle(1, 1) in line])  # still hidden
                self.assertEqual(lines[-3], counters)

    def test_a_part_not_finished_leaves_the_output_unfiltered_with_a_line_naming_it(self):
        for status in ("running", "lost", "unknown"):
            with self.subTest(status=status):
                group_id = "demo-%s" % status
                self.group(group_id, [("finished", [self.mutant(1), self.mutant(2)]), (status, [])])
                line = "%s (part 2 (%s-p2) is %s)" % (self.HIDDEN, group_id, status)
                for ref in (group_id, group_id + "-p1"):
                    lines = self.lines(ref, "--survived")
                    self.assertEqual(lines[-1], line, ref)
                    self.assertEqual(len([l for l in lines if "3 Boundary" in l]), 2, lines)  # the accepted one too
                    self.assertFalse([l for l in lines if literal_handle(1, 1) in l])  # no handles: not filtered
                    document = self.document(ref, "--survived")
                    self.assertEqual(document["warnings"], [line])
                    self.assertNotIn("acceptance", document)
                    self.assertEqual([m["id"] for m in document["mutants"]], ["1", "2"])
                group_document = self.document(group_id, "--survived")
                self.assertEqual(len(group_document["parts"]), 2)
                self.assertEqual(group_document["group_id"], group_id)
        # a lost part whose directory is gone as well: still unfiltered, the line names that part
        self.group("demo-gone", [("finished", [self.mutant(1), self.mutant(2)]), ("lost", [])])
        shutil.rmtree(self.runs.config.runs_dir / "demo-gone-p2")
        named = "%s (part 2 (demo-gone-p2) is " % self.HIDDEN
        lines = self.lines("demo-gone-p1", "--survived")
        self.assertTrue([line for line in lines if line.startswith(named)], lines)
        self.assertEqual(len([l for l in lines if "3 Boundary" in l]), 2, lines)  # the accepted one too
        [warning] = self.document("demo-gone-p1", "--survived")["warnings"]
        self.assertTrue(warning.startswith(named), warning)
        # unfiltered, but still narrowed to the file named: `--survived [<file>]`
        self.group("demo-fl", [("finished", [self.mutant(1), self.mutant(2, file="calc/io.py")]), ("lost", [])])
        lines = self.lines("demo-fl-p1", "--survived", "io.py")
        self.assertEqual(lines[-1], "%s (part 2 (demo-fl-p2) is lost)" % self.HIDDEN)
        self.assertIn("calc/io.py: 1 survived", lines)
        self.assertFalse([line for line in lines if "calc/core.py" in line], lines)


class ShowSurvivedPartTest(ShowSurvivedCase):
    """Row 53: by a part's id of a finished group, the part's mutants with the group's handles and classes: a twin in
    another part makes the mutant ambiguous; the JSON is the part's object with the fields of accepting beside."""

    def test_the_part_is_the_group_narrowed_to_it(self):
        self.write(self.entry_of(1), self.entry_of(2))
        self.group("demo-g", [("finished", [self.mutant(1), self.mutant(2)]),
                              ("finished", [self.mutant(2), self.mutant(3)])])
        group_lines = self.lines("demo-g", "--survived")
        lines = self.lines("demo-g-p1", "--survived")
        twin = literal_handle(1, 2)
        self.assertEqual(self.line_of(lines, twin), self.line_of(group_lines, twin))  # the same handle, the same row
        self.assertTrue(self.line_of(lines, twin).endswith(" [ambiguous]"))
        self.assertFalse([line for line in lines if literal_handle(2, 3) in line])  # the other part's not listed
        self.assertFalse([line for line in lines if literal_handle(1, 1) in line])  # accepted: hidden
        self.assertEqual(lines[-3:], ["survived 2: to review 0 · accepted 1 · ambiguous 1",
                                      "1 accepted — reasons: progon show demo-g-p1 --accepted",
                                      self.HINT % "demo-g-p1"])
        document = self.document("demo-g-p1", "--survived")
        self.assertLessEqual({"completeness", "done", "plan_size", "mutants"}, set(document))
        self.assertEqual([(m["id"], m["acceptance"]["state"]) for m in document["mutants"]],
                         [("1", "accepted"), ("2", "ambiguous")])
        self.assertEqual(document["mutants"][1]["acceptance"]["handle"], twin)
        twin_row = document["mutants"][1]
        self.assertEqual((twin_row["status"], twin_row["file"]), ("Survived", "calc/core.py"))


class ShowGrantInfraTest(ShowSurvivedCase):
    def test_completed_infrastructure_preserves_vm_identity_from_old_and_new_reports(self):
        run_id = "demo-completed"
        self.add_run(run_id, status="finished")
        path = self.runs.config.runs_dir / run_id / "report.json"
        report = model.read_report(path)
        cleanup = {"state": "released"}
        report["meta"].update(vm="vm2", grant_id="grant-1", cleanup=cleanup)
        model.write_report(path, report)
        legacy = self.document(run_id, "--infra")
        self.assertEqual((legacy["vm"], legacy["grant_id"], legacy["cleanup"]), ("vm2", "grant-1", cleanup))
        self.assertNotIn("vm_host", legacy)
        report["meta"]["vm_host"] = "host2"
        model.write_report(path, report)
        self.assertEqual(self.document(run_id, "--infra"), dict(legacy, vm_host="host2"))
        self.assertTrue(any("vm2 (host2)" in line and "grant-1" in line for line in self.lines(run_id, "--infra")))

    def test_completed_diagnostics_use_the_report_id_with_the_run_directory_as_fallback(self):
        run_id = "demo-completed"
        self.add_run(run_id, status="finished")
        path = self.runs.config.runs_dir / run_id / "report.json"
        report = model.read_report(path)
        for meta, expected in (({}, run_id), ({"run_id": "demo-earlier"}, "demo-earlier")):
            model.write_report(path, dict(report, meta=meta))
            for view in ("--infra", "--build-log"):
                with self.subTest(view=view, expected=expected):
                    lines = self.lines(run_id, view)

                    self.assertTrue(any(line.startswith("run " + expected) for line in lines), lines)

    def test_running_infrastructure_reports_the_granted_host(self):
        run_id = "demo-running"
        self.add_run(run_id, status="running")
        store.update_state(self.runs.config.runs_dir / run_id, vm="vm2", vm_host="host2", grant_id="grant-1")
        document = self.document(run_id, "--infra")
        self.assertIs(document["running"], True)
        self.assertEqual((document["vm"], document["vm_host"], document["grant_id"]), ("vm2", "host2", "grant-1"))
        self.assertTrue(any("vm2 (host2)" in line and "grant-1" in line for line in self.lines(run_id, "--infra")))


class ShowSurvivedLiveTest(ShowSurvivedCase):
    """Row 54 (INV-12, edge 17): while a run or a part of a group runs, `--survived` and `--survived --all` print the
    live rows unfiltered and one line that accepted survivors are hidden once it is finished; the JSON has only
    `warnings` beside its keys."""

    HIDDEN = "accepted survivors are hidden once the run is finished"
    LIVE = {"updated": "10:00:00", "phase": "test", "mutants": {"done": 1, "total": 3},
            "survivors": [{"file": "calc/core.py", "line": 3, "mutator": "Boundary", "replacement": "v >= hi"}]}

    def live(self, run_id):
        store.write_json(self.runs.config.runs_dir / run_id / "live-state.json", self.LIVE)

    def assert_live(self, ref, line, keys):
        self.write(self.entry_of(1))
        lines = self.lines(ref, "--survived")
        self.assertEqual(self.lines(ref, "--survived", "--all"), lines)
        self.assertEqual(lines[-1], line)
        self.assertEqual(len([l for l in lines if l.startswith(self.HIDDEN)]), 1)
        self.assertTrue([l for l in lines if "calc/core.py" in l and "Boundary" in l], lines)
        document = self.document(ref, "--survived")
        self.assertEqual(document["warnings"], [line])
        self.assertEqual(set(document) - {"warnings"}, keys)
        self.assertEqual(len(document["mutants"]), 1)

    def test_a_single_run(self):
        self.add_run("demo-r", status="running")
        self.live("demo-r")
        self.assert_live("demo-r", "%s (demo-r is running)" % self.HIDDEN,
                         {"completeness", "incomplete_reason", "done", "plan_size", "mutants", "running", "as_of"})
        # a run still going: `partial`, `running` and `as_of`, the time of its live snapshot (README, show --json)
        document = self.document("demo-r", "--survived")
        self.assertEqual((document["completeness"], document["running"], document["as_of"]),
                         ("partial", True, self.LIVE["updated"]))
        self.assertIs(document["running"], True)
        # the run finishes between the read of its live state and the check of whether it is finished: the live
        # rows as read, and no line naming a state that is not finished
        with mock.patch("progon.acceptance.run_status", return_value="finished"):
            lines = self.lines("demo-r", "--survived")
            document = self.document("demo-r", "--survived")
        self.assertFalse([l for l in lines if l.startswith(self.HIDDEN)], lines)
        self.assertTrue([l for l in lines if "calc/core.py" in l and "Boundary" in l], lines)
        self.assertEqual((document["warnings"], len(document["mutants"])), ([], 1))

    def test_a_group(self):
        self.group("demo-g", [("running", []), ("finished", [self.mutant(1)])])
        self.live("demo-g-p1")
        line = "%s (part 1 (demo-g-p1) is running)" % self.HIDDEN
        self.assert_live("demo-g-p1", line,
                         {"completeness", "incomplete_reason", "done", "plan_size", "mutants", "running", "as_of"})
        lines = self.lines("demo-g", "--survived")
        self.assertEqual(self.lines("demo-g", "--survived", "--all"), lines)
        self.assertEqual(lines[-1], line)
        self.assertEqual(len([l for l in lines if "Boundary" in l]), 2, lines)  # the live row and part 2's, unfiltered
        # the group's directory gone: the part's live rows as before, and no line about hiding (no group to finish)
        shutil.rmtree(self.runs.config.groups_dir / "demo-g")
        lines = self.lines("demo-g-p1", "--survived")
        self.assertFalse([l for l in lines if l.startswith(self.HIDDEN)], lines)
        self.assertTrue([l for l in lines if "calc/core.py" in l and "Boundary" in l], lines)
        document = self.document("demo-g-p1", "--survived")
        self.assertEqual((document["warnings"], len(document["mutants"])), ([], 1))


class GroupPartFinishingMeanwhileTest(ShowSurvivedCase):
    """The last part of a group finishes while `show` reads the group, its report holding the twin of a part 1
    survivor an entry accepts: the filter and the reports come from one observation, so the survivor is never hidden
    by a filter that saw the part finished but read the reports before it was."""

    HIDDEN = "accepted survivors are hidden once the run is finished"

    def show_while_the_last_part_finishes(self, *args):
        last = self.runs.config.runs_dir / "demo-t-p2"
        real = store.settled_state
        reads = []

        def settled(run_dir):
            if Path(run_dir) == last:
                reads.append(run_dir)
                if len(reads) <= 2:  # its first two reads see it running: it finishes after them
                    return self.runs.state("running")
            return real(run_dir)
        with mock.patch("progon.store.settled_state", side_effect=settled):
            return self.lines("demo-t", "--survived", *args)

    def test_the_last_part_finishing_with_a_twin(self):
        self.write(self.entry_of(1))
        self.group("demo-t", [("finished", [self.mutant(1)]), ("finished", [dict(self.mutant(1), id="7")])])
        lines = self.show_while_the_last_part_finishes()
        self.assertEqual(lines[-1], "%s (part 2 (demo-t-p2) is running)" % self.HIDDEN)
        self.assertIn("SURVIVED calc/core.py:3 Boundary", lines)  # part 1's survivor, listed
        document = json.loads("\n".join(self.show_while_the_last_part_finishes("--json")))
        self.assertEqual(document["warnings"], ["%s (part 2 (demo-t-p2) is running)" % self.HIDDEN])
        self.assertEqual([(m["part"], m["id"]) for m in document["mutants"]], [(1, "1")])
        self.assertNotIn("acceptance", document)
        # once seen finished, its twin makes both ambiguous: nothing is hidden
        lines = self.lines("demo-t", "--survived")
        self.assertTrue(self.line_of(lines, literal_handle(1, 1)).endswith(" [ambiguous]"))
        self.assertTrue(self.line_of(lines, literal_handle(2, 7)).endswith(" [ambiguous]"))


class GroupPartReportUnreadableTest(ShowSurvivedCase):
    """A finished part whose report.json is there but is no report (not JSON, or JSON of another form): read as a part
    without its report, named, nothing filtered; `show` by the group's id and by the other part's id answer."""

    HIDDEN = "accepted survivors are hidden once the run is finished"

    def test_a_broken_report_of_the_other_part(self):
        self.write(self.entry_of(1))
        for content in ("{", "[]", "null"):
            with self.subTest(content=content):
                group_id = "demo-b%d" % len(content)
                self.group(group_id, [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
                (self.runs.config.runs_dir / (group_id + "-p2") / "report.json").write_text(content)
                line = "%s (part 2 (%s-p2) has no readable report)" % (self.HIDDEN, group_id)
                for ref in (group_id, group_id + "-p1"):
                    lines = self.lines(ref, "--survived")
                    self.assertEqual(lines[-1], line, ref)
                    self.assertTrue([l for l in lines if "calc/core.py:3" in l or "Boundary" in l], ref)
                    document = self.document(ref, "--survived")
                    self.assertEqual(document["warnings"], [line], ref)
                    self.assertNotIn("acceptance", document)
                    self.assertIn("1", [m["id"] for m in document["mutants"]])  # the accepted one, not hidden
        # a broken report beside a part still running: every part that is not finished is named, in order
        self.group("demo-r", [("finished", [self.mutant(1)]), ("running", [])])
        (self.runs.config.runs_dir / "demo-r-p1" / "report.json").write_text("{")
        self.assertEqual(self.document("demo-r", "--survived")["warnings"],
                         ["%s (part 1 (demo-r-p1) has no readable report; part 2 (demo-r-p2) is running)"
                          % self.HIDDEN])

    def test_a_report_that_is_no_regular_file(self):
        # a FIFO in place of the other part's report.json is not opened (no writer would ever come): it is a part
        # without a readable report, and `show --accepted` refuses at once naming it; in a process of its own, so a
        # read that waits fails the test by its timeout instead of hanging the suite
        self.write(self.entry_of(1))
        self.group("demo-f", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        report = self.runs.config.runs_dir / "demo-f-p2" / "report.json"
        report.unlink()
        os.mkfifo(report)
        command = str(Path(__file__).resolve().parents[1] / "bin" / "progon")
        try:
            done = subprocess.run([sys.executable, "-I", command, "show", "demo-f-p1", "--accepted"], cwd=self.repo,
                                  capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            self.fail("show --accepted waited on the FIFO")
        self.assertEqual(done.returncode, EXIT_USAGE, done.stderr)
        self.assertIn("part 2 (demo-f-p2) has no readable report", done.stderr)

    def test_bad_cached_metadata_does_not_hide_a_healthy_group_part(self):
        group_id = "demo-metadata"
        self.group(group_id, [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        path = self.runs.config.runs_dir / (group_id + "-p2") / "report.json"
        original = model.read_report(path)
        cpu = {"state": "measured", "scope": "test", "seconds": 2, "pressure": 0.1,
               "host_pressure": None, "throttled_share": 0.25, "periods": 4,
               "throttled": 1, "throttled_seconds": 0.5}
        memory = {"state": "last_known", "peak": 2048, "limit": "max"}
        files = {"declared": ["coverage.xml"], "skipped": [{"path": "coverage.xml", "reason": "absent"}]}
        valid = dict(original["meta"], files=files, runner_cpu=cpu, runner_memory=memory)
        model.write_report(path, dict(original, meta=valid))
        self.assertEqual([row["report"] is not None for row in self.document(group_id)["parts"]], [True, True])

        no_throttled_seconds = dict(cpu)
        del no_throttled_seconds["throttled_seconds"]
        for field, value in (
                ("seconds", "two"),
                ("tool", {"name": "mutmut"}),
                ("image", []),
                ("image_build", {"images": {}}),
                ("files", dict(files, declared=[3])),
                ("files", dict(files, skipped=[{"path": 3, "reason": "absent"}])),
                ("runner_memory", dict(memory, peak="2048")),
                ("runner_cpu", dict(cpu, seconds="two")),
                ("runner_cpu", dict(cpu, pressure="0.1")),
                ("runner_cpu", dict(cpu, throttled_seconds="0.5")),
                ("runner_cpu", no_throttled_seconds)):
            with self.subTest(field=field, value=value):
                model.write_report(path, dict(original, meta=dict(valid, **{field: value})))

                first, second = self.document(group_id)["parts"]

                self.assertEqual(first["report"]["mutation"]["mutants"][0]["id"], "1")
                self.assertIsNone(second["report"])
                self.assertEqual(second["exit"], EXIT_INFRASTRUCTURE)


class SummaryTailCase(ShowSurvivedCase):
    """The summary of finished runs and groups as `show`, `wait` and `status` print it."""

    GONE = {"app/calc/gone.py": [[1, "gone.py"]]}

    def finished(self, run_dir):
        """A finished run whose report has what a summary names, and its state the exit of its verdict."""
        from progon.summary import summary_lines
        report = model.read_report(run_dir / "report.json")
        report["meta"] = dict(report["meta"], project="demo", kind="mutation", seconds=1)
        model.write_report(run_dir / "report.json", report)
        _, code = summary_lines(report)
        state = store.read_json(run_dir / "state.json")
        store.write_json(run_dir / "state.json", dict(state, exit=code))
        return run_dir

    def run_of(self, run_id, mutants, **changes):
        return self.finished(self.add_run(run_id, mutants, **changes))

    def outputs(self, ref):
        """{command: (exit code, its lines)} of `show`, `wait` and `status` of `ref`."""
        found = {}
        for command in ("show", "wait", "status"):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main([command, ref])
            self.assertEqual(err.getvalue(), "", command)
            found[command] = (code, out.getvalue().splitlines())
        return found

    def gone_entry(self):
        """An entry of a file no run has any more: calc/gone.py, accepted when it was under the source of app/calc."""
        from progon import acceptance
        form = acceptance.canonical(self.mutant(1, file="calc/gone.py", tree="app/calc/gone.py"), self.context(),
                                    self.GONE)
        self.assertIsNotNone(form)
        digest = acceptance.digest_of(form)
        return dict(self.seed, id=acceptance.entry_id(digest), digest=digest, fingerprint=form,
                    readable=dict(self.seed["readable"], file="calc/gone.py"))


class SummaryTailTest(SummaryTailCase):
    """Row 55 (US-2, US-7, INV-9, SC-007): the line of accepting in the summary of a finished run is counted from the
    registry as it is now, stale entries come from the runs' directory, the summary lists no survivor, and a run
    without a context prints its summary.txt."""

    def test_accepting_after_the_run_changes_the_counters(self):
        self.run_of("demo-a", [self.mutant(1), self.mutant(2), self.mutant(3, "Killed")])
        before = self.outputs("demo-a")
        for command, (_, lines) in before.items():
            with self.subTest(command=command):
                self.assertEqual(lines[-3:], ["survived 2: to review 2 · accepted 0 · ambiguous 0",
                                              "0 accepted — reasons: progon show demo-a --accepted",
                                              self.HINT % "demo-a"])
        code, _, err = self.accept("demo-a", literal_handle(None, 1), "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        for command, (_, lines) in self.outputs("demo-a").items():
            with self.subTest(command=command):
                self.assertEqual(lines[-3:-1], ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                                                "1 accepted — reasons: progon show demo-a --accepted"])
                text = "\n".join(lines)
                for number in (1, 2, 3):  # no survivor listed: only the counters (INV-9)
                    self.assertNotIn(literal_handle(None, number), text)
                self.assertFalse([line for line in lines if line.startswith("calc/core.py")])
        # a registry that cannot be used: its warning, with its path, just before the counters of nothing hidden
        self.registry.write_bytes(b"{broken")
        for command, (_, lines) in self.outputs("demo-a").items():
            with self.subTest(command=command, registry="invalid"):
                self.assertIn(str(self.registry), lines[-4])
                self.assertIn("accepted survivors are not hidden", lines[-4])
                self.assertEqual(lines[-3], "survived 2: to review 2 · accepted 0 · ambiguous 0")

    def test_a_run_whose_mutations_never_ran_has_no_queue_and_no_hints(self):
        run_dir = self.add_run("demo-i", [self.mutant(1, "Pending"), self.mutant(2, "Pending")])
        report = model.read_report(run_dir / "report.json")
        report["results"]["tests"] = [model.new_test("t_init", model.FAILED, ["s"], message="boom",
                                                     rawStatus="initial-run")]
        model.write_report(run_dir / "report.json", report)
        self.finished(run_dir)
        for command, (_, lines) in self.outputs("demo-i").items():
            with self.subTest(command=command):
                self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)
                self.assertFalse([line for line in lines if line.startswith("survived ") or "nothing to review" in line
                                  or "accepted — reasons" in line or line.startswith("to accept a survivor")])
                # nothing of accepting at all: no stale entry, and the tail was counted
                self.assertFalse([line for line in lines if "stale" in line
                                  or line.startswith("accepted survivors not counted")])
        # the stale line is what such a run ends with: a full run of complete data (compile errors only) whose
        # mutations never ran, with an entry of a file gone
        self.write(self.gone_entry())
        run_dir = self.add_run("demo-j", [self.mutant(1, "CompileError")])
        report = model.read_report(run_dir / "report.json")
        report["results"]["tests"] = [model.new_test("t_init", model.FAILED, ["s"], message="boom",
                                                     rawStatus="initial-run")]
        model.write_report(run_dir / "report.json", report)
        self.finished(run_dir)
        for command, (_, lines) in self.outputs("demo-j").items():
            with self.subTest(command=command):
                self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)
                self.assertEqual(lines[-1], "1 stale — progon show demo-j --accepted")

    def show_lines(self, ref):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(["show", ref])
        self.assertEqual(err.getvalue(), "")
        return out.getvalue().splitlines()

    def test_a_full_run_of_compile_errors_only_has_its_counters(self):
        # mutations ran (no test failed in the initial run): FR-003, nothing to review
        self.run_of("demo-c", [self.mutant(1, "CompileError"), self.mutant(2, "CompileError")])
        for command, (_, lines) in self.outputs("demo-c").items():
            with self.subTest(command=command):
                self.assertIn("survived 0: to review 0 · accepted 0 · ambiguous 0 · nothing to review", lines)
                self.assertIn('to accept a survivor: progon accept demo-c <handle>... --reason "..."', lines)

    def test_a_group_of_counter_and_partial_data_and_its_parts(self):
        self.group("demo-x", [("finished", [self.mutant(1, "Pending")]), ("finished", [])])
        counter = self.runs.config.runs_dir / "demo-x-p2"
        report = model.read_report(counter / "report.json")
        report["mutation"] = model.new_mutation("t", [], model.COUNTER, "counter", plan_size=4, done=2)
        model.write_report(counter / "report.json", report)
        for number in (1, 2):
            self.finished(self.runs.config.runs_dir / ("demo-x-p%d" % number))
        counters = "survived 0: to review 0 · accepted 0 · ambiguous 0 · nothing to review"
        no_data = ("survived: no data per mutant in this run (data counter): nothing can be told accepted or to "
                   "review")
        for command, (_, lines) in self.outputs("demo-x").items():  # the group's data: partial, not one counter
            with self.subTest(command=command):
                self.assertIn(counters, lines)
                self.assertNotIn(no_data, lines)
        self.assertIn(counters, self.show_lines("demo-x-p1"))
        lines = self.show_lines("demo-x-p2")
        self.assertIn(no_data, lines)
        self.assertFalse([line for line in lines if line.startswith("survived ") or line.startswith("to accept")])
        self.assertEqual(self.lines("demo-x-p2", "--survived")[-1], no_data)  # its view ends the same way
        # a single run of counter data, with the registry's entries and with no registry at all
        run_dir = self.add_run("demo-z")
        report = model.read_report(run_dir / "report.json")
        report["mutation"] = model.new_mutation("t", [], model.COUNTER, "counter", plan_size=4, done=2)
        model.write_report(run_dir / "report.json", report)
        self.finished(run_dir)
        for registry in ("with entries", "missing"):
            if registry == "missing":
                self.registry.unlink()
            for command, (_, lines) in self.outputs("demo-z").items():
                with self.subTest(registry=registry, command=command):
                    self.assertEqual(lines[-1], no_data)
        # a part whose report has no mutation part: its own data is `none`
        self.group("demo-w", [("finished", [self.mutant(1)]), ("finished", [])])
        empty = self.runs.config.runs_dir / "demo-w-p2"
        report = model.read_report(empty / "report.json")
        report["mutation"] = None
        model.write_report(empty / "report.json", report)
        for number in (1, 2):
            self.finished(self.runs.config.runs_dir / ("demo-w-p%d" % number))
        self.assertEqual(self.show_lines("demo-w-p2")[-1],
                         "survived: no data per mutant in this run (data none): nothing can be told accepted or to "
                         "review")

    def test_a_part_whose_initial_run_failed_has_no_queue(self):
        self.group("demo-y", [("finished", [self.mutant(1, "Pending")]), ("finished", [self.mutant(2)])])
        failed = self.runs.config.runs_dir / "demo-y-p1"
        report = model.read_report(failed / "report.json")
        report["results"]["tests"] = [model.new_test("t_init", model.FAILED, ["s"], message="boom",
                                                     rawStatus="initial-run")]
        model.write_report(failed / "report.json", report)
        for number in (1, 2):
            self.finished(self.runs.config.runs_dir / ("demo-y-p%d" % number))
        lines = self.show_lines("demo-y-p1")
        self.assertFalse([line for line in lines if line.startswith("survived ") or line.startswith("to accept")])
        # the group measured a mutant in its other part: its mutations ran, its counters stand
        self.assertIn("survived 1: to review 1 · accepted 0 · ambiguous 0", self.show_lines("demo-y"))

    def test_a_stale_line_in_a_full_run_and_none_in_a_diff_run(self):
        self.write(self.gone_entry())
        self.run_of("demo-full", [self.mutant(2)])
        self.run_of("demo-diff", [self.mutant(2)], mode="diff")
        stale = "1 stale — progon show demo-full --accepted"
        for command, (_, lines) in self.outputs("demo-full").items():
            self.assertIn(stale, lines, command)
            self.assertEqual(lines.index(stale), len(lines) - 3, command)  # after the counters, before the hints
        for command, (_, lines) in self.outputs("demo-diff").items():
            self.assertFalse([line for line in lines if "stale" in line], command)

    def test_a_run_without_a_context_prints_its_summary_txt(self):
        run_dir = self.finished(self.runs.run("demo-n", "finished", [self.mutant(1)], with_context=False))
        (run_dir / "summary.txt").write_text("the summary at the end\nits last line\n")
        for command, (_, lines) in self.outputs("demo-n").items():
            self.assertEqual(lines[-2:], ["the summary at the end", "its last line"], command)
        # as it is stored: only the newline at its end is left out, never the letters or spaces before it
        for last in ("its last line ends in X", "its last line ends in a space "):
            with self.subTest(last=last):
                (run_dir / "summary.txt").write_text("the summary at the end\n%s\n" % last)
                for command, (_, lines) in self.outputs("demo-n").items():
                    self.assertEqual(lines[-2:], ["the summary at the end", last], command)


class SummaryVerdictTest(SummaryTailCase):
    """Row 56 (INV-2): the verdict, the score and the exit code of `show`, `wait` and `status` are the same without
    a registry and with one that accepts every survivor."""

    @staticmethod
    def verdict(found):
        return {command: (code, lines[0 if command != "status" else 1],
                          [line for line in lines if line.startswith("mutation")])
                for command, (code, lines) in found.items()}

    def test_the_registry_changes_no_verdict(self):
        self.run_of("demo-a", [self.mutant(1), self.mutant(2), self.mutant(3, "Killed")])
        self.registry.unlink()  # no registry
        without = self.outputs("demo-a")
        self.assertTrue(all(lines[-3].startswith("survived 2: to review 2") for _, lines in without.values()))
        code, _, err = self.accept("demo-a", literal_handle(None, 1), literal_handle(None, 2), "--reason", "equivalent")
        self.assertEqual((code, err), (0, ""))
        accepting = self.outputs("demo-a")
        self.assertTrue(all(lines[-3].endswith("accepted 2 · ambiguous 0 · nothing to review")
                            for _, lines in accepting.values()))
        self.assertEqual(self.verdict(accepting), self.verdict(without))
        self.assertTrue(all(found[2] for found in self.verdict(without).values()))  # a score line is compared
        # lines of accepting that cannot be counted at all change no verdict either: the summary still stands
        with mock.patch("progon.acceptance.summary_tail", side_effect=ValueError("boom")):
            failing = self.outputs("demo-a")
        self.assertEqual(self.verdict(failing), self.verdict(without))


class SummaryGroupTest(SummaryTailCase):
    """Row 57: `wait`, `status` and `show <group>` of a group with a lost part end with the line naming the part,
    nothing filtered; a group with an unknown part has no tail of accepting; all parts finished, the filter is on."""

    HIDDEN = "accepted survivors are hidden once the run is finished"

    def setUp(self):
        super().setUp()
        self.write(self.entry_of(1))

    def make(self, group_id, second):
        directory = self.group(group_id, [("finished", [self.mutant(1), self.mutant(2)]), (second, [])])
        self.finished(self.runs.config.runs_dir / (group_id + "-p1"))
        if second == "finished":
            self.finished(self.runs.config.runs_dir / (group_id + "-p2"))
        return directory

    def test_a_lost_part_is_named_and_nothing_filtered(self):
        self.make("demo-g", "lost")
        line = "%s (part 2 (demo-g-p2) is lost)" % self.HIDDEN
        for command, (_, lines) in self.outputs("demo-g").items():
            with self.subTest(command=command):
                self.assertEqual(lines[-1], line)
                self.assertFalse([l for l in lines if l.startswith("survived ") or "accepted —" in l])
        # a wait of several: the group ended (a lost part is no part progon cannot follow), its summary ends the same
        code, lines = self.wait_several("demo-g")
        self.assertEqual(lines[lines.index(line) + 1], "")  # then the next summary
        self.assertTrue(lines[-1].startswith("all 2 ended: "), lines)

    def wait_several(self, group_id):
        """`wait <group> <a finished run>`: (exit code, lines); nothing on stderr."""
        self.run_of("demo-a", [self.mutant(3)])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["wait", group_id, "demo-a"])
        self.assertEqual(err.getvalue(), "")
        return code, out.getvalue().splitlines()

    def test_an_unknown_part_is_named_and_nothing_filtered(self):
        # as a lost part for `wait` (its refusal's code kept) and `status`; `show` keeps its refusal of a group going
        self.make("demo-g", "unknown")
        line = "%s (part 2 (demo-g-p2) is unknown)" % self.HIDDEN
        for command, expected in (("wait", EXIT_INFRASTRUCTURE), ("status", 0), ("show", EXIT_USAGE)):
            with self.subTest(command=command):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main([command, "demo-g"])
                lines = out.getvalue().splitlines()
                self.assertEqual(code, expected, err.getvalue())
                self.assertFalse([l for l in lines if l.startswith("survived ") or "accepted —" in l])
                if command == "show":
                    self.assertEqual(lines, [])
                    self.assertIn("group demo-g is still running", err.getvalue())
                else:
                    self.assertEqual(lines[-1], line)

    def test_an_unknown_part_beside_a_running_one_is_named_by_every_wait(self):
        # the line comes from the group's readiness, not from a report of another part
        self.group("demo-r", [("running", []), ("unknown", [])])
        self.run_of("demo-a", [self.mutant(2)])
        line = "%s (part 1 (demo-r-p1) is running; part 2 (demo-r-p2) is unknown)" % self.HIDDEN
        for argv, expected in ((["status", "demo-r"], 0), (["wait", "demo-r"], EXIT_INFRASTRUCTURE),
                               (["wait", "demo-r", "demo-a"], EXIT_INFRASTRUCTURE)):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(argv)
                self.assertEqual(code, expected, err.getvalue())
                self.assertIn(line, out.getvalue().splitlines())

    def test_the_control_every_part_finished_filters(self):
        self.make("demo-g", "finished")
        for command, (_, lines) in self.outputs("demo-g").items():
            with self.subTest(command=command):
                self.assertEqual(lines[-3:], ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                                              "1 accepted — reasons: progon show demo-g --accepted",
                                              self.HINT % "demo-g"])
        # a part's summary: the group's counters narrowed to that part
        self.assertEqual(self.show("demo-g-p1")[1].splitlines()[-3:],
                         ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                          "1 accepted — reasons: progon show demo-g-p1 --accepted", self.HINT % "demo-g-p1"])
        self.assertEqual(self.show("demo-g-p2")[1].splitlines()[-3:],
                         ["survived 0: to review 0 · accepted 0 · ambiguous 0 · nothing to review",
                          "0 accepted — reasons: progon show demo-g-p2 --accepted", self.HINT % "demo-g-p2"])
        # a wait of several prints the group's summary with the same lines, counted again
        code, lines = self.wait_several("demo-g")
        tail = ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                "1 accepted — reasons: progon show demo-g --accepted", self.HINT % "demo-g"]
        start = lines.index(tail[0])
        self.assertEqual(lines[start:start + 4], tail + [""])
        self.assertTrue(lines[-1].startswith("all 2 ended: "), lines)


class ShowNewAcceptedTest(ShowSurvivedCase):
    """Row 60 (US-5, INV-8, INV-12): `--survived --new` on a directory of runs: the classes are those of every
    survivor, counted before the accepted ones are left out of the text; a kill or timeout a real later run measured
    is marked in any class; the JSON keeps its arrays, each row with its `acceptance`; a part's id compares with the
    previous run (`previous_run`), a group's with the previous group (`previous_group`); a group with a lost or
    unknown part filters nothing."""

    HIDDEN = "accepted survivors are hidden once the run is finished"

    @staticmethod
    def mutant(number, status="Survived", **changes):
        """With its own source line: the identity `--new` compares by tells the mutants apart."""
        return dict(ShowSurvivedCase.mutant(number, status, **changes), sourceLine="line %d" % number)

    def age(self, run_id, seconds):
        """The run's plan written `seconds` ago: `previous_run` orders runs by it."""
        stamp = time.time() - seconds
        os.utime(self.runs.config.runs_dir / run_id / "plan.json", (stamp, stamp))

    def test_a_run_classes_before_hiding_and_kills_in_any_class(self):
        self.write(self.entry_of(1), self.entry_of(2), self.entry_of(5))
        self.add_run("demo-k", [self.mutant(5, "Killed")])  # after the entries' date, before the previous run
        self.add_run("demo-a", [self.mutant(1, "Killed"), self.mutant(2), self.mutant(3, "Killed"),
                                self.mutant(5, "RuntimeError")])
        self.add_run("demo-b", [self.mutant(1), self.mutant(2), self.mutant(3), self.mutant(5)])
        for run_id, seconds in (("demo-k", 300), ("demo-a", 200), ("demo-b", 100)):
            self.age(run_id, seconds)
        h = {n: literal_handle(None, n) for n in (1, 2, 3, 5)}
        lines = self.lines("demo-b", "--survived", "--new")
        # the counts of every survivor: the accepted 2 is still the one known
        self.assertEqual(lines[0], "2 new survivor(s) compared with demo-a (4 in total, 1 known, "
                                   "1 with nothing to compare)")
        self.assertFalse([line for line in lines if h[2] in line])  # accepted: not listed
        self.assertTrue(self.line_of(lines, h[1]).endswith(" [killed demo-a]"))  # new, killed by the previous run
        self.assertEqual(self.line_of(lines, h[3]), "  %s 3 Boundary: line 3" % h[3])
        self.assertIn("nothing to compare (1):", lines)
        self.assertTrue(self.line_of(lines, h[5]).endswith(" [killed demo-k]"))  # nothing to compare, killed earlier
        self.assertEqual(lines[-3:], ["survived 4: to review 3 · accepted 1 · ambiguous 0",
                                      "1 accepted — reasons: progon show demo-b --accepted", self.HINT % "demo-b"])
        document = self.document("demo-b", "--survived", "--new")
        self.assertEqual(document["compared_with"], "demo-a")
        self.assertEqual(([m["id"] for m in document["mutants"]], [m["id"] for m in document["known"]],
                          [m["id"] for m in document["nothing_to_compare"]]), (["1", "3"], ["2"], ["5"]))
        self.assertEqual(document["known"][0]["acceptance"]["state"], "accepted")
        self.assertEqual(document["mutants"][0]["acceptance"]["mark"], {"status": "killed", "run": "demo-a"})
        self.assertEqual(document["nothing_to_compare"][0]["acceptance"]["mark"], {"status": "killed", "run": "demo-k"})
        self.assertEqual(document["acceptance"]["accepted"], 1)
        self.assertEqual((document["acceptance"]["registry"], document["warnings"]), (str(self.registry), []))
        # a file no survivor is in: nothing in total, no class, no counter
        self.assertIn("0 new survivor(s) compared with demo-a (0 in total, 0 known, 0 with nothing to compare)",
                      self.lines("demo-b", "--survived", "--new", "io.py"))
        document = self.document("demo-b", "--survived", "--new", "io.py")
        self.assertEqual((document["mutants"], document["known"], document["nothing_to_compare"]), ([], [], []))
        self.assertEqual((document["acceptance"]["survived"], document["acceptance"]["accepted"]), (0, 0))
        # an accepted survivor that is new is not listed either, a NoCoverage one is; `<file>` narrows the counters
        self.write(self.entry_of(6))
        self.add_run("demo-c", [self.mutant(8, "Killed")])
        self.add_run("demo-d", [self.mutant(6), self.mutant(7, "NoCoverage"), self.mutant(9, file="calc/io.py")])
        for run_id, seconds in (("demo-c", 50), ("demo-d", 10)):
            self.age(run_id, seconds)
        lines = self.lines("demo-d", "--survived", "--new")
        self.assertEqual(lines[0], "3 new survivor(s) compared with demo-c (3 in total, 0 known, "
                                   "0 with nothing to compare)")
        self.assertFalse([line for line in lines if literal_handle(None, 6) in line])
        self.assertTrue(self.line_of(lines, literal_handle(None, 7)).endswith("(no coverage): line 7"))
        self.assertEqual(lines[-3], "survived 2: to review 1 · accepted 1 · ambiguous 0 · no coverage 1")
        narrowed = self.lines("demo-d", "--survived", "--new", "io.py")
        self.assertEqual(narrowed[-3], "survived 1: to review 1 · accepted 0 · ambiguous 0")
        document = self.document("demo-d", "--survived", "--new", "io.py")
        self.assertEqual(document["acceptance"], {"survived": 1, "review": 1, "accepted": 0, "ambiguous": 0,
                                                  "no_coverage": 0, "stale": 0, "registry": str(self.registry)})
        # data with no mutant by name: the no-data line in place of the counters
        run_dir = self.add_run("demo-e")
        report = model.new_report({"run_id": "demo-e"})
        report["mutation"] = model.new_mutation("mutmut", [], model.COUNTER, "counter", plan_size=8, done=3)
        model.write_report(run_dir / "report.json", report)
        self.assertEqual(self.lines("demo-e", "--survived", "--new")[-1],
                         "survived: no data per mutant in this run (data counter): nothing can be told accepted or "
                         "to review")

    def at(self, run_id, stamp):
        os.utime(self.runs.config.runs_dir / run_id / "plan.json", (stamp, stamp))

    def test_a_broken_earlier_candidate_is_passed_over(self):
        for number, content in enumerate(("{", "[]", None)):
            with self.subTest(plan=content):
                base = 1700000000 + 1000 * number  # each case after the last: the earlier ones are older still
                suffix = "abc"[number]
                previous, broken, current = "demo-p" + suffix, "demo-x" + suffix, "demo-c" + suffix
                self.add_run(previous, [self.mutant(1)])
                self.add_run(broken, [self.mutant(1)])
                self.add_run(current, [self.mutant(1), self.mutant(2)])
                plan = self.runs.config.runs_dir / broken / "plan.json"
                if content is None:
                    plan.unlink()
                else:
                    plan.write_text(content)
                    self.at(broken, base + 200)
                self.at(previous, base + 100)
                self.at(current, base + 300)
                document = self.document(current, "--survived", "--new")
                self.assertEqual((document["compared_with"], [m["id"] for m in document["mutants"]]), (previous, ["2"]))
        # a run still going between them has no report: it is no finished run to compare with
        self.add_run("demo-pd", [self.mutant(1)])
        self.add_run("demo-rd", status="running")
        self.add_run("demo-cd", [self.mutant(1), self.mutant(2)])
        for run_id, stamp in (("demo-pd", 1700005100), ("demo-rd", 1700005200), ("demo-cd", 1700005300)):
            self.at(run_id, stamp)
        document = self.document("demo-cd", "--survived", "--new")
        self.assertEqual((document["compared_with"], [m["id"] for m in document["mutants"]]), ("demo-pd", ["2"]))

    def test_a_part_and_a_group_pass_over_a_broken_earlier_candidate(self):
        previous = self.group("demo-pg", [("finished", [self.mutant(1)]), ("finished", [self.mutant(3)])])
        store.write_json(previous / "group.json", dict(store.read_json(previous / "group.json"), created=1700000000))
        odd = '{"group_id": "demo-xc", "project": "demo", "kind": "mutation", "created": "soon", "parts": []}'
        for name, content in (("demo-xa", "{"), ("demo-xb", "[]"), ("demo-xc", odd)):
            broken = self.runs.config.groups_dir / name
            broken.mkdir()
            (broken / "group.json").write_text(content)
        self.add_run("demo-s", [self.mutant(1)])
        (self.add_run("demo-x", [self.mutant(1)]) / "plan.json").write_text("[]")
        self.group("demo-g", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        for run_id, stamp in (("demo-pg-p1", 1700000000), ("demo-pg-p2", 1700000000), ("demo-s", 1700000100),
                              ("demo-x", 1700000200), ("demo-g-p1", 1700000300), ("demo-g-p2", 1700000300)):
            self.at(run_id, stamp)
        part = self.document("demo-g-p1", "--survived", "--new")
        self.assertEqual((part["compared_with"], [m["id"] for m in part["mutants"]]), ("demo-s", ["2"]))
        whole = self.document("demo-g", "--survived", "--new")
        self.assertEqual((whole["compared_with"], [(m["part"], m["id"]) for m in whole["mutants"]]),
                         ("demo-pg", [(1, "2")]))

    def test_with_only_broken_earlier_candidates_there_is_none(self):
        (self.add_run("demo-x", [self.mutant(1)]) / "plan.json").write_text("{")
        self.add_run("demo-c", [self.mutant(1)])
        self.at("demo-x", 1700000100)
        self.at("demo-c", 1700000200)
        document = self.document("demo-c", "--survived", "--new")
        self.assertEqual((document["compared_with"], [m["id"] for m in document["nothing_to_compare"]]), (None, ["1"]))
        self.assertEqual(self.lines("demo-c", "--survived", "--new")[0],
                         "0 new survivor(s) compared with no earlier finished run (1 in total, 0 known, "
                         "1 with nothing to compare)")

    def test_a_part_compares_with_the_previous_run_and_a_group_with_the_previous_group(self):
        self.write(self.entry_of(2))
        previous = self.group("demo-pg", [("finished", [self.mutant(1, "Killed"), self.mutant(2)]),
                                          ("finished", [self.mutant(3)])])
        store.write_json(previous / "group.json", dict(store.read_json(previous / "group.json"),
                                                       created=time.time() - 1000))
        self.add_run("demo-s", [self.mutant(1), self.mutant(2, "Killed")])  # a run alone, newer than demo-pg's parts
        self.group("demo-g", [("finished", [self.mutant(1), self.mutant(2)]), ("finished", [self.mutant(3)])])
        for run_id, seconds in (("demo-pg-p1", 300), ("demo-pg-p2", 300), ("demo-s", 200), ("demo-g-p1", 100),
                                ("demo-g-p2", 100)):
            self.age(run_id, seconds)
        part = self.document("demo-g-p1", "--survived", "--new")
        self.assertEqual((part["compared_with"], [m["id"] for m in part["mutants"]], [m["id"] for m in part["known"]]),
                         ("demo-s", ["2"], ["1"]))
        self.assertEqual(part["mutants"][0]["acceptance"]["mark"], {"status": "killed", "run": "demo-s"})
        whole = self.document("demo-g", "--survived", "--new")
        self.assertEqual((whole["compared_with"], [(m["part"], m["id"]) for m in whole["mutants"]],
                          [(m["part"], m["id"]) for m in whole["known"]]),
                         ("demo-pg", [(1, "1")], [(1, "2"), (2, "3")]))
        self.assertEqual(whole["known"][0]["acceptance"]["mark"], {"status": "killed", "run": "demo-s"})  # known
        # each row of a group by its own part: the handle of part 2's mutant is its own
        self.assertEqual([m["acceptance"]["handle"] for m in whole["known"]],
                         [literal_handle(1, 2), literal_handle(2, 3)])
        lines = self.lines("demo-g", "--survived", "--new")
        self.assertTrue(self.line_of(lines, literal_handle(1, 1)))
        known = self.line_of(lines, literal_handle(1, 2))  # known, and killed by a later run: listed with its mark
        self.assertTrue(known.endswith(" [killed demo-s]"), known)
        self.assertIn("known with a history mark (1):", lines)
        self.assertFalse([l for l in lines if l.startswith("  %s " % literal_handle(2, 3))])  # known, no mark
        self.assertEqual(lines[-1], self.HINT % "demo-g")
        # the group's text names the previous group with the classes of every survivor; its JSON has its own keys
        self.assertEqual([l for l in lines if " new survivor(s) compared with " in l],
                         ["1 new survivor(s) compared with demo-pg (3 in total, 2 known, 0 with nothing to compare)"])
        self.assertEqual((whole["group_id"], [row["run_id"] for row in whole["parts"]]),
                         ("demo-g", ["demo-g-p1", "demo-g-p2"]))
        # a file no survivor is in: nothing in total, no class, no counter
        narrowed = self.lines("demo-g", "--survived", "--new", "io.py")
        self.assertIn("0 new survivor(s) compared with demo-pg (0 in total, 0 known, 0 with nothing to compare)",
                      narrowed)
        document = self.document("demo-g", "--survived", "--new", "io.py")
        self.assertEqual((document["mutants"], document["known"], document["nothing_to_compare"]), ([], [], []))
        self.assertEqual((document["acceptance"]["survived"], document["acceptance"]["accepted"]), (0, 0))

    def test_a_group_with_a_lost_or_unknown_part_filters_nothing(self):
        self.write(self.entry_of(2))
        self.group("demo-l", [("finished", [self.mutant(1), self.mutant(2)]), ("lost", [])])
        line = "%s (part 2 (demo-l-p2) is lost)" % self.HIDDEN
        for ref in ("demo-l", "demo-l-p1"):
            with self.subTest(ref=ref):
                lines = self.lines(ref, "--survived", "--new")
                self.assertEqual(lines[-1], line)
                self.assertFalse([l for l in lines if literal_handle(1, 1) in l or literal_handle(1, 2) in l])
                self.assertEqual(len([l for l in lines if "Boundary: line 2" in l]), 1)  # the accepted one listed
                if ref == "demo-l-p1":  # its own complete data, no earlier run: both with nothing to compare
                    self.assertEqual(lines[:3], ["0 new survivor(s) compared with no earlier finished run (2 in total, "
                                                 "0 known, 2 with nothing to compare)", "nothing to compare (2):",
                                                 "calc/core.py: 2 survived"])
                document = self.document(ref, "--survived", "--new")
                self.assertEqual(document["warnings"], [line])
                self.assertNotIn("acceptance", document)
        self.group("demo-u", [("finished", [self.mutant(1), self.mutant(2)]), ("unknown", [])])
        code, out, _ = self.show("demo-u", "--survived", "--new")
        self.assertEqual((code, out), (EXIT_USAGE, ""))  # a group not ended is not compared, nothing filtered
        line = "%s (part 2 (demo-u-p2) is unknown)" % self.HIDDEN
        lines = self.lines("demo-u-p1", "--survived", "--new")  # its finished part: compared, nothing filtered
        self.assertEqual(lines[-1], line)
        self.assertFalse([l for l in lines if literal_handle(1, 1) in l or literal_handle(1, 2) in l])
        document = self.document("demo-u-p1", "--survived", "--new")
        self.assertEqual(document["warnings"], [line])
        self.assertNotIn("acceptance", document)
        self.assertEqual(sorted(m["id"] for m in document["mutants"] + document["known"]
                                + document["nothing_to_compare"]), ["1", "2"])  # the accepted 2 among them
        # an earlier group, and its part an earlier run: nothing filtered, compared as before, the arrays kept
        earlier = self.group("demo-e", [("finished", [self.mutant(1, "Killed"), self.mutant(2)])])
        store.write_json(earlier / "group.json", dict(store.read_json(earlier / "group.json"),
                                                      created=time.time() - 1000))
        for run_id, seconds in (("demo-e-p1", 300), ("demo-l-p1", 100), ("demo-l-p2", 100)):
            self.age(run_id, seconds)
        for ref, against in (("demo-l", "demo-e"), ("demo-l-p1", "demo-e-p1")):
            with self.subTest(ref=ref, against=against):
                lines = self.lines(ref, "--survived", "--new")
                self.assertEqual([l for l in lines if " new survivor(s) compared with " in l],
                                 ["1 new survivor(s) compared with %s (2 in total, 1 known, 0 with nothing to compare)"
                                  % against])
                self.assertEqual(lines[-1], "%s (part 2 (demo-l-p2) is lost)" % self.HIDDEN)
                document = self.document(ref, "--survived", "--new")
                self.assertEqual(([m["id"] for m in document["mutants"]], [m["id"] for m in document["known"]],
                                  document["nothing_to_compare"], document["compared_with"]), (["1"], ["2"], [], against))
                # narrowed to a file no survivor is in: nothing in total
                self.assertIn("0 new survivor(s) compared with %s (0 in total, 0 known, 0 with nothing to compare)"
                              % against, self.lines(ref, "--survived", "--new", "io.py"))
        # the earlier run's report this client cannot read: the comparison is unavailable, as for a run alone
        report = self.runs.config.runs_dir / "demo-e-p1" / "report.json"
        report.write_text(json.dumps(dict(json.loads(report.read_text()), schema="progon/99")))
        document = self.document("demo-l-p1", "--survived", "--new")
        self.assertTrue(document["comparison_unavailable"])
        self.assertEqual([m["id"] for m in document["nothing_to_compare"]], ["1", "2"])


class ShowAcceptedTest(SummaryTailCase):
    """Row 62 (US-3, US-4, INV-6): `show <run> --accepted [FILE] [--all] [--json]` on a directory of runs with
    snapshot-files.json and a source's exclude: the registry's path, each entry with its id, state, reason and the
    command that drops it; stale in a full run without its file, not in a diff run; an excluded file under a source
    with a dest is not in the run, listed only with --all."""

    def setUp(self):
        super().setUp()
        self.gone = self.gone_entry()
        self.write(self.entry_of(1), self.entry_of(5), self.gone)
        self.ids = {"seed": self.seed["id"], "matched": self.entry_of(1)["id"], "ambiguous": self.entry_of(5)["id"],
                    "gone": self.gone["id"]}

    def entry_lines(self, lines, entry_id):
        """The three lines of one entry: what it is, its reason, its drop command."""
        [start] = [n for n, line in enumerate(lines) if line.startswith(entry_id + " ")]
        return lines[start:start + 3]

    def test_a_full_run(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2), self.mutant(5), dict(self.mutant(5), id="6")])
        lines = self.lines("demo-a", "--accepted")
        self.assertEqual(lines[0], "registry: %s" % self.registry)
        self.assertEqual(self.entry_lines(lines, self.ids["matched"]),
                         ["%s matched: calc/core.py:3 Boundary: v > hi -> v >= hi" % self.ids["matched"],
                          "  reason: accepted before",
                          "  drop: progon accept demo-a --drop %s" % self.ids["matched"]])
        self.assertTrue(self.entry_lines(lines, self.ids["ambiguous"])[0].startswith(
            "%s ambiguous: " % self.ids["ambiguous"]))
        self.assertTrue(self.entry_lines(lines, self.ids["gone"])[0].startswith(
            "%s stale: calc/gone.py:3 " % self.ids["gone"]))
        self.assertFalse([line for line in lines if line.startswith(self.ids["seed"])])  # not in the run
        self.assertEqual(lines[-1], "1 not in this run — progon show demo-a --accepted --all")
        everything = self.lines("demo-a", "--accepted", "--all")
        self.assertTrue(self.entry_lines(everything, self.ids["seed"])[0].startswith(
            "%s not in run: " % self.ids["seed"]))
        narrowed = self.lines("demo-a", "--accepted", "gone")
        self.assertEqual([line.split()[0] for line in narrowed if not line.startswith(("  ", "registry:"))],
                         [self.ids["gone"]])
        # `<file>` narrows the count of the entries not in the run too: the seed is of calc/core.py
        self.assertEqual(self.lines("demo-a", "--accepted", "core.py")[-1],
                         "1 not in this run — progon show demo-a --accepted --all")
        nothing = self.lines("demo-a", "--accepted", "nomatch")  # a filter no entry has: exit 0, no entry
        self.assertEqual(nothing[0], "registry: %s" % self.registry)
        self.assertFalse([line for line in nothing if line.split()[0] in self.ids.values()])
        document = self.document("demo-a", "--accepted", "--all")
        self.assertEqual((document["registry"], document["warnings"]), (str(self.registry), []))
        self.assertEqual({row["id"]: row["state"] for row in document["entries"]},
                         {self.ids["seed"]: "not in run", self.ids["matched"]: "matched",
                          self.ids["ambiguous"]: "ambiguous", self.ids["gone"]: "stale"})
        self.assertEqual({row["id"]: row["drop"] for row in document["entries"]},
                         {entry_id: "progon accept demo-a --drop %s" % entry_id for entry_id in self.ids.values()})
        # the printed command drops the entry
        argv = self.entry_lines(lines, self.ids["matched"])[2].split(": ", 1)[1].split()
        self.assertEqual(argv[:2], ["progon", "accept"])
        code, _, err = self.accept(*argv[2:])
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(self.ids["matched"], [entry["id"] for entry in self.entries()])
        # --all lists those not in the run: no line counting them and pointing at --all
        self.assertFalse([line for line in everything if "not in this run" in line], everything)
        # a usable run context with no registry file yet still names the registry's path
        self.registry.unlink()
        self.assertEqual(self.lines("demo-a", "--accepted")[0], "registry: %s" % self.registry)
        document = self.document("demo-a", "--accepted")
        self.assertEqual((document["registry"], document["warnings"], document["entries"]),
                         (str(self.registry), [], []))

    def test_a_full_report_without_fingerprints_makes_no_entry_stale(self):
        bare = [{key: value for key, value in self.mutant(n).items() if key != "fingerprint"} for n in (2, 3)]
        self.add_run("demo-n", bare)
        self.add_run("demo-f", [self.mutant(2), self.mutant(3)])  # the control: the same run with its fingerprints
        self.add_run("demo-p", [self.mutant(2), self.mutant(3, "Pending")])  # fingerprints, data not complete
        for run_id, state in (("demo-n", "not in run"), ("demo-f", "stale"), ("demo-p", "not in run")):
            with self.subTest(run=run_id):
                document = self.document(run_id, "--accepted", "--all")
                [row] = [row for row in document["entries"] if row["id"] == self.ids["gone"]]
                self.assertEqual(row["state"], state)
                everything = self.lines(run_id, "--accepted", "--all")
                self.assertTrue(self.entry_lines(everything, self.ids["gone"])[0].startswith(
                    "%s %s: calc/gone.py:3 " % (self.ids["gone"], state)))

    def test_a_file_whose_mutants_are_only_ignored_is_not_stale(self):
        # the tool gave a mutant of the file, Ignored: the file is in the run, so its entry is not in it, not stale
        ignored = self.mutant(9, "Ignored", file="calc/gone.py", tree="app/calc/gone.py")
        self.add_run("demo-g", [self.mutant(2), self.mutant(3), ignored])
        self.add_run("demo-f", [self.mutant(2), self.mutant(3)])  # the control: no mutant of the file at all
        for run_id, state in (("demo-g", "not in run"), ("demo-f", "stale")):
            with self.subTest(run=run_id):
                [row] = [row for row in self.document(run_id, "--accepted", "--all")["entries"]
                         if row["id"] == self.ids["gone"]]
                self.assertEqual(row["state"], state)

    def test_the_text_shows_the_lines_without_their_indentation(self):
        entry = self.entry_of(7)
        self.write(dict(entry, readable=dict(entry["readable"], source="        v > hi", replacement="        v >= hi")))
        deletion = self.entry_of(8, replacement="")  # a known deletion: its replacement is ""
        self.write(dict(deletion, readable=dict(deletion["readable"], replacement="")))
        insertion = self.entry_of(9)  # an insertion: nothing stood there before
        self.write(dict(insertion, readable=dict(insertion["readable"], source="")))
        self.add_run("demo-i", [self.mutant(7), self.mutant(8, replacement=""), self.mutant(9)])
        lines = self.lines("demo-i", "--accepted")
        self.assertEqual(self.entry_lines(lines, entry["id"])[0],
                         "%s matched: calc/core.py:3 Boundary: v > hi -> v >= hi" % entry["id"])
        self.assertEqual(self.entry_lines(lines, deletion["id"])[0],
                         "%s matched: calc/core.py:3 Boundary: v > hi -> " % deletion["id"])
        self.assertEqual(self.entry_lines(lines, insertion["id"])[0],
                         "%s matched: calc/core.py:3 Boundary:  -> v >= hi" % insertion["id"])
        [row] = [row for row in self.document("demo-i", "--accepted")["entries"] if row["id"] == entry["id"]]
        self.assertEqual(row["source"], "        v > hi")  # the JSON has the entry's text as it is

    def test_an_excluded_file_under_a_dest_and_a_diff_run_are_not_stale(self):
        sources = [{"index": 0, "dest": "", "repo": "..", "exclude": []},
                   {"index": 1, "dest": "app/calc", "repo": "../../calc", "exclude": ["gone.py"]}]
        self.add_run("demo-x", [self.mutant(2)], sources=sources)
        self.add_run("demo-d", [self.mutant(2)], mode="diff")
        for run_id in ("demo-x", "demo-d"):
            with self.subTest(run=run_id):
                lines = self.lines(run_id, "--accepted")
                self.assertFalse([line for line in lines if line.startswith(self.ids["gone"])])
                self.assertFalse([line for line in lines if " stale" in line])
                everything = self.lines(run_id, "--accepted", "--all")
                self.assertTrue(self.entry_lines(everything, self.ids["gone"])[0].startswith(
                    "%s not in run: " % self.ids["gone"]))


class ShowFlagMatrixTest(SummaryTailCase):
    """Rows 63 and 64: each combination the matrix forbids is a usage error (exit 64); --accepted of a run still
    going, or of a group with a part not finished (by its id and a part's), is refused, naming the part."""

    def test_forbidden_combinations(self):
        self.add_run("demo-a", [self.mutant(1)])
        self.group("demo-g", [("finished", [self.mutant(1)])])
        cases = [("--survived", "--new", "--all"), ("--all",), ("--failed", "--all"), ("--infra", "--all"),
                 ("--skipped", "--all"), ("--timeouts", "--all"), ("--errors", "--all"), ("--new", "--all"),
                 ("--accepted", "--survived"), ("--accepted", "--failed"), ("--accepted", "--new"),
                 ("--accepted", "--timeouts"), ("--accepted", "--errors"), ("--accepted", "--infra"),
                 ("--accepted", "--skipped")]
        for ref in ("demo-a", "demo-g"):
            for args in cases:
                with self.subTest(ref=ref, args=args):
                    code, out, err = self.show(ref, *args)
                    self.assertEqual((code, out), (EXIT_USAGE, ""), err)
                    if args[0] == "--accepted":  # the refusal ends with the form the view is used in
                        self.assertTrue(err.rstrip("\n").endswith(" show <run> --accepted [<file>] [--all]"), err)
                    code, out, _ = self.show(ref, *args, "--json")
                    self.assertEqual((code, out), (EXIT_USAGE, ""))

    def test_accepted_is_refused_until_finished(self):
        self.add_run("demo-r", status="running")
        code, out, err = self.show("demo-r", "--accepted")
        self.assertEqual((code, out), (EXIT_USAGE, ""))
        self.assertIn("demo-r is running", err)
        for status in ("running", "lost", "unknown"):
            group_id = "demo-%s" % status
            self.group(group_id, [("finished", [self.mutant(1)]), (status, [])])
            for ref in (group_id, group_id + "-p1"):
                with self.subTest(status=status, ref=ref):
                    code, out, err = self.show(ref, "--accepted", "--json")
                    self.assertEqual((code, out), (EXIT_USAGE, ""))
                    self.assertIn("part 2 (%s-p2) is %s" % (group_id, status), err)


def has_key(document, key):
    """Whether `key` is a key of any object in `document`, however deep."""
    if isinstance(document, dict):
        return key in document or any(has_key(value, key) for value in document.values())
    if isinstance(document, list):
        return any(has_key(value, key) for value in document)
    return False


class ShowFormsKeepTheirFieldsTest(SummaryTailCase):
    """Row 65, SC-005 (INV-8): the JSON forms of before keep their keys and rows, literally as client/docs/model.md
    and the contract tests name them: no `acceptance` in any of them, the report's `fingerprint` of a mutant passed as
    it is, the live forms with only `warnings` new, and no text before any JSON. The owner each run keeps in its state
    is in `status --json` alone: no form of `show --json` has an `owner`, and a part's row keeps its keys."""

    VIEW_KEYS = {"completeness", "incomplete_reason", "done", "plan_size", "mutants"}
    OWNER = "team/claude=sess1"

    def setUp(self):
        super().setUp()
        self.write(self.entry_of(1))
        run_dir = self.run_of("demo-a", [self.mutant(1), self.mutant(2, "Timeout"), self.mutant(3, "RuntimeError")])
        store.update_state(run_dir, owner=self.OWNER)
        report = model.read_report(run_dir / "report.json")
        report["results"]["tests"] = [model.new_test("t_fail", model.FAILED, ["s"], message="boom"),
                                      model.new_test("t_skip", model.SKIPPED, ["s"], message="not here")]
        model.write_report(run_dir / "report.json", report)
        self.report = report

    def fingerprints(self, rows):
        return {row["id"]: row["fingerprint"] for row in rows}

    def owned(self, group_id, parts):
        """The parts of the group `group_id` with the owner in their states."""
        for number in range(1, parts + 1):
            store.update_state(self.runs.config.runs_dir / ("%s-p%d" % (group_id, number)), owner=self.OWNER)

    def test_the_forms_of_a_run(self):
        whole = self.document("demo-a")
        self.assertEqual(set(whole), {"schema", "meta", "stages", "results", "mutation", "baseline"})
        self.assertEqual(self.fingerprints(whole["mutation"]["mutants"]),
                         self.fingerprints(self.report["mutation"]["mutants"]))
        tests = self.document("demo-a", "t_fail")
        self.assertEqual([test["name"] for test in tests], ["t_fail"])
        self.assertEqual(set(self.document("demo-a", "--failed")), {"tests", "stages"})
        self.assertEqual(set(self.document("demo-a", "--infra")),
                         {"vm", "grant_id", "cleanup", "stages", "broker", "death", "completeness",
                          "incomplete_reason", "unreadable", "export", "runner_memory",
                          "runner_cpu"})
        self.assertEqual(set(self.document("demo-a", "--skipped")), {"tests"})
        for view, mutant_id in (("--timeouts", "2"), ("--errors", "3")):
            document = self.document("demo-a", view)
            self.assertEqual(set(document), self.VIEW_KEYS, view)
            self.assertEqual([row["id"] for row in document["mutants"]], [mutant_id], view)
            self.assertEqual(document["mutants"][0]["fingerprint"],
                             self.fingerprints(self.report["mutation"]["mutants"])[mutant_id], view)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["status", "demo-a", "--json"]), 0)
        status = json.loads(out.getvalue())
        self.assertEqual((status["run_id"], status["status"]), ("demo-a", "finished"))
        self.assertEqual(status["owner"], self.OWNER)
        shown = [whole, tests] + [self.document("demo-a", view) for view in
                                  ("--failed", "--infra", "--skipped", "--timeouts", "--errors")]
        self.assertFalse([d for d in shown + [status] if has_key(d, "acceptance")])
        # the survivors of the run, and of a later run compared with it: both runs keep an owner
        store.update_state(self.run_of("demo-b", [self.mutant(1), self.mutant(5)]), owner=self.OWNER)
        survivors = [self.document("demo-a", "--survived"), self.document("demo-b", "--survived", "--new")]
        self.assertFalse([d for d in shown + survivors if has_key(d, "owner")])

    def test_failed_json_lists_only_counted_failures(self):
        path = self.runs.config.runs_dir / "demo-a" / "report.json"
        report = model.read_report(path)
        report["results"]["tests"] += [
            model.new_test("passes", model.PASSED, ["s"]),
            model.new_test("parent", model.FAILED, ["s"], extra={"hasChildren": True, "descendantFailed": True}),
        ]
        model.write_report(path, report)

        document = self.document("demo-a", "--failed")

        self.assertEqual([row["name"] for row in document["tests"]], ["t_fail"])

    def test_show_lists_many_matching_tests_only_in_json(self):
        path = self.runs.config.runs_dir / "demo-a" / "report.json"
        report = model.read_report(path)
        tests = [model.new_test("matching", model.PASSED, ["suite-%d" % index]) for index in range(21)]
        for count, expected in ((20, 0), (21, EXIT_USAGE)):
            with self.subTest(count=count):
                report["results"]["tests"] = tests[:count]
                model.write_report(path, report)

                code, _, _ = self.show("demo-a", "matching")
                document = self.document("demo-a", "matching")

                self.assertEqual(code, expected)
                self.assertEqual(len(document), count)

    def test_show_resolves_a_test_attachment_in_the_owning_part(self):
        self.group("demo-attachments", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        first = self.runs.config.runs_dir / "demo-attachments-p1"
        second = self.runs.config.runs_dir / "demo-attachments-p2"
        attachment = second / "results" / "test.log"
        attachment.parent.mkdir(exist_ok=True)
        attachment.write_text("test output\n")
        report = model.read_report(second / "report.json")
        report["results"]["tests"] = [
            model.new_test("failed", model.FAILED, ["suite"], extra={"attachments": [attachment.name]}),
        ]
        model.write_report(second / "report.json", report)

        for args in (("demo-attachments", "--failed"), (second.name, "failed")):
            with self.subTest(args=args):
                lines = self.lines(*args)

                self.assertIn(str(attachment), [line.strip() for line in lines])
                self.assertFalse(any(str(first / "results" / attachment.name) in line for line in lines))

    def test_the_entries_of_accepted_json_field_by_field(self):
        self.add_run("demo-k", [self.mutant(1, "Killed")])  # finished after the entry's date: its mark
        entry = self.entry_of(1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["show", "demo-a", "--accepted", "--all", "--json"]), 0)
        document = json.loads(out.getvalue())  # nothing but the JSON
        self.assertEqual(set(document), {"registry", "warnings", "entries"})
        self.assertEqual(document["entries"], sorted([  # the registry's order: file, line, then id
            {"id": entry["id"], "state": "matched", "mark": {"status": "killed", "run": "demo-k"},
             "file": "calc/core.py", "line": 3, "mutator": "Boundary", "source": "v > hi", "replacement": "v >= hi",
             "reason": "accepted before", "run": "demo-old", "date": "2020-01-01T00:00:00Z",
             "drop": "progon accept demo-a --drop %s" % entry["id"]},
            {"id": self.seed["id"], "state": "not in run", "mark": None, "file": "calc/core.py", "line": 3,
             "mutator": "Boundary", "source": "v > hi", "replacement": "v >= hi", "reason": "accepted before",
             "run": "demo-old", "date": "2026-12-01T09:00:00Z",
             "drop": "progon accept demo-a --drop %s" % self.seed["id"]},
        ], key=lambda row: row["id"]))
        # the text has the mark after the state: `<id> <state>[, mark]: <file>:<line> <mutator>: <source> ->
        # <replacement>`
        lines = self.lines("demo-a", "--accepted")
        self.assertIn("%s matched, killed demo-k: calc/core.py:3 Boundary: v > hi -> v >= hi" % entry["id"], lines)
        # a mark without a run: a later run has a mutant of the entry's file without a fingerprint
        unverifiable = self.entry_of(4)
        self.write(unverifiable)
        self.add_run("demo-u", [{key: value for key, value in self.mutant(9).items() if key != "fingerprint"}])
        self.add_run("demo-v", [self.mutant(4)])
        [row] = [row for row in self.document("demo-v", "--accepted")["entries"] if row["id"] == unverifiable["id"]]
        self.assertEqual((row["state"], row["mark"]), ("matched", {"status": "history unverifiable", "run": None}))
        self.assertIn("%s matched, history unverifiable: calc/core.py:3 Boundary: v > hi -> v >= hi"
                      % unverifiable["id"], self.lines("demo-v", "--accepted"))

    def test_the_forms_of_a_finished_group(self):
        self.group("demo-f", [("finished", [self.mutant(1), self.mutant(2, "Timeout")]),
                              ("finished", [self.mutant(3, "RuntimeError"), self.mutant(4, "Killed")])])
        self.owned("demo-f", 2)
        whole = self.document("demo-f")
        self.assertEqual(set(whole), {"group_id", "project", "kind", "adapter", "parts", "created", "exit", "label"})
        self.assertEqual((whole["group_id"], whole["project"], whole["kind"], whole["exit"], whole["label"]),
                         ("demo-f", "demo", "mutation", 0, "GREEN"))
        self.assertEqual([{key: row[key] for key in ("part", "run_id", "selection", "status", "exit")}
                          for row in whole["parts"]],
                         [{"part": 1, "run_id": "demo-f-p1", "selection": "part 1", "status": "finished", "exit": 0},
                          {"part": 2, "run_id": "demo-f-p2", "selection": "part 2", "status": "finished", "exit": 0}])
        self.assertEqual([set(row) for row in whole["parts"]],
                         [{"part", "run_id", "selection", "status", "exit", "report"}] * 2)
        self.assertEqual(whole["parts"][0]["report"],
                         model.read_report(self.runs.config.runs_dir / "demo-f-p1" / "report.json"))
        infra = self.document("demo-f", "--infra")
        self.assertEqual(set(infra), {"group_id", "parts"})
        self.assertEqual([(row["part"], row["run_id"], row["status"]) for row in infra["parts"]],
                         [(1, "demo-f-p1", "finished"), (2, "demo-f-p2", "finished")])
        self.assertEqual([set(row["infra"]) for row in infra["parts"]],
                         [{"vm", "grant_id", "cleanup", "stages", "broker", "death", "completeness",
                           "incomplete_reason", "unreadable", "export", "runner_memory",
                           "runner_cpu"}] * 2)
        views = []
        for view, rows, number in (("--errors", [(2, "3", "RuntimeError")], 3),
                                   ("--timeouts", [(1, "2", "Timeout")], 2)):
            document = self.document("demo-f", view)
            self.assertEqual(set(document), self.VIEW_KEYS, view)
            self.assertEqual([(row["part"], row["id"], row["status"]) for row in document["mutants"]], rows, view)
            # the fingerprint passed as the fixture gave it
            self.assertEqual(document["mutants"][0]["fingerprint"], self.mutant(number)["fingerprint"], view)
            views.append(document)
        self.assertFalse([d for d in [whole, infra] + views if has_key(d, "acceptance")])
        survived = self.document("demo-f", "--survived")
        self.assertFalse([d for d in [whole, infra, survived] + views if has_key(d, "owner")])

    def test_group_infra_reads_a_cached_numeric_string_and_visits_the_healthy_part(self):
        self.group("demo-f", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        first = self.runs.config.runs_dir / "demo-f-p1" / "report.json"
        second = self.runs.config.runs_dir / "demo-f-p2" / "report.json"
        first_report = model.read_report(first)
        first_report["mutation"]["unreadable"] = "2"
        model.write_report(first, first_report)
        second_report = model.read_report(second)
        second_report["mutation"]["unreadable"] = 3
        model.write_report(second, second_report)

        lines = self.lines("demo-f", "--infra")

        counters = [line.rsplit(" ", 1)[-1] for line in lines if "unreadable records of the tool:" in line]
        self.assertEqual(counters, ["2", "3"])

    def test_the_forms_of_a_group_and_the_live_forms(self):
        self.group("demo-g", [("finished", [self.mutant(1), self.mutant(2, "Timeout")]), ("running", [])])
        self.owned("demo-g", 2)
        store.write_json(self.runs.config.runs_dir / "demo-g-p2" / "live-state.json",
                         {"updated": "10:00:00", "phase": "test", "mutants": {"done": 1, "total": 3},
                          "survivors": [{"file": "calc/core.py", "line": 3, "mutator": "Boundary",
                                         "replacement": "v >= hi"}]})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["status", "demo-g", "--json"]), 0)
        status = json.loads(out.getvalue())
        self.assertEqual(set(status), {"group_id", "status", "exit", "parts"})
        self.assertEqual([row["owner"] for row in status["parts"]], [self.OWNER] * 2)
        failed = self.document("demo-g", "--failed")
        self.assertEqual(set(failed), {"group_id", "parts", "tests", "stages"})
        timeouts = self.document("demo-g", "--timeouts")
        self.assertEqual([row["id"] for row in timeouts["mutants"]], ["2"])
        self.assertIn("fingerprint", timeouts["mutants"][0])
        self.assertFalse([d for d in (status, failed, timeouts) if has_key(d, "acceptance")])
        hidden = "accepted survivors are hidden once the run is finished (part 2 (demo-g-p2) is running)"
        live = self.document("demo-g-p2", "--survived")
        self.assertEqual(set(live), self.VIEW_KEYS | {"running", "as_of", "warnings"})
        self.assertEqual(live["warnings"], [hidden])
        group = self.document("demo-g", "--survived")
        self.assertEqual(set(group), self.VIEW_KEYS | {"group_id", "parts", "warnings"})
        self.assertEqual(group["warnings"], [hidden])
        self.assertFalse([d for d in (live, group) if has_key(d, "acceptance")])
        running = [self.document("demo-g-p2", view) for view in ("--failed", "--infra")]  # the running part
        self.assertFalse([d for d in [failed, timeouts, live, group] + running if has_key(d, "owner")])


class OwnerOnlyInTheJsonOfStatusTest(SummaryTailCase):
    """The owner a run keeps in its state is not in the text of `status` (a finished run, a running one, a group)
    nor in `list`."""

    MARK = "ownerq7xz"  # in no other text
    OWNER = "team/claude=" + MARK

    def test_the_text_of_status_and_list_has_no_owner(self):
        self.run_of("demo-a", [self.mutant(1)])
        self.add_run("demo-b", status="running")
        self.group("demo-g", [("finished", [self.mutant(2)]), ("running", [])])
        for run_id in ("demo-a", "demo-b", "demo-g-p1", "demo-g-p2"):
            store.update_state(self.runs.config.runs_dir / run_id, owner=self.OWNER)
        for argv in (["status", "demo-a"], ["status", "demo-b"], ["status", "demo-g"], ["list"]):
            with self.subTest(argv=argv):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(main(argv), 0)
                self.assertTrue(out.getvalue().strip())
                self.assertNotIn(self.MARK, out.getvalue() + err.getvalue())
        out = io.StringIO()  # the control: the state the text was made from has it, and the JSON shows it
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["status", "demo-b", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["owner"], self.OWNER)


class AcceptTest(AcceptCase):
    """Row 29: an entry per named survivor, the registry's path and the reminder to commit it; a part's handles are
    its group's."""

    def test_one_entry_per_named_survivor_and_no_other(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2), self.mutant(3)])
        handles = [literal_handle(None, n) for n in (1, 2, 3)]
        self.assertEqual(len(set(handles)), 3)  # 6 digits tell them apart: no longer handle
        first, second, _ = handles
        code, out, err = self.accept("demo-a", first, second, "--reason", "equivalent: the bound is never reached")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0].split()[-2:], [first, second])  # the handles accepted, each a word
        entries = {e["id"]: e for e in self.entries()}
        expected = {"r" + literal_digest(n).split(":")[1]: n for n in (1, 2)}
        self.assertEqual(set(entries), set(expected) | {self.seed["id"]})  # mutant 3 is not accepted
        for entry_id, number in expected.items():
            entry = entries[entry_id]
            self.assertEqual((entry["digest"], entry["reason"], entry["run"]),
                             (literal_digest(number), "equivalent: the bound is never reached", "demo-a"))
            self.assertRegex(entry["date"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            self.assertEqual(entry["readable"], {"file": "calc/core.py", "line": 3, "source": "v > hi",
                                                 "replacement": "v >= hi", "mutator": "Boundary"})
            self.assertEqual(entry["fingerprint"]["place"]["position"]["line"], number)
        self.assertIn(str(self.registry), out)
        self.assertTrue(Path(out.split("registry: ", 1)[1].split("\n", 1)[0]).is_absolute(), out)
        self.assertIn("commit", out)
        # the registry's absolute path on a line of its own, and the reminder to commit it: `git add` of that path
        self.assertIn("registry: %s" % self.registry, out.splitlines())
        self.assertTrue(out.splitlines()[-1].startswith("commit"), out)
        self.assertTrue(out.splitlines()[-1].endswith(" git add %s" % self.registry), out)
        # from a subdirectory of the repository, in a time zone that is not UTC: written, the entry's date in UTC
        (self.repo / "sub").mkdir()
        zone = mock.patch.dict(os.environ, {"TZ": "XYZ-5"})  # POSIX form: five hours east of UTC
        zone.start()
        self.addCleanup(time.tzset)
        self.addCleanup(zone.stop)
        time.tzset()
        before = time.time()
        code, out, err = self.accept("demo-a", handles[2], "--reason", "equivalent", cwd=self.repo / "sub")
        self.assertEqual((code, err), (0, ""))
        [entry] = [e for e in self.entries() if e["id"] == "r" + literal_digest(3).split(":")[1]]
        written = calendar.timegm(time.strptime(entry["date"], "%Y-%m-%dT%H:%M:%SZ"))
        self.assertLessEqual(abs(written - before), 60, entry["date"])

    def test_a_reason_that_is_the_word_drop_is_a_reason_in_either_form(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)])
        for number, reason in ((1, ["--reason", "--drop"]), (2, ["--reason=--drop"])):
            with self.subTest(reason=reason):
                handle = self.handle("demo-a", "demo-a", number)
                code, _, err = self.accept("demo-a", handle, *reason)
                self.assertEqual((code, err), (0, ""))
        self.assertEqual(sorted(e["reason"] for e in self.entries() if e["id"] != self.seed["id"]),
                         ["--drop", "--drop"])

    def test_the_same_reason_again_changes_nothing(self):
        self.add_run("demo-a", [self.mutant(1)])
        handle = self.handle("demo-a", "demo-a", 1)
        self.assertEqual(self.accept("demo-a", handle, "--reason=equivalent")[0], 0)
        written = self.registry.read_bytes()
        code, out, _ = self.accept("demo-a", handle, "--reason", "equivalent")
        self.assertEqual(code, 0)
        self.assertIn("nothing changed", out)
        self.assertEqual(out.splitlines()[0].split()[-1], handle)  # the handle named, a word of its own
        self.assertEqual(self.registry.read_bytes(), written)

    def test_a_parts_id_resolves_handles_in_its_group(self):
        self.group("demo-g", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        handle = literal_handle(2, 2)  # the mutant "2" of part 2
        self.assertNotEqual(literal_handle(1, 1), handle)
        code, out, err = self.accept("demo-g-p1", handle, "--reason", "equivalent")  # by another part's id
        self.assertEqual((code, err), (0, ""))
        [entry] = [e for e in self.entries() if e["id"] != self.seed["id"]]
        self.assertEqual((entry["id"], entry["digest"], entry["run"]),
                         ("r" + literal_digest(2).split(":")[1], literal_digest(2), "demo-g-p2"))


class AcceptRefusalTest(AcceptCase):
    """Row 30: a refused argument refuses the whole command, each one named with its code; the registry keeps its
    bytes."""

    def test_refused_handles(self):
        no_area = self.mutant(7)
        del no_area["fingerprint"]["area"]
        no_place = self.mutant(8)
        del no_place["fingerprint"]
        unknown_replacement = self.mutant(9)
        unknown_replacement["fingerprint"]["replacement"] = None  # stored, with its area: the replacement unknown
        no_path = self.mutant(10)
        del no_path["fingerprint"]["area"]["path"]  # a function's area without the path around it
        self.add_run("demo-r", [self.mutant(1), self.mutant(2, "Killed"), self.mutant(3, "NoCoverage"),
                            self.mutant(4), self.mutant(5, position={"line": 4}), no_area, no_place,
                            unknown_replacement, no_path])
        h = {n: self.handle("demo-r", "demo-r", n) for n in (1, 2, 3, 4, 5, 7, 8, 9, 10)}
        cases = [
            ([h[1], "abcdefabcdef"], [("abcdefabcdef", "unknown")]),
            ([h[1], h[1]], [(h[1], "repeated")]),
            ([h[2]], [(h[2], "not-survived")]),
            ([h[3]], [(h[3], "not-survived")]),
            ([h[8]], [(h[8], "no-fingerprint")]),
            ([h[7]], [(h[7], "no-fingerprint")]),
            ([h[9]], [(h[9], "no-fingerprint")]),
            ([h[10]], [(h[10], "no-fingerprint")]),
            ([h[4]], [(h[4], "ambiguous")]),  # mutant 5 has its fingerprint
            ([h[1], h[2], h[4], h[8]], [(h[2], "not-survived"), (h[4], "ambiguous"), (h[8], "no-fingerprint")]),
        ]
        for handles, problems in cases:
            with self.subTest(handles=handles):
                self.refused(["demo-r", *handles, "--reason", "equivalent"], problems)
        with self.subTest("the why of a repeated handle and of one not survived"):
            err = self.refused(["demo-r", h[1], h[1], h[2], h[3], "--reason", "equivalent"],
                               [(h[1], "repeated"), (h[2], "not-survived"), (h[3], "not-survived")])
            self.assertIn("named 2 times", why_of(err, h[1]))
            self.assertIn("Killed", why_of(err, h[2]))  # the status the mutant has
            self.assertIn("NoCoverage", why_of(err, h[3]))
        with self.subTest("a mix: two valid handles and one refused, nothing accepted"):
            self.add_run("demo-m", [self.mutant(11), self.mutant(12), self.mutant(13, "Killed")])
            valid = [self.handle("demo-m", "demo-m", 11), self.handle("demo-m", "demo-m", 12)]
            killed = self.handle("demo-m", "demo-m", 13)
            self.refused(["demo-m", *valid, killed, "--reason", "equivalent"], [(killed, "not-survived")])
        # every argument is checked: one refused first does not hide the next one refused
        for handles, problems in [([h[1], h[1], "abcdefabcdef"], [(h[1], "repeated"), ("abcdefabcdef", "unknown")]),
                                  (["abcdefabcdef", h[2]], [("abcdefabcdef", "unknown"), (h[2], "not-survived")]),
                                  ([h[8], h[2]], [(h[8], "no-fingerprint"), (h[2], "not-survived")])]:
            with self.subTest(handles=handles):
                err = self.refused(["demo-r", *handles, "--reason", "equivalent"], problems)
                self.assertNotIn("nothing dropped", err)  # an accept, not a --drop
        with self.subTest("an unknown option is a usage error"):
            err = self.refused(["demo-r", h[1], "--bogus", "--reason", "equivalent"], [])
            # it names the option and ends with the form the command takes
            self.assertIn("--bogus", err)
            self.assertTrue(err.rstrip("\n").endswith(" <handle>... --reason TEXT)"), err)
        with self.subTest("--drop after a handle is a usage error that shows where --drop goes"):
            err = self.refused(["demo-r", h[1], "--drop", self.seed["id"]], [])
            self.assertTrue(err.rstrip("\n").endswith(" --drop <handle|entry id>..."), err)

    def test_a_missing_or_empty_reason(self):
        self.add_run("demo-a", [self.mutant(1)])
        handle = self.handle("demo-a", "demo-a", 1)
        for reason in ([], ["--reason", ""], ["--reason", "  "], ["--reason="], ["--reason"]):
            with self.subTest(reason=reason):
                self.refused(["demo-a", handle, *reason], [("--reason", "no-reason")])
        with self.subTest("a --reason with no word after it, among refused handles: each named"):
            self.refused(["demo-a", handle, "abcdefabcdef", "--reason"],
                         [("--reason", "no-reason"), ("abcdefabcdef", "unknown")])
        # no handle to accept, or none to drop: a usage error that points to the help on accepting
        for argv in (["demo-a"], ["demo-a", "--reason", "x"], ["demo-a", "--drop"]):
            with self.subTest(argv=argv):
                err = self.refused(argv, [])
                self.assertIn("progon help setup", err)

    def test_another_reason_for_an_accepted_mutant_names_its_entry(self):
        self.add_run("demo-a", [self.mutant(99)])
        handle = self.handle("demo-a", "demo-a", 99)
        err = self.refused(["demo-a", handle, "--reason", "something else"], [(handle, "other-reason")])
        self.assertIn(self.seed["id"], err)
        self.assertIn("accepted before", err)
        # beside a refused handle, the other reason is still named before any write
        self.add_run("demo-o", [self.mutant(99), self.mutant(2, "Killed")])
        accepted, killed = self.handle("demo-o", "demo-o", 99), self.handle("demo-o", "demo-o", 2)
        self.refused(["demo-o", accepted, killed, "--reason", "something else"],
                     [(accepted, "other-reason"), (killed, "not-survived")])

    def test_a_run_that_is_not_finished(self):
        for status in ("running", "lost", "unknown"):
            with self.subTest(status):
                self.add_run("demo-" + status, [], status)
                err = self.refused(["demo-" + status, "abcdef", "--reason", "x"], [("run", "not-finished")])
                self.assertIn("demo-%s is %s" % (status, status), err)

    def test_a_group_by_its_id_and_by_each_parts_id(self):
        for status in ("running", "lost", "unknown"):
            group_id = "demo-g" + status
            self.group(group_id, [("finished", [self.mutant(1)]), (status, [self.mutant(2)])])
            handle = "abcdef"  # not resolved: a group that is not finished is refused before its handles
            for ref in (group_id, group_id + "-p1", group_id + "-p2"):
                with self.subTest(status=status, ref=ref):
                    err = self.refused([ref, handle, "--reason", "x"], [("run", "not-finished")])
                    self.assertIn("part 2 (%s-p2) is %s" % (group_id, status), err)
        with self.subTest("control: every part finished, by a part's id"):
            self.group("demo-gf", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
            handle = self.handle("demo-gf", "demo-gf-p1", 1)
            self.assertEqual(self.accept("demo-gf-p2", handle, "--reason", "x")[0], 0)

    def test_a_finished_run_or_part_without_a_readable_report(self):
        """A finished run, or part, whose report is missing or broken is not finished for a decision: `not-finished`,
        naming it, exit 64, no traceback."""
        for name, damage in (("missing", lambda report: report.unlink()),
                             ("broken", lambda report: report.write_text("{broken")),
                             ("no report", lambda report: report.write_text("[]"))):
            with self.subTest(name):
                run_dir = self.add_run("demo-r" + name.replace(" ", ""), [self.mutant(1)])
                handle = self.handle(run_dir.name, run_dir.name, 1)
                damage(run_dir / "report.json")
                err = self.refused([run_dir.name, handle, "--reason", "x"], [("run", "not-finished")])
                self.assertIn("%s has no readable report" % run_dir.name, err)
                self.assertNotIn("Traceback", err)
            group_id = "demo-g" + name.replace(" ", "")
            self.group(group_id, [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
            handle = self.handle(group_id, group_id + "-p1", 1)
            damage(self.runs.config.runs_dir / (group_id + "-p2") / "report.json")
            for ref in (group_id, group_id + "-p1", group_id + "-p2"):
                with self.subTest(name, ref=ref):
                    err = self.refused([ref, handle, "--reason", "x"], [("run", "not-finished")])
                    self.assertIn("part 2 (%s-p2) has no readable report" % group_id, err)
                    self.assertNotIn("Traceback", err)

    def test_a_run_without_its_context(self):
        self.runs.run("demo-old", "finished", [self.mutant(1)], with_context=False)
        handle = self.handle("demo-old", "demo-old", 1)
        self.refused(["demo-old", handle, "--reason", "x"], [("run", "no-context"), (handle, "no-fingerprint")])
        # a context that is no object is no context either
        self.runs.run("demo-str", "finished", [self.mutant(1)], with_context=False)
        plan_file = self.runs.config.runs_dir / "demo-str" / "plan.json"
        store.write_json(plan_file, dict(store.read_json(plan_file), context="old"))
        handle = self.handle("demo-str", "demo-str", 1)
        self.refused(["demo-str", handle, "--reason", "x"], [("run", "no-context"), (handle, "no-fingerprint")])
        # a context without its profile, or without its project, names no registry: no-context
        for key in ("profile", "project"):
            with self.subTest(without=key):
                lacking = self.context()
                del lacking[key]
                run_id = "demo-no-" + key
                self.runs.run(run_id, "finished", [self.mutant(1)], lacking)
                self.refused([run_id, self.handle(run_id, run_id, 1), "--reason", "x"], [("run", "no-context")])
        # a group whose parts name different profiles: no-context, both named
        self.group("demo-two", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        other = str(self.repo / ".progon" / "other.toml")
        plan_file = self.runs.config.runs_dir / "demo-two-p2" / "plan.json"
        plan = store.read_json(plan_file)
        plan["context"]["profile"] = other
        store.write_json(plan_file, plan)
        err = self.refused(["demo-two", self.handle("demo-two", "demo-two-p1", 1), "--reason", "x"],
                           [("run", "no-context")])
        self.assertIn(other, err)
        self.assertIn(str(self.profile), err)

    def test_a_profile_that_is_gone_or_in_another_worktree(self):
        gone = self.repo / ".progon" / "gone.toml"
        self.runs.run("demo-gone", "finished", [self.mutant(1)], self.context(profile=str(gone)))
        handle = self.handle("demo-gone", "demo-gone", 1)
        err = self.refused(["demo-gone", handle, "--reason", "x"], [("profile", "no-profile")])
        self.assertIn(str(gone), err)
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "start"], check=True)
        worktree = self.runs.root / "beside"
        subprocess.run(git + ["worktree", "add", "-q", str(worktree)], check=True)
        (worktree / ".progon").mkdir(exist_ok=True)
        beside = worktree / ".progon" / "demo.toml"
        beside.write_text("schema = 1\n")
        self.runs.run("demo-beside", "finished", [self.mutant(1)], self.context(profile=str(beside)))
        handle = self.handle("demo-beside", "demo-beside", 1)
        err = self.refused(["demo-beside", handle, "--reason", "x"], [("profile", "outside-repository")])
        self.assertIn(str(beside), err)
        self.assertFalse((worktree / ".progon" / "accepted").exists())
        # the profile's accepted/ a link out of the repository: found by the write, refused as the profile's
        elsewhere = self.runs.root / "elsewhere"
        elsewhere.mkdir()
        (self.repo / "linked").mkdir()
        linked = self.repo / "linked" / "demo.toml"
        linked.write_text("schema = 1\n")
        os.symlink(elsewhere, self.repo / "linked" / "accepted")
        self.runs.run("demo-linked", "finished", [self.mutant(1)], self.context(profile=str(linked)))
        handle = self.handle("demo-linked", "demo-linked", 1)
        err = self.refused(["demo-linked", handle, "--reason", "x"], [("profile", "outside-repository")])
        [why] = [line for line in err.splitlines() if line.startswith("  profile: outside-repository: ")]
        self.assertIn(os.path.join("linked", "accepted"), why)  # the why names the link
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_project_of_the_stored_context_that_is_no_file_name(self):
        # INV-11: `<project>.json` from a run's plan.json must stay a file of accepted/ in this repository
        from progon import registry
        outside = self.runs.root / "outside"
        for number, project in enumerate(("../../escape", "../accepted2/x", str(outside / "abs"), "", ".", "..",
                                          "a/b")):
            run_id = "demo-bad%d" % number
            with self.subTest(project=project):
                self.add_run(run_id, [self.mutant(1)], project=project)
                handle = self.handle(run_id, run_id, 1)
                self.refused([run_id, handle, "--reason", "x"], [("run", "no-context")])
                self.refused([run_id, "--drop", handle], [("run", "no-context")])
                with self.assertRaises(registry.RegistryError):
                    registry.apply(self.profile, project, add=[self.seed], cwd=self.repo)
                self.assertEqual(self.registry.read_bytes(), self.before)
        self.assertFalse(outside.exists())
        found = sorted(str(p.relative_to(self.runs.root)) for p in self.runs.root.rglob("*.json")
                       if "home" not in p.relative_to(self.runs.root).parts)
        self.assertEqual(found, ["repo/.progon/accepted/demo.json"])  # no registry anywhere else
        # a NUL byte: no file name either
        self.add_run("demo-nul", [self.mutant(1)], project="a\0b")
        self.refused(["demo-nul", self.handle("demo-nul", "demo-nul", 1), "--reason", "x"], [("run", "no-context")])
        with self.assertRaises(registry.RegistryError):
            registry.apply(self.profile, "a\0b", add=[self.seed], cwd=self.repo)
        self.assertEqual(self.registry.read_bytes(), self.before)

    def test_a_registry_that_cannot_be_used_is_not_written_over(self):
        self.add_run("demo-a", [self.mutant(1)])
        handle = self.handle("demo-a", "demo-a", 1)
        for data in (b"{not json", json.dumps({"format": 2, "entries": []}).encode(), b"\xff\xfe"):
            with self.subTest(data=data):
                self.registry.write_bytes(data)
                self.before = data
                err = self.refused(["demo-a", handle, "--reason", "x"], [("registry", "registry-unusable")])
                self.assertIn(str(self.registry), err)


class AcceptProcessesTest(AcceptCase):
    """Row 31 (SC-003): N `progon accept` processes of different mutants, started together while the registry's
    directory is locked, all wait for the lock and then leave exactly N new entries in one whole file."""

    PROCESSES = 4

    def test_parallel_accepts_lose_no_entry(self):
        from tests.test_registry import blocked_on
        numbers = range(1, self.PROCESSES + 1)
        self.add_run("demo-p", [self.mutant(n) for n in numbers])
        handles = [self.handle("demo-p", "demo-p", n) for n in numbers]
        accepted = self.registry.parent
        lock = os.open(accepted, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(lambda: lock is None or os.close(lock))
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = str(Path(__file__).resolve().parents[1] / "bin" / "progon")
        processes = [subprocess.Popen([sys.executable, "-I", command, "accept", "demo-p", handle, "--reason",
                                       "equivalent"], cwd=self.repo, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT) for handle in handles]
        blocked_on(self, accepted, [p.pid for p in processes])
        self.assertEqual(self.registry.read_bytes(), self.before)  # nothing written while the lock is held
        os.close(lock)
        lock = None
        for process in processes:
            output = process.communicate(timeout=120)[0].decode()
            self.assertEqual(process.returncode, 0, output)
        expected = {"r" + self.digest(n).split(":")[1] for n in numbers} | {self.seed["id"]}
        self.assertEqual(sorted(e["id"] for e in self.entries()), sorted(expected))
        self.assertEqual(sorted(p.name for p in accepted.iterdir()), ["demo.json"])


class DropCase(AcceptCase):
    def entry_id(self, number):
        return "r" + self.digest(number).split(":")[1]

    def accepted(self, ref, run_id, *numbers):
        """Accept the mutants `numbers` of `run_id` by `ref`; the registry's bytes after are the ones kept."""
        handles = [self.handle(ref, run_id, n) for n in numbers]
        code, _, err = self.accept(ref, *handles, "--reason", "equivalent")
        self.assertEqual(code, 0, err)
        self.before = self.registry.read_bytes()
        return handles

    def ids(self):
        return {e["id"] for e in self.entries()}


class DropTest(DropCase):
    """Row 34: --drop by handle and by entry id drops exactly the entries named; a handle of another part of a
    finished group drops its entry."""

    def test_by_handle_and_by_id_exactly_the_named_entries(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2), self.mutant(3)])
        first, _, _ = self.accepted("demo-a", "demo-a", 1, 2, 3)
        code, out, err = self.accept("demo-a", "--drop", first, self.entry_id(2))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.ids(), {self.seed["id"], self.entry_id(3)})
        self.assertIn("dropped 2 entries", out)
        self.assertEqual(out.splitlines()[0].split()[-2:], [self.entry_id(1), self.entry_id(2)])  # each id a word
        self.assertIn(str(self.registry), out)
        self.assertIn("commit", out)
        # as accept: the registry's absolute path on a line of its own, and `git add` of that path to commit it
        self.assertIn("registry: %s" % self.registry, out.splitlines())
        self.assertTrue(out.splitlines()[-1].startswith("commit"), out)
        self.assertTrue(out.splitlines()[-1].endswith(" git add %s" % self.registry), out)

    def test_a_handle_of_another_part_of_a_finished_group(self):
        self.group("demo-g", [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
        [handle] = self.accepted("demo-g", "demo-g-p2", 2)
        code, _, err = self.accept("demo-g-p1", "--drop", handle)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.ids(), {self.seed["id"]})


class DropRefusalTest(DropCase):
    """Row 35: a refused argument refuses the whole --drop, each named with its code; the registry keeps its
    bytes."""

    def test_refused_arguments(self):
        no_place = self.mutant(8)
        del no_place["fingerprint"]
        self.add_run("demo-r", [self.mutant(1), self.mutant(2), self.mutant(3), self.mutant(4),
                            self.mutant(5, position={"line": 4}), no_place])
        h = {n: self.handle("demo-r", "demo-r", n) for n in (1, 2, 3, 4, 8)}
        self.accepted("demo-r", "demo-r", 1, 2)
        nowhere = "r" + "0" * 64
        cases = [
            ([h[1], h[1]], [(h[1], "repeated")]),
            ([h[1], self.entry_id(1)], [(h[1], "repeated"), (self.entry_id(1), "repeated")]),
            ([h[1], h[1], self.entry_id(1)], [(h[1], "repeated"), (self.entry_id(1), "repeated")]),
            ([self.entry_id(1), self.entry_id(1), h[1]], [(self.entry_id(1), "repeated"), (h[1], "repeated")]),
            (["abcdefabcdef", "abcdefabcdef"], [("abcdefabcdef", "repeated")]),
            (["abcdefabcdef"], [("abcdefabcdef", "unknown")]),
            ([nowhere], [(nowhere, "unknown")]),
            ([h[3]], [(h[3], "unknown")]),  # a mutant of the run that no entry accepts
            ([h[8]], [(h[8], "no-fingerprint")]),
            ([h[4]], [(h[4], "ambiguous")]),
            ([h[1], self.entry_id(2), "abcdefabcdef"], [("abcdefabcdef", "unknown")]),  # a mix: nothing dropped
        ]
        for targets, problems in cases:
            with self.subTest(targets=targets):
                err = self.refused(["demo-r", "--drop", *targets], problems)
                self.assertIn("nothing dropped", err)
        with self.subTest("every argument checked before the write: three unknown ones, each named"):
            # a survivor no entry accepts, an entry id the registry does not hold, a handle of no mutant
            self.refused(["demo-r", "--drop", h[3], nowhere, "abcdefabcdef"],
                         [(h[3], "unknown"), (nowhere, "unknown"), ("abcdefabcdef", "unknown")])
        with self.subTest("the why of a repeated argument names the other or the count"):
            err = self.refused(["demo-r", "--drop", h[1], self.entry_id(1)],
                               [(h[1], "repeated"), (self.entry_id(1), "repeated")])
            self.assertIn(self.entry_id(1), why_of(err, h[1]))  # the entry the handle names
            self.assertIn(h[1], why_of(err, self.entry_id(1)))  # the other argument that names it
            err = self.refused(["demo-r", "--drop", h[1], h[1]], [(h[1], "repeated")])
            self.assertIn("named 2 times", why_of(err, h[1]))
            self.refused(["demo-r", "--drop", h[1], "--bogus"], [])

    def test_a_run_or_group_that_is_not_finished(self):
        for status in ("running", "lost", "unknown"):
            with self.subTest(status):
                self.add_run("demo-" + status, [], status)
                self.refused(["demo-" + status, "--drop", self.seed["id"]], [("run", "not-finished")])
            group_id = "demo-g" + status
            self.group(group_id, [("finished", [self.mutant(1)]), (status, [self.mutant(2)])])
            for ref in (group_id, group_id + "-p1", group_id + "-p2"):
                with self.subTest(status=status, ref=ref):
                    err = self.refused([ref, "--drop", self.seed["id"]], [("run", "not-finished")])
                    self.assertIn("part 2 (%s-p2) is %s" % (group_id, status), err)
                    self.assertIn("nothing dropped", err)  # the header of every refused --drop

    def test_a_finished_run_or_part_without_a_readable_report(self):
        """A finished run, or part, whose report is missing or broken: `not-finished`, naming it, nothing dropped."""
        for name, damage in (("missing", lambda report: report.unlink()),
                             ("broken", lambda report: report.write_text("{broken"))):
            with self.subTest(name):
                run_dir = self.add_run("demo-r" + name, [self.mutant(1)])
                damage(run_dir / "report.json")
                err = self.refused([run_dir.name, "--drop", self.seed["id"]], [("run", "not-finished")])
                self.assertIn("%s has no readable report" % run_dir.name, err)
                self.assertIn("nothing dropped", err)
                self.assertNotIn("Traceback", err)
            group_id = "demo-g" + name
            self.group(group_id, [("finished", [self.mutant(1)]), ("finished", [self.mutant(2)])])
            damage(self.runs.config.runs_dir / (group_id + "-p2") / "report.json")
            for ref in (group_id, group_id + "-p1", group_id + "-p2"):
                with self.subTest(name, ref=ref):
                    err = self.refused([ref, "--drop", self.seed["id"]], [("run", "not-finished")])
                    self.assertIn("part 2 (%s-p2) has no readable report" % group_id, err)
                    self.assertNotIn("Traceback", err)

    def test_a_profile_in_another_worktree(self):
        git = ["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "start"], check=True)
        worktree = self.runs.root / "beside"
        subprocess.run(git + ["worktree", "add", "-q", str(worktree)], check=True)
        (worktree / ".progon").mkdir(exist_ok=True)
        beside = worktree / ".progon" / "demo.toml"
        beside.write_text("schema = 1\n")
        self.runs.run("demo-beside", "finished", [self.mutant(1)], self.context(profile=str(beside)))
        handle = self.handle("demo-beside", "demo-beside", 1)
        self.refused(["demo-beside", "--drop", handle], [("profile", "outside-repository")])
        self.assertFalse((worktree / ".progon" / "accepted").exists())

    def test_a_registry_that_cannot_be_used(self):
        self.add_run("demo-a", [self.mutant(1)])
        for data in (b"{not json", json.dumps({"format": 2, "entries": []}).encode()):
            with self.subTest(data=data):
                self.registry.write_bytes(data)
                self.before = data
                self.refused(["demo-a", "--drop", self.seed["id"]], [("registry", "registry-unusable")])


class UnderTheLockTest(DropCase):
    """Refusals the registry finds under its lock, after the command checked its arguments: another process wrote
    first. Each refused argument is named with the code it would have had before the write; nothing of this command
    is written."""

    def another_first(self, **change):
        """registry.apply whose call is preceded by another writer's: `change(add, drop)` gives that writer's
        (add, drop). The registry's bytes after the other writer are kept in self.before."""
        from progon import registry
        real = registry.apply

        def apply(profile, project, add=(), drop=(), cwd=None, owned=False):
            other_add, other_drop = change["change"](list(add), list(drop))
            real(profile, project, add=other_add, drop=other_drop, cwd=cwd, owned=owned)
            self.before = self.registry.read_bytes()
            return real(profile, project, add=add, drop=drop, cwd=cwd, owned=owned)
        return mock.patch.object(registry, "apply", apply)

    def test_an_accept_of_the_same_mutants_with_another_reason(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2), self.mutant(3)])
        first, second, third = (self.handle("demo-a", "demo-a", n) for n in (1, 2, 3))
        other = lambda add, drop: ([dict(e, reason="another reason") for e in add[:2]], [])  # noqa: E731
        with self.another_first(change=other):
            err = self.refused(["demo-a", first, second, third, "--reason", "equivalent"],
                               [(first, "other-reason"), (second, "other-reason")])
        self.assertIn("another reason", err)
        reasons = {e["id"]: e["reason"] for e in self.entries()}
        self.assertNotIn(self.entry_id(3), reasons)  # the third was not refused, and not written either
        self.assertEqual(reasons[self.entry_id(1)], "another reason")
        self.assertNotIn("nothing dropped", err)  # an accept refused under the lock, not a --drop

    def test_a_drop_of_an_entry_another_process_dropped(self):
        self.add_run("demo-a", [self.mutant(1), self.mutant(2)])
        first, _ = self.accepted("demo-a", "demo-a", 1, 2)
        with self.another_first(change=lambda add, drop: ([], drop[:1])):
            err = self.refused(["demo-a", "--drop", first, self.entry_id(2)], [(first, "unknown")])
        self.assertEqual(self.ids(), {self.seed["id"], self.entry_id(2)})  # the id of the second is still there
        self.assertIn("nothing dropped", err)  # the header of every refused --drop, under the lock too

    def test_a_registry_made_unusable_before_the_lock_is_named_with_its_code(self):
        from progon import registry
        self.add_run("demo-a", [self.mutant(1)])
        handle = self.handle("demo-a", "demo-a", 1)
        real = registry.apply

        def apply(*args, **kwargs):
            self.registry.write_bytes(b"{broken")
            self.before = b"{broken"
            return real(*args, **kwargs)
        with mock.patch.object(registry, "apply", apply):
            self.refused(["demo-a", handle, "--reason", "x"], [("registry", "registry-unusable")])
        # a --drop the same way: named with its code, under the header of a refused --drop
        self.registry.write_bytes(registry.dump([self.seed]))
        with mock.patch.object(registry, "apply", apply):
            err = self.refused(["demo-a", "--drop", self.seed["id"]], [("registry", "registry-unusable")])
        self.assertIn("nothing dropped", err)
        # the registry replaced after it was read, by something without its lock: registry-changed
        self.registry.write_bytes(registry.dump([self.seed]))
        real_fsync = os.fsync

        def fsync_then_replace(fd):
            real_fsync(fd)
            if [p for p in self.registry.parent.iterdir() if p.name.endswith(".tmp")]:  # the write's own file
                other = self.registry.parent / "other.json"
                other.write_bytes(b"checked out\n")
                os.rename(other, self.registry)
                self.before = b"checked out\n"
        with mock.patch("progon.registry.os.fsync", side_effect=fsync_then_replace):
            self.refused(["demo-a", handle, "--reason", "x"], [("registry", "registry-changed")])
        self.assertEqual(sorted(p.name for p in self.registry.parent.iterdir()), ["demo.json"])


class DropProcessesTest(DropCase):
    """Row 36 (SC-003): with {a, b, c} in the registry, processes started together while its directory is locked drop
    a (by handle) and b (by id) and accept d and e: exactly {c, d, e} is left."""

    def test_parallel_drops_and_accepts_lose_no_entry_and_bring_none_back(self):
        from tests.test_registry import blocked_on
        self.add_run("demo-p", [self.mutant(n) for n in (1, 2, 3, 4)])
        a, _ = self.accepted("demo-p", "demo-p", 1, 2)  # c is the seed
        d, e = self.handle("demo-p", "demo-p", 3), self.handle("demo-p", "demo-p", 4)
        accepted = self.registry.parent
        lock = os.open(accepted, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(lambda: lock is None or os.close(lock))
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = [sys.executable, "-I", str(Path(__file__).resolve().parents[1] / "bin" / "progon"), "accept",
                   "demo-p"]
        processes = [subprocess.Popen(command + arguments, cwd=self.repo, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT)
                     for arguments in (["--drop", a], ["--drop", self.entry_id(2)], [d, "--reason", "equivalent"],
                                       [e, "--reason", "equivalent"])]
        blocked_on(self, accepted, [p.pid for p in processes])
        self.assertEqual(self.registry.read_bytes(), self.before)  # nothing written while the lock is held
        os.close(lock)
        lock = None
        for process in processes:
            output = process.communicate(timeout=120)[0].decode()
            self.assertEqual(process.returncode, 0, output)
        self.assertEqual(self.ids(), {self.seed["id"], self.entry_id(3), self.entry_id(4)})
        self.assertEqual(sorted(p.name for p in accepted.iterdir()), ["demo.json"])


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


# A client in a process of its own: `progon demo unit --background <narrowing>` through the real preparation, the VM
# side replaced; prints, after its own lines, the exit code and the prepared run's directory. ASCII only: the locale under test may be one.
NARROWED_CLIENT = r"""
import sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
from progon.cli import main
from tests.prepared_runner import runner_in
started = []
with runner_in(Path(sys.argv[2])), mock.patch("progon.cli.auto_update", return_value=None), \
        mock.patch("progon.server.local_transport", return_value=object()), \
        mock.patch("progon.orchestrate.start_background", side_effect=lambda config, run_dir: started.append(run_dir)):
    code = main(["demo", "unit", "--profile", sys.argv[3], "--background", "--"] + [
        token.encode("ascii").decode("unicode_escape") for token in sys.argv[4:]])
print(code)
print(started[0] if started else "")
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("sh"), "git and sh are needed")
class NarrowingThroughTheCommandLineTest(unittest.TestCase):
    """What a prepare step finds in $PROGON_NARROWING of a run started as typed (profiles.md, "Narrowing in prepare
    steps"): the arguments the adapter took, one per line, UTF-8; nothing without narrowing."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.env = dict(os.environ, PROGON_CONFIG=str(self.root / "none.toml"), PROGON_HOME=str(self.root / "home"),
                        PROGON_OWNER="agent", PROGON_VM_HOSTS="tester@vm.invalid", PROGON_VM_ROOT="/srv/progon",
                        PROGON_NO_AUTO_UPDATE="1")
        repo = self.root / "repo"
        (repo / "billing").mkdir(parents=True)
        (repo / "go.mod").write_text("module example.com/demo\n")
        (repo / "billing" / "billing.go").write_text("package billing\n")
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        self.profile = self.root / "demo.toml"
        self.profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                                '[kind.unit]\nprepare = [%s]\n' % OBSERVE_STEP)

    def prepared_in_a_process(self, tokens, **env):
        """The run prepared by a client process with `env` on top; (exit code, run directory or None)."""
        client = Path(__file__).resolve().parent.parent
        escaped = [token.encode("unicode_escape").decode("ascii") for token in tokens]
        done = subprocess.run([sys.executable, "-c", NARROWED_CLIENT, str(client), str(self.root / "layout"), str(self.profile)] + escaped, capture_output=True, timeout=HANG_GUARD_SECONDS,
                              env=dict(self.env, **env))
        lines = done.stdout.decode("ascii", "replace").splitlines()[-2:]  # after the client's own lines
        self.assertEqual((done.returncode, len(lines)), (0, 2), done.stderr.decode(errors="replace"))
        self.stderr = done.stderr.decode(errors="replace")
        return int(lines[0]), (Path(lines[1]) if lines[1] else None)

    def test_a_client_in_a_locale_that_is_not_utf8_writes_utf8(self):
        tokens = ["./billing/...", "-run=TestПлатёж|café"]
        code, run_dir = self.prepared_in_a_process(tokens, LC_ALL="C", LANG="C", PYTHONUTF8="0",
                                                   PYTHONCOERCECLOCALE="0")
        self.assertEqual((code, run_dir is not None), (0, True), self.stderr)
        self.assertEqual(seen_in_prepare(run_dir, self.root / "layout", env=self.env),
                         "./billing/...\n-run=TestПлатёж|café\n".encode("utf-8"))

    def prepared_in_the_background(self, *args):
        """`progon demo unit --background <args>` in this process through the real preparation; the run directory."""
        started = []
        with mock.patch.dict(os.environ, self.env), runner_in(self.root / "layout"), \
                mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()), \
                mock.patch("progon.server.SshTransport", side_effect=AssertionError("no VM may be contacted")), \
                mock.patch("progon.orchestrate.start_background",
                           side_effect=lambda config, run_dir: started.append(run_dir)), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = main(["demo", "unit", "--profile", str(self.profile), "--background", *args])
        self.assertEqual((code, len(started)), (0, 1), err.getvalue())
        return started[0]

    def test_the_arguments_as_typed_before_and_after_the_double_dash(self):
        run_dir = self.prepared_in_the_background("./billing/...", "--", "-run=TestBilling")
        self.assertEqual(seen_in_prepare(run_dir, self.root / "layout", env=self.env),
                         b"./billing/...\n-run=TestBilling\n")

    def test_without_narrowing_nothing_not_the_profile_s_default(self):
        self.profile.write_text(self.profile.read_text() + '[kind.unit.selection]\ndefault = ["./billing/..."]\n')
        run_dir = self.prepared_in_the_background()
        self.assertEqual(seen_in_prepare(run_dir, self.root / "layout", env=self.env), b"")

    def test_a_refused_argument_ends_run_and_check_before_the_run_and_is_never_shown(self):
        # a line break would split an argument of the file; bytes of argv the locale could not decode reach Python as
        # lone surrogates (`café` in Latin-1: caf\udce9). The argument may be anywhere, and may hold a secret.
        secret = "s3cr3t-value"
        prepared = []
        with mock.patch.dict(os.environ, self.env), mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()), \
                mock.patch("progon.server.SshTransport", side_effect=AssertionError("no VM may be contacted")), \
                mock.patch("progon.orchestrate.prepare", side_effect=lambda *a, **k: prepared.append(a) or 1 / 0):
            def main_(command, *tokens):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(command + ["demo", "unit", "--profile", str(self.profile), "--", *tokens])
                return code, out.getvalue() + err.getvalue()
            for command in (["check"], []):
                for refused in ("-run=X\n" + secret, "./a\r" + secret, "caf\udce9" + secret):
                    with self.subTest(command=command, refused=refused):
                        code, output = main_(command, "./billing/...", refused)
                        self.assertEqual((code, prepared), (EXIT_USAGE, []))
                        self.assertNotIn(secret, output)
            # the same profile and environment with valid arguments: check passes, a run reaches its preparation
            self.assertEqual(main_(["check"], "./billing/...", "-run=TestBilling")[0], 0)
            self.assertEqual((main_([], "./billing/...", "-run=TestBilling")[0], len(prepared)), (EXIT_INFRASTRUCTURE, 1))


IMAGE_PROFILE = """\
schema = 1
root = ".."
[defaults]
adapter = "go"
cpu = 1
memory_mib = 1024
timeout_seconds = 900
test_timeout_seconds = 300
[kind.unit]
%s
"""


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class ImageDescriptionRefusalTest(unittest.TestCase):
    """Every refusal of the local list, by `progon check` and by the start of a run, before any VM
    is asked: exit 64, the code, the rule (or the profile key) and the hint, no transport made."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        (self.repo / "go.mod").write_text("module example.com/demo\n")
        self.profile = self.repo / ".progon" / "demo.toml"
        self.profile.parent.mkdir()
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "none.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_OWNER": "agent", "PROGON_VM_HOSTS": "tester@vm.invalid", "PROGON_VM_ROOT": "/srv/progon"})
        environment.start()
        self.addCleanup(environment.stop)

    def folder(self, name, dockerfile="FROM alpine:3.20\n"):
        folder = self.profile.parent / "images" / name
        folder.mkdir(parents=True, exist_ok=True)
        if dockerfile is not None:
            (folder / "Dockerfile").write_text(dockerfile)
        return folder

    def outcome(self, *command):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("progon.server.SshTransport") as ssh, mock.patch("progon.server.local_transport") as local, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*command, "--profile", str(self.profile)])
        self.assertEqual((ssh.call_count, local.call_count), (0, 0))  # no VM was asked
        return code, out.getvalue() + err.getvalue()

    def assertRefused(self, fragments):
        for command in (("check", "demo", "unit"), ("demo", "unit")):
            with self.subTest(command=command):
                code, text = self.outcome(*command)
                self.assertEqual(code, EXIT_USAGE, text)
                for fragment in fragments:
                    self.assertIn(fragment, text)

    def assertFolderRefused(self, rule, place):
        self.assertRefused(["image_build_invalid", "rule %s" % rule, place, "Building the runner image"])

    def kind(self, keys):
        self.profile.write_text(IMAGE_PROFILE % keys)

    def test_a_valid_description_passes_check(self):
        self.kind('image_build = "ci"')
        self.folder("ci", "FROM progon.local/base\n")
        self.folder("base")
        code, text = self.outcome("check", "demo", "unit")
        self.assertEqual(code, 0, text)
        self.assertIn("image_build ci: 2 folders, tree sha256:", text)

    def test_the_profile_keys(self):
        self.folder("ci")
        for keys, key in (('image_build = "Bad"', "kind.unit.image_build"),
                          ('image = "alpine:3.20"\nimage_build = "ci"', "kind.unit.image_build"),
                          ('image_build = "ci"\nimage_setup = ["true"]', "kind.unit.image_setup"),
                          ('image_build = "ci"\nprepare_image = false', "kind.unit.prepare_image"),
                          ('image_build = "ci"\nimage_build_timeout_seconds = 59', "image_build_timeout_seconds"),
                          ('image_build = "ci"\nimage_build_timeout_seconds = 86401', "image_build_timeout_seconds"),
                          ('image = "alpine:3.20"\nimage_build_timeout_seconds = 600', "image_build_timeout_seconds")):
            with self.subTest(keys=keys):
                self.kind(keys)
                self.assertRefused(["configuration error", key])

    def test_no_folder_and_no_dockerfile(self):
        self.kind('image_build = "ci"')
        self.assertFolderRefused("folder_missing", "ci")
        self.folder("ci", dockerfile=None)
        (self.profile.parent / "images" / "ci" / "README").write_text("r")
        self.assertFolderRefused("dockerfile_missing", "Dockerfile")

    def test_a_folder_outside_a_git_working_tree(self):
        outside = self.root / "plain" / ".progon"
        outside.mkdir(parents=True)
        self.profile = outside / "demo.toml"
        self.kind('image_build = "ci"')
        self.folder("ci")
        self.assertFolderRefused("not_in_git", "ci")

    def test_the_references_to_neighbour_folders(self):
        self.kind('image_build = "ci"')
        # the place: the folder whose Dockerfile names the reference, and its line
        for dockerfile, rule, place in (("FROM progon.local/absent\n", "folder_missing",
                                         "image folder ci: Dockerfile line 1"),
                                        ("FROM progon.local/base:1\n", "local_reference",
                                         "image folder ci: Dockerfile line 1"),
                                        ("ARG L=progon.local/base\nFROM $L\n", "local_reference_variable",
                                         "image folder ci: Dockerfile line 2")):
            with self.subTest(rule=rule):
                self.folder("ci", dockerfile)
                self.assertFolderRefused(rule, place)

    def test_a_chain_that_reaches_a_folder_again(self):
        self.kind('image_build = "ci"')
        self.folder("ci", "FROM progon.local/base\n")
        self.folder("base", "FROM progon.local/ci\n")
        self.assertFolderRefused("chain_cycle", "image folder ci: ci -> base -> ci")

    def test_a_chain_deeper_than_eight_folders(self):
        self.kind('image_build = "f0"')
        for index in range(8):
            self.folder("f%d" % index, "FROM progon.local/f%d\n" % (index + 1))
        self.folder("f8")
        self.assertFolderRefused("chain_depth", "image folder f0: f0 -> f1")
        self.folder("f7")  # eight folders: the deepest chain there may be
        code, text = self.outcome("check", "demo", "unit")
        self.assertEqual(code, 0, text)

    def test_a_dockerfile_the_parser_refuses(self):
        self.kind('image_build = "ci"')
        # the place is the folder and `Dockerfile line N`, or `Dockerfile` alone for a refusal of no one line
        for dockerfile, rule, place in (("RUN true\n", "dockerfile_syntax", "image folder ci: Dockerfile line 1: "),
                                        ("ARG A=1\n", "dockerfile_syntax", "image folder ci: Dockerfile: "),
                                        ("FROM --platform=linux/arm64 alpine\n", "platform",
                                         "image folder ci: Dockerfile line 1: "),
                                        ("FROM alpine\nCOPY --from=3 /a /b\n", "stage_index",
                                         "image folder ci: Dockerfile line 2: "),
                                        ("ARG BASE\nFROM $BASE\n", "arg_without_default",
                                         "image folder ci: Dockerfile line ")):
            with self.subTest(rule=rule):
                self.folder("ci", dockerfile)
                self.assertFolderRefused(rule, place)

    def test_the_content_of_a_folder(self):
        self.kind('image_build = "ci"')
        os.symlink("Dockerfile", self.folder("ci") / "link")
        self.assertFolderRefused("link", "link")

class ShowBuildLogTest(unittest.TestCase):
    """`progon show <run> --build-log` for each way the image stage can end: a log when there was one, the key when
    nothing was built, and what is known when the log did not arrive."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)

    def run_with(self, stage, logs=(), files=None):
        run_dir = finished_run(self.config, "demo-unit-1", "unit", 0, [], 5, "vm1")
        report = model.read_report(run_dir / "report.json")
        if stage is not None:
            report["meta"]["image_build"] = model.new_image_build("ci", stage,
                                                                  [dict({"error": None}, **l) for l in logs])
        model.write_report(run_dir / "report.json", report)
        for folder, data in (files or {}).items():
            (run_dir / "image").mkdir(exist_ok=True)
            (run_dir / "image" / (folder + ".log")).write_bytes(data)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_show(self.config, ["demo-unit-1", "--build-log"]), 0)
        return out.getvalue()

    def image(self, result, folder="ci"):
        return {"folder": folder, "key": "k" * 64, "result": result, "seconds": 3, "registry_checked": True}

    def test_a_built_image_prints_its_log(self):
        out = self.run_with({"state": "succeeded", "images": [self.image("built")]},
                            [{"folder": "ci", "size": 12, "kept": 12, "complete": True}], {"ci": b"#1 RUN make\nok\n"})
        self.assertIn("#1 RUN make", out)
        self.assertIn("k" * 64, out)

    def test_a_previously_saved_build_log_is_marked_not_on_disk_when_missing(self):
        out = self.run_with({"state": "succeeded", "images": [self.image("built")]},
                            [{"folder": "ci", "size": 12, "kept": 12, "complete": True}])
        self.assertIn("ci.log (not on disk)", out)

    def test_a_failed_build_keeps_its_diagnostic_tail_after_its_partial_log_is_gone(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {
            "folder": "ci", "step": 2, "tail": ["make: Error 2"]}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 64, "kept": 14, "complete": True}])
        self.assertIn("ci.log (not on disk)", out)
        self.assertIn("14 of 64 bytes", out)
        self.assertIn("make: Error 2", out)

    def test_present_and_waited_say_no_build_ran_and_name_the_key(self):
        for result in ("present", "waited"):
            with self.subTest(result=result):
                shutil.rmtree(self.config.runs_dir / "demo-unit-1", ignore_errors=True)
                out = self.run_with({"state": "succeeded", "images": [self.image(result)]})
                self.assertIn("no build in this run", out)
                self.assertIn("k" * 64, out)
                self.assertNotIn("==", out)  # no log printed, empty or not

    def test_a_failed_timed_out_or_cancelled_build_prints_the_partial_log(self):
        for code in ("image_build_failed", "image_build_timeout", "image_grant_closed"):
            with self.subTest(code=code):
                shutil.rmtree(self.config.runs_dir / "demo-unit-1", ignore_errors=True)
                stage = {"state": "failed", "error": {"code": code, "details": {"folder": "ci", "step": 2,
                                                                               "mode": "build"}}}
                out = self.run_with(stage, [{"folder": "ci", "size": 8, "kept": 8, "complete": True}],
                                    {"ci": b"#2 RUN x\n"})
                self.assertIn("#2 RUN x", out)
                self.assertIn(code, out)

    def test_a_wait_that_timed_out_prints_what_came_or_that_no_step_had_begun(self):
        stage = {"state": "failed", "error": {"code": "image_build_timeout", "details": {"folder": "ci",
                                                                                        "mode": "wait"}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 0, "kept": 0, "complete": True}], {"ci": b""})
        self.assertIn("had not started its steps", out)
        shutil.rmtree(self.config.runs_dir / "demo-unit-1")
        out = self.run_with(stage, [{"folder": "ci", "size": 9, "kept": 9, "complete": True}], {"ci": b"#1 FROM x\n"})
        self.assertIn("#1 FROM x", out)

    def test_a_refusal_before_the_first_step_prints_the_resolution_log(self):
        stage = {"state": "failed", "error": {"code": "image_base_not_found", "details": {"folder": "ci"}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 20, "kept": 20, "complete": True}],
                            {"ci": b"resolving golang:9.9\n"})
        self.assertIn("resolving golang:9.9", out)

    def test_a_log_that_did_not_arrive_gives_the_code_and_the_tail(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {
            "folder": "ci", "step": 4, "tail": ["make: *** [all] Error 2"]}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 50, "kept": 0, "complete": True, "error": "lost"}])
        self.assertIn("image_build_failed", out)
        self.assertIn("make: *** [all] Error 2", out)
        self.assertIn("did not arrive", out)

    def test_a_run_without_the_stage_says_so(self):
        out = self.run_with(None)
        self.assertIn("no image stage", out)
        self.assertTrue(out.startswith("run demo-unit-1 has no image stage"), out)

    def fresh(self):
        shutil.rmtree(self.config.runs_dir / "demo-unit-1", ignore_errors=True)

    def test_an_empty_log_is_said_empty_unless_the_failed_build_had_not_started_its_steps(self):
        empty = [{"folder": "ci", "size": 0, "kept": 0, "complete": True}]
        for name, stage, after in (
                ("built", {"state": "succeeded", "images": [self.image("built")]}, "(the log is empty)"),
                ("failed at a step", {"state": "failed", "error": {"code": "image_build_failed", "details": {
                    "folder": "ci", "step": 2, "mode": "build"}}}, "(the log is empty)"),
                ("refused before its steps", {"state": "failed", "error": {"code": "image_base_not_found",
                                                                           "details": {"folder": "ci"}}},
                 "(the build had not started its steps)")):
            with self.subTest(name):
                self.fresh()
                lines = self.run_with(stage, empty, {"ci": b""}).splitlines()
                heading = next(i for i, line in enumerate(lines) if line.startswith("== image ci: "))
                self.assertEqual(lines[heading + 1:], [after])

    def test_the_folder_a_failure_names_or_else_the_final_one_is_not_built(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {"folder": "base"}}}
        out = self.run_with(stage, [{"folder": "base", "size": 4, "kept": 4, "complete": True}], {"base": b"#1 x"})
        self.assertIn("== image base: not built (image_build_failed) ==", out.splitlines())
        self.fresh()
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 4, "kept": 4, "complete": True}], {"ci": b"#1 x"})
        self.assertIn("== image ci: not built (image_build_failed) ==", out.splitlines())
        self.assertNotIn("result not reported", out)

    def test_every_folder_of_a_failed_stage_is_listed_also_without_its_log(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {
            "folder": "ci", "step": 4, "tail": ["make: Error 2"]}}}
        out = self.run_with(stage, [{"folder": "base", "size": 50, "kept": 0, "complete": True, "error": "lost"}])
        self.assertEqual(out.splitlines(),
                         ["image base: result not reported (the stage failed); the full build log did not arrive",
                          "image ci: not built (image_build_failed); the full build log did not arrive",
                          "  | make: Error 2"])

    def test_present_and_waited_each_say_which_and_every_folder_follows(self):
        out = self.run_with({"state": "succeeded", "images": [self.image("present", "base"), self.image("waited")]})
        self.assertEqual(out.splitlines(),
                         ["image base: no build in this run (the VM had the image), key " + "k" * 64,
                          "image ci: no build in this run (another run on the VM built it), key " + "k" * 64])

    def test_a_log_that_is_not_utf_8_is_shown(self):
        out = self.run_with({"state": "succeeded", "images": [self.image("built")]},
                            [{"folder": "ci", "size": 12, "kept": 12, "complete": True}], {"ci": b"#1 RUN x\n\xff\xfe\n"})
        self.assertIn("#1 RUN x", out.splitlines())
        self.assertIn("�", out)

    def test_a_log_kept_in_part_says_so_in_its_heading(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "details": {"folder": "ci", "step": 2}}}
        out = self.run_with(stage, [{"folder": "ci", "size": 64, "kept": 14, "complete": True}],
                            {"ci": b"#2 RUN make\nx\n"})
        self.assertIn("== image ci: not built (image_build_failed), log incomplete (14 of 64 bytes) ==",
                      out.splitlines())

    def test_the_build_log_is_text_only_and_json_is_refused(self):
        self.run_with({"state": "succeeded", "images": [self.image("built")]},
                      [{"folder": "ci", "size": 3, "kept": 3, "complete": True}], {"ci": b"ok\n"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(UsageError) as caught:
            cmd_show(self.config, ["demo-unit-1", "--build-log", "--json"])
        self.assertIn("text only", str(caught.exception))
        self.assertEqual(out.getvalue(), "")  # nothing printed before the refusal

    def test_a_child_that_failed_does_not_label_the_parent_it_was_built_on(self):
        # a failed stage's outcome names no image: the parent built, the child failed, both with a log
        stage = {"state": "failed", "error": {"code": "image_build_failed", "message": "step 4 exited 2",
                                              "details": {"folder": "ci", "step": 4, "tail": ["make: Error 2"]}}}
        logs = [{"folder": "base", "size": 10, "kept": 10, "complete": True},
                {"folder": "ci", "size": 9, "kept": 9, "complete": True}]
        out = self.run_with(stage, logs, {"base": b"#5 DONE 1s\n", "ci": b"#4 ERROR\n"})
        self.assertIn("== image base: result not reported (the stage failed) ==", out)
        self.assertIn("== image ci: not built (image_build_failed) ==", out)
        self.assertNotIn("image base: not built", out)
        from progon.summary import summary_lines
        report = model.read_report(self.config.runs_dir / "demo-unit-1" / "report.json")
        lines = [l for l in summary_lines(report)[0] if l.startswith("image ")]
        self.assertEqual(lines, ["image ci: image_build_failed at step 4, the last lines of its build:"])
        meta = report["meta"]["image_build"]
        self.assertEqual((meta["error"]["folder"], meta["images"]), ("ci", []))


if __name__ == "__main__":
    unittest.main()
