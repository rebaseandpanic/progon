"""Mapping what the server side of a run came to (the outcome of a grant) to stages and exit codes."""

import shutil
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.go import GoAdapter
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT
from progon.orchestrate import CALLS_LOG, DIAGNOSTICS_FILE, _finalize, new_outcome
from progon.summary import verdict

EDGE_REPORT = Path(__file__).parent / "fixtures" / "go" / "edge-report"
DIAGNOSTICS = Path(__file__).parent / "fixtures" / "diagnostics" / "fixture-cleanup-refused.json"
INITIAL_RUN = Path(__file__).parent / "fixtures" / "mutation" / "initial-run"
PLAN = {"run_id": "demo-unit-1", "timeout_seconds": 900, "options": {}, "selection": {}, "baseline": False}


class FinalizeTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        (self.run_dir / "results" / "progon").mkdir(parents=True)
        (self.run_dir / "server").mkdir()
        (self.run_dir / CALLS_LOG).write_text("")
        self.outcome = new_outcome()
        self.summary()

    def summary(self, **fields):
        self.outcome = dict(new_outcome(), run_state="exited", vm="vm1", grant_id="g", cleanup="released",
                            container_exit=0)
        self.outcome.update(fields)

    def stages(self, *rows):
        (self.run_dir / "results" / "progon" / "stages.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))

    def finalize(self, cancelled=False, activity=None, seconds=None, live_broker=None):
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit", "seconds": seconds})
        _finalize(report, self.run_dir, PLAN, GoAdapter(), self.outcome, cancelled, activity, live_broker)
        return report

    def failed_stage(self, report):
        return next(s for s in report["stages"] if s["status"] == "fail")

    def test_a_failed_release_is_an_infrastructure_failure_even_when_the_tests_passed(self):
        self.stages(("test", "ok", "0", "1"))
        self.summary(cleanup="release failed: cleanup_pending")
        report = self.finalize()
        stage = self.failed_stage(report)
        self.assertEqual(stage["name"], "release")
        self.assertIn("cleanup_pending", stage["reason"])
        self.assertEqual(verdict(report)[0], 2)

    def test_a_released_grant_adds_no_stage(self):
        self.stages(("test", "ok", "0", "1"))
        self.assertFalse([s for s in self.finalize()["stages"] if s["name"] == "release"])

    def test_capacity_refusal_is_the_quota_stage(self):
        self.summary(run_state=None, refusal={"code": "insufficient_capacity"}, grant_id=None)
        self.assertEqual(self.failed_stage(self.finalize())["name"], "quota")

    def test_capacity_refusal_gives_progon_advice(self):
        refusal = {"code": "insufficient_capacity",
                   "vm_reasons": {"vm1": {"reason": "insufficient_capacity"}, "vm2": {"reason": "insufficient_capacity"}}}
        self.summary(run_state=None, refusal=refusal, grant_id=None)
        reason = self.failed_stage(self.finalize())["reason"]
        self.assertEqual(reason, "refused: insufficient_capacity (vm1: insufficient_capacity, vm2: insufficient_capacity); "
                                 "the VMs are busy; retry later, or wait for capacity with --quota-wait S "
                                 "(quota_wait_seconds in the profile)")

    def test_a_drained_vm_is_named_with_its_reason(self):
        refusal = {"code": "draining", "vm_reasons": {"vm1": {"reason": "draining", "drain_reason": "docker upgrade"},
                                                      "vm2": {"reason": "draining", "drain_reason": None}}}
        self.summary(run_state=None, refusal=refusal, grant_id=None)
        stage = self.failed_stage(self.finalize())
        self.assertEqual(stage["name"], "quota")
        self.assertTrue(stage["reason"].startswith(
            "refused: draining (vm1: draining (docker upgrade), vm2: draining); the VMs are drained for maintenance"))

    def test_an_expired_quota_wait_says_so(self):
        self.summary(run_state=None, refusal={"code": "insufficient_capacity", "quota_wait_expired": True})
        self.assertIn("within the quota wait", self.failed_stage(self.finalize())["reason"])

    def test_run_timeout_names_the_running_stage_and_exits_three(self):
        self.summary(run_state="timeout")
        self.stages(("preparation", "start", "", "1"), ("preparation", "ok", "0", "2"), ("test", "start", "", "3"))
        report = self.finalize()
        stage = self.failed_stage(report)
        self.assertEqual((stage["name"], stage.get("timeout")), ("test", True))
        self.assertEqual(verdict(report)[0], EXIT_TIMEOUT)

    def test_failed_preparation_reason_is_the_last_log_line(self):
        self.summary(container_exit=90)
        self.stages(("preparation", "start", "", "1"), ("preparation", "fail", "1", "2"))
        (self.run_dir / "results" / "progon" / "preparation.log").write_text("go: downloading x\ngo: module x: no network\n")
        report = self.finalize()
        stage = self.failed_stage(report)
        self.assertEqual((stage["name"], stage["reason"]), ("preparation", "exit 1: go: module x: no network"))
        self.assertTrue(stage["log"].endswith("preparation.log"))

    def test_an_error_names_its_stage_and_the_calls_log(self):
        self.summary(run_state=None, error={"stage": "server", "reason": "progon 0.2.0 speaks protocol 1, ..."})
        stage = self.failed_stage(self.finalize())
        self.assertEqual(stage["name"], "server")
        self.assertTrue(stage["log"].endswith(CALLS_LOG))

    def test_a_runner_that_never_started_is_the_image_stage_with_the_container_exit(self):
        self.summary(container_exit=125, oom_killed=False)
        stage = self.failed_stage(self.finalize())
        self.assertEqual(stage["name"], "image")
        self.assertIn("container exit 125", stage["reason"])

    def test_finished_tests_are_parsed(self):
        self.summary()
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        shutil.copytree(EDGE_REPORT, self.run_dir / "results" / "go")
        report = self.finalize()
        self.assertFalse([s for s in report["stages"] if s["status"] == "fail"])
        _, overall = model.totals(report["results"]["tests"])
        self.assertEqual(overall["failed"], 5)
        # The edge sample contains a test that hit the per-binary timeout.
        self.assertEqual(verdict(report)[0], EXIT_TIMEOUT)

    def test_nonzero_test_exit_without_failing_test_is_not_green(self):
        self.summary()
        self.stages(("test", "start", "", "1"), ("test", "done", "2", "4"))
        go = self.run_dir / "results" / "go"
        go.mkdir()
        (go / "test.jsonl").write_text('{"Action":"pass","Package":"p","Test":"TestA","Elapsed":0}\n')
        report = self.finalize()
        self.assertEqual(self.failed_stage(report)["name"], "test")
        self.assertNotEqual(verdict(report)[0], 0)

    def test_cancelled(self):
        self.summary(run_state="interrupted")
        self.stages(("test", "start", "", "1"))
        report = self.finalize(cancelled=True, seconds=42)
        self.assertEqual((self.failed_stage(report)["name"], self.failed_stage(report)["reason"]),
                         ("test", "cancelled during stage test after 42s"))

    def test_cancel_after_the_tests_completed_says_so(self):
        self.summary(run_state="interrupted")
        self.stages(("test", "start", "", "1"), ("test", "done", "0", "40"))
        go = self.run_dir / "results" / "go"
        go.mkdir()
        (go / "test.jsonl").write_text('{"Action":"pass","Package":"p","Test":"TestA","Elapsed":0}\n')
        report = self.finalize(cancelled=True, seconds=80)
        stage = self.failed_stage(report)
        self.assertEqual(stage["reason"], "cancelled after the tests had completed (stage test, 80s)")
        self.assertEqual(verdict(report)[1], "CANCELLED")

    def test_tails_have_no_colour_codes(self):
        self.summary(container_exit=90)
        self.stages(("preparation", "start", "", "1"), ("preparation", "fail", "1", "2"))
        (self.run_dir / "results" / "progon" / "preparation.log").write_text(
            "\x1b[91mnpm error\x1b[39m code E404\n\x1b[2K\r\u280b fetching\r\u2819 fetching\n")
        stage = self.failed_stage(self.finalize())
        self.assertEqual(stage["tail"], ["npm error code E404", "\u2819 fetching"])

    def test_initial_test_run_failure_of_stryker_js_is_a_failed_test_not_infrastructure(self):
        from progon.adapters.stryker_js import StrykerJsAdapter
        self.summary()
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        shutil.copytree(INITIAL_RUN / "stryker-js", self.run_dir / "results" / "stryker-js")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        _finalize(report, self.run_dir, PLAN, StrykerJsAdapter(), self.outcome, False)
        self.assertEqual([s for s in report["stages"] if s["status"] == "fail"], [])
        self.assertEqual(verdict(report), (EXIT_TESTS_FAILED, "FAILED"))

    def test_cancel_during_fixture_keeps_the_activity_and_the_fixture_log(self):
        self.summary(run_state="interrupted")
        self.stages(("fixture", "start", "", "1"))
        (self.run_dir / "results" / "progon" / "fixture.log").write_text(
            "".join("/var/run/postgresql:5432 - no response\n" for _ in range(8)))
        report = self.finalize(cancelled=True, seconds=95,
                               activity="fixture pg: waiting for ready, 80/600 s, last: /var/run/postgresql:5432 - no response")
        self.assertIn("last activity: fixture pg: waiting for ready, 80/600 s", self.failed_stage(report)["reason"])
        # The runner's exported activity is newer than the last live read.
        (self.run_dir / "results" / "progon" / "activity.txt").write_text(
            "fixture pg: waiting for ready, 90/600 s, last: /var/run/postgresql:5432 - no response\n")
        report = self.finalize(cancelled=True, seconds=95, activity="fixture pg: waiting for ready, 80/600 s")
        stage = self.failed_stage(report)
        self.assertEqual(stage["name"], "fixture")
        self.assertEqual(stage["reason"], "cancelled during stage fixture after 95s; last activity: fixture pg: waiting "
                                          "for ready, 90/600 s, last: /var/run/postgresql:5432 - no response")
        self.assertTrue(stage["log"].endswith("fixture.log"))
        self.assertEqual(len(stage["tail"]), 8)

    def test_failed_stage_carries_its_log_tail_and_meta_the_broker_digest(self):
        self.summary(container_exit=90)
        self.stages(("fixture", "start", "", "1"), ("fixture", "fail", "1", "2"))
        log = ["line %d" % n for n in range(80)] + ["fixture pg is not running: exited, exit code 3"]
        (self.run_dir / "results" / "progon" / "fixture.log").write_text("\n\n".join(log) + "\n")
        shutil.copy(DIAGNOSTICS, self.run_dir / DIAGNOSTICS_FILE)
        report = self.finalize()
        stage = self.failed_stage(report)
        self.assertEqual(len(stage["tail"]), 50)
        self.assertEqual(stage["tail"][-1], "fixture pg is not running: exited, exit code 3")
        self.assertEqual((report["meta"]["broker"]["refused"], len(report["meta"]["broker"]["benign"])), (2, 1))
        self.assertEqual((report["meta"]["vm"], report["meta"]["grant_id"]), ("vm1", "g"))

    def test_without_the_release_export_the_last_live_digest_is_kept_and_marked(self):
        live = {"refused": 2, "by": [["docker_api_error", 409, 2]], "benign": [], "last": None,
                "dropped": False, "containers": []}
        report = self.finalize(cancelled=True, live_broker=live)
        self.assertEqual(report["meta"]["broker"], dict(live, live=True))
        shutil.copy(DIAGNOSTICS, self.run_dir / DIAGNOSTICS_FILE)
        report = self.finalize(cancelled=True, live_broker=live)
        self.assertNotIn("live", report["meta"]["broker"])  # the read before release wins
        self.assertEqual(report["meta"]["broker"]["refused"], 2)


class TestsFailedVerdictTest(unittest.TestCase):
    def test_failed_tests_exit_one(self):
        report = model.new_report({})
        report["results"]["tests"] = [model.new_test("TestA", model.FAILED, ["p"])]
        self.assertEqual(verdict(report)[0], EXIT_TESTS_FAILED)


if __name__ == "__main__":
    unittest.main()
