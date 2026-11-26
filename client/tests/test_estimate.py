"""The time estimate from earlier runs, and `--split auto`."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, estimate, model, store
from progon.adapters.gomutants import GomutantsAdapter
from progon.errors import UsageError
from progon.summary import unmeasured_reason, summary_lines


class Profile:
    timeout_seconds = 7200
    limits = {"max_timeout_seconds": 7200}


def record(runs, name, weight, seconds, basis="since", status="Killed", stage_status="ok"):
    path = Path(runs) / name
    path.mkdir()
    store.write_json(path / "plan.json", {"project": "p", "kind": "m", "work": {"weight": weight, "basis": basis}})
    report = model.new_report({"project": "p", "kind": "m", "seconds": seconds, "run_id": name})
    report["mutation"] = {"tool": "t", "mutants": [model.new_mutant("1", "f", "m", status, 1)]}
    if stage_status == "fail":
        report["stages"].append(model.new_stage("test", "fail", "boom", None))
    model.write_report(path / "report.json", report)


class SpeedTest(unittest.TestCase):
    def setUp(self):
        self.runs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.runs)

    def test_no_history_means_no_estimate(self):
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (None, 0))
        self.assertEqual(estimate.speed(self.runs + "/none", "p", "m", "since"), (None, 0))

    def test_the_slowest_of_the_runs_of_the_same_basis_counts(self):
        record(self.runs, "a", 100, 200)    # 2 s per unit
        record(self.runs, "b", 100, 500)    # 5 s per unit
        record(self.runs, "c", 10, 900, basis="explicit")
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (5.0, 2))

    def test_a_run_that_measured_nothing_or_failed_a_stage_says_nothing(self):
        record(self.runs, "a", 100, 200, status="NoCoverage")
        record(self.runs, "b", 100, 900, stage_status="fail")
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (None, 0))


class AutoPartsTest(unittest.TestCase):
    UNITS = [("u%d" % i, 100) for i in range(6)]  # weight 600

    def test_without_an_estimate_two_parts_and_the_reason(self):
        count, text = estimate.parts_for(self.UNITS, None, 7200)
        self.assertEqual(count, 2)
        self.assertIn("no earlier finished run", text)

    def test_parts_are_enough_for_the_share_of_the_timeout(self):
        # 600 units at 10 s: 6000 s; a part may take 0.6 * 7200 = 4320 s: two parts
        self.assertEqual(estimate.parts_for(self.UNITS, 10.0, 7200)[0], 2)
        # 600 units at 25 s: 15000 s: 4 parts
        self.assertEqual(estimate.parts_for(self.UNITS, 25.0, 7200)[0], 4)

    def test_a_short_run_stays_one_run_and_a_huge_one_says_it_does_not_fit(self):
        self.assertEqual(estimate.parts_for(self.UNITS, 1.0, 7200)[0], 1)
        count, text = estimate.parts_for(self.UNITS, 100.0, 7200)
        self.assertEqual(count, 4)
        self.assertIn("do not fit", text)

    def test_never_more_parts_than_units(self):
        self.assertEqual(estimate.parts_for([("a", 1000), ("b", 1000)], 100.0, 7200)[0], 2)


class WarningTest(unittest.TestCase):
    def test_only_a_run_estimated_beyond_the_timeout_is_warned_about(self):
        works = [{"weight": 100, "basis": "since"}, {"weight": 1000, "basis": "since"}]
        lines = estimate.warnings(works, 10.0, 3, Profile(), ["part 1", "part 2"])
        self.assertEqual(len(lines), 1)
        self.assertIn("part 2 is estimated at 2h 47m", lines[0])
        self.assertIn("timeout_seconds=7200", lines[0])
        self.assertEqual(estimate.warnings(works, None, 0, Profile(), ["a", "b"]), [])


class UnmeasuredReasonTest(unittest.TestCase):
    def test_no_mutant_at_all(self):
        self.assertIn("generated 0 mutants", unmeasured_reason([]))

    def test_mutants_that_did_not_run_are_counted_by_cause(self):
        mutants = [model.new_mutant(str(i), "f", "m", status, 1)
                   for i, status in enumerate(["NoCoverage", "NoCoverage", "Ignored"])]
        text = unmeasured_reason(mutants)
        self.assertIn("listed 3 mutant(s), none ran", text)
        self.assertIn("2 NoCoverage (no test reaches them)", text)
        self.assertIn("1 Ignored", text)

    def test_the_run_summary_carries_the_reason(self):
        report = model.new_report({"project": "p", "kind": "m", "run_id": "r", "seconds": 1})
        report["results"]["tests"] = [model.new_test("t", model.PASSED, ["s"])]
        report["mutation"] = {"tool": "t", "mutants": []}
        lines, code = summary_lines(report)
        self.assertIn("no mutant measured", lines[0])
        self.assertTrue(any(l.startswith("no mutant measured: the tool generated 0 mutants") for l in lines))


class PlanTest(unittest.TestCase):
    """`progon <project> <kind>`: what is started, decided locally from the snapshot and the earlier runs."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.config = mock.Mock(runs_dir=str(self.runs))
        self.profile = mock.Mock(project="p", kind="m", workdir=".", timeout_seconds=7200,
                                 limits={"max_timeout_seconds": 7200}, selection={"default": ["./..."]})
        files = {}
        for name in ("a", "b", "c", "d"):
            path = self.root / (name + ".go")
            path.write_text("package x\n" * 100)
            files[name + "/" + name + ".go"] = path
        patcher = mock.patch("progon.snapshot.snapshot_files", return_value=files)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, *args):
        options, narrowing = cli._parse_run_args(list(args))
        selection = GomutantsAdapter().parse_narrowing(narrowing, self.profile)
        return cli._plan(self.config, self.profile, GomutantsAdapter(), selection, options, narrowing, None)

    def test_split_takes_a_number_or_auto(self):
        self.assertEqual(cli._parse_run_args(["--split", "auto"]), ({"split": "auto"}, []))
        with self.assertRaises(UsageError):
            cli._parse_run_args(["--split", "many"])

    def test_auto_without_history_is_two_parts_and_says_why(self):
        plan = self.plan("--split", "auto")
        self.assertTrue(plan.grouped)
        self.assertEqual(len(plan.selections), 2)
        self.assertIn("no earlier finished run", plan.lines[0])
        self.assertEqual([w["weight"] for w in plan.works], [200, 200])

    def test_auto_with_history_takes_as_many_parts_as_the_timeout_needs(self):
        record(self.runs, "old", 100, 3000, basis="default")  # 30 s per line: 12000 s for 400 lines
        plan = self.plan("--split", "auto")
        self.assertEqual(len(plan.selections), 3)
        self.assertIn("split auto: 3 part(s), estimated 3h 20m in total", plan.lines[0])

    def test_auto_of_a_short_run_is_one_plain_run(self):
        record(self.runs, "old", 100, 10, basis="default")
        plan = self.plan("--split", "auto")
        self.assertFalse(plan.grouped)
        self.assertEqual(len(plan.selections), 1)
        self.assertIn("one run", plan.lines[0])

    def test_a_plain_run_estimated_beyond_the_timeout_is_warned_about(self):
        record(self.runs, "old", 100, 3000, basis="default")
        plan = self.plan()
        self.assertFalse(plan.grouped)
        self.assertTrue(plan.lines[0].startswith("warning: the run is estimated at 3h 20m"))

    def test_a_run_without_history_has_no_estimate_to_warn_with(self):
        self.assertEqual(self.plan().lines, [])
        self.assertEqual(self.plan().works, [{"weight": 400, "basis": "default"}])


if __name__ == "__main__":
    unittest.main()
