"""Progress lines from live snapshots."""

import json
import unittest
from pathlib import Path

from progon.diagnostics import digest_data
from progon.orchestrate import image_activity
from progon.live import (ProgressPrinter, Quiet, RateEstimator, broker_snapshot, format_remaining, live_files,
                         live_state, quiet_text, snapshot, status_text)
from progon.server import EXIT_CREDENTIAL, EXIT_STATE, EXIT_USAGE, ServerError

DIAGNOSTICS = Path(__file__).parent / "fixtures" / "diagnostics" / "fixture-cleanup-refused.json"

COUNTS = "progon/counts.tsv"
FAILURES = "progon/failures.tsv"
PHASE = "progon/phase.txt"
ACTIVITY = "progon/activity.txt"
STAGES = "progon/stages.tsv"


class ImageActivityTest(unittest.TestCase):
    """`progon status` during the image stage: one line of where the stage is, from the `current` of its poll."""

    def status(self, current):
        return status_text({"updated": "10:00:00", "phase": "image", "activity": image_activity(current)})

    def test_each_mode_has_its_line(self):
        cases = [
            ({"folder": "ci", "mode": "building", "step": 3, "steps": 7, "elapsed": 62},
             "building image ci (step 3/7, 1m 02s)"),
            ({"folder": "ci", "mode": "building", "step": 3, "steps": None, "elapsed": 5},
             "building image ci (step 3, 5s)"),
            ({"folder": "ci", "mode": "building", "step": None, "steps": None, "elapsed": 5},
             "building image ci (5s)"),
            ({"folder": "base", "mode": "waiting", "elapsed": 3725},
             "waiting for image base: built by another run on this VM (1h 02m)"),
            ({"folder": "ci", "mode": "evicting", "elapsed": 9}, "freeing disk for image ci (9s)"),
            ({"folder": "ci", "mode": "present", "elapsed": 0}, "image ci: present"),
        ]
        for current, line in cases:
            with self.subTest(mode=current["mode"], step=current.get("step"), steps=current.get("steps")):
                self.assertEqual(self.status(current), "as of 10:00:00 UTC: stage image; " + line)

    def test_an_unknown_number_of_steps_never_shows_a_total(self):
        line = image_activity({"folder": "ci", "mode": "building", "step": 1, "steps": None, "elapsed": 1})
        self.assertNotIn("/", line)


class ProgressPrinterTest(unittest.TestCase):
    def setUp(self):
        self.lines = []
        self.printer = ProgressPrinter(self.lines.append, interval=15)

    def test_failure_is_printed_on_the_first_poll_that_sees_it_and_only_once(self):
        files = {PHASE: "test\n", FAILURES: "pkg/a\tTestX\n", COUNTS: "pkg/a\t3\t1\t0\t0\n"}
        self.printer.update(files, now=100)
        self.assertEqual(self.lines, ["stage: test", "FAIL pkg/a TestX", "tests: 4 done, 1 failed; suites: 0 finished, 1 running"])
        self.printer.update(files, now=200)
        self.assertEqual(len(self.lines), 3)

    def test_a_stage_shorter_than_a_poll_is_named_with_its_duration(self):
        stages = "fixture\tstart\t\t1000\nfixture\tok\t0\t1004\npreparation\tstart\t\t1004\n"
        self.printer.update({STAGES: stages, PHASE: "preparation\n"}, now=100)
        self.assertEqual(self.lines, ["stage: fixture", "stage fixture: ok in 4 s", "stage: preparation"])
        stages += "preparation\tok\t0\t1010\ntest\tstart\t\t10"  # the last line is still being written
        self.printer.update({STAGES: stages, PHASE: "test\n"}, now=115)
        self.assertEqual(self.lines[3:], ["stage preparation: ok in 6 s", "stage: test"])
        self.printer.update({STAGES: stages + "10\n", PHASE: "test\n"}, now=130)
        self.printer.update({PHASE: "test\n"}, now=145)  # a read without the file changes nothing
        self.assertEqual(len(self.lines), 5)

    def test_counts_are_one_rate_limited_line_for_all_suites(self):
        self.printer.update({COUNTS: "pkg/a\t1\t0\t0\t0\npkg/b\t2\t0\t0\t0\n"}, now=100)
        self.printer.update({COUNTS: "pkg/a\t2\t0\t0\t1\npkg/b\t2\t0\t0\t0\n"}, now=105)
        self.assertEqual(self.lines, ["tests: 3 done, 0 failed; suites: 0 finished, 2 running"])
        self.printer.update({COUNTS: "pkg/a\t2\t0\t0\t1\npkg/b\t3\t0\t1\t0\n"}, now=116)
        self.assertEqual(self.lines[-1], "tests: 6 done, 0 failed, 1 skipped; suites: 1 finished, 1 running")

    def test_suite_finished_with_failures_is_named_once(self):
        files = {COUNTS: "pkg/a\t5\t2\t0\t1\npkg/b\t3\t0\t0\t1\n"}
        self.printer.update(files, now=100)
        self.printer.update(files, now=200)
        self.assertEqual([l for l in self.lines if "finished:" in l], ["pkg/a finished: 5 passed, 2 failed, 0 skipped"])

    def test_unknown_suite_completion_is_not_reported_as_running(self):
        self.printer.update({COUNTS: "a.test.ts\t4\t0\t1\t-\nb.test.ts\t2\t1\t0\t-\n"}, now=100)
        self.assertEqual(self.lines, ["tests: 8 done, 1 failed, 1 skipped; 2 suite(s)"])

    def test_partial_lines_are_ignored(self):
        self.printer.update({COUNTS: "pkg/a\t1\t0", FAILURES: "pkg/a"}, now=100)
        self.assertEqual(self.lines, [])

    def test_heartbeat_says_what_the_stage_is_doing(self):
        files = {PHASE: "fixture\n", ACTIVITY: "fixture pg: waiting for ready, 25/60 s, last: no response\n"}
        self.printer.update(files, now=100)
        self.printer.heartbeat(85, now=116)
        self.assertEqual(self.lines[-1], "running: fixture, 85s; fixture pg: waiting for ready, 25/60 s, last: no response")
        state = live_state(files, "12:00:00")
        self.assertEqual(status_text(state),
                         "as of 12:00:00 UTC: stage fixture; fixture pg: waiting for ready, 25/60 s, last: no response")
        # A read taken while the runner stops may come without the file: the last activity stays.
        self.printer.update({PHASE: "fixture\n"}, now=117)
        self.printer.heartbeat(90, now=133)
        self.assertTrue(self.lines[-1].endswith("; fixture pg: waiting for ready, 25/60 s, last: no response"))
        self.printer.update({PHASE: "test\n", ACTIVITY: ""}, now=120)
        self.printer.heartbeat(100, now=140)
        self.assertEqual(self.lines[-1], "running: test, 100s")

    def test_broker_refusals_are_printed_when_their_count_grows(self):
        data = json.loads(DIAGNOSTICS.read_text())
        info = digest_data(data)
        self.assertTrue(self.printer.broker_update(info, now=100))
        self.assertEqual(self.lines, ["broker refused 2 request(s) so far: broker_error 503 \u00d71, "
                                      "runner_protected 403 \u00d71; last at 11:52:20 UTC"])
        self.assertFalse(self.printer.broker_update(info, now=130))
        self.assertFalse(self.printer.broker_update(None, now=140))  # a failed read keeps what is known
        self.assertEqual(self.printer.broker, info)
        data["events"].append({"at": "2026-11-16T11:53:00+00:00", "kind": "broker_refusal", "code": "runner_protected",
                               "http_status": 403, "message": "DELETE /containers/pg: The run container is managed"})
        self.assertTrue(self.printer.broker_update(digest_data(data), now=160))
        self.assertEqual(self.lines[-1], "broker refused 3 request(s) so far: runner_protected 403 \u00d72, "
                                         "broker_error 503 \u00d71; last at 11:53:00 UTC")
        self.assertEqual(len(self.lines), 2)

    def test_status_names_broker_refusals(self):
        state = {"updated": "12:00:00", "phase": "fixture", "broker": digest_data(json.loads(DIAGNOSTICS.read_text()))}
        self.assertEqual(status_text(state), "as of 12:00:00 UTC: stage fixture; broker refused 2 request(s) so far: "
                                             "broker_error 503 \u00d71, runner_protected 403 \u00d71; last at 11:52:20 UTC")

    def test_status_before_the_first_stage_says_starting(self):
        self.assertEqual(status_text({"updated": "12:00:00", "phase": None}), "as of 12:00:00 UTC: stage starting")

    def test_suites_that_finished_without_a_test_are_not_counted(self):
        # A Go package without tests ends at once with no test: the summary does not count it either.
        self.printer.update({COUNTS: "pkg/a\t3\t0\t0\t1\npkg/empty\t0\t0\t0\t1\npkg/b\t0\t0\t0\t0\n"}, now=100)
        self.assertEqual(self.lines, ["tests: 3 done, 0 failed; suites: 1 finished, 1 running"])

    def test_activity_drops_colour_codes_and_keeps_the_last_drawing_of_a_spinner(self):
        files = {ACTIVITY: "test: \x1b[32mINFO\x1b[39m \u280b Running stats\r\u2819 Running stats\r\n"}
        self.assertEqual(live_state(files, "12:00:00")["activity"], "\u2819 Running stats")

    def test_heartbeat_when_nothing_changes(self):
        self.printer.update({PHASE: "test"}, now=100)
        self.printer.heartbeat(30, now=110)
        self.assertEqual(self.lines, ["stage: test"])
        self.printer.heartbeat(45, now=116)
        self.assertEqual(self.lines[-1], "running: test, 45s")

    def test_mutation_progress(self):
        self.printer.update({"progon/mutants.tsv": "120\t800\t9\n"}, now=100)
        self.assertEqual(self.lines, ["mutation: 120/800 mutants, 9 survived"])

    def test_mutation_line_gets_an_estimate_once_the_counter_moves(self):
        self.printer.update({"progon/mutants.tsv": "100\t800\t3\n"}, now=100)
        self.printer.update({"progon/mutants.tsv": "200\t800\t5\n"}, now=160)
        # 100 mutants in 60 s; 600 left → 360 s.
        self.assertEqual(self.lines, ["mutation: 100/800 mutants, 3 survived",
                                      "mutation: 200/800 mutants, 5 survived, ~6m left"])

    def test_baseline_failures_are_labelled(self):
        self.printer.update({"progon/failures-baseline.tsv": "pkg/a\tTestRegression\n"}, now=100)
        self.assertEqual(self.lines, ["baseline FAIL pkg/a TestRegression"])


class EstimateTest(unittest.TestCase):
    def test_no_estimate_without_movement_or_total(self):
        rate = RateEstimator()
        self.assertIsNone(rate.remaining_seconds(10, 100, now=0))
        self.assertIsNone(rate.remaining_seconds(10, 100, now=30))
        self.assertIsNone(RateEstimator().remaining_seconds(10, None, now=0))

    def test_average_rate_since_the_first_observation(self):
        rate = RateEstimator()
        rate.remaining_seconds(0, 100, now=0)
        rate.remaining_seconds(10, 100, now=10)
        self.assertEqual(rate.remaining_seconds(20, 100, now=40), 160)

    def test_format(self):
        self.assertEqual([format_remaining(s) for s in (None, 30, 360, 9000)], [None, "~30s left", "~6m left", "~2.5h left"])


class LiveStateTest(unittest.TestCase):
    def test_state_of_a_running_run(self):
        files = {PHASE: "test\n", FAILURES: "pkg/a\tTestX\n", COUNTS: "pkg/a\t3\t1\t2\t0\n",
                 "progon/mutants.tsv": "7\t20\t2\n", "progon/survivors.tsv": "a.go\t5\t\t< \u2192 <=\n"}
        state = live_state(files, "12:00:00")
        self.assertEqual(state["phase"], "test")
        self.assertEqual(state["failures"], [{"suite": "pkg/a", "test": "TestX"}])
        self.assertEqual(state["tests"], {"done": 6, "failed": 1, "skipped": 2})
        self.assertEqual(state["mutants"], {"done": 7, "total": 20, "survived": 2})
        self.assertEqual(state["survivors"], [{"file": "a.go", "line": "5", "mutator": "", "replacement": "< \u2192 <="}])


class QuietTest(unittest.TestCase):
    """The time without progress: since the live files last changed (progon-122)."""

    def test_any_change_of_a_live_file_is_progress_and_nothing_else_is(self):
        quiet = Quiet(100)
        self.assertEqual(quiet.see({PHASE: "test\n", ACTIVITY: "test: a\n"}, 100), 0)
        self.assertEqual(quiet.see({PHASE: "test\n", ACTIVITY: "test: a\n"}, 160), 60)
        # the same activity line, but the log it is taken from grew
        self.assertEqual(quiet.see({PHASE: "test\n", ACTIVITY: "test: a\n", "progon/activity.size": "9\n"}, 170), 0)
        self.assertEqual(quiet.see({PHASE: "test\n", ACTIVITY: "test: a\n", "progon/activity.size": "9\n"}, 500), 330)
        self.assertEqual(quiet.see({PHASE: "test\n", ACTIVITY: "test: a\n", "progon/activity.size": "9\n",
                                    COUNTS: "pkg\t1\t0\t0\t0\n"}, 510), 0)

    def test_the_size_of_the_log_is_read_live(self):
        self.assertIn("progon/activity.size", live_files())

    def test_the_quiet_time_is_said_from_five_minutes(self):
        self.assertEqual(quiet_text(299), "no progress for 4m")
        self.assertEqual(quiet_text(3900), "no progress for 1h 05m")
        state = {"updated": "12:00:00", "phase": "test", "activity": "test: Running clean tests"}
        self.assertNotIn("no progress", status_text(dict(state, idle_seconds=299)))
        self.assertEqual(status_text(dict(state, idle_seconds=2943)),
                         "as of 12:00:00 UTC: stage test; no progress for 49m; test: Running clean tests")
        printer = ProgressPrinter([].append, 15)
        lines = []
        printer.emit = lines.append
        printer.update({PHASE: "test"}, now=100)
        printer.quiet = 2943
        printer.heartbeat(14404, now=200)
        self.assertEqual(lines[-1], "running: test, 14404s, no progress for 49m")
        # in a phase the tool logs nothing in (the adapter's quiet_phase): the phase, where no progress would be
        self.assertEqual(quiet_text(3900, "X's capture"), "in X's capture for 1h 05m, which logs no progress")
        self.assertEqual(status_text(dict(state, idle_seconds=2943, quiet_phase="X's capture")),
                         "as of 12:00:00 UTC: stage test; in X's capture for 49m, which logs no progress; "
                         "test: Running clean tests")
        printer.quiet_phase = "X's capture"
        printer.heartbeat(14420, now=300)
        self.assertEqual(lines[-1], "running: test, 14420s, in X's capture for 49m, which logs no progress")


class FakeGrant:
    """A grant whose `diagnostics` answers with a payload or raises a server error."""

    def __init__(self, reply):
        self.reply = reply

    def diagnostics(self):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def live(self, files, max_bytes):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class BrokerSnapshotTest(unittest.TestCase):
    """The server's `diagnostics` during the run (protocol §3)."""

    def test_the_view_of_the_open_grant_is_digested(self):
        info, problem, again = broker_snapshot(FakeGrant(json.loads(DIAGNOSTICS.read_text())))
        self.assertEqual((info["refused"], problem, again), (2, None, True))

    def test_a_refusal_of_the_call_itself_is_not_asked_again(self):
        for exit_code in (EXIT_USAGE, EXIT_CREDENTIAL, EXIT_STATE):
            with self.subTest(exit_code=exit_code):
                info, problem, again = broker_snapshot(FakeGrant(ServerError("vm1", "diagnostics", "grant_unknown",
                                                                             "m", exit_code=exit_code)))
                self.assertEqual((info, again), (None, False))
                self.assertIn("grant_unknown", problem)

    def test_a_transport_failure_may_pass(self):
        info, problem, again = broker_snapshot(FakeGrant(ServerError("vm1", "diagnostics", "ssh_failed", "timeout")))
        self.assertEqual((info, again), (None, True))


class SnapshotTest(unittest.TestCase):
    def test_a_live_read_returns_the_files(self):
        self.assertEqual(snapshot(FakeGrant({PHASE: "test\n"})), ({PHASE: "test\n"}, None))

    def test_a_failed_live_read_is_one_line(self):
        files, problem = snapshot(FakeGrant(ServerError("vm1", "live", "grant_expired", "gone", exit_code=4)))
        self.assertIsNone(files)
        self.assertIn("grant_expired", problem)


if __name__ == "__main__":
    unittest.main()
