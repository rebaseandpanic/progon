"""The run cache's retention: what of <home>/runs and <home>/groups goes, what stays, and when a pass runs."""

import contextlib
import fcntl
import io
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, model, retention, store
from progon.config import Config, load_config
from progon.errors import EXIT_INFRASTRUCTURE, ProgonError, UsageError

DAY = 86400
NOW = time.time()  # the runs' times count back from here; a forced pass reads the clock itself
RAW = ("results", "server", "run.json", "src")
COMPACT = ("plan.json", "state.json", "report.json", "summary.txt")


def make_config(home, keep_days=14, keep_results_days=2):
    return Config([], None, None, "owner", Path(home), [], None, "environment", keep_days=keep_days,
                  keep_results_days=keep_results_days)


def dead_pid():
    process = subprocess.Popen(["true"])
    process.wait()
    return process.pid


class Cache:
    """Runs and groups written as progon leaves them, ended a given number of days before NOW."""

    def __init__(self, config):
        self.config = config
        config.runs_dir.mkdir(parents=True)
        config.groups_dir.mkdir(parents=True)

    def run(self, run_id, days_ago, project="demo", kind="unit", state=None, group=None, raw=True, files_meta=None):
        run_dir = self.config.runs_dir / run_id
        run_dir.mkdir()
        plan = {"run_id": run_id, "project": project, "kind": kind, "adapter": "go"}
        if group:
            plan["group"] = {"id": group, "part": 1, "parts": 2}
        store.write_json(run_dir / "plan.json", plan)
        os.utime(run_dir / "plan.json", (NOW - days_ago * DAY, NOW - days_ago * DAY))
        if state is None:
            state = {"status": "finished", "exit": 1, "finished": NOW - days_ago * DAY}
        store.write_json(run_dir / "state.json", state)
        report = model.new_report({"run_id": run_id, "project": project, "kind": kind})
        if files_meta is not None:
            report["meta"]["files"] = files_meta
        model.write_report(run_dir / "report.json", report)
        (run_dir / "summary.txt").write_text("summary\n")
        if raw:
            (run_dir / "results" / "go").mkdir(parents=True)
            (run_dir / "results" / "go" / "stream.log").write_text("x" * 4096)
            (run_dir / "server").mkdir()
            (run_dir / "server" / "calls.log").write_text("acquire\n")
            (run_dir / "run.json").write_text("{}")
            (run_dir / "src").mkdir()
            (run_dir / "src" / "main.go").write_text("package main\n")
        return run_dir

    def group(self, group_id, parts, project="demo", kind="mutation"):
        group_dir = self.config.groups_dir / group_id
        group_dir.mkdir()
        store.write_json(group_dir / "group.json", {
            "group_id": group_id, "project": project, "kind": kind, "adapter": "go",
            "parts": [{"part": n, "run_id": run_id, "selection_text": ""} for n, run_id in enumerate(parts, 1)],
            "created": NOW - 30 * DAY})
        os.utime(group_dir, (NOW - 30 * DAY, NOW - 30 * DAY))
        return group_dir


class RetentionCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.config = make_config(self.root / "home")
        self.cache = Cache(self.config)

    def clean(self, **kwargs):
        return retention.run(self.config, now=NOW, **kwargs)

    def names(self, directory):
        return sorted(p.name for p in directory.iterdir())


class TiersTest(RetentionCase):
    def test_raw_results_go_after_keep_results_days_and_whole_runs_after_keep_days(self):
        # the five newest of the kind stay whatever their age: other kinds fill them here
        for n in range(5):
            self.cache.run("fresh-%d" % n, 0.1 * n, kind="other")
        recent = self.cache.run("recent", 1)
        aged = self.cache.run("aged", 3, kind="other")
        old = self.cache.run("old", 15, kind="other")
        result = self.clean()
        self.assertEqual(self.names(recent), sorted(COMPACT + RAW))
        self.assertEqual(self.names(aged), sorted(COMPACT))
        self.assertFalse(old.exists())
        self.assertEqual((result.runs, result.groups, result.raw), (1, 0, 1))
        self.assertGreater(result.bytes, 4096)

    def test_the_project_files_a_green_run_kept_stay_when_its_raw_results_go(self):
        run_dir = self.cache.run("green", 3, files_meta=None)
        target = run_dir / "results" / "go" / "files"
        target.mkdir()
        (target / "coverage.out").write_text("mode: set\n")
        report = model.read_report(run_dir / "report.json")
        report["meta"]["files"] = {"total": 1, "dir": str(target)}
        model.write_report(run_dir / "report.json", report)
        self.clean()
        self.assertEqual((target / "coverage.out").read_text(), "mode: set\n")
        self.assertEqual(self.names(run_dir / "results"), ["go"])
        self.assertEqual(self.names(run_dir / "results" / "go"), ["files"])
        self.assertFalse((run_dir / "server").exists())

    def test_the_newest_five_of_each_project_and_kind_stay_whatever_their_age(self):
        for n in range(7):
            self.cache.run("unit-%d" % n, 20 + n)
        self.cache.run("other-kind", 40, kind="integ")
        self.cache.run("other-project", 40, project="api")
        self.clean()
        self.assertEqual(self.names(self.config.runs_dir),
                         ["other-kind", "other-project", "unit-0", "unit-1", "unit-2", "unit-3", "unit-4"])

    def test_dry_run_counts_what_a_pass_removes_and_removes_nothing(self):
        for n in range(6):
            self.cache.run("unit-%d" % n, 20 + n)
        before = sorted(str(p) for p in self.root.rglob("*"))
        dry = self.clean(dry_run=True)
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), before)
        real = self.clean()
        self.assertEqual((dry.runs, dry.raw, dry.bytes), (real.runs, real.raw, real.bytes))
        self.assertEqual((real.runs, real.raw), (1, 5))

    def test_a_directory_left_by_a_run_never_prepared_goes_by_its_own_age(self):
        young = self.config.runs_dir / "being-made"
        (young / "src").mkdir(parents=True)
        old = self.config.runs_dir / "died-making"
        (old / "src").mkdir(parents=True)
        os.utime(old, (NOW - 20 * DAY, NOW - 20 * DAY))
        os.utime(young, (NOW - 60, NOW - 60))
        self.clean()
        self.assertEqual(self.names(self.config.runs_dir), ["being-made"])
        self.assertTrue((young / "src").is_dir())


class LiveRunsTest(RetentionCase):
    def running(self, **fields):
        return dict({"status": "running", "pid": os.getpid()}, **fields)

    def test_a_run_whose_supervisor_is_alive_or_unidentified_stays_and_a_lost_one_goes(self):
        alive = self.cache.run("alive", 30, state=self.running(pid_identity=store.process_identity(os.getpid())))
        unidentified = self.cache.run("unidentified", 30, state=self.running())
        lost = self.cache.run("lost", 30, state={"status": "running", "pid": dead_pid(), "pid_identity": "proc:x:1"})
        os.utime(lost / "state.json", (NOW - 30 * DAY, NOW - 30 * DAY))
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        self.clean()
        self.assertEqual(self.names(alive), sorted(COMPACT + RAW))
        self.assertEqual(self.names(unidentified), sorted(COMPACT + RAW))
        self.assertFalse(lost.exists())

    def test_a_group_with_a_part_still_going_keeps_every_part(self):
        self.cache.run("g1-p1", 30, group="g1")
        self.cache.run("g1-p2", 30, group="g1",
                       state=self.running(pid_identity=store.process_identity(os.getpid())))
        group_dir = self.cache.group("g1", ["g1-p1", "g1-p2"])
        result = self.clean()
        self.assertEqual(self.names(self.config.runs_dir / "g1-p1"), sorted(COMPACT + RAW))
        self.assertTrue((group_dir / "group.json").is_file())
        self.assertFalse(result)


class GroupsTest(RetentionCase):
    def test_an_ended_group_goes_with_its_parts_as_one(self):
        for n in range(5):
            self.cache.group("new-%d" % n, [])
            os.utime(self.config.groups_dir / ("new-%d" % n), (NOW - 0.1 * DAY, NOW - 0.1 * DAY))
        self.cache.run("g1-p1", 30, group="g1")
        self.cache.run("g1-p2", 20, group="g1")
        self.cache.group("g1", ["g1-p1", "g1-p2"])
        result = self.clean()
        self.assertFalse((self.config.groups_dir / "g1").exists())
        self.assertEqual(self.names(self.config.runs_dir), [])
        self.assertEqual((result.runs, result.groups), (0, 1))

    def test_an_ended_group_within_keep_days_loses_only_its_parts_raw_results(self):
        self.cache.run("g1-p1", 30, group="g1")
        self.cache.run("g1-p2", 3, group="g1")
        group_dir = self.cache.group("g1", ["g1-p1", "g1-p2"])
        result = self.clean()
        self.assertTrue((group_dir / "group.json").is_file())
        for part in ("g1-p1", "g1-p2"):
            self.assertEqual(self.names(self.config.runs_dir / part), sorted(COMPACT))
        self.assertEqual((result.groups, result.raw), (0, 2))

    def test_a_part_whose_group_is_gone_goes_by_its_own_age(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1, kind="mutation")
        orphan = self.cache.run("gone-p1", 30, kind="mutation", group="gone")
        self.clean()
        self.assertFalse(orphan.exists())

    def test_a_group_file_never_names_a_path_outside_the_runs(self):
        outside = self.config.home / "precious"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        self.cache.group("g1", ["../precious", "..", "", "/etc"])
        self.clean(keep_days=0, keep_results_days=0)
        self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.assertTrue(self.config.runs_dir.is_dir())


class AutomaticTest(RetentionCase):
    def setUp(self):
        super().setUp()
        for n in range(6):
            self.cache.run("unit-%d" % n, 20 + n)

    def test_a_pass_runs_at_most_once_an_hour(self):
        first = retention.automatic(self.config, now=NOW)
        self.assertEqual(first.runs, 1)
        self.cache.run("later", 30, kind="other")
        for n in range(5):
            self.cache.run("other-%d" % n, 0.1, kind="other")
        self.assertIsNone(retention.automatic(self.config, now=NOW + 3599))
        self.assertTrue((self.config.runs_dir / "later").exists())
        self.assertEqual(retention.automatic(self.config, now=NOW + 3601).runs, 1)

    def test_a_pass_the_time_budget_cut_leaves_the_rest_to_the_next_run(self):
        ticks = iter([0, 0, 100] + [100] * 50)
        cut = retention.automatic(self.config, now=NOW, clock=lambda: next(ticks))
        self.assertFalse(cut.complete)
        self.assertEqual(cut.runs, 1)
        self.assertFalse((self.config.home / retention.STAMP).exists())
        rest = retention.automatic(self.config, now=NOW + 60)
        self.assertTrue(rest.complete)
        self.assertEqual(rest.raw, 5)

    def test_no_pass_while_another_holds_the_lock(self):
        handle = os.open(self.config.home / retention.LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.assertIsNone(retention.automatic(self.config, now=NOW))
        self.assertEqual(len(self.names(self.config.runs_dir)), 6)

    def test_the_line_says_what_went_and_where_the_settings_are(self):
        line = retention.removed_line(retention.automatic(self.config, now=NOW))
        self.assertRegex(line, r"^progon: run cache: removed 1 run and the raw results of 5 runs: \d+ KiB "
                               r"\(keep_days, keep_results_days: progon help configuration\)$")
        self.assertIsNone(retention.removed_line(retention.Result()))


class RoomTest(RetentionCase):
    def test_too_little_room_cleans_at_once_then_refuses_with_the_numbers(self):
        for n in range(6):
            self.cache.run("unit-%d" % n, 20 + n)
        (self.config.home / retention.STAMP).touch()  # a pass just ran: a forced one goes all the same
        lines = []
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, 512 * 1024 ** 2, lines.append, free=lambda path: 600 * 1024 ** 2)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("snapshot", EXIT_INFRASTRUCTURE))
        self.assertIn("only 600 MiB free in %s; the run needs 1.5 GiB (512 MiB for its snapshots, 1.0 GiB for its "
                      "results)" % self.config.home, caught.exception.reason)
        self.assertIn("progon clean --days N", caught.exception.reason)
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(self.names(self.config.runs_dir)), 5)

    def test_a_cleanup_that_makes_room_lets_the_run_go(self):
        frees = iter([10, 2 * 1024 ** 3])
        retention.ensure_room(self.config, 512 * 1024 ** 2, [].append, free=lambda path: next(frees))

    def test_enough_room_touches_nothing(self):
        self.cache.run("old", 30)
        retention.ensure_room(self.config, 0, [].append, free=lambda path: 2 * 1024 ** 3)
        self.assertTrue((self.config.runs_dir / "old" / "results").exists())


class CleanCommandTest(RetentionCase):
    def command(self, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_clean(self.config, args)
        return code, out.getvalue().splitlines()

    def test_dry_run_then_removal_with_days(self):
        for n in range(7):
            self.cache.run("unit-%d" % n, 3 + n)
        with mock.patch("time.time", return_value=NOW):
            code, lines = self.command(["--dry-run", "--days", "5"])
            self.assertEqual(code, 0)
            self.assertRegex(lines[0], r"^would remove 2 runs and the raw results of 5 runs: \d+ KiB$")
            self.assertEqual(len(self.names(self.config.runs_dir)), 7)
            code, lines = self.command(["--days=5"])
            self.assertRegex(lines[0], r"^removed 2 runs and the raw results of 5 runs: \d+ KiB$")
            self.assertEqual(self.command([])[1],
                             ["nothing to remove: runs stay 14 days, their raw results 2, and the 5 newest of each "
                              "project and kind stay"])

    def test_wrong_arguments(self):
        for args in (["--days"], ["--days", "-1"], ["--days", "two"], ["--all"], ["last"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                self.command(args)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.file = self.root / "config.toml"
        clean = {k: v for k, v in os.environ.items() if not k.startswith("PROGON_")}
        clean["PROGON_CONFIG"] = str(self.file)
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_file_and_environment(self):
        self.file.write_text("")
        config = load_config()
        self.assertEqual((config.keep_days, config.keep_results_days), (14, 2))
        self.file.write_text("[run]\nkeep_days = 30\nkeep_results_days = 7\n")
        config = load_config()
        self.assertEqual((config.keep_days, config.keep_results_days), (30, 7))
        with mock.patch.dict(os.environ, {"PROGON_KEEP_DAYS": "60", "PROGON_KEEP_RESULTS_DAYS": "1"}):
            config = load_config()
        self.assertEqual((config.keep_days, config.keep_results_days), (60, 1))

    def test_a_setting_that_is_no_whole_number_of_days_is_refused(self):
        for text in ("keep_days = 0", "keep_days = -3", "keep_days = 1.5", 'keep_days = "7"', "keep_days = true",
                     "keep_results_days = 0"):
            with self.subTest(text=text):
                self.file.write_text("[run]\n%s\n" % text)
                with self.assertRaises(ProgonError) as caught:
                    load_config()
                self.assertEqual(caught.exception.stage, "config")
        self.file.write_text("")
        for value in ("0", "7d", "-1", "١"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"PROGON_KEEP_DAYS": value}):
                with self.assertRaises(ProgonError):
                    load_config()


class RunStartTest(RetentionCase):
    def test_a_failing_pass_is_one_line_and_the_run_goes_on(self):
        profile = mock.Mock(max_snapshot_mib=64)
        err = io.StringIO()
        with mock.patch.object(retention, "automatic", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(retention, "ensure_room") as room, contextlib.redirect_stderr(err):
            cli._clean_cache(self.config, profile, 3)
        self.assertEqual(err.getvalue(), "progon: run cache: the cleanup failed: [Errno 13] Permission denied\n")
        self.assertEqual(room.call_args.args[1], 3 * 64 * 1024 ** 2)


if __name__ == "__main__":
    unittest.main()
