"""The runner's memory journal read back (docs/model.md, "Runner memory")."""

import shutil
import tempfile
import unittest
from pathlib import Path

from progon import memory, model
from tests import test_script
from tests.test_script import CgroupAdapter, Profile, ScriptCase

MIB = 1024 * 1024


def reading(label, peak, limit, kills, epoch=1700000000):
    return "\t".join(list(label) + [str(epoch), str(peak), str(limit), str(kills), str(kills)])


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)
        (self.results / "progon").mkdir()

    def read(self, *lines):
        (self.results / "progon" / "memory.tsv").write_text("".join(line + "\n" for line in lines))
        return memory.read(self.results)

    def test_a_journal_with_its_final_reading(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "preparation", "begin"), 100, 4000, 0),
                          reading(("phase", "preparation", "end"), 300, 4000, 1),  # a kill in the preparation
                          reading(("phase", "test", "begin"), 300, 4000, 1),
                          reading(("periodic",), 900, 4000, 2),
                          reading(("phase", "test", "end"), 1200, 4000, 3),
                          reading(("final",), 1250, 4000, 3))
        self.assertEqual(state, {"state": "final", "peak": 1250, "limit": 4000, "oom_kills": 3,
                                 "oom_kills_test": 2})

    def test_a_runner_that_died_before_its_final_reading_has_its_last_known_one_without_a_count(self):
        state = self.read("cgroup\tv2", reading(("phase", "test", "begin"), 300, 4000, 0),
                          reading(("periodic",), 900, 4000, 1))
        self.assertEqual((state["state"], state["peak"], state["limit"], state["oom_kills"]),
                         ("last_known", 900, 4000, None))
        self.assertEqual(state["oom_kills_test"], 1)  # to the last reading: the test stage did not end

    def test_a_journal_begun_without_a_reading_is_unavailable(self):
        self.assertEqual(self.read("cgroup\tv2")["state"], "unavailable")

    def test_no_cgroup_is_none_and_no_journal_is_no_state(self):
        self.assertEqual(self.read("cgroup\tnone")["state"], "none")
        (self.results / "progon" / "memory.tsv").unlink()
        self.assertIsNone(memory.read(self.results))

    def test_no_limit_reads_max(self):
        state = self.read("cgroup\tv2", reading(("final",), 1250, "max", 0))
        self.assertEqual(state["limit"], "max")

    def test_kills_only_in_the_preparation_are_not_the_test_s(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "preparation", "begin"), 100, 4000, 0),
                          reading(("phase", "preparation", "end"), 300, 4000, 2),
                          reading(("phase", "test", "begin"), 300, 4000, 2),
                          reading(("phase", "test", "end"), 400, 4000, 2),
                          reading(("final",), 400, 4000, 2))
        self.assertEqual((state["oom_kills"], state["oom_kills_test"]), (2, 0))

    def test_a_line_cut_off_is_not_read(self):
        state = self.read("cgroup\tv2", reading(("final",), 1250, 4000, 1), "periodic\t1700000001\t13")
        self.assertEqual((state["state"], state["peak"]), ("final", 1250))


class JournalEdgesTest(unittest.TestCase):
    """The journal as the reader takes it whatever came of it: damaged lines among good ones, the test window."""

    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)
        (self.results / "progon").mkdir()

    def journal(self, *lines, raw=b""):
        (self.results / "progon" / "memory.tsv").write_bytes("\n".join(lines).encode() + b"\n" + raw)
        return memory.read(self.results)

    def test_a_damaged_line_among_good_ones_is_skipped_not_the_end(self):
        got = self.journal("cgroup\tv2", reading(("phase", "test", "begin"), 10, 100, 0), "periodic\t1",
                           "periodic\t1\tx\t100\t0\t0", reading(("phase", "test", "end"), 20, 100, 1),
                           reading(("final",), 30, 100, 2), raw=b"periodic\t\xff\n")
        self.assertEqual((got["state"], got["peak"], got["oom_kills"], got["oom_kills_test"]), ("final", 30, 2, 1))

    def test_the_test_window_ends_at_the_test_stage_s_end_line(self):
        # kills after the tests (another stage, the final reading) are not the tests'
        got = self.journal("cgroup\tv2", reading(("phase", "test", "begin"), 10, 100, 0),
                           reading(("phase", "test", "end"), 20, 100, 1), reading(("phase", "baseline", "begin"), 20,
                                                                                 100, 1),
                           reading(("final",), 30, 100, 3))
        self.assertEqual(got["oom_kills_test"], 1)

    def test_no_test_stage_counts_no_kill_of_the_tests(self):
        got = self.journal("cgroup\tv2", reading(("phase", "preparation", "begin"), 10, 100, 0),
                           reading(("final",), 30, 100, 2))
        self.assertEqual((got["oom_kills"], got["oom_kills_test"]), (2, 0))

    def test_an_empty_journal_is_no_journal(self):
        (self.results / "progon" / "memory.tsv").write_text("")
        self.assertIsNone(memory.read(self.results))

    def test_apply_puts_the_reading_into_the_report_and_nothing_without_one(self):
        report = {"meta": {}, "mutation": None}
        memory.apply(report, self.results)
        self.assertNotIn("runner_memory", report["meta"])
        self.journal("cgroup\tv2", reading(("final",), 30, 100, 0))
        memory.apply(report, self.results)
        self.assertEqual(report["meta"]["runner_memory"]["peak"], 30)


class WriterReaderTest(ScriptCase):
    """The journal the real runner writes on a fake cgroup, read back by memory.py: the same window, the same final."""

    fake_cgroup = test_script.ScriptTest.fake_cgroup  # by the module: its tests are not run here again

    def test_the_runner_s_journal_reads_back_with_its_test_window_and_final(self):
        cgroup = self.fake_cgroup(peak=1000, limit="2000", oom_kill=0)
        events = "low 0\\nhigh 0\\nmax 0\\noom %d\\noom_kill %d\\noom_group_kill 0\\n"
        profile = Profile()
        # one kill in the preparation, two more in the test stage, where the peak reaches 1700
        profile.prepare = ["printf '%s' > %s" % (events % (1, 1), cgroup / "memory.events")]

        class Killing(CgroupAdapter):
            def test_fragment(self, profile, selection, ctx):
                return "\n".join(["printf '%s' > %s" % (events % (3, 3), cgroup / "memory.events"),
                                  super().test_fragment(profile, selection, ctx)])

        code, stages = self.run_script(profile, Killing(cgroup, ["1700"]))
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        state = memory.read(self.root / "results")
        self.assertEqual(state, model.new_runner_memory("final", peak=1700, limit=2000, oom_kills=3,
                                                        oom_kills_test=2))


@unittest.skipUnless(shutil.which("sh"), "the journal's lines run in sh")
class MonitorStopTest(unittest.TestCase):
    """The monitor is stopped for every line of the runner and at its end, also when a TERM would not stop it: dash
    forks the monitor with the runner's TERM trap still set and drops a TERM that comes before the child clears it
    (jobs.c forkshell, trap.c onsig/clear_traps/dotrap), so a stop right after a restart left it running and the EXIT
    trap waiting for it until the run's timeout."""

    def test_a_monitor_a_term_does_not_stop_neither_holds_the_end_nor_keeps_the_final_line(self):
        import os
        import signal
        import subprocess
        from progon import script
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        cgroup = directory / "cgroup"
        cgroup.mkdir()
        (cgroup / "memory.peak").write_text("1000\n")
        (cgroup / "memory.max").write_text("2000\n")
        (cgroup / "memory.events").write_text("oom 0\noom_kill 0\n")
        (directory / "self").write_text("0::/\n")
        ack = directory / "ack"
        # each stop comes only once the monitor has said it ignores TERM (the state a lost TERM leaves it in), so
        # the stop never lands before the stub's trap, whatever the scheduling
        wait_ack = 'while [ ! -f %s ]; do sleep 0.1; done; rm -f %s' % (ack, ack)
        text = "\n".join(
            ["set -u", "P=%s" % (directory / "progon"), "progon_cg=%s" % cgroup, "progon_cg_self=%s" % (directory / "self"),
             'mkdir -p "$P"'] + script.MEMORY_LINES + script.CPU_LINES + script.PROGON_BOUNDED + [
                "progon_mem_monitor() { trap '' TERM; : > %s; while :; do sleep 1; done; }" % ack,
                "progon_mem_start",
                "trap progon_on_exit EXIT",
                wait_ack,
                "progon_mem_line phase test end",
                wait_ack,
                "exit 0"])
        # its own process group, ended whole whatever happens: a monitor left running never outlives the test
        process = subprocess.Popen(["sh", "-c", text], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        self.addCleanup(lambda: os.killpg(process.pid, signal.SIGKILL) if process.poll() is None else None)
        try:
            _, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail("the end waited for a monitor a TERM does not stop")
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)  # whatever of the group is left (the stub's sleep)
            except ProcessLookupError:
                pass
        self.assertEqual(process.returncode, 0, stderr)
        rows = [line.split("\t") for line in (directory / "progon" / "memory.tsv").read_text().splitlines()]
        self.assertEqual([row[:1] for row in rows], [["cgroup"], ["phase"], ["final"]])
        final = rows[-1]
        self.assertEqual((len(final), final[2:]), (6, ["1000", "2000", "0", "0"]))
        self.assertTrue(final[1].isdigit())



def _reading(label, kills):
    return "%s\t2\t4000\t4000\t%d\t%d\n" % (label, kills, kills)


class KillsOutsideToolTest(unittest.TestCase):
    """memory.kills_outside_tool: the kills the cgroup counted outside the test stage's tool process."""

    def test_kills_outside_the_test_stage_s_tool(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "progon").mkdir()
        path = directory / "progon" / "memory.tsv"
        r = _reading
        stage_begin, tool_begin = r("phase\ttest\tbegin", 0), r("tool\tmain\tbegin", 0)
        cases = (  # journal after the header -> kills outside the tool
            ("a kill while the tool ran", stage_begin + tool_begin + r("tool\tmain\tend", 1)
             + r("phase\ttest\tend", 1) + r("final", 1), 0),
            ("a kill after the tool ended (collection)", stage_begin + tool_begin + r("tool\tmain\tend", 0)
             + r("phase\ttest\tend", 1) + r("final", 2), 2),
            # a helper before the tool started: its kill is no kill of the tool's
            ("a kill before the tool started", stage_begin + r("tool\tmain\tbegin", 1) + r("tool\tmain\tend", 1)
             + r("phase\ttest\tend", 1) + r("final", 1), 1),
            # the baseline's invocation writes `tool main` readings of its own, after the test stage: the collection's
            # kill between the two stays outside
            ("the baseline's own readings after a collection kill", stage_begin + tool_begin + r("tool\tmain\tend", 0)
             + r("phase\ttest\tend", 1) + r("phase\tbaseline\tbegin", 1) + r("tool\tmain\tbegin", 1)
             + r("tool\tmain\tend", 1) + r("phase\tbaseline\tend", 1) + r("final", 1), 1),
            ("only another phase's readings", stage_begin + r("tool\tbaseline\tbegin", 0)
             + r("tool\tbaseline\tend", 1) + r("phase\ttest\tend", 1) + r("final", 1), None),
            ("no reading of the tool's start", stage_begin + r("tool\tmain\tend", 1) + r("phase\ttest\tend", 1)
             + r("final", 1), None),
            ("no final reading", stage_begin + tool_begin + r("tool\tmain\tend", 1) + r("phase\ttest\tend", 1), None),
            ("no end of the test stage", stage_begin + tool_begin + r("tool\tmain\tend", 1) + r("final", 1), None),
            ("no test stage", tool_begin + r("tool\tmain\tend", 1) + r("final", 1), None))
        for name, rows, expected in cases:
            with self.subTest(name):
                path.write_text("cgroup\tv2\n" + rows)
                self.assertEqual(memory.kills_outside_tool(directory), expected)
        path.write_text("cgroup\tnone\n")
        self.assertIsNone(memory.kills_outside_tool(directory))


if __name__ == "__main__":
    unittest.main()
