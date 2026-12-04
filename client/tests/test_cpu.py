"""The runner's CPU journal read back (docs/model.md, "Runner CPU"), and what the summary and `show --infra` say of
it."""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import cpu, model, summary
from progon.script import Paths
from tests.test_script import FakeAdapter, Profile, ScriptCase

EPOCH = 1700000000


def reading(label, seconds, usage, periods, throttled, throttled_usec, pressure, host):
    """A journal line `seconds` after EPOCH; None stands for a value the runner could not read (`-`)."""
    values = [usage, periods, throttled, throttled_usec, pressure, host]
    return "\t".join(list(label) + [str(EPOCH + seconds)] + ["-" if v is None else str(v) for v in values])


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)
        (self.results / "progon").mkdir()

    def read(self, *lines):
        (self.results / "progon" / "cpu.tsv").write_text("".join(line + "\n" for line in lines))
        return cpu.read(self.results)

    def test_the_test_stage_from_its_begin_to_its_end(self):
        # 100 s of tests: 1000 periods, 400 of them throttled for 30 s; 20 s of waiting in the cgroup, 50 s on the VM
        state = self.read("cgroup\tv2",
                          reading(("phase", "preparation", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          reading(("phase", "test", "begin"), 50, 9_000_000, 500, 450, 60_000_000, 5_000_000,
                                  70_000_000),
                          reading(("phase", "test", "end"), 150, 99_000_000, 1500, 850, 90_000_000, 25_000_000,
                                  120_000_000),
                          reading(("final",), 160, 99_500_000, 1600, 900, 99_000_000, 26_000_000, 121_000_000))
        self.assertEqual(state, model.new_runner_cpu(
            "measured", scope="test", seconds=100, periods=1000, throttled=400, throttled_share=0.4,
            throttled_seconds=30.0, pressure=0.2, host_pressure=0.5))

    def test_a_runner_stopped_in_its_tests_takes_its_final_reading_as_their_end(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          reading(("final",), 20, 1, 200, 50, 0, 0, 2_000_000))
        self.assertEqual((state["scope"], state["seconds"], state["throttled_share"], state["host_pressure"]),
                         ("test", 20, 0.25, 0.1))

    def test_without_a_test_stage_the_whole_runner(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "preparation", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          reading(("phase", "preparation", "end"), 30, 1, 300, 30, 0, 0, 0),
                          reading(("final",), 40, 1, 400, 40, 0, 0, 0))
        self.assertEqual((state["scope"], state["seconds"], state["periods"], state["throttled"]),
                         ("runner", 40, 400, 40))

    def test_values_the_runner_could_not_read_are_unknown(self):
        # no CPU limit (no nr_*), no PSI in the cgroup nor on the host
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, None, None, None, None, None),
                          reading(("phase", "test", "end"), 60, 5, None, None, None, None, None))
        self.assertEqual((state["state"], state["periods"], state["throttled_share"], state["throttled_seconds"],
                          state["pressure"], state["host_pressure"]), ("measured", None, None, None, None, None))

    def test_a_span_too_short_for_whole_seconds_has_no_pressure_share(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          reading(("phase", "test", "end"), 9, 1, 90, 9, 0, 9_000_000, 9_000_000))
        self.assertEqual((state["throttled_share"], state["pressure"], state["host_pressure"]), (0.1, None, None))

    def test_a_share_is_at_most_whole(self):
        # PSI of several CPUs can sum above the wall time of the span
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          reading(("phase", "test", "end"), 10, 1, 0, 0, 0, 0, 25_000_000))
        # no period: no share and no time held
        self.assertEqual((state["host_pressure"], state["throttled_share"], state["throttled_seconds"]),
                         (1.0, None, None))

    def test_a_journal_without_two_readings_is_unavailable(self):
        self.assertEqual(self.read("cgroup\tv2")["state"], "unavailable")
        self.assertEqual(self.read("cgroup\tv2", reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0))["state"],
                         "unavailable")

    def test_no_cgroup_is_none_and_no_journal_is_no_state(self):
        self.assertEqual(self.read("cgroup\tnone")["state"], "none")
        (self.results / "progon" / "cpu.tsv").unlink()
        self.assertIsNone(cpu.read(self.results))

    def test_a_journal_without_the_runner_s_header_is_unavailable_not_absent(self):
        body = (reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                reading(("phase", "test", "end"), 20, 1, 200, 20, 0, 0, 0))
        for header in ("cgroup\tv3", "\x00garbage", "", "cgroup\tv2 "):
            with self.subTest(header=header):
                self.assertEqual(self.read(header, *body)["state"], "unavailable")
        self.assertEqual(self.read()["state"], "unavailable")  # an empty file
        report = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        report["meta"].update({"vm": "vm1", "grant_id": "g"})
        self.read("cgroup\tv3", *body)
        cpu.apply(report, self.results)
        self.assertEqual(report["meta"]["runner_cpu"]["state"], "unavailable")
        self.assertIn("runner cpu: measurement unavailable", summary.infra_lines(report))
        from progon.cli import _infra_object
        self.assertEqual(_infra_object(report)["runner_cpu"]["state"], "unavailable")

    def test_damaged_and_unknown_lines_are_skipped(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                          "phase\ttest\tend\t1700000005\t13",  # cut off
                          reading(("periodic",), 5, 1, 50, 50, 0, 0, 0),  # not a label of this journal
                          "phase\ttest\tend\t1700000006\tx\t1\t1\t1\t1\t1",  # not a number
                          reading(("phase", "test", "end"), 20, 1, 200, 20, 0, 0, 0))
        self.assertEqual((state["seconds"], state["periods"], state["throttled"]), (20, 200, 20))

    def test_a_counter_beyond_the_kernel_s_or_a_number_of_another_form_is_a_damaged_line(self):
        begin = reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0)
        for damaged in ("phase\ttest\tend\t1700000020\t1\t200\t20\t%d\t0\t0" % 2 ** 64,
                        "phase\ttest\tend\t1700000020\t1\t200\t20\t%s\t0\t0" % ("9" * 400),
                        "phase\ttest\tend\t1700000020\t1\t2_00\t20\t0\t0\t0",
                        "phase\ttest\tend\t1700000020\t1\t+200\t20\t0\t0\t0",
                        "phase\ttest\tend\t%d\t1\t200\t20\t0\t0\t0" % 2 ** 41):
            with self.subTest(damaged=damaged[:60]):
                self.assertEqual(self.read("cgroup\tv2", begin, damaged)["state"], "unavailable")
        largest = "phase\ttest\tend\t1700000020\t1\t%d\t%d\t%d\t0\t0" % (2 ** 64 - 1, 2 ** 64 - 1, 2 ** 64 - 1)
        state = self.read("cgroup\tv2", begin, largest)
        self.assertEqual((state["throttled_share"], state["throttled_seconds"]), (1.0, 18446744073709.6))

    def test_a_journal_larger_than_a_runner_writes_is_unavailable(self):
        line = reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0)
        lines = ["cgroup\tv2"] + [line] * (cpu.MAX_JOURNAL_BYTES // len(line))
        self.assertEqual(self.read(*lines)["state"], "unavailable")
        self.assertEqual(self.read(*lines[:3])["state"], "measured")

    def test_the_span_of_another_stage(self):
        lines = ("cgroup\tv2",
                 reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                 reading(("phase", "test", "end"), 100, 1, 1000, 0, 0, 0, 0),
                 reading(("phase", "baseline", "begin"), 110, 1, 1100, 0, 0, 0, 0),
                 reading(("final",), 160, 1, 1600, 400, 9_000_000, 20_000_000, 30_000_000))
        state = self.read(*lines)
        self.assertEqual((state["scope"], state["seconds"], state["throttled"]), ("test", 100, 0))
        state = cpu.read(self.results, "baseline")
        self.assertEqual((state["scope"], state["seconds"], state["periods"], state["throttled"],
                          state["pressure"], state["host_pressure"]), ("baseline", 50, 500, 400, 0.4, 0.6))
        report = {"meta": {}, "stages": [{"name": "test", "status": "ok"},
                                         {"name": "baseline", "status": "fail", "timeout": True}]}
        cpu.apply(report, self.results)
        self.assertEqual(report["meta"]["runner_cpu"]["scope"], "baseline")
        report = {"meta": {}, "stages": [{"name": "test", "status": "fail", "timeout": True}]}
        cpu.apply(report, self.results)
        self.assertEqual(report["meta"]["runner_cpu"]["scope"], "test")

    def test_only_a_stage_of_the_runner_is_read(self):
        # the name of a stage comes from the project's results: another one is not looked for in the journal
        strange = "evil\x1b[2J"
        self.read("cgroup\tv2",
                  reading(("phase", "test", "begin"), 0, 0, 0, 0, 0, 0, 0),
                  reading(("phase", strange, "begin"), 10, 1, 100, 0, 0, 0, 0),
                  reading(("final",), 60, 1, 600, 0, 0, 0, 0))
        report = {"meta": {}, "stages": [{"name": strange, "status": "fail", "timeout": True}]}
        cpu.apply(report, self.results)
        self.assertEqual((report["meta"]["runner_cpu"]["scope"], report["meta"]["runner_cpu"]["seconds"]),
                         ("runner", 60))
        self.assertEqual(cpu.read(self.results, strange)["scope"], "runner")

    def test_a_counter_that_went_back_and_a_value_unknown_at_one_end(self):
        state = self.read("cgroup\tv2",
                          reading(("phase", "test", "begin"), 0, 0, 100, 12, 0, 1_000_000, 0),
                          reading(("phase", "baseline", "begin"), 10, 1, 250, 5, 0, 2_000_000, 4_000_000),
                          reading(("phase", "x", "end"), 20, 1, 300, 2, 0, None, 8_000_000),
                          "phase\tbaseline\tend\t17000")  # cut off: no final
        self.assertEqual(state, {"state": "measured", "scope": "test", "seconds": 20, "periods": 200,
                                 "throttled": None, "throttled_share": None, "throttled_seconds": 0.0,
                                 "pressure": None, "host_pressure": 0.4})

    def test_apply_puts_the_reading_into_the_report_and_nothing_without_one(self):
        report = {"meta": {}, "stages": []}
        cpu.apply(report, self.results)
        self.assertNotIn("runner_cpu", report["meta"])
        self.read("cgroup\tnone")
        cpu.apply(report, self.results)
        self.assertEqual(report["meta"]["runner_cpu"]["state"], "none")


class WriterReaderTest(ScriptCase):
    """The journal the real runner writes from a fake cgroup and a fake host PSI file, read back by cpu.py."""

    def fake_cgroup(self, stat, pressure, host):
        cgroup = self.root / "cgroup"
        cgroup.mkdir(exist_ok=True)
        for name, text in (("cpu.stat", stat), ("cpu.pressure", pressure)):
            if text is not None:
                (cgroup / name).write_text(text)
        (self.root / "host-psi").write_text(host)
        (self.root / "proc-self-cgroup").write_text("0::/\n")
        self.paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=self.paths.scratch,
                           cgroup=str(cgroup), proc_cgroup=str(self.root / "proc-self-cgroup"),
                           host_psi=str(self.root / "host-psi"))
        return cgroup

    @staticmethod
    def stat(usage, periods, throttled, throttled_usec):
        return ("usage_usec %d\nuser_usec 1\nsystem_usec 1\nnr_periods %d\nnr_throttled %d\nthrottled_usec %d\n"
                "nr_bursts 0\nburst_usec 0\n" % (usage, periods, throttled, throttled_usec))

    @staticmethod
    def psi(total):
        return ("some avg10=1.00 avg60=2.00 avg300=3.00 total=%d\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=7\n"
                % total)

    def test_the_runner_s_journal_reads_back_over_the_test_stage(self):
        cgroup = self.fake_cgroup(self.stat(1000, 10, 2, 500), self.psi(100), self.psi(1000))
        host = self.root / "host-psi"

        class Busy(FakeAdapter):
            # the tests move every counter: 300 periods, 120 of them throttled for 4 s
            def test_fragment(self, profile, selection, ctx):
                return "\n".join([
                    "printf '%s' > %s" % (WriterReaderTest.stat(900_000, 310, 122, 4_000_500), cgroup / "cpu.stat"),
                    "printf '%s' > %s" % (WriterReaderTest.psi(2_000_100), cgroup / "cpu.pressure"),
                    "printf '%s' > %s" % (WriterReaderTest.psi(3_001_000), host),
                    super().test_fragment(profile, selection, ctx)])

        code, stages = self.run_script(Profile(), Busy(0))
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        rows = [line.split("\t") for line in (self.root / "results/progon/cpu.tsv").read_text().splitlines()]
        self.assertEqual(rows[0], ["cgroup", "v2"])
        self.assertEqual([row[:3] if row[0] == "phase" else row[:1] for row in rows[1:]],
                         [["phase", "test", "begin"], ["phase", "test", "end"], ["final"]])
        self.assertEqual(rows[1][4:], ["1000", "10", "2", "500", "100", "1000"])
        self.assertEqual(rows[2][4:], ["900000", "310", "122", "4000500", "2000100", "3001000"])
        state = cpu.read(self.root / "results")
        self.assertEqual((state["state"], state["scope"], state["periods"], state["throttled"],
                          state["throttled_share"], state["throttled_seconds"]),
                         ("measured", "test", 300, 120, 0.4, 4.0))

    def labels(self):
        rows = [line.split("\t") for line in (self.root / "results/progon/cpu.tsv").read_text().splitlines()]
        return [tuple(row[:3]) if row[0] == "phase" else tuple(row[:1]) for row in rows[1:]]

    def test_a_failed_preparation_ends_its_stage_and_the_journal_once(self):
        self.fake_cgroup(self.stat(1, 1, 0, 0), self.psi(1), self.psi(1))
        profile = Profile()
        profile.prepare = ["false"]
        code, stages = self.run_script(profile, FakeAdapter(0))
        self.assertEqual(stages[-1][:2], ["preparation", "fail"])
        self.assertEqual(self.labels(), [("phase", "preparation", "begin"), ("phase", "preparation", "end"),
                                         ("final",)])

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"),
                         "the baseline reverts its patch with git or patch")
    def test_a_baseline_has_its_own_span_after_the_tests(self):
        from progon.script import generate
        self.fake_cgroup(self.stat(1, 1, 0, 0), self.psi(1), self.psi(1))
        (self.root / "repo" / "sub" / "dummy.txt").write_text("x\n")
        (self.root / "repo" / "sub" / "kept.txt").write_text("x\n")  # the reverted patch leaves the workdir
        patch = self.root / "baseline.patch"
        patch.write_text("diff --git a/sub/dummy.txt b/sub/dummy.txt\nnew file mode 100644\n--- /dev/null\n"
                         "+++ b/sub/dummy.txt\n@@ -0,0 +1 @@\n+x\n")
        text = generate(Profile(), FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake",
                        baseline_patch=str(patch), paths=self.paths)
        (self.root / "run.sh").write_text(text)
        result = subprocess.run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.labels(), [("phase", "test", "begin"), ("phase", "test", "end"),
                                         ("phase", "baseline", "begin"), ("phase", "baseline", "end"), ("final",)])
        self.assertEqual(cpu.read(self.root / "results", "baseline")["scope"], "baseline")

    def test_without_a_limit_or_psi_the_values_are_dashes(self):
        self.fake_cgroup("usage_usec 5\nuser_usec 1\nsystem_usec 1\n", None, "")
        (self.root / "host-psi").unlink()
        code, _ = self.run_script(Profile(), FakeAdapter(0))
        self.assertEqual(code, 0)
        rows = [line.split("\t") for line in (self.root / "results/progon/cpu.tsv").read_text().splitlines()]
        self.assertEqual(rows[0], ["cgroup", "v2"])
        self.assertEqual(rows[-1][0], "final")
        self.assertEqual(rows[-1][2:], ["5", "-", "-", "-", "-", "-"])

    def test_no_cpu_stat_or_another_cgroup_namespace_keeps_no_journal(self):
        for case in ("no cpu.stat", "host namespace"):
            with self.subTest(case=case):
                self.setUp()
                if case == "no cpu.stat":
                    self.fake_cgroup(None, self.psi(1), self.psi(1))
                else:
                    self.fake_cgroup(self.stat(1, 1, 0, 0), self.psi(1), self.psi(1))
                    (self.root / "proc-self-cgroup").write_text("0::/system.slice/docker-0123456789ab.scope\n")
                code, stages = self.run_script(Profile(), FakeAdapter(0))
                self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
                self.assertEqual((self.root / "results/progon/cpu.tsv").read_text(), "cgroup\tnone\n")


def report(status="passed", runner_cpu=None, timeout=False, stopped=None):
    """A unit run's report; `stopped`: the stage the run timed out in."""
    test = {"name": "t", "suite": ["s"], "status": status, "rawStatus": "timeout" if timeout else status}
    meta = {"project": "demo", "kind": "unit", "run_id": "demo-unit-1", "vm": "vm1", "grant_id": "g"}
    if runner_cpu is not None:
        meta["runner_cpu"] = runner_cpu
    stages = [{"name": "test", "status": "ok"}]
    if stopped:
        stages.append({"name": stopped, "status": "fail", "reason": "run exceeded timeout_seconds=60",
                       "timeout": True})
    return {"meta": meta, "results": {"tests": [test]}, "stages": stages}


def measured(throttled_share, host_pressure, pressure=0.1, seconds=600, periods=6000, scope="test"):
    return model.new_runner_cpu("measured", scope=scope, seconds=seconds, periods=periods,
                                throttled=None if throttled_share is None else int(periods * throttled_share),
                                throttled_share=throttled_share, throttled_seconds=12.5, pressure=pressure,
                                host_pressure=host_pressure)


def hint(line):
    """(cause, percentages) of a `cpu:` hint, its cause told by a part of its words: `limit` (the run's own CPU
    limit), `vm` (a saturated VM), `wait` (the run's own tasks waiting for a core); the wording itself is the summary's, not the test's."""
    if not line.startswith("cpu: "):
        raise AssertionError("not a cpu hint: %r" % line)
    cause = ("vm" if "VM was" in line else "limit" if "own CPU limit in" in line
             else "wait" if "waited for a core" in line else "?")
    return cause, [int(number) for number in re.findall(r"(\d+)%", line)]


def hints(lines):
    """The hints of summary lines, a group's `part N: ` taken off: [(part or None, cause, percentages)]."""
    found = []
    for line in lines:
        match = re.match(r"(?:part (\d+): )?(cpu: .*)", line)
        if match:
            found.append((int(match.group(1)) if match.group(1) else None, *hint(match.group(2))))
    return found


LIMIT = "limit"
VM = "vm"
WAIT = "wait"


class SummaryTest(unittest.TestCase):
    def assertLine(self, runner_cpu, cause=None, *percentages, **kwargs):
        """The hint of a failed and of a timed-out run: none, or its cause and the percentages it says."""
        for failing in (report("failed", runner_cpu, **kwargs), report("failed", runner_cpu, timeout=True, **kwargs)):
            with self.subTest(runner_cpu=runner_cpu, verdict=summary.verdict(failing)[1], **kwargs):
                line = summary.cpu_line(failing)
                self.assertEqual(hint(line) if line else None, (cause, list(percentages)) if cause else None)

    def test_the_run_s_own_limit_above_its_threshold(self):
        self.assertLine(measured(0.6, 0.1), LIMIT, 60)
        # a run at its own limit makes the VM's tasks wait too: the VM is not named for it
        self.assertLine(measured(0.6, 0.5, pressure=0.7), LIMIT, 60)
        self.assertLine(measured(0.25, 0.1))
        self.assertLine(measured(0.26, 0.1), LIMIT, 26)

    def test_the_threshold_is_compared_as_printed(self):
        # 25.1% prints as 25%: not above 25%
        self.assertLine(measured(0.251, 0.1))
        self.assertLine(measured(0.1, 0.9, pressure=0.251))

    def test_the_run_s_own_limit_needs_a_span_long_enough_to_say_so(self):
        # each bound alone: a span under 10 s with periods enough, 10 s with a period too few
        self.assertLine(measured(1.0, None, pressure=None, seconds=9, periods=100))
        self.assertLine(measured(1.0, 0.1, seconds=10, periods=99))
        self.assertLine(measured(1.0, 0.1, seconds=10, periods=100), LIMIT, 100)

    def test_a_saturated_vm_needs_the_run_s_own_tasks_waiting_below_its_limit_and_the_vm_s_own(self):
        self.assertLine(measured(0.1, 0.4, pressure=0.4), VM, 40, 40)
        self.assertLine(measured(0.1, 0.26, pressure=0.26), VM, 26, 26)
        self.assertLine(measured(0.1, 0.25, pressure=0.25))
        # the run waited, the VM is not known to be busy: the run's own waiting, no word of the VM's load
        self.assertLine(measured(0.1, 0.1, pressure=0.26), WAIT, 26, 10)
        self.assertLine(measured(0.1, 0.25, pressure=0.26), WAIT, 26, 25)
        self.assertLine(measured(0.1, None, pressure=0.3), WAIT, 30)
        # the VM's pressure alone says nothing of this run: another load, a test waiting for a service
        self.assertLine(measured(0.1, 0.9, pressure=0.0))
        self.assertLine(measured(0.1, 0.9, pressure=None))
        # not known to be below its own limit: its own tasks may have waited at it
        self.assertLine(measured(None, 0.9, pressure=0.9))

    def test_nothing_measured_names_nothing(self):
        self.assertLine(model.new_runner_cpu("none"))
        self.assertLine(model.new_runner_cpu("unavailable"))

    def test_a_timeout_is_read_over_the_stage_that_timed_out(self):
        failing = report("passed", measured(0.6, 0.1, scope="baseline"), stopped="baseline")
        self.assertEqual(summary.verdict(failing)[1], "TIMEOUT")
        self.assertEqual(hint(summary.cpu_line(failing)), (LIMIT, [60]))
        self.assertIn("runner cpu over the baseline stage (600 s)", "\n".join(summary.infra_lines(failing)))
        # a reading of another stage is no diagnosis of this one
        self.assertIsNone(summary.cpu_line(report("passed", measured(0.6, 0.1), stopped="baseline")))
        # nor one of the whole runner: the journal has no reading of the stage
        runner = report("passed", measured(0.6, 0.1, scope="runner"), stopped="baseline")
        self.assertIsNone(summary.cpu_line(runner))
        self.assertIn("runner cpu over the whole runner (600 s)", "\n".join(summary.infra_lines(runner)))
        self.assertIsNone(summary.cpu_line(report("failed", measured(0.6, 0.1, scope="runner"))))
        # a stage named like the whole runner's span is no stage of the runner
        self.assertIsNone(summary.cpu_line(report("passed", measured(0.6, 0.1, scope="runner"), stopped="runner")))

    def test_the_span_is_named_in_fixed_words(self):
        for scope, words in (("fixture", "the fixture stage"), ("preparation", "the preparation stage"),
                             ("test", "the tests"), ("baseline", "the baseline stage"),
                             ("runner", "the whole runner"), ("evil\x1b[2J", "the run")):
            with self.subTest(scope=scope):
                line = summary.runner_cpu_text(measured(0.1, 0.1, scope=scope))
                self.assertTrue(line.startswith("runner cpu over %s (600 s)" % words), line)
                self.assertNotIn("\x1b", line)

    def test_a_green_run_has_no_cpu_line(self):
        self.assertIsNone(summary.cpu_line(report("passed", measured(0.9, 0.9))))
        self.assertIsNone(summary.cpu_line(report("passed")))

    def test_the_summary_carries_the_line(self):
        lines, _ = summary.summary_lines(report("failed", measured(0.6, 0.1)))
        self.assertEqual(hints(lines), [(None, LIMIT, [60])])

    def test_show_infra_always_says_the_cpu_when_there_is_a_journal(self):
        lines = summary.infra_lines(report("passed", measured(0.1, 0.05)))
        cpu_lines = [line for line in lines if line.startswith("runner cpu")]
        self.assertEqual(len(cpu_lines), 1)
        for part in ("over the tests (600 s)", "throttled in 10% of CPU periods (600 of 6000, 12.5 s)",
                     "waited for a core 10% of the time", "the VM's 5%"):
            self.assertIn(part, cpu_lines[0])
        self.assertIn("runner cpu: not measured", "\n".join(summary.infra_lines(report(
            "passed", model.new_runner_cpu("none")))))
        self.assertIn("runner cpu: measurement unavailable", "\n".join(summary.infra_lines(report(
            "passed", model.new_runner_cpu("unavailable")))))
        unknown = [line for line in summary.infra_lines(report("passed", measured(None, None, pressure=None)))
                   if line.startswith("runner cpu")][0]
        self.assertIn("throttling unknown", unknown)
        self.assertIn("waited for a core unknown of the time, the VM's unknown", unknown)
        self.assertFalse(any(line.startswith("runner cpu") for line in summary.infra_lines(report("passed"))))


if __name__ == "__main__":
    unittest.main()
