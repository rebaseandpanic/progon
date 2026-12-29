"""The run cache's retention: what of <home>/runs and <home>/groups goes, what stays, and when a pass runs."""

import contextlib
import errno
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

from progon import cli, model, resume, retention, store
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

    def group(self, group_id, parts, project="demo", kind="mutation", days_ago=30):
        group_dir = self.config.groups_dir / group_id
        group_dir.mkdir()
        store.write_json(group_dir / "group.json", {
            "group_id": group_id, "project": project, "kind": kind, "adapter": "go",
            "parts": [{"part": n, "run_id": run_id, "selection_text": ""} for n, run_id in enumerate(parts, 1)],
            "created": NOW - days_ago * DAY})
        os.utime(group_dir / "group.json", (NOW - days_ago * DAY, NOW - days_ago * DAY))
        os.utime(group_dir, (NOW - days_ago * DAY, NOW - days_ago * DAY))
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
    def timed_run(self, name, age, basis, seconds, weight=1, raw=False):
        run = self.cache.run(name, age, kind="mutation", raw=raw)
        plan = store.read_json(run / "plan.json")
        store.write_json(run / "plan.json", dict(plan, work={"basis": basis, "weight": weight}))
        os.utime(run / "plan.json", (NOW - age * DAY, NOW - age * DAY))
        report = model.read_report(run / "report.json")
        report["meta"]["seconds"] = seconds
        report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Killed", 1)],
                                                model.COMPLETE, "final")
        model.write_report(run / "report.json", report)
        return run

    def test_whole_cleanup_keeps_five_recent_timings_per_basis_without_invalid_samples(self):
        from progon import estimate

        for n in range(5):
            self.cache.run("new-%d" % n, 0.1, kind="mutation", raw=False)
        for rate in range(1, 7):
            self.timed_run("lines-%d" % rate, 30 + rate, "lines", rate)
        self.timed_run("other-basis", 30, "file-lines", 50)
        self.timed_run("negative", 22, "lines", -10)
        self.timed_run("zero-rate", 24, "lines", 1, weight=float("inf"))

        self.assertEqual(self.clean().runs, 9)
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (5, 5))
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "file-lines"), (50, 1))

    @unittest.skipIf(os.geteuid() == 0, "root can update a read-only directory")
    def test_dry_runs_keep_using_the_projected_archive_when_its_directory_becomes_read_only(self):
        from progon import acceptance, estimate

        home = self.config.home
        archive = home / "estimates.json"
        store.write_json(archive, [{"run": "archived-%d" % age, "key": ["demo", "mutation", "lines"],
                                    "at": NOW - age * DAY, "rate": 3} for age in range(2, 6)])
        before = archive.read_bytes()
        acceptance.evidence_path(home, "demo", "mutation").parent.mkdir(parents=True)
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        first = self.timed_run("first", 32, "lines", 10)
        second = self.timed_run("second", 31, "lines", 20)
        os.utime(second / "plan.json", (NOW - 33 * DAY, NOW - 33 * DAY))
        read_report = model.read_report

        def restrict_archive_before_the_second_retirement(path):
            if Path(path) == second / "report.json":
                home.chmod(0o500)
            return read_report(path)

        mode = home.stat().st_mode & 0o777
        try:
            with mock.patch.object(model, "read_report", side_effect=restrict_archive_before_the_second_retirement):
                dry = self.clean(dry_run=True)
        finally:
            home.chmod(mode)
        self.assertEqual((dry.runs, dry.failed), (2, 0))
        self.assertEqual(archive.read_bytes(), before)
        self.assertTrue(first.is_dir())
        self.assertTrue(second.is_dir())

        applied = self.clean()
        self.assertEqual((applied.runs, applied.failed), (2, 0))
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (10, 5))

    def test_an_invalid_estimate_archive_does_not_supply_timings(self):
        from progon import estimate

        archive = self.config.runs_dir.parent / "estimates.json"
        sample = {"run": "old", "key": ["demo", "mutation", "lines"], "at": NOW, "rate": 2}
        store.write_json(archive, [sample])
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (2, 1))
        cases = (0, {"run": 1}, {"key": ["demo", "lines"]}, {"key": ["demo", "mutation", 1]},
                 {"at": "yesterday"}, {"at": float("inf")}, {"rate": True}, {"rate": 0})
        for invalid in cases:
            with self.subTest(invalid=invalid):
                row = dict(sample, **invalid) if isinstance(invalid, dict) else invalid
                store.write_json(archive, [sample, row])
                self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (None, 0))

    def test_whole_cleanup_rebuilds_an_invalid_estimate_archive(self):
        from progon import estimate

        archive = self.config.home / "estimates.json"
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        nested = b"[" * 100_000 + b"0" + b"]" * 100_000
        invalid = {"truncated": b"[", "wrong shape": b"{}", "invalid UTF-8": b"\xff", "too deeply nested": nested}
        for reason, broken in invalid.items():
            with self.subTest(reason=reason):
                old = self.timed_run("old", 30, "lines", 10)
                archive.write_bytes(broken)
                self.assertEqual(self.clean().runs, 1)
                self.assertFalse(old.exists())
                self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (10, 1))

    def test_whole_cleanup_keeps_the_run_when_the_estimate_archive_has_an_io_error(self):
        from progon import estimate

        archive = self.config.home / "estimates.json"
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        old = self.timed_run("old", 30, "lines", 10, raw=True)
        store.write_json(archive, [{"run": "earlier", "key": ["demo", "mutation", "lines"], "at": NOW, "rate": 20}])
        before = archive.read_bytes()
        read_json = store.read_json

        def temporarily_unreadable(path):
            if Path(path) == archive:
                raise OSError(errno.EIO, "injected I/O error")
            return read_json(path)

        with mock.patch.object(store, "read_json", side_effect=temporarily_unreadable):
            result = self.clean()
        self.assertEqual((result.runs, result.raw, result.failed), (0, 1, 1))
        self.assertTrue((old / "report.json").is_file())
        self.assertEqual(archive.read_bytes(), before)
        self.assertEqual(self.clean().runs, 1)
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (20, 2))

    def test_slow_comparison_does_not_prevent_raw_cleanup_when_a_timing_cannot_be_kept(self):
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        standalone = self.timed_run("standalone", 31, "lines", 10, raw=True)
        eligible = self.cache.run("eligible", 32, kind="mutation")
        raw_due = self.cache.run("raw-due", 3)
        group_part = self.cache.run("old-p1", 30, kind="mutation", group="old")
        self.cache.group("old", [group_part.name])
        (self.config.home / "estimates.json").mkdir()
        read_report = model.read_report
        elapsed = 0

        def slow_comparison(path):
            nonlocal elapsed
            if Path(path) == group_part / "report.json":
                elapsed = 2
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=slow_comparison):
            dry = self.clean(dry_run=True, deadline=1, clock=lambda: elapsed)
            self.assertIs(dry.complete, False)
            self.assertEqual((dry.runs, dry.groups, dry.raw, dry.failed), (1, 0, 2, 1))
            for path in (standalone, eligible, raw_due, group_part):
                self.assertTrue((path / "results" / "go" / "stream.log").is_file())
            self.assertFalse((self.config.home / retention.TRASH).exists())

            elapsed = 0
            applied = self.clean(deadline=1, clock=lambda: elapsed)

        self.assertIs(applied.complete, False)
        self.assertEqual((applied.runs, applied.groups, applied.raw, applied.failed), (1, 0, 2, 1))
        self.assertFalse(eligible.exists())
        self.assertEqual(self.names(raw_due), sorted(COMPACT))
        self.assertEqual(self.names(standalone), sorted(COMPACT))
        self.assertTrue((group_part / "report.json").is_file())
        self.assertTrue((group_part / "results").is_dir())

    def test_dry_run_counts_only_raw_cleanup_when_the_timing_archive_path_is_blocked(self):
        archive = self.config.home / "estimates.json"
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        timed = [self.timed_run("old-%d" % age, age, "lines", 10, raw=True) for age in (31, 30)]
        untimed = self.cache.run("untimed", 29, kind="mutation")
        archive.mkdir()

        for deadline in (None, 1):
            with self.subTest(bounded=deadline is not None):
                dry = self.clean(dry_run=True, deadline=deadline, clock=lambda: 0)
                self.assertEqual((dry.runs, dry.raw, dry.failed), (1, 2, 2))
                self.assertTrue(all((old / "results").is_dir() for old in timed))
                self.assertTrue(untimed.is_dir())
        applied = self.clean()
        self.assertEqual((applied.runs, applied.raw, applied.failed), (1, 2, 2))
        self.assertTrue(all(old.is_dir() for old in timed))
        self.assertFalse(untimed.exists())
        self.assertTrue(archive.is_dir())

    def test_bounded_passes_reclaim_raw_results_from_blocked_retirements(self):
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        first = self.timed_run("first", 31, "lines", 10, raw=True)
        second = self.timed_run("second", 30, "lines", 10, raw=True)
        part = self.cache.run("old-p1", 29, kind="mutation", group="old")
        self.cache.group("old", [part.name])
        (self.config.home / "estimates.json").mkdir()
        reports = {path / "report.json": (path / "report.json").read_bytes() for path in (first, second)}
        read_report = model.read_report
        elapsed = 0

        def costly_report(path):
            nonlocal elapsed
            if Path(path) in reports:
                elapsed += 1
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=costly_report):
            for reclaimed, remaining in ((first, second), (second, None)):
                with self.subTest(run=reclaimed.name):
                    elapsed = 0
                    result = self.clean(deadline=2, clock=lambda: elapsed)
                    self.assertFalse(result.complete)
                    self.assertEqual((result.runs, result.raw), (0, 1))
                    self.assertEqual(self.names(reclaimed), sorted(COMPACT))
                    if remaining is not None:
                        self.assertTrue((remaining / "results").is_dir())
        for report, before in reports.items():
            self.assertEqual(report.read_bytes(), before)

    def test_expired_raw_results_are_reclaimed_when_only_compact_retirements_are_due(self):
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        compact = self.timed_run("compact", 31, "lines", 10)
        raw_due = self.cache.run("raw-due", 3)
        (self.config.home / "estimates.json").mkdir()
        read_report = model.read_report
        elapsed = 0

        def costly_report(path):
            nonlocal elapsed
            if Path(path) == compact / "report.json":
                elapsed = 2
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=costly_report):
            result = self.clean(deadline=1, clock=lambda: elapsed)

        self.assertFalse(result.complete)
        self.assertEqual((result.runs, result.raw), (0, 1))
        self.assertEqual(self.names(compact), sorted(COMPACT))
        self.assertEqual(self.names(raw_due), sorted(COMPACT))

    def test_expired_raw_results_keep_progressing_while_a_standalone_preservation_read_times_out(self):
        from progon import estimate

        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        old = self.timed_run("standalone", 31, "lines", 10, raw=True)
        first = self.cache.run("raw-due", 3)
        second = self.cache.run("raw-due-next-day", 2)
        report = old / "report.json"
        before = report.read_bytes()
        read_report = model.read_report
        elapsed = 0

        def costly_report(path):
            nonlocal elapsed
            if Path(path) == report:
                elapsed = 2
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=costly_report):
            for now, due in ((NOW, first), (NOW + DAY, second)):
                with self.subTest(run=due.name):
                    elapsed = 0
                    result = retention.run(self.config, now=now, deadline=1, clock=lambda: elapsed)
                    self.assertFalse(result.complete)
                    self.assertEqual((result.runs, result.raw), (0, 1))
                    self.assertEqual(self.names(due), sorted(COMPACT))
                    self.assertEqual(report.read_bytes(), before)
                    self.assertTrue((old / "results" / "go" / "stream.log").is_file())
                    if due == first:
                        self.assertTrue((second / "results" / "go" / "stream.log").is_file())

        resumed = self.clean(deadline=1, clock=lambda: 0)
        self.assertTrue(resumed.complete)
        self.assertEqual(resumed.runs, 1)
        self.assertFalse(old.exists())
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (10, 1))

    def test_scanning_a_standalone_results_directory_honors_the_pass_deadline(self):
        for n in range(5):
            self.cache.run("new-%d" % n, 1, raw=False)
        old = self.cache.run("old", 30)
        results = old / "results"
        (results / "another-log").write_text("another log\n")
        scan = os.scandir
        read = []

        @contextlib.contextmanager
        def scan_directory(path):
            with scan(path) as entries:
                if path != results:
                    yield entries
                    return

                def scan_results():
                    for entry in entries:
                        read.append(entry.name)
                        yield entry

                yield scan_results()

        with mock.patch.object(os, "scandir", side_effect=scan_directory):
            result = self.clean(deadline=1, clock=lambda: int(bool(read)))
        self.assertFalse(result.complete)
        self.assertEqual(len(read), 1)
        self.assertTrue((results / "go" / "stream.log").is_file())
        self.assertTrue((old / "report.json").is_file())

    def test_a_slow_timing_report_cannot_cause_a_write_after_the_cleanup_deadline(self):
        archive = self.config.home / "estimates.json"
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        old = self.timed_run("old", 30, "lines", 10)
        elapsed = 0
        read_report = model.read_report

        def slow_report(path):
            nonlocal elapsed
            if Path(path) == old / "report.json":
                elapsed = 2
            return read_report(path)

        with mock.patch.object(model, "read_report", side_effect=slow_report):
            cut = self.clean(deadline=1, clock=lambda: elapsed)
        self.assertFalse(cut.complete)
        self.assertTrue(old.is_dir())
        self.assertFalse(archive.exists())
        self.assertEqual(self.clean().runs, 1)
        self.assertTrue(archive.is_file())

    def test_dry_run_checks_whether_the_timing_archive_can_be_written(self):
        from progon import estimate

        archive = self.config.home / "estimates.json"
        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        old = self.timed_run("old", 30, "lines", 10, raw=True)
        archive.write_bytes(b"[")
        access = os.access

        def read_only(path, mode, **kwargs):
            if Path(path) == self.config.home and mode & os.W_OK:
                return False
            return access(path, mode, **kwargs)

        with mock.patch.object(os, "access", side_effect=read_only):
            dry = self.clean(dry_run=True)
            applied = self.clean()
        self.assertEqual((dry.runs, dry.raw, dry.failed), (0, 1, 1))
        self.assertEqual((applied.runs, applied.raw, applied.failed), (0, 1, 1))
        self.assertTrue(old.is_dir())

        self.assertEqual(self.clean(dry_run=True).runs, 1)
        self.assertEqual(archive.read_bytes(), b"[")
        self.assertTrue(old.is_dir())
        self.assertEqual(self.clean().runs, 1)
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (10, 1))

    def test_dry_run_uses_the_credentials_available_for_archive_writes(self):
        for supports_effective, real_may_write, effective_may_write, retired in (
                (True, False, True, 1),
                (True, True, False, 0),
                (False, True, False, 1),
                (False, False, True, 0),
        ):
            with self.subTest(supports_effective=supports_effective, real_may_write=real_may_write):
                self.setUp()
                for n in range(5):
                    self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
                old = self.timed_run("old", 30, "lines", 10)
                archive = self.config.home / "estimates.json"
                real_access = os.access

                def access(path, mode, *, effective_ids=False):
                    if Path(path) != archive.parent or not mode & os.W_OK:
                        return real_access(path, mode)
                    if effective_ids and not supports_effective:
                        raise NotImplementedError("effective-ID access is unavailable")
                    return effective_may_write if effective_ids else real_may_write

                with (mock.patch.object(os, "access", access),
                      mock.patch.object(os, "supports_effective_ids", {access} if supports_effective else set())):
                    dry = self.clean(dry_run=True)

                self.assertEqual((dry.runs, dry.failed), (retired, 1 - retired))
                self.assertTrue(old.is_dir())
                self.assertFalse(archive.exists())

    def test_comparison_group_and_split_estimates_survive_newer_unsplit_runs(self):
        from progon import estimate, group

        compact_part = self.cache.run("old-p0", 30, kind="mutation", group="old", raw=False)
        old_part = self.cache.run("old-p1", 30, kind="mutation", group="old")
        previous = self.cache.group("old", [compact_part.name, old_part.name])
        recent_part = self.cache.run("recent-p1", 24, kind="mutation", group="recent")
        recent = self.cache.group("recent", [recent_part.name])
        info = group.load(recent)
        store.write_json(recent / group.GROUP_FILE, dict(info, created=NOW - 24 * DAY))
        record = self.cache.run("timed", 25, kind="mutation")
        for path in (compact_part, old_part, recent_part, record):
            report = model.read_report(path / "report.json")
            report["meta"]["seconds"] = 60
            report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Survived", 1)],
                                                    model.COMPLETE, "final")
            model.write_report(path / "report.json", report)
        plan = store.read_json(record / "plan.json")
        store.write_json(record / "plan.json", dict(plan, work={"basis": "lines", "weight": 20}))
        for path in (old_part, previous, record):
            (path / "images").mkdir()
            (path / "images" / "large").write_bytes(b"image data")
        (previous / "progress.log").write_text("progress\n")
        kept_files = old_part / "results" / "go" / "files"
        kept_files.mkdir()
        (kept_files / "coverage.out").write_text("coverage\n")
        os.utime(previous, (NOW - 30 * DAY, NOW - 30 * DAY))
        for number in range(5):
            self.cache.run("new-%d" % number, 0.1, kind="mutation")

        dry = self.clean(dry_run=True)
        self.assertTrue(kept_files.is_dir())
        applied = self.clean()

        found = group.previous_group(self.config, group.load(recent))
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "old")
        self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (3, 1))
        self.assertFalse(record.exists())
        self.assertFalse((previous / "images").exists())
        self.assertFalse((previous / "progress.log").exists())
        self.assertFalse((old_part / "images").exists())
        self.assertFalse((old_part / "results").exists())
        self.assertEqual((dry.runs, dry.raw, dry.raw_groups), (1, 1, 1))
        self.assertEqual((applied.runs, applied.raw, applied.raw_groups), (1, 1, 1))
        self.assertEqual(dry.bytes, applied.bytes)

    def test_build_logs_and_image_archives_follow_raw_retention_even_without_test_results(self):
        for days in (1, 3):
            run = self.cache.run("image-run-%d" % days, days, raw=False)
            for name in ("image/ci.log", "images/ci.tar.gz"):
                artifact = run / name
                artifact.parent.mkdir()
                artifact.write_bytes(b"fixture")
        self.assertEqual(self.clean(dry_run=True).raw, 1)
        self.assertEqual(self.clean().raw, 1)
        recent, aged = (self.config.runs_dir / ("image-run-%d" % days) for days in (1, 3))
        self.assertTrue((recent / "image" / "ci.log").is_file())
        self.assertTrue((recent / "images" / "ci.tar.gz").is_file())
        self.assertEqual(self.names(aged), sorted(COMPACT))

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

    def test_partial_file_collection_survives_raw_cleanup_without_a_report_entry(self):
        from progon import files

        run = self.cache.run("partially-collected", 3)
        results = run / "results"
        exports = results / ".progon-export" / "repo"
        exports.mkdir(parents=True)
        (exports / "a.txt").write_text("already collected")
        (exports / "b.txt").write_text("copy failed")
        real_copy = shutil.copyfile

        def copy(source, destination, **kwargs):
            if Path(source).name == "b.txt":
                raise OSError("the second file cannot be copied")
            return real_copy(source, destination, **kwargs)

        report = model.read_report(run / "report.json")
        report["meta"]["files"] = files.new_meta(["*.txt"])
        with mock.patch.object(shutil, "copyfile", side_effect=copy), self.assertRaises(OSError):
            files.collect(report["meta"]["files"], results, "go", ".", None, None, run / "src")
        report["stages"].append(model.new_stage("collection", "fail"))
        model.write_report(run / "report.json", report)
        self.clean()

        target = results / "go" / "files"
        self.assertEqual((target / "a.txt").read_text(), "already collected")
        self.assertFalse((results / "go" / "stream.log").exists())
        self.assertFalse(exports.exists())

    def test_completed_file_metadata_lets_raw_cleanup_remove_the_runs_own_files(self):
        run = self.cache.run("unmatched", 3, raw=False, files_meta={"dir": None})
        aside_run = self.cache.run("collected-aside", 3, raw=False)
        aside = aside_run / "files"
        aside.mkdir()
        (aside / "kept.txt").write_text("declared by the project")
        for path, stage, destination in ((run, "test", None), (aside_run, "collection", str(aside))):
            report = model.read_report(path / "report.json")
            report["meta"]["files"] = {"dir": destination}
            report["stages"].append(model.new_stage(stage, "fail"))
            model.write_report(path / "report.json", report)
            own = path / "results" / "go" / "files"
            own.mkdir(parents=True)
            (own / "unrelated.txt").write_text("made by the run")
            (own.parent / "stream.log").write_text("raw output")

        self.assertEqual(self.clean().raw, 2)
        self.assertFalse((run / "results").exists())
        self.assertFalse((aside_run / "results").exists())
        self.assertEqual((aside / "kept.txt").read_text(), "declared by the project")

    def test_incomplete_report_metadata_keeps_files_with_unknown_ownership(self):
        run = self.cache.run("interrupted", 3)
        report_path = run / "report.json"
        report = model.read_report(report_path)
        del report["meta"]
        model.write_report(report_path, report)
        files = run / "results" / "go" / "files"
        files.mkdir()
        (files / "collected.txt").write_text("already collected")

        self.assertEqual(self.clean().raw, 1)
        self.assertEqual((files / "collected.txt").read_text(), "already collected")
        self.assertFalse((files.parent / "stream.log").exists())

    def declared(self, run_dir):
        """results/go/files of `run_dir` named by its report as the project's files."""
        target = run_dir / "results" / "go" / "files"
        report = model.read_report(run_dir / "report.json")
        report["meta"]["files"] = {"total": 1, "dir": str(target)}
        model.write_report(run_dir / "report.json", report)
        return target

    def test_completed_split_checkpoint_expires_with_raw_results(self):
        for days_ago in (1, 3):
            run = self.cache.run("split-%d-p1" % days_ago, days_ago, kind="mutation",
                                 group="split-%d" % days_ago, raw=False)
            checkpoint = run / resume.COMPLETED_PART
            checkpoint.mkdir()
            (checkpoint / "stryker-incremental.json").write_text("{}")

        self.assertEqual(self.clean().raw, 1)
        runs = self.config.runs_dir
        self.assertTrue((runs / "split-1-p1" / resume.COMPLETED_PART).is_dir())
        self.assertFalse((runs / "split-3-p1" / resume.COMPLETED_PART).exists())
        self.assertTrue((runs / "split-3-p1" / "report.json").is_file())

    def test_a_run_whose_kept_files_are_all_that_is_left_is_counted_once(self):
        run_dir = self.cache.run("green", 3)
        target = self.declared(run_dir)
        target.mkdir()
        (target / "coverage.out").write_text("mode: set\n")
        self.assertEqual(self.clean().raw, 1)
        again = self.clean()
        self.assertFalse(again)
        self.assertEqual((target / "coverage.out").read_text(), "mode: set\n")

    def test_files_an_earlier_cleanup_left_aside_are_put_back_not_removed(self):
        run_dir = self.cache.run("cut-off", 3)
        target = run_dir / "results" / "go" / "files"
        aside = run_dir / retention.KEPT_ASIDE
        aside.mkdir()
        (aside / "coverage.out").write_text("mode: set\n")
        self.assertEqual(self.clean().raw, 1)
        self.assertEqual((target / "coverage.out").read_text(), "mode: set\n")
        self.assertFalse(aside.exists())
        self.assertEqual(self.names(run_dir), sorted(COMPACT + ("results",)))

    def test_the_project_files_stay_when_the_report_names_their_place_by_another_path(self):
        run_dir = self.cache.run("kept-red", 3)
        target = run_dir / "results" / "go" / "files"
        target.mkdir()
        (target / "coverage.out").write_text("mode: set\n")
        report = model.read_report(run_dir / "report.json")
        report["meta"]["files"] = {"total": 1, "dir": "/a/link/to/the/cache/runs/kept-red/results/go/files"}
        model.write_report(run_dir / "report.json", report)
        self.clean()
        self.assertEqual((target / "coverage.out").read_text(), "mode: set\n")
        self.assertFalse((run_dir / "results" / "go" / "stream.log").exists())

    def test_files_aside_that_cannot_be_put_back_stay_and_so_do_the_results(self):
        run_dir = self.cache.run("both", 3)
        target = self.declared(run_dir)
        target.mkdir()
        aside = run_dir / retention.KEPT_ASIDE
        aside.mkdir()
        (aside / "coverage.out").write_text("mode: set\n")
        dry = self.clean(dry_run=True)
        result = self.clean()
        self.assertEqual((dry.raw, dry.failed), (result.raw, result.failed))
        self.assertEqual((result.raw, result.failed), (0, 1))  # not counted as cleaned: results/ is still there
        self.assertEqual((aside / "coverage.out").read_text(), "mode: set\n")
        self.assertTrue((run_dir / "results" / "go" / "stream.log").is_file())
        self.assertFalse((run_dir / "server").exists())

    def test_raw_cleanup_counts_two_blocked_runs_and_still_cleans_the_later_run(self):
        already_clean = self.cache.run("compact", 12, raw=False)
        blocked = [self.cache.run("blocked-%d" % age, age) for age in (11, 10)]
        allocated = 0
        for path in blocked:
            self.declared(path).mkdir()
            (path / retention.KEPT_ASIDE).mkdir()
            (path / "src" / "payload").write_bytes(b"x" * 8192)
            allocated += (path / "src" / "payload").stat().st_blocks * 512
        later = self.cache.run("later", 9)
        kept = self.declared(later)
        kept.mkdir()
        (kept / "coverage.out").write_text("mode: set\n")
        log = kept.parent / "stream.log"
        allocated += log.stat().st_blocks * 512

        dry = self.clean(dry_run=True)
        self.assertEqual((dry.raw, dry.failed), (1, 2))
        self.assertEqual(dry.bytes, sum(retention.dir_bytes(path) for path in
                                       (log, later / "server", later / "run.json", later / "src")))
        self.assertTrue(log.is_file())
        applied = self.clean()
        self.assertEqual((applied.raw, applied.failed), (1, 2))
        self.assertGreaterEqual(applied.bytes, allocated)
        self.assertFalse(log.exists())
        self.assertEqual((kept / "coverage.out").read_text(), "mode: set\n")
        self.assertEqual(self.names(already_clean), sorted(COMPACT))
        for path in blocked:
            self.assertTrue((path / "results" / "go" / "stream.log").is_file())
            self.assertFalse((path / "src").exists())

    def test_raw_cleanup_counts_bytes_deleted_before_the_deadline_and_resumes(self):
        first = self.cache.run("first", 5)
        later = self.cache.run("later", 4)
        log = first / "results" / "go" / "stream.log"
        allocated = log.stat().st_blocks * 512

        cut = self.clean(deadline=1, clock=lambda: 0 if log.exists() else 1)

        self.assertFalse(cut.complete)
        self.assertEqual((cut.raw, cut.failed, cut.bytes), (0, 0, allocated))
        self.assertFalse(log.exists())
        self.assertTrue((first / "server" / "calls.log").is_file())
        self.assertTrue((later / "results" / "go" / "stream.log").is_file())
        resumed = self.clean()
        self.assertEqual((resumed.raw, resumed.failed), (2, 0))
        self.assertEqual(self.names(first), sorted(COMPACT))
        self.assertEqual(self.names(later), sorted(COMPACT))

    def test_expired_raw_inventory_stops_reading_the_results_directory(self):
        first = self.cache.run("first", 5)
        results = first / "results"
        (results / "another.log").write_text("log\n")
        later = self.cache.run("later", 4)
        scan = os.scandir
        read = []

        @contextlib.contextmanager
        def watch_results(path):
            with scan(path) as entries:
                def track_entries():
                    for entry in entries:
                        if path == results:
                            read.append(entry.name)
                        yield entry

                yield track_entries()

        with mock.patch.object(os, "scandir", side_effect=watch_results):
            cut = self.clean(deadline=1, clock=lambda: int(bool(read)))
        self.assertFalse(cut.complete)
        self.assertEqual((cut.raw, cut.failed, cut.bytes), (0, 0, 0))
        self.assertLessEqual(len(read), 1)
        self.assertTrue((results / "another.log").is_file())
        self.assertTrue((later / "results" / "go" / "stream.log").is_file())
        self.assertEqual(self.clean().raw, 2)

    def test_what_could_not_be_removed_is_counted_apart_and_a_group_that_stays_keeps_its_parts(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1, kind="mutation")
        self.cache.run("g1-p1", 30, group="g1", kind="mutation")
        group_dir = self.cache.group("g1", ["g1-p1"])
        with mock.patch.object(store, "remove_tree", lambda path: None), \
                mock.patch.object(retention.os, "rename", side_effect=OSError("cannot be moved")):
            result = self.clean()
        self.assertEqual((result.groups, result.failed), (0, 1))
        self.assertTrue((group_dir / "group.json").is_file())
        self.assertTrue((self.config.runs_dir / "g1-p1" / "plan.json").is_file())
        self.assertEqual(result.text(), "nothing; 1 could not be removed")

    def test_runs_whose_evidence_for_accepted_mutants_cannot_be_kept_stay(self):
        from progon import acceptance

        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        blocked = [self.cache.run("blocked-%d" % age, age) for age in (32, 31)]
        later = self.cache.run("later", 30)
        acceptance.evidence_path(self.config.home, "demo", "unit").mkdir(parents=True)
        for path in blocked:
            report_path = path / "report.json"
            report = model.read_report(report_path)
            report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Killed", 1)],
                                                    model.COMPLETE, "final")
            model.write_report(report_path, report)

        result = self.clean()
        self.assertEqual((result.runs, result.failed, result.raw), (1, 2, 2))
        self.assertFalse(later.exists())
        for path in blocked:
            self.assertEqual(self.names(path), sorted(COMPACT))

    def test_a_dry_run_counts_a_run_whose_evidence_cannot_be_kept_as_the_cleanup_does(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        old = self.cache.run("old", 30)
        with mock.patch("progon.acceptance.keep_evidence", return_value=False) as keep:
            dry = self.clean(dry_run=True)
        keep.assert_called_once_with(self.config, "run", old, True, {})
        self.assertEqual((dry.runs, dry.failed), (0, 1))
        self.assertTrue((old / "results").exists())

    def test_dry_run_keeps_a_run_when_the_evidence_directory_cannot_be_created(self):
        from progon import acceptance

        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1, kind="mutation")
        old = self.cache.run("old", 30, kind="mutation")
        report = model.read_report(old / "report.json")
        report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Survived", 1)],
                                                model.COMPLETE, "final")
        model.write_report(old / "report.json", report)
        destination = acceptance.evidence_path(self.config.home, "demo", "mutation")
        ancestor = destination.parent.parent
        ancestor.mkdir()
        real_access = os.access

        def read_and_walk_only(path, mode, **kwargs):
            if path == ancestor:
                return not (mode & os.W_OK)
            return real_access(path, mode, **kwargs)

        with mock.patch.object(os, "access", side_effect=read_and_walk_only):
            restricted = self.clean(dry_run=True)
        self.assertEqual((restricted.runs, restricted.failed, restricted.raw), (0, 1, 1))
        destination.parent.write_text("a file blocks the evidence directory")

        dry = self.clean(dry_run=True)
        self.assertTrue((old / "results").is_dir())
        applied = self.clean()

        self.assertEqual((dry.runs, dry.failed, dry.raw), (0, 1, 1))
        self.assertEqual((applied.runs, applied.failed, applied.raw), (0, 1, 1))
        self.assertTrue(old.exists())
        self.assertFalse((old / "results").exists())

    def test_a_cleanup_that_cannot_read_a_report_of_the_history_goes_on(self):
        old = self.cache.run("old", 30)
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        with mock.patch("progon.acceptance.keep_evidence", side_effect=ValueError("not of its form")):
            result = self.clean()
        self.assertEqual((result.failed, result.raw), (1, 1))
        self.assertTrue((old / "report.json").is_file())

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

    def test_cleanup_counts_bytes_from_every_retired_run_and_group(self):
        for n in range(5):
            self.cache.run("new-%d" % n, 0.1, kind="mutation", raw=False)
        old = self.cache.run("old", 20, kind="mutation")
        part = self.cache.run("split-p1", 25, kind="mutation", group="split")
        group = self.cache.group("split", [part.name])
        expected = sum(retention.dir_bytes(path) for path in (old, part, group))
        dry = self.clean(dry_run=True)
        self.assertEqual((dry.runs, dry.groups, dry.bytes), (1, 1, expected))
        self.assertTrue(all(path.exists() for path in (old, part, group)))
        applied = self.clean()
        self.assertEqual((applied.runs, applied.groups), (1, 1))
        self.assertGreaterEqual(applied.bytes, expected)
        self.assertFalse(any(path.exists() for path in (old, part, group)))

    def test_raw_cleanup_does_not_count_bytes_still_held_by_a_hard_link(self):
        run = self.cache.run("aged", 3, raw=False)
        shared = self.root / "shared.log"
        data = b"x" * 8192
        shared.write_bytes(data)
        os.link(shared, run / "server")
        result = self.clean()
        self.assertEqual((result.raw, result.bytes), (1, 0))
        self.assertFalse((run / "server").exists())
        self.assertEqual(shared.read_bytes(), data)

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

    def test_a_run_whose_supervisor_died_lately_counts_from_its_last_progress_not_its_start(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        lost = self.cache.run("lost", 30, state={"status": "running", "pid": dead_pid(), "pid_identity": "proc:x:1"})
        os.utime(lost / "state.json", (NOW - 30 * DAY, NOW - 30 * DAY))
        (lost / "progress.log").write_text("mutant 812 of 900\n")
        os.utime(lost / "progress.log", (NOW - 600, NOW - 600))
        self.clean()
        self.assertEqual(self.names(lost), sorted(COMPACT + RAW + ("progress.log",)))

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
    def test_group_age_keeps_and_then_retires_parts_with_missing_metadata(self):
        for n in range(5):
            self.cache.run("recent-%d" % n, 1)
        manifestless = self.config.groups_dir / "preparing"
        manifestless.mkdir()
        plan_only = self.cache.run("preparing-p1", 30, group="preparing")
        recent = NOW - DAY
        os.utime(manifestless, (recent, recent))

        manifest_only = self.cache.run("published-p1", 30)
        (manifest_only / "plan.json").unlink()
        old = NOW - 30 * DAY
        os.utime(manifest_only, (old, old))
        published = self.cache.group("published", [manifest_only.name])
        manifest = published / "group.json"
        info = store.read_json(manifest)
        info["independent"] = True
        info["parts"].append({"run_id": "missing-run"})
        store.write_json(manifest, info)
        os.utime(manifest, (old, old))
        summary = published / "summary.txt"
        summary.write_text("finished\n")
        os.utime(summary, (recent, recent))

        result = self.clean()
        self.assertEqual((result.runs, result.groups), (0, 0))
        self.assertTrue(all(path.is_dir() for path in (manifestless, published, plan_only, manifest_only)))

        os.utime(manifestless, (old, old))
        os.utime(summary, (old, old))
        result = self.clean()
        self.assertEqual((result.runs, result.groups), (0, 2))
        self.assertFalse(any(path.exists() for path in (manifestless, published, plan_only, manifest_only)))

    def test_a_blocked_group_raw_cleanup_does_not_spend_the_budget_before_group_retirement(self):
        from progon import acceptance

        for n in range(5):
            self.cache.run("new-%d" % n, 1, kind="mutation", raw=False)
        blocked = self.cache.run("blocked-p1", 31, kind="mutation", group="blocked")
        ready = self.cache.run("ready-p1", 30, kind="mutation", group="ready")
        blocked_group = self.cache.group("blocked", [blocked.name])
        ready_group = self.cache.group("ready", [ready.name])
        (blocked / "report.json").write_text("{")
        evidence = acceptance.evidence_path(self.config.home, "demo", "mutation")
        evidence.parent.mkdir(parents=True)
        evidence.write_text("{")
        raw_log = blocked / "results" / "go" / "stream.log"

        result = self.clean(deadline=1, clock=lambda: 0 if raw_log.exists() else 1)
        self.assertFalse(result.complete)
        self.assertEqual(result.groups, 1)
        self.assertFalse(ready_group.exists())
        self.assertTrue(blocked_group.is_dir())
        self.assertTrue((blocked / "report.json").is_file())
        self.assertEqual(evidence.read_text(), "{")

    def test_a_groups_shared_archives_are_cleaned_and_its_age_stays_the_same(self):
        groups, archives = [], []
        for gid in ("g1", "g2"):
            part = self.cache.run(gid + "-p1", 3, group=gid, raw=False)
            group = self.cache.group(gid, [part.name])
            archive = group / "images" / "ci.tar.gz"
            archive.parent.mkdir()
            archive.write_bytes(b"fixture" * 2048)
            os.utime(group, (NOW - 3 * DAY, NOW - 3 * DAY))
            groups.append(group)
            archives.append(archive)
        allocated = sum(archive.stat().st_blocks * 512 for archive in archives)
        self.assertGreater(allocated, 0)
        dry = self.clean(dry_run=True)
        self.assertTrue(all(archive.is_file() for archive in archives))
        real = self.clean()
        self.assertTrue(real)
        self.assertEqual((dry.raw_groups, dry.bytes), (real.raw_groups, real.bytes))
        self.assertEqual(real.raw_groups, 2)
        self.assertGreaterEqual(real.bytes, allocated)
        self.assertTrue(all(not archive.parent.exists() for archive in archives))
        self.assertTrue(all((group / "group.json").is_file() for group in groups))
        self.assertEqual([unit.ended for unit in retention.units(self.config)], [NOW - 3 * DAY] * 2)

    def test_group_archives_wait_for_recent_group_work(self):
        complete = self.cache.group("complete", [])
        (complete / "summary.txt").write_text("group summary\n")
        incomplete = self.config.groups_dir / "incomplete"
        incomplete.mkdir()
        for group in (complete, incomplete):
            (group / "images").mkdir()
        os.utime(complete, (NOW - 3 * DAY, NOW - 3 * DAY))
        result = self.clean()
        self.assertEqual(result.raw_groups, 0)
        self.assertTrue(all((group / "images").is_dir() for group in (complete, incomplete)))

    def test_a_group_whose_shared_archives_cannot_be_removed_is_counted_as_failed(self):
        blocked = [self.cache.group("blocked-%d" % age, [], days_ago=age) / "images" for age in (5, 4)]
        later = self.cache.group("later", [], days_ago=3) / "images"
        for images in blocked + [later]:
            images.mkdir()
        rmdir = os.rmdir

        def block_the_earlier_archives(path, **kwargs):
            if Path(path) in blocked:
                raise PermissionError(errno.EACCES, "cannot remove an archive directory")
            return rmdir(path, **kwargs)

        with mock.patch.object(os, "rmdir", side_effect=block_the_earlier_archives):
            result = self.clean()
        self.assertTrue(all(path.is_dir() for path in blocked))
        self.assertFalse(later.exists())
        self.assertEqual((result.raw_groups, result.failed), (1, 2))

    def test_group_archive_cleanup_resumes_after_the_time_budget(self):
        group = self.cache.group("g1", [])
        archive = group / "images" / "ci.tar.gz"
        archive.parent.mkdir()
        archive.write_bytes(b"fixture")

        cut = self.clean(deadline=1, clock=lambda: 0 if archive.exists() else 1)

        self.assertFalse(cut.complete)
        self.assertEqual((cut.raw_groups, cut.failed), (0, 0))
        self.assertFalse(archive.exists())
        self.assertTrue(archive.parent.is_dir())
        self.assertEqual(self.clean().raw_groups, 1)
        self.assertFalse(archive.parent.exists())

    def test_an_ended_group_goes_with_its_parts_as_one(self):
        for n in range(5):
            self.cache.group("new-%d" % n, [], days_ago=0.1)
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

    def test_comparison_group_raw_cleanup_resumes_after_the_time_budget(self):
        part = self.cache.run("old-p1", 30, kind="mutation", group="old")
        old = self.cache.group("old", [part.name])
        report_path = part / "report.json"
        report = model.read_report(report_path)
        report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Survived", 1)],
                                                model.COMPLETE, "final")
        model.write_report(report_path, report)
        for n in range(5):
            self.cache.run("fresh-%d" % n, 1, kind="mutation", raw=False)
        log = part / "results" / "go" / "stream.log"
        allocated = log.stat().st_blocks * 512

        cut = self.clean(deadline=1, clock=lambda: 0 if log.exists() else 1)

        self.assertFalse(cut.complete)
        self.assertEqual((cut.groups, cut.raw, cut.failed, cut.bytes), (0, 0, 0, allocated))
        self.assertTrue((part / "server" / "calls.log").is_file())
        resumed = self.clean()
        self.assertEqual((resumed.groups, resumed.raw, resumed.failed), (0, 1, 0))
        self.assertTrue((old / "group.json").is_file())
        self.assertTrue(report_path.is_file())
        self.assertFalse((part / "server").exists())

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


class TrashTest(RetentionCase):
    def test_a_run_leaves_the_cache_whole_before_its_files_are_deleted(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        old = self.cache.run("old", 30)
        real = os.unlink

        def deleted(path, **kwargs):
            # what a reader of the cache sees while the files go: nothing of the run
            self.assertFalse(old.exists())
            real(path, **kwargs)

        with mock.patch.object(os, "unlink", side_effect=deleted) as remove:
            result = self.clean()
        self.assertTrue(remove.called)
        self.assertEqual(result.runs, 1)
        self.assertEqual(self.names(self.config.home / retention.TRASH), [])

    def test_a_run_that_cannot_be_moved_out_stays_whole(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        old = self.cache.run("old", 30)
        before = self.names(old)
        with mock.patch.object(retention.os, "rename", side_effect=OSError("another file system")):
            result = self.clean()
        self.assertEqual((result.runs, result.failed, result.bytes), (0, 1, 0))
        self.assertEqual(self.names(old), before)

    def test_bytes_a_deletion_left_in_the_trash_count_when_they_go(self):
        for n in range(5):
            self.cache.run("newer-%d" % n, 0.1)
        old = self.cache.run("old", 30)
        held = retention._usage(old)
        with mock.patch.object(os, "unlink", side_effect=OSError("cannot unlink")):
            first = self.clean()
        self.assertEqual((first.runs, first.bytes), (1, 0))  # gone from the cache, not yet from the disk
        self.assertFalse(old.exists())
        second = self.clean()
        self.assertGreaterEqual(second.bytes, held)
        self.assertTrue(second)
        self.assertRegex(second.text(), r"^what an earlier cleanup left in its trash: \d+ KiB$")
        self.assertEqual(self.names(self.config.home / retention.TRASH), [])

    def test_a_group_whose_part_cannot_be_moved_out_resumes_on_the_next_pass(self):
        for n in range(5):
            self.cache.group("new-%d" % n, [], days_ago=0.1)
        self.cache.run("g1-p1", 30, group="g1")
        stuck = self.cache.run("g1-p2", 20, group="g1")
        self.cache.group("g1", ["g1-p1", "g1-p2"])
        real = os.rename

        def part_stuck(source, target):
            if Path(source) == stuck:
                raise OSError("busy")
            return real(source, target)

        with mock.patch.object(retention.os, "rename", side_effect=part_stuck):
            result = self.clean()
        self.assertEqual((result.groups, result.failed), (1, 1))
        self.assertFalse((self.config.groups_dir / "g1").exists())
        self.assertEqual(self.names(self.config.runs_dir), ["g1-p2"])
        self.clean()
        self.assertFalse(stuck.exists())

    def test_group_retirements_accumulate_pending_parts_failures_and_removed_bytes(self):
        for n in range(5):
            self.cache.group("new-%d" % n, [], days_ago=1)
        old_parts = [self.cache.run("old-p%d" % n, 40, kind="mutation", group="old") for n in (1, 2)]
        self.cache.group("old", [part.name for part in old_parts], days_ago=40)
        rename = os.rename
        blocked = set(old_parts)

        def sometimes_busy(source, target):
            if Path(source) in blocked:
                raise OSError(errno.EBUSY, "fixture path is busy")
            return rename(source, target)

        with mock.patch.object(os, "rename", side_effect=sometimes_busy):
            initial = self.clean()
        self.assertEqual((initial.groups, initial.failed), (1, 2))

        failures = [self.cache.group("blocked-%d" % age, [], days_ago=age) for age in (34, 33)]
        later = []
        for age in (32, 31):
            name = "retired-%d" % age
            part = self.cache.run(name + "-p1", age, kind="mutation", group=name)
            group = self.cache.group(name, [part.name], days_ago=age)
            payload = part / "src" / "payload"
            payload.write_bytes(b"x" * 8192)
            later.extend((part, group))
        allocated = sum(retention.dir_bytes(path) for path in later)
        blocked.update(failures)
        with mock.patch.object(os, "rename", side_effect=sometimes_busy):
            dry = self.clean(dry_run=True)
            self.assertEqual((dry.runs, dry.groups, dry.raw, dry.failed), (0, 4, 0, 0))
            self.assertTrue(all(path.exists() for path in old_parts + failures + later))
            applied = self.clean()
        self.assertEqual((applied.runs, applied.groups, applied.raw, applied.failed), (0, 2, 0, 4))
        self.assertGreaterEqual(applied.bytes, allocated)
        self.assertTrue(all(path.exists() for path in old_parts + failures))
        self.assertTrue(all((path / "results" / "go" / "stream.log").is_file() for path in old_parts))
        self.assertFalse(any(path.exists() for path in later))

        resumed = self.clean()
        self.assertEqual((resumed.runs, resumed.groups, resumed.failed), (0, 2, 0))
        self.assertFalse(any(path.exists() for path in old_parts + failures))

    def test_a_group_retirement_cut_after_rename_does_not_promote_its_parts(self):
        for n in range(5):
            self.cache.group("new-%d" % n, [], days_ago=1)
        child = self.cache.run("old-p1", 30, kind="mutation", group="old")
        old = self.cache.group("old", [child.name])

        first = retention.automatic(self.config, now=NOW, clock=lambda: 0 if old.exists() else 100)
        self.assertFalse(first.complete)
        self.assertFalse(old.exists())
        self.assertTrue(child.exists())

        for n in range(5):
            newer = self.config.groups_dir / ("new-%d" % n)
            newer.rename(self.root / newer.name)
        self.clean()
        self.assertFalse(child.exists())

    def test_what_a_pass_cut_off_left_in_the_trash_is_deleted_by_the_next(self):
        left = self.config.home / retention.TRASH / "tmp1" / "old"
        left.mkdir(parents=True)
        (left / "report.json").write_text("{}")
        self.clean(dry_run=True)
        self.assertTrue(left.is_dir())
        self.clean()
        self.assertEqual(self.names(self.config.home / retention.TRASH), [])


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
        oldest = self.config.runs_dir / "unit-5"
        cut = retention.automatic(self.config, now=NOW, clock=lambda: 0 if oldest.exists() else 100)
        self.assertFalse(cut.complete)
        self.assertEqual(cut.runs, 1)
        self.assertFalse((self.config.home / retention.STAMP).exists())
        self.assertTrue(any((self.config.home / retention.TRASH).iterdir()))
        rest = retention.automatic(self.config, now=NOW + 60)
        self.assertTrue(rest.complete)
        self.assertEqual(cut.raw + rest.raw, 5)
        self.assertEqual(self.names(self.config.home / retention.TRASH), [])

    def test_inventory_stops_reading_plans_after_its_budget(self):
        read = retention._json_object
        plans = []

        def reading(path):
            if path.name == "plan.json":
                plans.append(path)
            return read(path)

        with mock.patch.object(retention, "_json_object", side_effect=reading):
            cut = retention.automatic(self.config, now=NOW, clock=lambda: 100 if plans else 0)
        self.assertFalse(cut.complete)
        self.assertEqual(len(plans), 1)
        self.assertEqual(cut.runs, 0)
        self.assertFalse((self.config.home / retention.STAMP).exists())

    def test_inventory_stops_enumerating_runs_and_groups_after_its_budget(self):
        for n in range(3):
            self.cache.group("group-%d" % n, [])
        scandir = os.scandir
        for parent in (self.config.runs_dir, self.config.groups_dir):
            with self.subTest(directory=parent.name):
                visited = []

                @contextlib.contextmanager
                def scan(path):
                    with scandir(path) as entries:
                        if path != parent:
                            yield entries
                            return

                        def read_entries():
                            for entry in entries:
                                visited.append(entry.name)
                                yield entry

                        yield read_entries()

                with mock.patch.object(os, "scandir", side_effect=scan):
                    cut = self.clean(deadline=1, clock=lambda: int(bool(visited)))
                self.assertFalse(cut.complete)
                self.assertEqual(len(visited), 1)
                self.assertEqual((cut.runs, cut.groups, cut.raw), (0, 0, 0))

    def test_slow_comparison_does_not_prevent_independent_cleanup_or_retirement(self):
        from progon import acceptance, estimate, group

        old_part = self.cache.run("old-p1", 30, kind="mutation", group="old")
        previous = self.cache.group("old", [old_part.name])
        report_path = old_part / "report.json"
        report = model.read_report(report_path)
        report["mutation"] = model.new_mutation("test", [model.new_mutant("a", "f", "m", "Survived", 1)],
                                                model.COMPLETE, "final")
        model.write_report(report_path, report)
        for number in range(5):
            self.cache.run("new-%d" % number, 0.1, kind="mutation")
        standalone = self.cache.run("standalone", 31, kind="mutation")
        plan = standalone / "plan.json"
        store.write_json(plan, dict(store.read_json(plan), work={"basis": "lines", "weight": 2}))
        os.utime(plan, (NOW - 31 * DAY, NOW - 31 * DAY))
        standalone_report = model.read_report(standalone / "report.json")
        standalone_report["meta"]["seconds"] = 10
        standalone_report["mutation"] = model.new_mutation(
            "test", [model.new_mutant("b", "standalone.py", "m", "Killed", 1)], model.COMPLETE, "final")
        model.write_report(standalone / "report.json", standalone_report)

        elapsed = 0
        read_report = model.read_report

        def slow_report(path):
            nonlocal elapsed
            if Path(path) == report_path:
                elapsed = 100
            return read_report(path)

        for name, retired in (("unit-0", 2), ("newly-due", 0)):
            with self.subTest(run=name):
                if name == "newly-due":
                    self.cache.run(name, 3, project="other")
                elapsed = 0
                with mock.patch.object(model, "read_report", side_effect=slow_report):
                    cut = retention.automatic(self.config, now=NOW, clock=lambda: elapsed)
                self.assertFalse(cut.complete)
                self.assertEqual((cut.runs, cut.failed), (retired, 0))
                self.assertFalse((self.config.runs_dir / name / "results").exists())
                self.assertFalse((self.config.runs_dir / "unit-5").exists())
                self.assertFalse(standalone.exists())
                self.assertEqual(estimate.speed(self.config.runs_dir, "demo", "mutation", "lines"), (5, 1))
                evidence = acceptance.kept_evidence(self.config, "demo", "mutation")
                self.assertIn(("standalone", ("standalone.py",)),
                              [(record["id"], tuple(record["unknown"])) for record in evidence])
                self.assertTrue(report_path.is_file())
                self.assertTrue((old_part / "results").is_dir())
                self.assertFalse((self.config.home / retention.STAMP).exists())

        self.assertTrue(retention.automatic(self.config, now=NOW).complete)
        upcoming = dict(group.load(previous), group_id="upcoming", created=NOW)
        self.assertEqual(group.previous_group(self.config, upcoming)[0], "old")

    def test_no_second_pass_when_another_went_through_while_this_one_waited_for_the_lock(self):
        @contextlib.contextmanager
        def turn_after_another(home, wait, **_):
            (Path(home) / retention.STAMP).touch()
            os.utime(Path(home) / retention.STAMP, (NOW, NOW))
            yield True

        with mock.patch.object(retention, "_locked", turn_after_another):
            self.assertIsNone(retention.automatic(self.config, now=NOW + 1))
        self.assertEqual(len(self.names(self.config.runs_dir)), 6)

    def test_a_pass_another_went_through_after_this_one_read_the_clock_is_not_repeated(self):
        @contextlib.contextmanager
        def turn_after_another(home, wait, **_):
            (Path(home) / retention.STAMP).touch()
            os.utime(Path(home) / retention.STAMP, (NOW - 5, NOW - 5))
            yield True

        with mock.patch.object(retention, "_locked", turn_after_another), \
                mock.patch.object(retention.time, "time", side_effect=[NOW - 10, NOW]):
            self.assertIsNone(retention.automatic(self.config))
        self.assertEqual(len(self.names(self.config.runs_dir)), 6)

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


MIB = 1024 ** 2


class RoomTest(RetentionCase):
    def recorded(self, run_id, days_ago, size, kind="unit"):
        self.cache.run(run_id, days_ago, kind=kind, state={"status": "finished", "exit": 0,
                                                           "finished": NOW - days_ago * DAY, "results_disk_bytes": size})

    def test_the_results_are_those_the_last_finished_run_of_the_project_and_kind_recorded(self):
        self.assertEqual(retention.results_bytes(self.config, "demo", "unit"), (None, None))
        self.recorded("older", 3, 900 * MIB)
        self.recorded("last", 1, 20 * MIB)
        self.recorded("other-kind", 0.5, 700 * MIB, kind="mutation")
        self.assertEqual(retention.results_bytes(self.config, "demo", "unit"), (20 * MIB, "last"))
        # a run that finished later without a figure (its results did not arrive whole) is the last: no figure
        self.cache.run("no-figure", 0.2)
        self.assertEqual(retention.results_bytes(self.config, "demo", "unit"), (None, "no-figure"))

    def test_the_need_is_the_larger_of_the_send_archive_and_twice_the_results_and_the_margin(self):
        self.recorded("last", 1, 100 * MIB)
        # the archive (300 MiB) beats the results twice (200 MiB): 364 MiB
        retention.ensure_room(self.config, "demo", "unit", 300 * MIB, [].append, free=lambda path: 364 * MIB)
        # the results twice beat a small archive: 264 MiB, so 263 MiB is too little even after the cleanup
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "unit", 10 * MIB, [].append, free=lambda path: 263 * MIB)
        reason = caught.exception.reason
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("snapshot", EXIT_INFRASTRUCTURE))
        # what the refusal must name: an estimate, where, what is free, what is needed and its parts, the largest
        # runs, and the cleanup with its note
        for part in ("estimated", str(self.config.runs_dir), "263 MiB free", "needs 264 MiB", "10 MiB", "200 MiB",
                     "100 MiB", "(last)", "64 MiB", "largest in the cache: last (", retention.CLEAN_ADVICE):
            self.assertIn(part, reason)

    def test_no_recorded_results_ask_the_default(self):
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: 575 * MIB)
        for part in ("needs 576 MiB", "512 MiB", "256 MiB", "no finished run of demo unit"):
            self.assertIn(part, caught.exception.reason)
        self.cache.run("no-figure", 0.2)  # the last run recorded nothing: the default too
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: 575 * MIB)
        self.assertIn("needs 576 MiB", caught.exception.reason)

    def test_the_free_space_is_the_runs_filesystems(self):
        # (progon-264) the archives and the results are written under runs/, which may be another filesystem
        frees = {str(self.config.runs_dir): 10 * MIB, str(self.config.home): 10 * 1024 ** 3}
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: frees[str(path)])
        self.assertIn("free on the disk of %s;" % self.config.runs_dir, caught.exception.reason)
        frees = {str(self.config.runs_dir): 10 * 1024 ** 3, str(self.config.home): 10 * MIB}
        retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: frees[str(path)])

    def test_a_split_asks_its_parts_archives_together_and_each_parts_results(self):
        self.recorded("last", 1, 50 * MIB, kind="mutation")
        retention.ensure_room(self.config, "demo", "mutation", 30 * MIB, [].append, parts=3,
                              free=lambda path: 364 * MIB)
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "mutation", 30 * MIB, [].append, parts=3,
                                  free=lambda path: 363 * MIB)
        for part in ("needs 364 MiB", "30 MiB", "3 parts", "300 MiB", "50 MiB a part"):
            self.assertIn(part, caught.exception.reason)

    def test_independent_parts_use_their_own_result_estimates(self):
        self.recorded("last-unit", 1, 2 * MIB)
        self.recorded("last-integration", 1, 5 * MIB, kind="integration")
        keys = [("demo", "unit"), ("demo", "integration")]
        retention.ensure_room(self.config, "group", "run", MIB, [].append, parts=2, part_keys=keys,
                              free=lambda path: 78 * MIB)
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "group", "run", MIB, [].append, parts=2, part_keys=keys,
                                  free=lambda path: 77 * MIB)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("snapshot", EXIT_INFRASTRUCTURE))

    def test_too_little_room_cleans_at_once_then_refuses(self):
        for n in range(6):
            self.cache.run("unit-%d" % n, 20 + n)
        (self.config.home / retention.STAMP).touch()  # a pass just ran: a forced one goes all the same
        lines = []
        with self.assertRaises(ProgonError):
            retention.ensure_room(self.config, "demo", "unit", MIB, lines.append, free=lambda path: 10 * MIB)
        self.assertEqual(len(lines), 1)
        self.assertEqual(len(self.names(self.config.runs_dir)), 5)

    def test_enough_room_cleans_nothing(self):
        self.cache.run("old", 30)
        with mock.patch.object(retention, "automatic") as forced:
            retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: 2 * 1024 ** 3)
        forced.assert_not_called()
        self.assertTrue((self.config.runs_dir / "old" / "results").exists())

    def test_a_cleanup_that_makes_room_lets_the_run_go(self):
        frees = iter([10, 2 * 1024 ** 3])
        retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: next(frees))

    def test_a_forced_pass_that_fails_says_so_and_still_checks_again(self):
        frees = iter([10, 2 * 1024 ** 3])
        lines = []
        with mock.patch.object(retention, "automatic", side_effect=OSError(28, "No space left on device")):
            retention.ensure_room(self.config, "demo", "unit", MIB, lines.append, free=lambda path: next(frees))
        self.assertEqual(lines, ["progon: run cache: the cleanup failed: [Errno 28] No space left on device"])

    def test_a_forced_pass_gives_up_on_a_lock_held_past_its_time(self):
        handle = os.open(self.config.home / retention.LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, handle)
        fcntl.flock(handle, fcntl.LOCK_EX)
        ticks = iter([0, 0, retention.ROOM_PASS_SECONDS + 1])
        with mock.patch.object(retention.time, "sleep"):
            self.assertIsNone(retention.automatic(self.config, now=NOW, clock=lambda: next(ticks), force=True))

    def test_the_forced_pass_stops_at_its_time_also_in_the_trash(self):
        for name in ("a", "b"):
            (self.config.home / retention.TRASH / name).mkdir(parents=True)
        ticks = iter([0] + [retention.ROOM_PASS_SECONDS + 1] * 50)
        result = retention.automatic(self.config, now=NOW, clock=lambda: next(ticks), force=True)
        self.assertFalse(result.complete)
        self.assertEqual(len(list((self.config.home / retention.TRASH).iterdir())), 2)  # left to the next pass
        self.assertFalse((self.config.home / retention.STAMP).exists())

    def test_the_forced_pass_does_not_start_a_removal_once_keeping_evidence_took_its_time(self):
        from progon import acceptance

        self.cache.run("old", 400)  # due whole: the newest runs of its project and kind are kept
        for n in range(retention.KEEP_NEWEST):
            self.cache.run("new-%d" % n, 0.1)
        now = [0]

        def keeping(*args, **kwargs):
            now[0] = retention.ROOM_PASS_SECONDS + 1
            return True
        with mock.patch.object(acceptance, "keep_evidence", side_effect=keeping):
            result = retention.automatic(self.config, now=NOW, clock=lambda: now[0], force=True)
        self.assertFalse(result.complete)
        self.assertEqual(result.runs, 0)
        self.assertTrue((self.config.runs_dir / "old").is_dir())

    def test_the_largest_shown_are_not_the_refused_runs_own(self):
        self.cache.run("kept", 3)
        mine = self.cache.run("mine", 0)
        (mine / "src" / "big").write_bytes(b"x" * (2 * MIB))
        with self.assertRaises(ProgonError) as caught:
            retention.ensure_room(self.config, "demo", "unit", MIB, [].append, free=lambda path: 0, own=[mine])
        self.assertIn("largest in the cache: kept (", caught.exception.reason)
        self.assertNotIn("mine (", caught.exception.reason)

    def test_the_full_disk_line(self):
        with mock.patch.object(retention, "_free_bytes", return_value=3 * MIB):
            text = retention.no_space_text("/c/runs/r1")
            self.assertEqual(text, "no space left on the disk of /c/runs/r1 (3 MiB free): free space, or remove "
                                   "older runs with " + retention.CLEAN_ADVICE)
            deep = "/c/" + "d" * 300
            text = retention.no_space_text(deep)
        self.assertIn("..." + deep[-(retention.PATH_SHOWN - 3):] + " (3 MiB free)", text)  # a long path keeps the rest
        self.assertLessEqual(len("while finishing the run: " + text), 300)  # a stage's reason is cut at 300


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
            self.assertFalse((self.config.home / retention.LOCK).exists())
            code, lines = self.command(["--days=5"])
            self.assertRegex(lines[0], r"^removed 2 runs and the raw results of 5 runs: \d+ KiB$")
            self.assertEqual(self.command([])[1],
                             ["nothing to remove: runs stay 14 days, their raw results 2, and the 5 newest of each "
                              "project and kind stay"])

    def test_shorter_days_override_removes_raw_results_from_a_retained_run(self):
        run = self.cache.run("recent", 1.5)
        logfile = run / "results" / "go" / "stream.log"
        with mock.patch("time.time", return_value=NOW):
            code, _ = self.command([])
            self.assertEqual(code, 0)
            self.assertTrue(logfile.is_file())
            dry_code, dry_lines = self.command(["--dry-run", "--days=1"])
            self.assertTrue(logfile.is_file())
            code, lines = self.command(["--days=1"])

        self.assertEqual((dry_code, code), (0, 0))
        self.assertRegex(dry_lines[0], r"^would remove the raw results of 1 run: \d+ KiB$")
        self.assertRegex(lines[0], r"^removed the raw results of 1 run: \d+ KiB$")
        self.assertEqual(self.names(run), sorted(COMPACT))

    def test_wrong_arguments(self):
        for args in (["--days"], ["--days", "-1"], ["--days", "0"], ["--days=00"], ["--days", "two"], ["--all"],
                     ["last"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                self.command(args)

    def test_dry_run_counts_after_an_active_cleanup_releases_the_lock(self):
        expired = self.cache.run("expired", 3)
        flock = fcntl.flock
        with (self.config.home / retention.LOCK).open("wb") as held:
            flock(held, fcntl.LOCK_EX)

            def finish_cleanup_on_blocking_request(fd, operation):
                if operation in (fcntl.LOCK_SH, fcntl.LOCK_EX):
                    expired.rename(self.root / "already-cleaned")
                    flock(held, fcntl.LOCK_UN)
                return flock(fd, operation)

            with mock.patch.object(fcntl, "flock", side_effect=finish_cleanup_on_blocking_request):
                result = retention.clean(self.config, dry_run=True)
        self.assertEqual((result.runs, result.raw), (0, 0))
        self.assertTrue((self.root / "already-cleaned").is_dir())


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
        err = io.StringIO()
        with mock.patch.object(retention, "automatic", side_effect=PermissionError(13, "Permission denied")), \
                mock.patch.object(retention, "ensure_room") as room, contextlib.redirect_stderr(err):
            cli._clean_cache(self.config)
        self.assertEqual(err.getvalue(), "progon: run cache: the cleanup failed: [Errno 13] Permission denied\n")
        room.assert_not_called()  # asked once the snapshot is made (prepare)

    def test_a_full_disk_met_anywhere_is_one_line_without_a_traceback(self):
        err = io.StringIO()
        with mock.patch.object(cli, "_main", side_effect=OSError(28, "No space left on device", "/c/runs/r1/x")), \
                mock.patch.object(retention, "_free_bytes", return_value=0), contextlib.redirect_stderr(err):
            code = cli.main(["demo", "unit"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(err.getvalue(), "progon: no space left on the disk of /c/runs/r1/x (0 KiB free): free space, "
                                         "or remove older runs with %s\n" % retention.CLEAN_ADVICE)

    def test_a_full_disk_without_a_path_is_said_of_the_runs(self):
        # (progon-264) a snapshot's write (relative to an open directory) names no file: it is one into the runs
        err = io.StringIO()
        with mock.patch.object(cli, "_main", side_effect=OSError(28, "No space left on device")), \
                mock.patch.object(cli, "load_config", return_value=self.config), \
                mock.patch.object(retention, "_free_bytes", return_value=0), contextlib.redirect_stderr(err):
            code = cli.main(["demo", "unit"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("no space left on the disk of %s (" % self.config.runs_dir, err.getvalue())


if __name__ == "__main__":
    unittest.main()
