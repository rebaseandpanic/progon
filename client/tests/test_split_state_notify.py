"""Split groups: each part keeps its own incremental state; notify_command fires once per group."""

import errno
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import model, state, store
from progon.orchestrate import _notify


class PartStateTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def test_each_part_selection_has_its_own_stable_directory(self):
        a = {"targets": ["./calc"], "since": None}
        b = {"targets": ["./util"], "since": None}
        self.assertEqual(state.part_directory(self.root, a), state.part_directory(self.root, dict(a)))
        self.assertNotEqual(state.part_directory(self.root, a), state.part_directory(self.root, b))

    def test_a_part_prefers_its_own_state_and_falls_back_to_the_unsplit_one(self):
        base = self.root / "base"
        part = state.part_directory(base, {"targets": ["./calc"]})
        base.mkdir()
        (base / "cache.json").write_text("unsplit")
        copied, source = state.restore_first([part, base], ["cache.json"], self.root / "t1")
        self.assertEqual((copied, source, (self.root / "t1" / "cache.json").read_text()), (["cache.json"], {"cache.json": base}, "unsplit"))
        part.mkdir(parents=True)
        (part / "cache.json").write_text("part")
        copied, source = state.restore_first([part, base], ["cache.json"], self.root / "t2")
        self.assertEqual((source, (self.root / "t2" / "cache.json").read_text()), ({"cache.json": part}, "part"))

    def test_nothing_kept_restores_nothing(self):
        self.assertEqual(state.restore_first([self.root / "x"], ["cache.json"], self.root / "t"), ([], {}))


class Config:
    def __init__(self, root):
        self.home = root  # the run cache's kept evidence (acceptance.history)
        self.runs_dir = root / "runs"
        self.groups_dir = root / "groups"
        self.notify_command = None


class GroupNotifyTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.config = Config(self.root)
        self.config.notify_command = ["sh", "-c", 'printf "%s %s\\n" "$PROGON_RUN_ID" "$PROGON_EXIT" >> "$0"',
                                      str(self.root / "notified.txt")]
        group_dir = self.config.groups_dir / "demo-g"
        group_dir.mkdir(parents=True)
        parts = []
        for number in (1, 2):
            run_id = "demo-g-p%d" % number
            parts.append({"part": number, "run_id": run_id, "selection_text": "./p%d" % number})
            run_dir = self.config.runs_dir / run_id
            run_dir.mkdir(parents=True)
            store.write_json(run_dir / "plan.json", {"run_id": run_id})
            # Both parts are running: their supervisor process is alive (this test's own).
            store.update_state(run_dir, status="running", pid=os.getpid(), pid_identity=store.process_identity(os.getpid()))
        store.write_json(group_dir / "group.json", {"group_id": "demo-g", "project": "demo", "kind": "mutation",
                                                   "adapter": "gomutants", "parts": parts})

    def finish(self, number, status):
        run_dir = self.config.runs_dir / ("demo-g-p%d" % number)
        report = model.new_report({"run_id": run_dir.name, "project": "demo", "kind": "mutation"})
        report["mutation"] = {"mutants": [model.new_mutant("1", "a.go", "X", status, 3)]}
        model.write_report(run_dir / "report.json", report)
        store.update_state(run_dir, status="finished", exit=0)
        _notify(self.config, run_dir, {"background": True, "run_id": run_dir.name,
                                       "group": {"id": "demo-g", "part": number, "parts": 2}}, 0)

    def notified(self):
        path = self.root / "notified.txt"
        return path.read_text().splitlines() if path.is_file() else []

    def test_one_notification_with_the_group_result_after_the_last_part(self):
        self.finish(1, "Killed")
        self.assertEqual(self.notified(), [])
        self.finish(2, "Pending")  # nothing measured in part 2: the group is not green
        self.assertEqual(self.notified(), ["demo-g 1"])
        _notify(self.config, self.config.runs_dir / "demo-g-p2",
                {"background": True, "run_id": "demo-g-p2", "group": {"id": "demo-g", "part": 2, "parts": 2}}, 0)
        self.assertEqual(self.notified(), ["demo-g 1"])
        self.assertIn("group demo-g", (self.config.groups_dir / "demo-g" / "summary.txt").read_text())

    def test_a_lost_part_does_not_hold_back_the_notification(self):
        store.update_state(self.config.runs_dir / "demo-g-p2", status="running", pid=None)
        self.finish(1, "Killed")
        self.assertEqual(self.notified(), ["demo-g 2"])

    def test_a_failed_summary_write_leaves_the_group_eligible_for_notification(self):
        self.finish(1, "Killed")
        original = Path.write_text

        def disk_full(path, *args, **kwargs):
            if path.name == "summary.txt" or path.name.startswith(".summary.txt."):
                raise OSError(errno.ENOSPC, "disk full")
            return original(path, *args, **kwargs)

        with (mock.patch.object(Path, "write_text", disk_full), mock.patch("progon.orchestrate.time.sleep"),
              self.assertRaises(OSError)):
            self.finish(2, "Killed")
        self.assertEqual(self.notified(), [])
        self.finish(2, "Killed")
        self.assertEqual(self.notified(), ["demo-g 0"])

    def test_the_only_finisher_retries_a_transient_summary_write_failure(self):
        self.finish(1, "Killed")
        original = Path.write_text
        failures = [OSError(errno.ENOSPC, "disk full")]

        def disk_full_once(path, *args, **kwargs):
            if path.name.startswith(".summary.txt.") and failures:
                raise failures.pop()
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "write_text", disk_full_once), mock.patch("progon.orchestrate.time.sleep"):
            self.finish(2, "Killed")
        self.assertEqual(failures, [])
        self.assertEqual(self.notified(), ["demo-g 0"])

    def test_the_only_finisher_notifies_when_a_prepared_part_becomes_abandoned(self):
        second = self.config.runs_dir / "demo-g-p2"
        store.update_state(second, status="prepared", pid=None, pid_identity=None)
        plan = second / "plan.json"
        mtime = plan.stat().st_mtime

        def expire(_):
            expired = mtime - store.START_GRACE_SECONDS - 1
            os.utime(plan, (expired, expired))

        with mock.patch("progon.orchestrate.time.sleep", side_effect=expire):
            self.finish(1, "Killed")
        self.assertEqual(self.notified(), ["demo-g 2"])


class GroupNotifyTailTest(unittest.TestCase):
    """Row 59: the group's summary.txt that notify_command gets ends with the lines of accepting. Every part finished:
    the filter is on (each part has its context in plan.json, the registry beside the profile has an entry whose full
    fingerprint is a survivor's, its source in snapshot-files.json). A lost part: nothing filtered, the part named."""

    def setUp(self):
        from progon import acceptance, registry
        from tests.test_acceptance import ORIGINS, Runs, context, mutant
        self.runs = Runs(self)
        repo, self.profile = self.runs.repository()
        self.context = context(profile=str(self.profile), group="demo-g")
        self.mutants = [dict(mutant(n, position={"line": n}), mutatorName="Boundary") for n in (1, 2)]
        form = acceptance.canonical(self.mutants[0], self.context, ORIGINS)
        digest = acceptance.digest_of(form)
        registry.apply(self.profile, "demo", cwd=repo, add=[{
            "id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
            "readable": {"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                         "mutator": "Boundary"},
            "reason": "equivalent", "run": "demo-old", "date": "2026-12-01T09:00:00Z"}])
        self.config = Config(self.runs.home)
        self.config.notify_command = ["sh", "-c", 'printf "%s\\n" "$PROGON_SUMMARY" >> "$0"',
                                      str(self.runs.root / "notified.txt")]

    def group(self, second):
        infos = []
        for number, status in ((1, "finished"), (2, second)):
            run_id = "demo-g-p%d" % number
            run_dir = self.runs.run(run_id, status, [self.mutants[number - 1]], self.context,
                                    group={"id": "demo-g", "part": number, "parts": 2})
            if status == "finished":
                report = model.read_report(run_dir / "report.json")
                report["meta"] = dict(report["meta"], project="demo", kind="mutation")
                model.write_report(run_dir / "report.json", report)
            infos.append({"part": number, "run_id": run_id, "selection_text": "./p%d" % number})
        directory = self.config.groups_dir / "demo-g"
        directory.mkdir()
        store.write_json(directory / "group.json", {"group_id": "demo-g", "project": "demo", "kind": "mutation",
                                                    "adapter": "mutmut", "parts": infos})
        _notify(self.config, self.config.runs_dir / "demo-g-p1",
                {"background": True, "run_id": "demo-g-p1", "group": {"id": "demo-g", "part": 1, "parts": 2}}, 0)
        summary = directory / "summary.txt"
        self.assertEqual((self.runs.root / "notified.txt").read_text().splitlines(), [str(summary)])
        return summary.read_text().splitlines()

    def test_every_part_finished_the_accepted_survivor_is_hidden(self):
        lines = self.group("finished")
        self.assertEqual(lines[-3:], ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                                      "1 accepted — reasons: progon show demo-g --accepted",
                                      'to accept a survivor: progon accept demo-g <handle>... --reason "..."'])

    def test_a_lost_part_filters_nothing_and_is_named(self):
        lines = self.group("lost")
        self.assertEqual(lines[-1], "accepted survivors are hidden once the run is finished "
                                    "(part 2 (demo-g-p2) is lost)")
        self.assertFalse([line for line in lines if line.startswith("survived ") or "accepted —" in line])


if __name__ == "__main__":
    unittest.main()
