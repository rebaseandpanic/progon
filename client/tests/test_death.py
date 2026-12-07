"""The cause of death of a mutation run (docs/model.md, "Cause of death"): a closed list, one main cause by facts."""

import shutil
import tempfile
import unittest
from pathlib import Path

from progon import death

RUNNING = ("1700000010", "running")  # stop.txt: the stop found the tool's process still running
EXITED = ("1700000010", "exited")  # ... found it ended
UNKNOWN = ("1700000010", "unknown")  # ... found nothing that orders the two


def decide(run_state="timeout", stop_confirmed=True, stop=RUNNING, tool_status=None, tool_exit=None,
           container_exit=143, test_done=False, oom_seen=False, open_stage=False):
    return death.decide(run_state, stop_confirmed, stop, tool_status, tool_exit, container_exit, test_done, oom_seen,
                        open_stage=open_stage)


class EndedShortTest(unittest.TestCase):
    """The test stage ended, the tool's plan not run (SC-001): the tool exited with another code than 0 (a launcher,
    npx or dotnet, passes its child's death on so) while mutants of the plan were not run."""

    @staticmethod
    def mutation(*reasons, unlisted=0):
        mutants = [{"id": "a", "status": "Timeout"}] + [
            {"id": str(n), "status": "Pending", "pendingReason": reason} for n, reason in enumerate(reasons)]
        return {"mutants": mutants, "unlisted": unlisted}

    def test_a_non_zero_exit_with_mutants_not_run_is_undetermined(self):
        for reason in ("result lost", "not reached"):
            with self.subTest(reason=reason):
                died = death.ended_short(("exit", "137"), "137", 1, self.mutation(reason), False)
                self.assertEqual((died["cause"], died["tool_status"], died["observations"]),
                                 ("undetermined (exit 137)", "exit 137", []))
        died = death.ended_short(None, "1", 1, self.mutation(unlisted=2), True)
        self.assertEqual((died["cause"], died["observations"]),
                         ("undetermined (exit 1)", [death.MEMORY_OBSERVATION]))

    def test_the_code_comes_from_the_status_else_the_exit_file_and_the_fields_are_kept(self):
        died = death.ended_short(("exit", "137"), None, 1, self.mutation("result lost"), False, "2026-12-01T00:00:00Z")
        self.assertEqual(died, {"cause": "undetermined (exit 137)", "observations": [], "tool_exit": "unknown",
                                "tool_status": "exit 137", "container_exit": 1, "finished_at": "2026-12-01T00:00:00Z"})
        died = death.ended_short(("unknown", "-"), "2", None, self.mutation("result lost"), False)
        self.assertEqual((died["cause"], died["tool_exit"], died["tool_status"], died["container_exit"],
                          died["finished_at"]), ("undetermined (exit 2)", "2", "unknown", "unknown", "unknown"))

    def test_failed_initial_tests_or_a_code_that_is_no_number_are_no_cause(self):
        self.assertIsNone(death.ended_short(("exit", "1"), "1", 1, self.mutation("result lost"), False,
                                            initial_failed=True))
        for code in ("13�7", "-", "x1"):
            with self.subTest(code=code):
                self.assertIsNone(death.ended_short(None, code, 1, self.mutation("result lost"), False))

    def test_unlisted_and_unrun_mutants_add_up(self):
        died = death.ended_short(("exit", "1"), "1", 1, self.mutation("result lost", unlisted=1), False)
        self.assertEqual(died["cause"], "undetermined (exit 1)")

    def test_no_cause_for_an_exit_0_a_whole_plan_or_attempts_that_died(self):
        self.assertIsNone(death.ended_short(("exit", "0"), "0", 0, self.mutation("result lost"), False))
        self.assertIsNone(death.ended_short(("exit", "1"), "1", 1, self.mutation(), False))
        # a mutant whose tests died of a signal or memory was run: its attempt is the tool's, not an end of it
        self.assertIsNone(death.ended_short(("exit", "1"), "1", 1, self.mutation("signal", "memory"), False))
        self.assertIsNone(death.ended_short(("exit", "137"), "137", 1, None, False))


class ToolEndTest(unittest.TestCase):
    """The tool's end without a signal: its status's exit code, else its exit file, else the container's."""

    def test_each_source_in_its_order(self):
        for status, tool_exit, cause in ((("exit", "2"), None, "undetermined (exit 2)"),
                                         (None, "1", "undetermined (exit 1)"),
                                         (None, None, "undetermined (exit 137)")):
            with self.subTest(status=status, tool_exit=tool_exit):
                died = decide("exited", stop=None, tool_status=status, tool_exit=tool_exit, container_exit=137,
                              test_done=None, open_stage=True)
                self.assertEqual(died["cause"], cause)

    def test_an_unknown_status_is_unknown_in_the_death(self):
        died = decide("exited", stop=None, tool_status=("unknown", "-"), container_exit=137, test_done=None,
                      open_stage=True)
        self.assertEqual(died["tool_status"], "unknown")
        died = decide("exited", stop=None, tool_status=("signal", "9"), container_exit=137, test_done=True)
        self.assertEqual(died["tool_status"], "signal 9")


class CauseTest(unittest.TestCase):
    def test_a_confirmed_stop_that_found_the_tool_running_is_the_cause(self):
        # a run stopped for no progress (stall_timeout_seconds) is a timeout too (progon-122)
        for run_state, cause in (("timeout", "timeout"), ("stalled", "timeout"), ("interrupted", "cancelled"),
                                 ("broker_refused", "stopped by the broker")):
            with self.subTest(run_state=run_state):
                died = decide(run_state)
                self.assertEqual((died["cause"], died["observations"]), (cause, []))

    def test_a_tool_that_ended_with_0_before_the_stop_leaves_the_stop_the_cause(self):
        died = decide("interrupted", stop=EXITED, tool_status=("exit", "0"), tool_exit="0")
        self.assertEqual(died["cause"], "cancelled")

    def test_a_stop_after_the_test_stage_ended_is_the_cause(self):
        died = decide("timeout", stop=EXITED, tool_status=("exit", "1"), tool_exit="1", test_done=True)
        self.assertEqual(died["cause"], "timeout")

    def test_a_tool_that_died_before_the_stop_is_the_cause_and_the_stop_goes_with_it(self):
        died = decide("timeout", stop=EXITED, tool_status=("signal", "9"), tool_exit="137")
        self.assertEqual(died["cause"], "tool killed by signal 9")
        self.assertEqual(len(died["observations"]), 1)
        self.assertIn("timeout", died["observations"][0])
        died = decide("broker_refused", stop=EXITED, tool_status=("exit", "3"), tool_exit="3")
        self.assertEqual(died["cause"], "undetermined (exit 3)")
        self.assertIn("stopped by the broker", died["observations"][0])

    def test_without_stop_txt_the_tool_s_end_is_the_cause(self):
        died = decide("timeout", stop=None, tool_status=("signal", "15"))
        self.assertEqual(died["cause"], "tool killed by signal 15")
        self.assertIn("timeout", died["observations"][0])

    def test_a_stop_without_the_server_s_answer_is_not_the_cause(self):
        # the stop's outcome is unknown: also the broker's stop is the cause only when it was confirmed
        for run_state in ("timeout", "interrupted", "broker_refused"):
            with self.subTest(run_state=run_state):
                died = decide(run_state, stop_confirmed=False, stop=RUNNING, container_exit=None)
                self.assertEqual(died["cause"], "undetermined (exit unknown)")
                self.assertEqual(len(died["observations"]), 1)

    def test_the_same_second_in_stop_txt_and_the_status_decides_nothing(self):
        # the order comes from what the stop found, never from comparing epochs
        for stop, cause in ((RUNNING, "timeout"), (EXITED, "tool killed by signal 9")):
            with self.subTest(stop=stop):
                self.assertEqual(decide(stop=stop, tool_status=("signal", "9"))["cause"], cause)

    def test_a_stop_that_found_nothing_to_order_is_not_the_cause(self):
        # `unknown`: the tool's process was neither seen alive nor ended (its status row not written yet)
        died = decide("timeout", stop=UNKNOWN, tool_status=None, tool_exit=None)
        self.assertEqual(died["cause"], "undetermined (exit 143)")
        self.assertIn("timeout", died["observations"][0])

    def test_a_signal_comes_only_from_the_wait_status(self):
        # exit 137 is no signal 9 by itself
        self.assertEqual(decide("exited", stop=None, tool_status=("exit", "137"), tool_exit="137")["cause"],
                         "undetermined (exit 137)")
        self.assertEqual(decide("exited", stop=None, tool_status=None, tool_exit=None, container_exit=137)["cause"],
                         "undetermined (exit 137)")
        self.assertEqual(decide("exited", stop=None, tool_status=("signal", "9"), tool_exit="137")["cause"],
                         "tool killed by signal 9")

    def test_without_any_code_the_cause_is_undetermined_unknown(self):
        died = decide("exited", stop=None, tool_status=None, tool_exit=None, container_exit=None)
        self.assertEqual(died["cause"], "undetermined (exit unknown)")
        self.assertEqual((died["tool_exit"], died["tool_status"], died["container_exit"]),
                         ("unknown", "unknown", "unknown"))

    def test_the_tool_s_and_the_container_s_codes_stay_apart(self):
        died = decide("exited", stop=None, tool_status=("signal", "9"), tool_exit="137", container_exit=0)
        self.assertEqual((died["tool_exit"], died["tool_status"], died["container_exit"]), ("137", "signal 9", 0))

    def test_a_run_that_ended_its_tests_or_never_began_them_has_no_death(self):
        self.assertIsNone(decide("exited", stop=None, tool_status=("exit", "0"), test_done=True))
        self.assertIsNone(decide("exited", stop=None, tool_status=("exit", "3"), test_done=True))
        self.assertIsNone(decide("exited", stop=None, test_done=None))  # a stage that failed and ended

    def test_a_tool_killed_by_a_signal_is_a_death_though_the_runner_ended_the_stage(self):
        died = decide("exited", stop=None, tool_status=("signal", "9"), tool_exit="137", test_done=True,
                      container_exit=1)
        self.assertEqual(died["cause"], "tool killed by signal 9")

    def test_a_runner_that_died_before_the_test_stage_has_a_cause(self):
        died = decide("exited", stop=None, test_done=None, container_exit=137, open_stage=True)
        self.assertEqual(died["cause"], "undetermined (exit 137)")


class MemoryTest(unittest.TestCase):
    """No evidence tells which process the kernel killed (no victim distinguisher): no cause names memory, an OOM
    kill seen in the run is an observation."""

    def test_an_oom_kill_without_a_proven_victim_is_an_observation(self):
        for tool_status, cause in ((None, "undetermined (exit 137)"), (("exit", "137"), "undetermined (exit 137)")):
            with self.subTest(tool_status=tool_status):
                died = decide("exited", stop=None, tool_status=tool_status, container_exit=137, oom_seen=True)
                self.assertEqual(died["cause"], cause)
                self.assertEqual(died["observations"], [death.MEMORY_OBSERVATION])

    def test_a_signal_after_an_oom_kill_is_the_cause_and_the_kill_an_observation(self):
        died = decide("exited", stop=None, tool_status=("signal", "9"), tool_exit="137", oom_seen=True)
        self.assertEqual(died["cause"], "tool killed by signal 9")
        self.assertIn(death.MEMORY_OBSERVATION, died["observations"])

    def test_no_cause_names_memory(self):
        for status in (None, ("signal", "9"), ("exit", "137"), ("unknown", "-")):
            died = decide("exited", stop=None, tool_status=status, container_exit=137, oom_seen=True)
            self.assertNotIn(died["cause"], ("runner killed for memory", "tool killed for memory"))


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.progon = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.progon)

    def test_stop_txt_and_the_status_file_are_read_as_the_runner_writes_them(self):
        (self.progon / "stop.txt").write_text("1700000010\trunning\n")
        (self.progon / "test-exit.status").write_text("baseline\texit\t0\t1700000001\nmain\tsignal\t9\t1700000009\n")
        (self.progon / "test-exit").write_text("137\n")
        self.assertEqual(death.read_stop(self.progon), ("1700000010", "running"))
        self.assertEqual(death.read_tool_status(self.progon), ("signal", "9"))
        self.assertEqual(death.read_tool_exit(self.progon), "137")

    def test_an_earlier_phase_that_ended_with_0_is_no_end_of_the_tool(self):
        # Cosmic Ray's baseline ended, its exec (main) was running when the container was killed: its end is not known
        (self.progon / "test-exit.status").write_text("baseline\texit\t0\t1700000001\n")
        self.assertIsNone(death.read_tool_status(self.progon))
        died = decide("exited", stop=None, tool_status=death.read_tool_status(self.progon), container_exit=137,
                      test_done=None, open_stage=True)
        self.assertEqual(died["cause"], "undetermined (exit 137)")
        # an earlier phase that failed or died is the tool's end (its main phase never ran)
        for line, status in (("baseline\tsignal\t9\t1700000001\n", ("signal", "9")),
                             ("baseline\texit\t2\t1700000001\n", ("exit", "2"))):
            with self.subTest(line=line):
                (self.progon / "test-exit.status").write_text(line)
                self.assertEqual(death.read_tool_status(self.progon), status)

    def test_bytes_that_are_no_text_do_not_stop_the_reading(self):
        # the runner writes these files; a byte that is no UTF-8 (a cut or damaged write) is read past, never raised
        (self.progon / "stop.txt").write_bytes(b"1700000010\trunning\xff\n")
        (self.progon / "test-exit.status").write_bytes(b"main\tsignal\t9\t1700000009\xff\n")
        (self.progon / "test-exit").write_bytes(b"137\xff\n")
        self.assertIsNone(death.read_stop(self.progon))  # its state word is damaged: no stop is read from it
        self.assertEqual(death.read_tool_status(self.progon), ("signal", "9"))
        self.assertEqual(death.read_tool_exit(self.progon), "137�")

    def test_a_cut_line_is_skipped_and_main_wins_over_an_earlier_phase(self):
        (self.progon / "test-exit.status").write_text("baseline\tsignal\t9\t1\nmain\texit\t0\t2\nmain\n")
        self.assertEqual(death.read_tool_status(self.progon), ("exit", "0"))
        (self.progon / "test-exit.status").write_text("main\tunknown\t-\t1700000009\n")
        self.assertEqual(death.read_tool_status(self.progon), ("unknown", "-"))

    def test_missing_or_cut_files_are_unknown(self):
        self.assertEqual((death.read_stop(self.progon), death.read_tool_status(self.progon),
                          death.read_tool_exit(self.progon)), (None, None, None))
        (self.progon / "stop.txt").write_text("1700000010\t")
        self.assertIsNone(death.read_stop(self.progon))


if __name__ == "__main__":
    unittest.main()
