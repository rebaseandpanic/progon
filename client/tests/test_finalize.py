"""Mapping what the server side of a run came to (the outcome of a grant) to stages and exit codes."""

import itertools
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.go import GoAdapter
from progon.adapters.mutation import MutationAdapter
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, IMAGE_TOOLS_MISSING
from progon.orchestrate import CALLS_LOG, DIAGNOSTICS_FILE, _finalize, new_outcome
from progon.script import MISSING_TOOLS, STAGE_FAILED_EXIT, STAGE_STOPPED
from progon.summary import infra_lines, summary_lines, verdict

EDGE_REPORT = Path(__file__).parent / "fixtures" / "go" / "edge-report"
DIAGNOSTICS = Path(__file__).parent / "fixtures" / "diagnostics" / "fixture-cleanup-refused.json"
INITIAL_RUN = Path(__file__).parent / "fixtures" / "mutation" / "initial-run"
MUTMUT = Path(__file__).parent / "fixtures" / "mutation" / "mutmut"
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

    def stages(self, *rows, done=True):
        """The runner's stage rows; `done`: the script reached its end (phase.txt), as it does after every stage."""
        (self.run_dir / "results" / "progon" / "stages.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))
        (self.run_dir / "results" / "progon" / "phase.txt").write_text("done\n" if done else "test\n")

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

    def cpu_journal(self, *rows):
        """The runner's CPU journal: (label, seconds, periods, throttled, pressure µs, host pressure µs) rows."""
        (self.run_dir / "results" / "progon" / "cpu.tsv").write_text("cgroup\tv2\n" + "".join(
            "%s\t%d\t1\t%d\t%d\t0\t%d\t%d\n" % (label, 1700000000 + seconds, periods, throttled, pressure, host)
            for label, seconds, periods, throttled, pressure, host in rows))

    def test_a_run_the_server_stopped_names_the_cpu_of_the_stage_it_stopped_in(self):
        self.summary(run_state="timeout")
        self.stages(("test", "start", "", "1"), ("test", "ok", "0", "100"), ("baseline", "start", "", "110"))
        self.cpu_journal(("phase\ttest\tbegin", 0, 0, 0, 0, 0), ("phase\ttest\tend", 100, 1000, 10, 0, 0),
                         ("phase\tbaseline\tbegin", 110, 1100, 10, 0, 0), ("final", 170, 1700, 310, 0, 0))
        report = self.finalize()
        self.assertEqual((self.failed_stage(report)["name"], verdict(report)[0]), ("baseline", EXIT_TIMEOUT))
        self.assertEqual((report["meta"]["runner_cpu"]["scope"], report["meta"]["runner_cpu"]["throttled_share"]),
                         ("baseline", 0.5))
        report["meta"].update({"vm": "vm1", "seconds": 170})
        lines, _ = summary_lines(report)
        from tests.test_cpu import LIMIT, hints
        self.assertEqual(hints(lines), [(None, LIMIT, [50])])

    def test_a_stage_that_timed_out_without_a_reading_of_its_own_gets_no_cpu_hint(self):
        # the tests were held at their limit; the stage that timed out has no begin in the journal (a damaged line),
        # or a name not of the runner's stages, `runner` included: the whole runner's reading is shown, and says
        # nothing of why that stage timed out
        from tests.test_cpu import hints
        for stopped in ("baseline", "runner"):
            with self.subTest(stopped=stopped):
                self.setUp()
                self.summary(run_state="timeout")
                self.stages(("test", "start", "", "1"), ("test", "ok", "0", "100"), (stopped, "start", "", "110"))
                self.cpu_journal(("phase\ttest\tbegin", 0, 0, 0, 0, 0),
                                 ("phase\ttest\tend", 100, 1000, 800, 0, 0), ("final", 170, 1010, 805, 0, 0))
                report = self.finalize()
                self.assertEqual((self.failed_stage(report)["name"], verdict(report)[0]), (stopped, EXIT_TIMEOUT))
                runner_cpu = report["meta"]["runner_cpu"]
                self.assertEqual((runner_cpu["scope"], runner_cpu["seconds"], runner_cpu["throttled"]),
                                 ("runner", 170, 805))
                report["meta"].update({"vm": "vm1", "seconds": 170})
                lines, _ = summary_lines(report)
                self.assertEqual(hints(lines), [])
                whole = [line for line in infra_lines(report)
                         if line.startswith("runner cpu over the whole runner (170 s)")]
                self.assertEqual(len(whole), 1)

    def test_a_run_stopped_in_any_stage_of_the_runner_names_the_cpu_of_that_stage(self):
        from tests.test_cpu import LIMIT, hints
        for stage, words in (("since-repo", "since-repo stage"), ("since", "since stage"),
                             ("finalize", "finalize stage"), ("fixture", "fixture stage"),
                             ("preparation", "preparation stage"), ("test", "tests"), ("baseline", "baseline stage")):
            with self.subTest(stage=stage):
                self.setUp()
                self.summary(run_state="timeout")
                self.stages((stage, "start", "", "1"))
                # 80 of 200 periods held over 20 s
                self.cpu_journal(("phase\t%s\tbegin" % stage, 0, 0, 0, 0, 0), ("final", 20, 200, 80, 0, 0))
                report = self.finalize()
                self.assertEqual((self.failed_stage(report)["name"], verdict(report)[0]), (stage, EXIT_TIMEOUT))
                self.assertEqual((report["meta"]["runner_cpu"]["scope"], report["meta"]["runner_cpu"]["seconds"],
                                  report["meta"]["runner_cpu"]["throttled_share"]), (stage, 20, 0.4))
                report["meta"].update({"vm": "vm1", "seconds": 20})
                self.assertEqual(hints(summary_lines(report)[0]), [(None, LIMIT, [40])])
                self.assertEqual(len([line for line in infra_lines(report)
                                      if line.startswith("runner cpu over the %s (20 s)" % words)]), 1)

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

    def test_a_runner_stopped_for_want_of_tools_is_the_image_stage_naming_them(self):
        (self.run_dir / "results" / MISSING_TOOLS).write_text("runner:mkdir\nsince:git\n")
        self.summary(container_exit=STAGE_FAILED_EXIT)  # no stage of the runner began
        report = self.finalize()
        failed = [stage for stage in report["stages"] if stage["status"] == "fail"]
        self.assertEqual([stage["name"] for stage in failed], ["image"])
        self.assertTrue(failed[0]["reason"].startswith(IMAGE_TOOLS_MISSING + ":"), failed[0]["reason"])
        self.assertIn("mkdir", failed[0]["reason"])
        self.assertIn("git", failed[0]["reason"])
        self.assertTrue(str(failed[0]["log"]).endswith(MISSING_TOOLS))
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_finished_tests_are_parsed(self):
        self.summary(container_exit=1)  # the runner exits 1 after tests that exited non-zero
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        shutil.copytree(EDGE_REPORT, self.run_dir / "results" / "go")
        report = self.finalize()
        self.assertFalse([s for s in report["stages"] if s["status"] == "fail"])
        _, overall = model.totals(report["results"]["tests"])
        self.assertEqual(overall["failed"], 5)
        # The edge sample contains a test that hit the per-binary timeout.
        self.assertEqual(verdict(report)[0], EXIT_TIMEOUT)

    def test_nonzero_test_exit_without_failing_test_is_not_green(self):
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "2", "4"))
        self.passing_go_report()
        report = self.finalize()
        self.assertEqual(self.failed_stage(report)["name"], "test")
        self.assertNotEqual(verdict(report)[0], 0)

    def test_a_failed_stage_the_adapter_found_is_the_reason_of_a_nonzero_exit(self):
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "4"))
        self.passing_go_report()

        class Adapter(GoAdapter):
            def collect(self, report_dir, options, selection):
                return [], [model.new_stage("test", "fail", "the web server did not start")], None
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit", "seconds": None})
        _finalize(report, self.run_dir, PLAN, Adapter(), self.outcome, False, None, None)
        self.assertEqual(self.failures(report), [("test", "the web server did not start")])
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_failed_stage_of_another_step_leaves_the_exit_unexplained(self):
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "4"))
        self.passing_go_report()

        class Adapter(GoAdapter):
            def collect(self, report_dir, options, selection):
                return [], [model.new_stage("collection", "fail", "a report could not be read")], None
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit", "seconds": None})
        _finalize(report, self.run_dir, PLAN, Adapter(), self.outcome, False, None, None)
        self.assertEqual([name for name, _ in self.failures(report)], ["collection", "test"])

    def passing_go_report(self):
        go = self.run_dir / "results" / "go"
        shutil.rmtree(go, ignore_errors=True)
        go.mkdir()
        (go / "test.jsonl").write_text('{"Action":"pass","Package":"p","Test":"TestA","Elapsed":0}\n')

    def failures(self, report):
        return [(s["name"], s["reason"]) for s in report["stages"] if s["status"] == "fail"]

    def test_a_runner_that_died_in_an_open_stage_is_an_infrastructure_failure(self):
        # The runner began a stage and never closed it: what the stage wrote is not a result, even a passing one.
        for exit_code, stage, rows in ((137, "test", [("test", "start", "", "1")]),
                                       (143, "preparation", [("preparation", "start", "", "1")])):
            with self.subTest(exit_code=exit_code, stage=stage):
                self.summary(container_exit=exit_code)
                self.stages(*rows)
                self.passing_go_report()
                report = self.finalize()
                failed = self.failed_stage(report)
                self.assertEqual(failed["name"], stage)
                self.assertTrue(failed["reason"].startswith(
                    "the runner exited during stage %s (container exit %d)" % (stage, exit_code)))
                self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))

    def test_a_runner_stopped_by_a_signal_in_a_stage_is_an_infrastructure_failure_naming_the_stop(self):
        # Its TERM trap wrote the `stopped` row (script.STOP_LINES); the passing partial report is no verdict.
        self.summary(container_exit=143)
        self.stages(("test", "start", "", "1"), ("test", STAGE_STOPPED, "143", "2"), done=False)
        self.passing_go_report()
        report = self.finalize()
        self.assertEqual(self.failures(report), [("test", "the runner was stopped by a signal during stage test "
                                                          "(it exited 143; container exit 143)")])
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))

    def test_a_mutation_tool_s_results_are_read_when_the_runner_died_before_the_test_stage(self):
        # What the tool wrote on the way is the partial result of a run that died, whatever stage it reached.
        class Partial(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                mutant = model.new_mutant("m1", "a.py", "M", "Pending", 1, pending_reason="not reached")
                return [], [], model.new_mutation("fake", [mutant], model.PARTIAL, "per-mutant", plan_size=1)

        self.summary(container_exit=137, results_whole=True)
        self.stages(("preparation", "start", "", "1"), done=False)
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": None})
        _finalize(report, self.run_dir, PLAN, Partial(), self.outcome, False, None, None)
        self.assertEqual([m["id"] for m in report["mutation"]["mutants"]], ["m1"])
        self.assertEqual((self.failed_stage(report)["name"], verdict(report)[0]), ("preparation", EXIT_INFRASTRUCTURE))
        # its cause, and no measurement of the runner's memory: it left no journal
        self.assertEqual(report["meta"]["death"]["cause"], "undetermined (exit 137)")
        self.assertIn("memory measurement unavailable", summary_lines(report)[0])

    def test_results_written_before_and_after_the_stop_count_and_a_mutant_without_one_is_pending(self):
        # the adapter's records: one written before stop.txt, one after it while the tool was dying, one never
        class Stopped(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                mutants = [model.new_mutant("before", "a.py", "M", "Killed", 1),
                           model.new_mutant("after", "a.py", "M", "Survived", 2),
                           model.new_mutant("never", "a.py", "M", "Pending", 3, pending_reason="not reached")]
                return [], [], model.new_mutation("fake", mutants, model.PARTIAL, "per-mutant", plan_size=3)

        self.summary(run_state="timeout", container_exit=143, stop_confirmed=True)
        self.stages(("test", "start", "", "1"), done=False)
        (self.run_dir / "results" / "progon" / "stop.txt").write_text("1700000010\trunning\n")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, Stopped(), self.outcome, False, None, None)
        self.assertEqual(report["meta"]["death"]["cause"], "timeout")
        counts = model.measured_counts(report["mutation"])
        self.assertEqual((counts["measured"], counts["not_measured"], counts["plan_size"]), (2, 1, 3))
        self.assertEqual(verdict(report), (EXIT_TIMEOUT, "TIMEOUT"))

    def test_the_runner_s_own_oom_kills_go_with_the_cause_and_a_fixture_s_do_not(self):
        # a test child killed for memory, then the tool killed by a signal: the signal is the cause, the kill an
        # observation, from the runner's journal; a fixture's OOM kill in the grant is not the runner's
        class Signalled(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                return [], [], model.new_mutation("fake", [model.new_mutant("k", "a.py", "M", "Killed", 1)],
                                                  model.PARTIAL, "per-mutant", plan_size=2)

        progon = self.run_dir / "results" / "progon"
        (progon / "test-exit.status").write_text("main\tsignal\t9\t1700000009\n")
        for journal, containers, observed in (
                ("phase\ttest\tbegin\t1\t100\t4000\t0\t0\nperiodic\t2\t200\t4000\t1\t1\n", {}, True),
                ("phase\ttest\tbegin\t1\t100\t4000\t0\t0\n", {"progon-1-pg": 137}, False)):
            with self.subTest(observed=observed):
                self.summary(container_exit=137, oom_containers=containers)
                self.stages(("test", "start", "", "1"), done=False)
                (progon / "memory.tsv").write_text("cgroup\tv2\n" + journal)
                report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                           "seconds": 1})
                _finalize(report, self.run_dir, PLAN, Signalled(), self.outcome, False, None, None)
                died = report["meta"]["death"]
                self.assertEqual(died["cause"], "tool killed by signal 9")
                self.assertEqual("processes killed for memory" in died["observations"], observed)

    def test_the_memory_advice_is_decided_from_what_the_runner_recorded(self):
        # decided at the end, from the run's results (after `prepare`), not when the run was prepared: a plan carries
        # none, and a plan of an older client that carries one is not taken
        from progon.adapters.mutmut import ISOLATION_FILE, MutmutAdapter

        class Mutmut(MutmutAdapter):
            def collect(self, report_dir, options, selection, export=None):
                return [], [], model.new_mutation("mutmut", [], model.PARTIAL, "per-mutant", plan_size=1)

        self.stages(("test", "ok", "0", "1"))
        report_dir = self.run_dir / "results" / "mutmut"
        plan = dict(PLAN, memory_advice="from the snapshot")
        for recorded, expected in ((None, "if mutmut ran with"), ("forkserver\n", "already runs with"),
                                   ("fork\n", "mutmut forks every mutant")):
            with self.subTest(recorded=recorded):
                if recorded is not None:
                    report_dir.mkdir(exist_ok=True)
                    (report_dir / ISOLATION_FILE).write_text(recorded)
                report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                           "seconds": 1})
                _finalize(report, self.run_dir, plan, Mutmut(), self.outcome, False, None, None)
                self.assertIn(expected, report["meta"]["memory_advice"])
        report = self.finalize()  # an adapter without advice: none
        self.assertNotIn("memory_advice", report["meta"])

    def test_baseline_oom_uses_the_isolation_of_the_stage_that_lost_processes(self):
        from progon.adapters.mutmut import ISOLATION_FILE, MutmutAdapter

        self.stages(("test", "ok", "0", "1"), ("baseline", "ok", "0", "1"))
        results = self.run_dir / "results"
        for directory, isolation in (("mutmut", "forkserver"), ("mutmut-baseline", "spawn")):
            path = results / directory
            path.mkdir()
            (path / ISOLATION_FILE).write_text(isolation + "\n")
        plan = dict(PLAN, baseline=True)
        adapter = MutmutAdapter()
        cases = ((0, 1, 0, "mutmut-baseline"), (1, 0, 0, "mutmut"), (1, 1, 0, None), (0, 0, 1, None))
        for test_kills, baseline_kills, later_kills, measured in cases:
            with self.subTest(test_kills=test_kills, baseline_kills=baseline_kills, later_kills=later_kills):
                last = test_kills + baseline_kills
                total = last + later_kills
                (results / "progon/memory.tsv").write_text(
                    "cgroup\tv2\nphase\ttest\tbegin\t1\t100\t4000\t0\t0\n"
                    f"phase\ttest\tend\t2\t200\t4000\t{test_kills}\t{test_kills}\n"
                    f"phase\tbaseline\tbegin\t3\t200\t4000\t{test_kills}\t{test_kills}\n"
                    f"phase\tbaseline\tend\t4\t300\t4000\t{last}\t{last}\n"
                    f"periodic\t5\t300\t4000\t{total}\t{total}\n"
                    f"final\t6\t300\t4000\t{total}\t{total}\n")
                report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                           "seconds": 1})
                _finalize(report, self.run_dir, plan, adapter, self.outcome, False)
                expected = adapter.memory_advice(plan.get("options") or {}, results / measured if measured else None)
                self.assertEqual(report["meta"]["memory_advice"], expected)

    def test_a_run_that_died_with_nothing_per_mutant_counts_by_its_progress(self):
        # the adapter found nothing to read; progon's own count of done mutants is what is known: done K of M
        class Nothing(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                return [], [], None

        self.summary(run_state="timeout", container_exit=143, stop_confirmed=True)
        self.stages(("test", "start", "", "1"), done=False)
        (self.run_dir / "results" / "progon" / "mutants.tsv").write_text("3\t8\t1\n")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, Nothing(), self.outcome, False, None, None)
        counts = model.measured_counts(report["mutation"])
        self.assertEqual((counts["completeness"], counts["done"], counts["plan_size"], counts["measured"]),
                         ("counter", 3, 8, None))
        line = next(l for l in summary_lines(report)[0] if l.startswith("mutation:"))
        self.assertIn("done 3 of 8", line)

    def test_the_counter_keeps_what_the_adapter_found_out(self):
        class Diagnosed(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                return [], [], model.new_mutation("fake", [], model.NONE, "per-mutant", unbound_signal=True,
                                                  unreadable=2, bound_kernel_oom=1, incomplete_reason="cut off")

        self.summary(run_state="timeout", container_exit=143, stop_confirmed=True)
        self.stages(("test", "start", "", "1"), done=False)
        (self.run_dir / "results" / "progon" / "mutants.tsv").write_text("3\t8\t1\n")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, Diagnosed(), self.outcome, False, None, None)
        mutation = report["mutation"]
        self.assertEqual((mutation["completeness"], mutation["done"]), ("counter", 3))
        self.assertEqual((mutation["unbound_signal"], mutation["unreadable"], mutation["bound_kernel_oom"],
                          mutation["incomplete_reason"]), (True, 2, 1, "cut off"))

    def test_a_run_that_died_with_no_result_at_all_has_data_none_and_keeps_its_failed_stage(self):
        class Nothing(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                return [], [], None

        # died in the tests, stopped by the timeout: no report, no progress count
        self.summary(run_state="timeout", container_exit=143, stop_confirmed=True)
        self.stages(("test", "start", "", "1"), done=False)
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, Nothing(), self.outcome, False, None, None)
        counts = model.measured_counts(report["mutation"])
        self.assertEqual((counts["completeness"], counts["measured"], counts["plan_size"]), ("none", None, None))
        line = next(l for l in summary_lines(report)[0] if l.startswith("mutation:"))
        self.assertIn("data none", line)
        self.assertEqual(verdict(report), (EXIT_TIMEOUT, "TIMEOUT"))
        # the tool killed by a signal, the stage ended: the failed stage of a run without a report stays
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "137", "5"))
        (self.run_dir / "results" / "progon" / "test-exit.status").write_text("main\tsignal\t9\t1700000009\n")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, Nothing(), self.outcome, False, None, None)
        self.assertEqual(report["meta"]["death"]["cause"], "tool killed by signal 9")
        self.assertEqual(model.completeness(report["mutation"]), "none")
        self.assertEqual((self.failed_stage(report)["name"], verdict(report)[0]), ("test", EXIT_INFRASTRUCTURE))

    def test_a_cancel_after_the_tests_ended_is_the_cause_and_the_final_report_is_complete(self):
        self.summary(run_state="interrupted", container_exit=143, stop_confirmed=True)
        self.stages(("test", "start", "", "1"), ("test", "done", "0", "40"))
        (self.run_dir / "results" / "progon" / "stop.txt").write_text("1700000050\trunning\n")
        shutil.rmtree(self.run_dir / "results" / "mutmut", ignore_errors=True)
        shutil.copytree(MUTMUT, self.run_dir / "results" / "mutmut")
        from progon.adapters.mutmut import MutmutAdapter
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "seconds": 60})
        _finalize(report, self.run_dir, PLAN, MutmutAdapter(), self.outcome, True, None, None)
        self.assertEqual(report["meta"]["death"]["cause"], "cancelled")
        self.assertEqual(model.completeness(report["mutation"]), model.COMPLETE)
        self.assertEqual(verdict(report)[1], "CANCELLED")

    def test_reports_of_a_shape_the_adapter_does_not_expect_are_a_collection_failure(self):
        class Broken(GoAdapter):
            def collect(self, report_dir, options, selection):
                raise TypeError("'int' object is not subscriptable")

        self.stages(("test", "start", "", "1"), ("test", "done", "0", "2"))
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        _finalize(report, self.run_dir, PLAN, Broken(), self.outcome, False)
        self.assertEqual([s["name"] for s in report["stages"] if s["status"] == "fail"], ["collection"])
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_baseline_reports_the_adapter_cannot_read_are_a_collection_failure(self):
        class BrokenBaseline(GoAdapter):
            def collect(self, report_dir, options, selection):
                if str(report_dir).endswith("-baseline"):
                    raise KeyError("Action")
                return super().collect(report_dir, options, selection)

        self.stages(("test", "start", "", "1"), ("test", "done", "0", "2"), ("baseline", "start", "", "3"),
                    ("baseline", "done", "1", "4"))
        self.passing_go_report()
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        _finalize(report, self.run_dir, dict(PLAN, baseline=True), BrokenBaseline(), self.outcome, False)
        self.assertEqual([s["name"] for s in report["stages"] if s["status"] == "fail"], ["collection"])
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_runner_that_exited_between_two_stages_is_an_infrastructure_failure(self):
        # Every stage closed, but the container did not exit as the script's own end does (script.py): killed after
        # `test done` and before the wrapper's `finalize`, or after preparation and before the test stage.
        for container_exit, rows, reason in (
                (137, [("test", "start", "", "1"), ("test", "done", "0", "2")],
                 "the runner exited after stage test ended without finishing (container exit 137; a runner that "
                 "finishes exits 0)"),
                (0, [("test", "start", "", "1"), ("test", "done", "1", "2")],
                 "the runner exited after stage test ended without finishing (container exit 0; a runner that "
                 "finishes exits 1)"),
                (None, [("test", "start", "", "1"), ("test", "done", "0", "2")],
                 "the runner exited after stage test ended without finishing (container exit None; a runner that "
                 "finishes exits 0)"),
                (0, [("preparation", "start", "", "1"), ("preparation", "ok", "0", "2")],
                 "the runner exited after stage preparation, before the test stage began (container exit 0)")):
            with self.subTest(container_exit=container_exit, rows=rows):
                self.summary(container_exit=container_exit)
                self.stages(*rows)
                self.passing_go_report()
                report = self.finalize()
                self.assertEqual(self.failures(report)[0][1], reason)
                self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)
        # The script's own ends: green after exit 0, red after exit 1 with the failed test, the tests' unknown exit
        # as STAGE_FAILED_EXIT (then the test stage fails on its own: an exit without a failing test).
        for container_exit, test_exit, report_file, expected in ((0, "0", None, (0, "GREEN")),
                                                                 (1, "1", EDGE_REPORT, (EXIT_TIMEOUT, "TIMEOUT")),
                                                                 (90, "unknown", None, (EXIT_INFRASTRUCTURE,
                                                                                        "INFRASTRUCTURE FAILURE"))):
            with self.subTest(container_exit=container_exit, test_exit=test_exit):
                self.summary(container_exit=container_exit)
                self.stages(("test", "start", "", "1"), ("test", "done", test_exit, "2"))
                self.passing_go_report()
                if report_file:
                    shutil.rmtree(self.run_dir / "results" / "go")
                    shutil.copytree(report_file, self.run_dir / "results" / "go")
                report = self.finalize()
                self.assertEqual(verdict(report), expected)
                self.assertEqual([n for n, _ in self.failures(report)], [] if container_exit != 90 else ["test"])

    def test_an_empty_test_exit_is_no_usable_exit(self):
        # The script's `case` sends anything but 0 and `unknown` to exit 1, an empty exit file included: the runner
        # finished as it should, but the tests have no usable exit, so a passing report is not green.
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "", "2"))
        self.passing_go_report()
        report = self.finalize()
        self.assertEqual([n for n, _ in self.failures(report)], ["test"])
        self.assertNotIn("the runner exited", self.failures(report)[0][1])  # the script's own end, not a dead runner
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_runner_that_did_not_reach_the_end_of_its_script_is_an_infrastructure_failure(self):
        # The wrapper's `finalize` never began: `test done` with exit 0 and a container exit of 0, but no end mark.
        self.summary(container_exit=0)
        self.stages(("test", "start", "", "1"), ("test", "done", "0", "2"), done=False)
        self.passing_go_report()
        report = self.finalize()
        stage = self.failed_stage(report)
        self.assertEqual(stage["name"], "test")
        self.assertTrue(stage["reason"].startswith("the runner exited after stage test ended, before the end of its "
                                                   "script (container exit 0"))
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_an_oom_killed_runner_is_an_infrastructure_failure_even_when_every_stage_closed(self):
        for container_exit, rows in ((0, [("test", "start", "", "1"), ("test", "done", "0", "5")]),
                                     (137, [("test", "start", "", "1")])):
            with self.subTest(container_exit=container_exit):
                self.summary(container_exit=container_exit, oom_killed=True)
                self.stages(*rows)
                self.passing_go_report()
                report = self.finalize()
                failed = self.failed_stage(report)
                self.assertEqual(failed["name"], "test")
                self.assertTrue(failed["reason"].startswith(
                    "container run was OOM-killed (exit %d)" % container_exit))
                self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_mutation_tool_s_process_killed_for_memory_in_a_runner_that_lived_is_no_infrastructure_failure(self):
        # The kernel killed one of the tool's processes (a mutant that grew; the runner gives the tool's processes the
        # highest oom_score_adj), and Docker marks the container OOM-killed: with the runner's final reading, every kill
        # in the test stage, the tool's own exit, the results whole and complete, and no other container of the grant
        # OOM-killed, the tool's results are the run's. Without any of them: infrastructure.
        # the tool's own start and end (`tool main begin|end`) around the kill: every kill fell while it ran
        begin = "phase\ttest\tbegin\t1\t100\t4000\t0\t0\ntool\tmain\tbegin\t1\t100\t4000\t0\t0\n"
        end = "tool\tmain\tend\t2\t4000\t4000\t1\t1\nphase\ttest\tend\t2\t4000\t4000\t1\t1\n"
        final = "final\t3\t4000\t4000\t1\t1\n"
        lived, exited = begin + end + final, "main\texit\t0\t1700000009\n"
        cases = (  # name, journal, tool status, outcome fields, extra results lines, infrastructure
            ("the runner lived", lived, exited, {}, "", False),
            ("the server counts the runner alone", lived, exited, {"oom_total": 1, "last_oom": "run"}, "", False),
            ("no final reading: the runner was killed", begin + end, exited, {}, "", True),
            ("a kill before the test stage too", "phase\ttest\tbegin\t1\t100\t4000\t1\t1\n"
             "tool\tmain\tbegin\t1\t100\t4000\t1\t1\ntool\tmain\tend\t2\t4000\t4000\t2\t2\nphase\ttest\tend\t2\t4000\t4000\t2\t2\nfinal\t3\t4000\t4000\t2\t2\n",
             exited, {}, "", True),
            # the kill came after the tool's process ended: collection (mutmut results, a helper) was killed
            ("a kill after the tool ended", begin + "tool\tmain\tend\t2\t4000\t4000\t0\t0\n"
             "phase\ttest\tend\t2\t4000\t4000\t1\t1\n" + final, exited, {}, "", True),
            ("no reading of the tool's end", begin + "phase\ttest\tend\t2\t4000\t4000\t1\t1\n" + final, exited, {},
             "", True),
            # a helper killed before the tool started (the tool then ran and exited 0)
            ("a kill before the tool started", "phase\ttest\tbegin\t1\t100\t4000\t0\t0\n"
             "tool\tmain\tbegin\t1\t100\t4000\t1\t1\n" + end + final, exited, {}, "", True),
            ("the results did not come whole", lived, exited, {"results_whole": False}, "", True),
            ("the tool's own process killed by a signal", lived, "main\tsignal\t9\t1700000009\n", {}, "", True),
            ("a wrapper passed on the tool's SIGKILL as 137", lived, "main\texit\t137\t1700000009\n", {}, "", True),
            ("no status of the tool's process", lived, None, {}, "", True),
            ("a mutant not measured", lived, exited, {}, "    calc.core.x_more__mutmut_1: not checked\n", True),
            ("another container of the grant counted, one no listing shows", lived, exited,
             {"oom_total": 2, "last_oom": "dep-7"}, "", True),
            ("the server's count could not be read last, with the broker", lived, exited,
             {"oom_total": 1, "last_oom": "run", "diagnostics_error": "timed out", "broker": True}, "", True),
            # without the broker the runner is the only container: a live count of 0 and a last read that failed
            ("without the broker, the last read failed", lived, exited,
             {"oom_total": 0, "diagnostics_error": "timed out"}, "", False),
            ("with the broker and no count from the server", lived, exited, {"broker": True}, "", True))
        status_file = self.run_dir / "results" / "progon" / "test-exit.status"
        for name, journal, status, fields, extra, infrastructure in cases:
            with self.subTest(case=name):
                self.summary(**dict({"container_exit": 0, "oom_killed": True, "results_whole": True}, **fields))
                (self.run_dir / "results" / "progon" / "memory.tsv").write_text("cgroup\tv2\n" + journal)
                if status is None:
                    status_file.unlink(missing_ok=True)
                else:
                    status_file.write_text(status)
                report = self.mutmut_run("0", extra)
                oom = [s for s in report["stages"] if s.get("oom_killed")]
                self.assertEqual(bool(oom), infrastructure)
                if infrastructure:
                    self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)
                else:
                    self.assertNotEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)
                    self.assertEqual(report["meta"]["runner_memory"]["oom_kills_test"], 1)

    def test_a_mutant_whose_tests_died_is_its_own_result_and_a_mutant_never_listed_is_not(self):
        # An adapter that binds the kill to its mutant (Pending, `signal`) gives that mutant its own result: the run is
        # incomplete (exit 1), not an infrastructure failure. A mutant of the plan the tool never listed is a run that
        # did not finish its plan: infrastructure.
        # gomutants and Cosmic Ray mark their data partial themselves once a mutant is Pending, with no reason: the
        # bound victim alone; a reason says a cause the fields do not show (a report cut, read from a cache).
        class Bound(MutationAdapter):
            name = "fake"
            default_install = ""
            unlisted = 0
            marked = model.COMPLETE
            reason = None
            lost = False

            def collect(self, report_dir, options, selection, export=None):
                died = model.new_mutant("d", "a.py", "M", "Pending", 2, pending_reason="signal")
                mutants = [model.new_mutant("k", "a.py", "M", "Killed", 1), died]
                if self.lost:
                    mutants.append(model.new_mutant("l", "a.py", "M", "Pending", 3, pending_reason="result lost"))
                return [], [], model.new_mutation("fake", mutants, self.marked, "final",
                                                  plan_size=len(mutants) + self.unlisted, unlisted=self.unlisted,
                                                  incomplete_reason=self.reason)

        progon = self.run_dir / "results" / "progon"
        # The tool's exit: 0, or 1 (StrykerJS's break threshold after a whole report): the bound victim was run.
        cases = (  # unlisted, the adapter's own completeness, its reason, another mutant's result lost -> infrastructure
            (0, model.COMPLETE, None, False, False),
            (1, model.COMPLETE, None, False, True),
            (0, model.PARTIAL, None, False, False),  # as gomutants and Cosmic Ray mark a bound victim
            (0, model.PARTIAL, None, True, True),
            (0, model.PARTIAL, "its report changed while it was read", False, True))
        for (unlisted, marked, reason, lost, infrastructure), tool_exit in itertools.product(cases, ("0", "1")):
            with self.subTest(unlisted=unlisted, marked=marked, reason=reason, lost=lost, tool_exit=tool_exit):
                # the runner exits 1 when the tool did (the script's own `case`)
                self.summary(container_exit=int(tool_exit), oom_killed=True, results_whole=True)
                self.stages(("test", "start", "", "1"), ("test", "done", tool_exit, "5"))
                (progon / "test-exit.status").write_text("main\texit\t%s\t1700000009\n" % tool_exit)
                (progon / "memory.tsv").write_text("cgroup\tv2\nphase\ttest\tbegin\t1\t100\t4000\t0\t0\n"
                                                   "tool\tmain\tbegin\t1\t100\t4000\t0\t0\n"
                                                   "tool\tmain\tend\t2\t4000\t4000\t1\t1\n"
                                                   "phase\ttest\tend\t2\t4000\t4000\t1\t1\nfinal\t3\t4000\t4000\t1\t1\n")
                adapter = Bound()
                adapter.unlisted, adapter.marked, adapter.reason, adapter.lost = unlisted, marked, reason, lost
                report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                           "seconds": 5})
                _finalize(report, self.run_dir, PLAN, adapter, self.outcome, False, None, None)
                self.assertEqual(any(s.get("oom_killed") for s in report["stages"]), infrastructure)
                self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE if infrastructure else EXIT_TESTS_FAILED)
                # a tool that exited 1 failed the test stage only when a mutant was not run
                self.assertEqual(any(s["name"] == "test" and s["status"] == "fail" and not s.get("oom_killed")
                                     for s in report["stages"]),
                                 tool_exit == "1" and infrastructure)
                if tool_exit == "1" and infrastructure:
                    # the reason names what decided: data not whole (unlisted, a result lost, a reason), not the victim
                    [stage] = [s for s in report["stages"] if s["name"] == "test" and s["status"] == "fail"
                               and not s.get("oom_killed")]
                    self.assertIn("with 1 mutant(s) not run" if lost else "with its data not whole", stage["reason"])

    def test_a_tool_a_signal_ended_fails_its_stage_whatever_its_report_holds(self):
        # A coordinator that wrote a whole report (with a bound victim, or every mutant measured), then was killed (no
        # OOM): the tool did not finish, the test stage fails as for any tool that stopped short. A tool that exited 1
        # by itself with such a report is the tool's own (StrykerJS's break threshold).
        class Report(MutationAdapter):
            name = "fake"
            default_install = ""
            victim = True

            def collect(self, report_dir, options, selection, export=None):
                mutants = [model.new_mutant("k", "a.py", "M", "Killed", 1)]
                if self.victim:
                    mutants.append(model.new_mutant("d", "a.py", "M", "Pending", 2, pending_reason="signal"))
                else:
                    mutants.append(model.new_mutant("s", "a.py", "M", "Survived", 2))
                return [], [], model.new_mutation("fake", mutants, model.COMPLETE, "final", plan_size=2)

        progon = self.run_dir / "results" / "progon"
        cases = (  # tool status, test exit, failed, reason
            ("main\texit\t1\t1700000009\n", "1", False, None),
            ("main\tsignal\t15\t1700000009\n", "143", True, "ended by signal 15"),
            ("main\texit\t137\t1700000009\n", "137", True, "with a signal's code"),
            # the launcher's fallback (the tool started without the gate) knows no status of the tool's process: the
            # stage's exit is the shell's, 128 + the signal
            ("main\tunknown\t-\t1700000009\n", "137", True, "with a signal's code"),
            # exit 1 without a status: no signal; a bound victim then fails it, as nothing shows the tool exited
            ("main\tunknown\t-\t1700000009\n", "1", "victim", "no status of its own exit"),
            (None, "143", True, "with a signal's code"))
        for victim in (True, False):
            for status, test_exit, failed, reason in cases:
                failed = victim if failed == "victim" else failed
                with self.subTest(victim=victim, status=status and status.split("\t")[1], code=test_exit):
                    self.summary(container_exit=1, results_whole=True)
                    self.stages(("test", "start", "", "1"), ("test", "done", test_exit, "5"))
                    status_file = progon / "test-exit.status"
                    if status is None:
                        status_file.unlink(missing_ok=True)
                    else:
                        status_file.write_text(status)
                    report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                               "seconds": 5})
                    adapter = Report()
                    adapter.victim = victim
                    _finalize(report, self.run_dir, PLAN, adapter, self.outcome, False, None, None)
                    stage = [s for s in report["stages"] if s["name"] == "test" and s["status"] == "fail"]
                    self.assertEqual(bool(stage), failed)
                    if failed:
                        self.assertIn(reason, stage[0]["reason"])
                        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)
                    else:
                        self.assertNotEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_tool_a_signal_ended_fails_its_stage_whatever_test_failed_before(self):
        # A failed test of the tool's initial run explains a tool that exited by itself (a test failure, exit 1), not
        # one a signal ended: the run did not finish, infrastructure.
        from progon.adapters.mutation import initial_failure

        class Initial(MutationAdapter):
            name = "fake"
            default_install = ""

            def collect(self, report_dir, options, selection, export=None):
                return ([initial_failure("t", "suite", "boom")], [],
                        model.new_mutation("fake", [], model.COMPLETE, "final", plan_size=0))

        progon = self.run_dir / "results" / "progon"
        # the stage's exit file missing (`unknown`, the runner exits 90) or empty (exit 1) does not hide the signal
        for status, test_exit, failed in (("main\texit\t1\t1700000009\n", "1", False),
                                          ("main\tsignal\t15\t1700000009\n", "143", True),
                                          ("main\tsignal\t15\t1700000009\n", "unknown", True),
                                          ("main\tsignal\t15\t1700000009\n", "", True)):
            with self.subTest(status=status.split("\t")[1], test_exit=test_exit):
                self.summary(container_exit=90 if test_exit == "unknown" else 1, results_whole=True)
                self.stages(("test", "start", "", "1"), ("test", "done", test_exit, "5"))
                (progon / "test-exit.status").write_text(status)
                report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                           "seconds": 5})
                _finalize(report, self.run_dir, PLAN, Initial(), self.outcome, False, None, None)
                stage = [s for s in report["stages"] if s["name"] == "test" and s["status"] == "fail"]
                self.assertEqual(bool(stage), failed)
                self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE if failed else EXIT_TESTS_FAILED)
                if failed:
                    self.assertIn("ended by signal 15", stage[0]["reason"])

    def mutmut_run(self, exit_code, extra_results="", cancelled=False):
        from progon.adapters.mutmut import MutmutAdapter
        self.stages(("test", "start", "", "1"), ("test", "done", exit_code, "40"))
        shutil.rmtree(self.run_dir / "results" / "mutmut", ignore_errors=True)
        shutil.copytree(MUTMUT, self.run_dir / "results" / "mutmut")
        results = self.run_dir / "results" / "mutmut" / "results.txt"
        results.write_text(results.read_text() + extra_results)
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        _finalize(report, self.run_dir, PLAN, MutmutAdapter(), self.outcome, cancelled)
        return report

    def test_a_mutation_tool_that_died_with_mutants_not_run_is_an_infrastructure_failure(self):
        # mutmut killed mid-queue: it exits non-zero and `mutmut results` lists the rest as `not checked`.
        self.summary(container_exit=1)
        report = self.mutmut_run("1", "    calc.core.x_more__mutmut_1: not checked\n"
                                      "    calc.core.x_more__mutmut_2: not checked\n")
        failed = self.failed_stage(report)
        self.assertEqual(failed["name"], "test")
        self.assertTrue(failed["log"].endswith("stream.log"))
        self.assertEqual(sum(1 for m in report["mutation"]["mutants"] if m["status"] == "Pending"), 2)
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_mutation_run_without_a_usable_tool_exit_is_an_infrastructure_failure(self):
        # The tool's exit file is missing (`unknown`, the script exits 90) or empty: its report, even one with every
        # mutant measured, is not known to be complete.
        for test_exit, container_exit, why in (("unknown", 90, "no exit file"), ("", 1, "an empty exit file")):
            with self.subTest(test_exit=test_exit):
                self.summary(container_exit=container_exit)
                report = self.mutmut_run(test_exit)
                self.assertFalse([m for m in report["mutation"]["mutants"] if m["status"] == "Pending"])
                failed = self.failed_stage(report)
                self.assertEqual(failed["name"], "test")
                self.assertTrue(failed["reason"].startswith("the tool's exit is unknown (%s)" % why))
                self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_failed_initial_test_run_of_mutmut_is_a_test_failure_not_infrastructure(self):
        # mutmut ran the tests once before any mutant; they failed, so it stopped with every mutant `not checked`
        # and exited 1: the failed tests explain the stop (exit 1), unlike a tool killed mid-queue (exit 2).
        from progon.adapters.mutmut import MutmutAdapter
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        shutil.copytree(INITIAL_RUN / "mutmut", self.run_dir / "results" / "mutmut")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        self.cpu_journal(("phase\ttest\tbegin", 1, 0, 0, 0, 0),
                         ("phase\ttest\tend", 40, 390, 0, 15_600_000, 19_500_000))
        _finalize(report, self.run_dir, PLAN, MutmutAdapter(), self.outcome, False)
        self.assertEqual(self.failures(report), [])
        self.assertTrue(report["mutation"]["mutants"])
        self.assertTrue(all(m["status"] == "Pending" for m in report["mutation"]["mutants"]))
        self.assertEqual(verdict(report), (EXIT_TESTS_FAILED, "FAILED"))
        # its tasks waited for a core 40% of the 39 s, not at the run's own limit
        report["meta"].update({"vm": "vm1", "seconds": 40})
        lines, _ = summary_lines(report)
        from tests.test_cpu import VM, hints
        self.assertEqual(hints(lines), [(None, VM, [40, 50])])

    def tool_files(self, exit_text, status_line=None):
        """The runner's files of the tool's process: its exit code and, when given, its raw status's main line."""
        progon = self.run_dir / "results" / "progon"
        (progon / "test-exit").write_text(exit_text)
        if status_line is not None:
            (progon / "test-exit.status").write_text(status_line)

    def test_failed_initial_tests_are_the_tool_s_own_end_not_a_death(self):
        from progon.adapters.mutmut import MutmutAdapter
        self.summary(container_exit=1)
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        shutil.copytree(INITIAL_RUN / "mutmut", self.run_dir / "results" / "mutmut")
        self.tool_files("1\n", "main\texit\t1\t40\n")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        _finalize(report, self.run_dir, PLAN, MutmutAdapter(), self.outcome, False)
        self.assertNotIn("death", report["meta"])
        self.assertEqual(verdict(report), (EXIT_TESTS_FAILED, "FAILED"))

    def test_a_tool_that_ended_with_its_plan_not_run_has_an_undetermined_cause(self):
        # a launcher (dotnet, npx) passes its killed child's end on as exit 137; the plan was not run (F2)
        self.summary(container_exit=1)
        self.tool_files("137\n", "main\texit\t137\t40\n")
        report = self.mutmut_run("137", "    calc.core.x_more__mutmut_1: not checked\n")
        self.assertEqual(report["meta"]["death"]["cause"], "undetermined (exit 137)")
        self.assertEqual(report["meta"]["death"]["tool_status"], "exit 137")

    def test_a_damaged_exit_code_is_no_cause(self):
        self.summary(container_exit=1)
        self.tool_files("13�7\n")
        report = self.mutmut_run("1", "    calc.core.x_more__mutmut_1: not checked\n")
        self.assertNotIn("death", report["meta"])

    def test_a_mutation_run_the_tool_finished_stays_green(self):
        # a mutant of the plan the tool did not run (mutmut's `not checked`) makes the run incomplete, not failed
        for exit_code, extra, expected in (("0", "    calc.core.x_more__mutmut_1: not checked\n",
                                            (EXIT_TESTS_FAILED, "NOT GREEN (incomplete mutants)")),
                                           ("1", "", (0, "GREEN"))):
            with self.subTest(exit_code=exit_code):
                self.summary(container_exit=int(exit_code))
                report = self.mutmut_run(exit_code, extra)
                self.assertEqual([s for s in report["stages"] if s["status"] == "fail"], [])
                self.assertEqual(verdict(report), expected)

    def diagnostics(self, *containers):
        records = [dict({"container_id": "c%d" % n, "image": "python:3.12", "state": "exited", "recorded_at": "t",
                         "removed": True}, **c) for n, c in enumerate(containers)]
        (self.run_dir / DIAGNOSTICS_FILE).write_text(json.dumps({"events": [], "containers": records}))

    def test_an_oom_killed_container_of_the_request_is_an_infrastructure_failure(self):
        # The report: mutmut under its wrapper with the broker; a container of the request exited 1, OOM-killed,
        # while the runner itself ended normally and mutmut left mutants not checked.
        self.summary(container_exit=0)
        self.diagnostics({"name": "run", "exit_code": 0, "oom_killed": False},
                         {"name": "mutant-worker", "exit_code": 1, "oom_killed": True})
        report = self.mutmut_run("0", "    calc.core.x_more__mutmut_1: not checked\n")
        failed = self.failed_stage(report)
        self.assertEqual(failed["name"], "test")
        self.assertTrue(failed["reason"].startswith("container mutant-worker was OOM-killed (exit 1)"))
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_an_oom_kill_a_live_read_saw_is_not_lost_when_the_final_read_no_longer_lists_it(self):
        self.summary(container_exit=0, broker=True, oom_containers={"mutant-worker": 1})
        self.diagnostics({"name": "run", "exit_code": 0, "oom_killed": False})
        report = self.mutmut_run("0")
        self.assertTrue(self.failed_stage(report)["reason"].startswith("container mutant-worker was OOM-killed (exit 1)"))
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)

    def test_a_broker_run_without_its_final_diagnostics_is_not_green(self):
        self.summary(container_exit=0, broker=True, diagnostics_error="internal_error")
        failed = self.failed_stage(self.mutmut_run("0"))
        self.assertEqual(failed["name"], "collection")
        self.assertEqual(failed["reason"], "the grant diagnostics were not read after the release (internal_error): "
                                           "an OOM kill of a container of the request cannot be ruled out")
        # A red run keeps its verdict and cause: only a green one needs the OOM kill ruled out.
        self.summary(container_exit=1, broker=True, diagnostics_error="internal_error")
        self.stages(("test", "start", "", "1"), ("test", "done", "1", "40"))
        self.passing_go_report()
        (self.run_dir / "results" / "go" / "test.jsonl").write_text(
            '{"Action":"fail","Package":"p","Test":"TestA","Elapsed":0}\n')
        red = self.finalize()
        self.assertEqual(([n for n, _ in self.failures(red)], verdict(red)), ([], (EXIT_TESTS_FAILED, "FAILED")))
        self.assertEqual([t["status"] for t in red["results"]["tests"]], [model.FAILED])
        # Without the broker the runner is the only container, and its `wait` reply says whether it was OOM-killed.
        self.summary(container_exit=0, broker=False, diagnostics_error="internal_error")
        self.assertEqual(verdict(self.mutmut_run("0"))[0], 0)

    def final_diagnostics(self, **fields):
        (self.run_dir / DIAGNOSTICS_FILE).write_text(json.dumps(dict({"events": [], "containers": []}, **fields)))

    def test_the_servers_oom_count_fails_a_run_even_when_the_containers_record_was_dropped(self):
        # A large suite: the server dropped the record of the OOM-killed container, its count over the grant stays.
        self.summary(container_exit=0)
        self.final_diagnostics(containers_dropped=True, oom_killed_total=1, last_oom_container="tc-postgres-7")
        report = self.mutmut_run("0")
        failed = self.failed_stage(report)
        self.assertEqual(failed["name"], "test")
        self.assertTrue(failed["reason"].startswith("container tc-postgres-7 was OOM-killed; raise the memory"))
        self.assertEqual(verdict(report)[0], EXIT_INFRASTRUCTURE)
        (self.run_dir / DIAGNOSTICS_FILE).unlink()
        self.summary(container_exit=0, oom_total=2, last_oom="tc-kafka-3")  # counted by a read during the run
        self.assertTrue(self.failed_stage(self.mutmut_run("0"))["reason"].startswith("container tc-kafka-3 was"))

    def test_dropped_container_records_alone_fail_nothing(self):
        # With the server's count at 0, dropped records hide no OOM kill.
        self.summary(container_exit=0)
        self.final_diagnostics(containers_dropped=True, oom_killed_total=0, last_oom_container=None)
        report = self.mutmut_run("0")
        self.assertEqual((verdict(report)[0], report["meta"].get("warnings")), (0, None))
        # An older server has no count: the run keeps its verdict and the summary says what it cannot see.
        self.final_diagnostics(containers_dropped=True)
        report = self.mutmut_run("0")
        self.assertEqual(verdict(report)[0], 0)
        self.assertIn("WARNING: older container records were dropped; an OOM kill among them is not visible: "
                      "update progon-server", summary_lines(report)[0])

    def test_an_oom_kill_goes_before_the_failures_it_causes_but_not_before_a_cancel(self):
        self.summary(container_exit=1, oom_containers={"mutant-worker": 137})
        report = self.mutmut_run("1", "    calc.core.x_more__mutmut_1: not checked\n")
        self.assertEqual([n for n, _ in self.failures(report)], ["test", "test"])
        self.assertTrue(self.failures(report)[0][1].startswith("container mutant-worker was OOM-killed (exit 137)"))
        self.summary(run_state="timeout", oom_containers={"mutant-worker": 137})
        self.stages(("test", "start", "", "1"))
        self.assertEqual(verdict(self.finalize()), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))
        self.summary(run_state="interrupted", oom_containers={"mutant-worker": 137})
        report = self.finalize(cancelled=True)
        self.assertEqual(verdict(report)[1], "CANCELLED")
        self.assertIn("container mutant-worker was OOM-killed", self.failures(report)[-1][1])

    def test_an_oom_killed_fixture_fails_the_run_and_a_plain_exit_fails_nothing(self):
        self.summary(container_exit=90)
        self.stages(("fixture", "start", "", "1"), ("fixture", "ok", "0", "2"), ("preparation", "start", "", "3"),
                    ("preparation", "fail", "1", "4"))
        self.diagnostics({"name": "progon-1-pg", "exit_code": 137, "oom_killed": True})
        failures = self.failures(self.finalize())
        self.assertEqual([n for n, _ in failures], ["preparation", "preparation"])
        self.assertTrue(failures[0][1].startswith("container progon-1-pg was OOM-killed (exit 137)"))
        self.summary()
        self.stages(("fixture", "start", "", "1"), ("fixture", "ok", "0", "2"), ("test", "start", "", "3"),
                    ("test", "done", "0", "4"))
        self.passing_go_report()
        stage = self.failed_stage(self.finalize())
        self.assertEqual((stage["name"], stage["reason"][:40]), ("test", "container progon-1-pg was OOM-killed (ex"))
        self.diagnostics({"name": "progon-1-pg", "exit_code": 1, "oom_killed": False},
                         {"name": "started-by-a-test", "exit_code": 137, "oom_killed": False})
        report = self.finalize()
        self.assertEqual([s for s in report["stages"] if s["status"] == "fail"], [])
        self.assertEqual(verdict(report)[0], 0)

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
        self.summary(container_exit=1)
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

    def test_a_stopped_run_names_the_last_line_of_its_log_that_is_not_the_tool_s_noise(self):
        # the JVM notes JAVA_TOOL_OPTIONS after the last line of the build: the reason does not end on that note
        from progon.adapters.jvm import JvmAdapter
        stream = self.run_dir / "results" / "jvm" / "stream.log"
        stream.parent.mkdir()
        stream.write_text("> Task :core:test\nCalcTest > adds PASSED\n"
                          "Picked up JAVA_TOOL_OPTIONS: -Djava.net.preferIPv6Addresses=true\n")
        (self.run_dir / "results" / "progon" / "activity.txt").write_text(
            "test: Picked up JAVA_TOOL_OPTIONS: -Djava.net.preferIPv6Addresses=true\n")
        self.stages(("test", "start", "", "1"), done=False)
        for run_state, cancelled, start in (("timeout", False, "run exceeded timeout_seconds="),
                                            ("interrupted", True, "cancelled during stage test after 95s")):
            with self.subTest(run_state=run_state):
                self.summary(run_state=run_state)
                report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit",
                                           "seconds": 95})
                _finalize(report, self.run_dir, PLAN, JvmAdapter(), self.outcome, cancelled,
                          "test: Picked up JAVA_TOOL_OPTIONS: -Djava.net.preferIPv6Addresses=true")
                reason = self.failed_stage(report)["reason"]
                self.assertTrue(reason.startswith(start), reason)
                self.assertTrue(reason.endswith("; last activity: test: CalcTest > adds PASSED"), reason)
        self.assertIn("Picked up JAVA_TOOL_OPTIONS", stream.read_text())  # the full log keeps it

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
        self.assertNotIn("live", report["meta"]["broker"])  # the final read, after the release, wins
        self.assertEqual(report["meta"]["broker"]["refused"], 2)


class TestsFailedVerdictTest(unittest.TestCase):
    def test_failed_tests_exit_one(self):
        report = model.new_report({})
        report["results"]["tests"] = [model.new_test("TestA", model.FAILED, ["p"])]
        self.assertEqual(verdict(report)[0], EXIT_TESTS_FAILED)


if __name__ == "__main__":
    unittest.main()
