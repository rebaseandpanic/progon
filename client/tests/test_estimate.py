"""The time estimate from earlier runs, and `--split auto`."""

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, estimate, model, script, snapshot, store
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.python import PythonAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.adapters.stryker_net import posix_cksum
from progon.errors import UsageError
from progon.profile import Fixture
from progon.summary import unmeasured_reason, summary_lines


class Profile:
    timeout_seconds = 7200
    limits = {"max_timeout_seconds": 7200}


def record(runs, name, weight, seconds, basis="since", status="Killed", stage_status="ok", stage_marks=()):
    path = Path(runs) / name
    path.mkdir()
    store.write_json(path / "plan.json", {"project": "p", "kind": "m", "work": {"weight": weight, "basis": basis}})
    report = model.new_report({"project": "p", "kind": "m", "seconds": seconds, "run_id": name})
    report["mutation"] = {"tool": "t", "mutants": [model.new_mutant("1", "f", "m", status, 1)]}
    if stage_status == "fail":
        stage = model.new_stage("test", "fail", "boom", None)
        stage.update({mark: True for mark in stage_marks})
        report["stages"].append(stage)
    model.write_report(path / "report.json", report)


class SpeedTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.runs = self.root / "runs"
        self.runs.mkdir()

    def test_no_history_means_no_estimate(self):
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (None, 0))
        self.assertEqual(estimate.speed(self.root / "no-runs", "p", "m", "since"), (None, 0))

    def test_an_archived_timing_can_use_the_largest_finite_rate(self):
        store.write_json(self.root / "estimates.json", [
            {"run": "retired", "key": ["p", "m", "since"], "at": 1, "rate": sys.float_info.max},
        ])
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (sys.float_info.max, 1))

    def test_the_slowest_of_the_runs_of_the_same_basis_counts(self):
        record(self.runs, "a", 100, 200)    # 2 s per unit
        record(self.runs, "b", 100, 500)    # 5 s per unit
        record(self.runs, "c", 10, 900, basis="explicit")
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (5.0, 2))

    def test_named_targets_take_the_adapters_basis(self):
        # mutmut's patterns weigh lines: a run that counted 1 per pattern (`explicit`) gives them no speed
        self.assertEqual(estimate.basis_of(True, None, False, "function-lines"), "function-lines")
        self.assertEqual(estimate.basis_of(True, None), "explicit")
        self.assertEqual(estimate.basis_of(True, {"ref": "main"}, False, "function-lines"), "since")
        record(self.runs, "a", 1, 7258, basis="explicit")  # one large pattern, 1 per pattern
        record(self.runs, "b", 400, 800, basis="function-lines")
        self.assertEqual(estimate.speed(self.runs, "p", "m", "function-lines"), (2.0, 1))

    def test_a_run_with_a_weight_not_known_gives_no_speed(self):
        # a pattern whose functions could not be read weighed 1: its run's seconds per weight are no speed
        record(self.runs, "a", 400, 800, basis="function-lines")
        record(self.runs, "b", 1, 7258, basis="function-lines")
        plan = store.read_json(Path(self.runs) / "b" / "plan.json")
        plan["work"]["comparable"] = False
        store.write_json(Path(self.runs) / "b" / "plan.json", plan)
        self.assertEqual(estimate.speed(self.runs, "p", "m", "function-lines"), (2.0, 1))

    def test_a_run_that_measured_nothing_or_failed_a_stage_says_nothing(self):
        record(self.runs, "a", 100, 200, status="NoCoverage")
        record(self.runs, "b", 100, 900, stage_status="fail")
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (None, 0))

    def test_a_run_whose_data_is_not_complete_says_nothing_of_the_speed(self):
        # a mutant whose tests died (Pending, signal) left no failed stage, but its run did not do the work it weighs
        record(self.runs, "done", 100, 200)  # 2 s per unit
        record(self.runs, "partial", 100, 100)
        path = Path(self.runs) / "partial" / "report.json"
        report = model.read_report(path)
        report["mutation"]["mutants"].append(model.new_mutant("2", "f", "m", "Pending", 2, pending_reason="signal"))
        model.write_report(path, report)
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (2.0, 1))

    def test_a_run_with_a_kill_no_mutant_explains_says_nothing_of_the_speed(self):
        # its data looks complete, but the mutant the kill hit is not known: its work may be missing
        record(self.runs, "done", 100, 200)  # 2 s per unit
        for name, flag in (("oom", "unbound_oom"), ("signal", "unbound_signal")):
            record(self.runs, name, 100, 100)
            path = Path(self.runs) / name / "report.json"
            report = model.read_report(path)
            report["mutation"][flag] = True
            model.write_report(path, report)
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (2.0, 1))

    def test_a_run_that_did_not_reach_its_end_says_nothing_of_the_speed(self):
        # its seconds are the ceiling or the moment it died, not the time its work takes (progon-124): a TIMEOUT, a
        # CANCELLED and an INFRASTRUCTURE FAILURE each end with a failed stage, whatever they measured before
        record(self.runs, "done", 100, 200)                                      # 2 s per unit
        record(self.runs, "timeout", 1, 14400, stage_status="fail", stage_marks=("timeout",))
        record(self.runs, "cancelled", 1, 9000, stage_status="fail", stage_marks=("cancelled",))
        record(self.runs, "infra", 1, 8000, stage_status="fail")                 # an OOM, a dead VM
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (2.0, 1))

    def test_interrupted_progress_is_normalized_to_the_fraction_of_work_done(self):
        record(self.runs, "partial", 100, 120, stage_status="fail", stage_marks=("timeout",))
        path = self.runs / "partial" / "report.json"
        report = model.read_report(path)
        report["mutation"] = model.new_mutation("t", [
            model.new_mutant("1", "f", "m", "Killed", 1),
            model.new_mutant("2", "f", "m", "Survived", 1),
            model.new_mutant("3", "f", "m", "Pending", 2),
            model.new_mutant("4", "f", "m", "Pending", 2),
        ], model.PARTIAL, "per-mutant", plan_size=4, reused=1)
        model.write_report(path, report)
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (4.8, 1))

    def test_a_cancelled_run_with_only_a_progress_counter_can_supply_an_estimate(self):
        record(self.runs, "partial", 200, 400, stage_status="fail", stage_marks=("cancelled",))
        path = self.runs / "partial" / "report.json"
        report = model.read_report(path)
        report["mutation"] = model.new_mutation("t", [], model.COUNTER, "counter", plan_size=80, done=20)
        model.write_report(path, report)
        self.assertEqual(estimate.speed(self.runs, "p", "m", "since"), (8.0, 1))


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

    def test_an_out_of_range_duration_still_uses_the_most_parts(self):
        count, text = estimate.parts_for(self.UNITS, sys.float_info.max, 7200)
        self.assertEqual(count, 4)
        self.assertIn("do not fit", text)

    def test_auto_plan_reports_total_and_largest_part_only_for_a_split(self):
        cases = (
            ([("a", 30), ("b", 30)], 1000, 1, ["1m"]),
            ([("a", 300), ("b", 300)], 500, 2, ["10m", "5m"]),
            ([("a", 600), ("b", 60)], 300, 2, ["11m", "10m"]),
        )
        for units, timeout, expected_parts, expected_durations in cases:
            with self.subTest(units=units, timeout=timeout):
                count, text = estimate.parts_for(units, 1.0, timeout)
                self.assertEqual(count, expected_parts)
                self.assertEqual(re.findall(r"\b(?:\d+h )?\d+m\b", text), expected_durations)


class WarningTest(unittest.TestCase):
    def test_only_a_run_estimated_beyond_the_timeout_is_warned_about(self):
        works = [{"weight": 100, "basis": "since"}, {"weight": 1000, "basis": "since"}]
        lines = estimate.warnings(works, 10.0, 3, Profile(), ["part 1", "part 2"])
        self.assertEqual(len(lines), 1)
        self.assertIn("part 2 is estimated at 2h 47m", lines[0])
        self.assertIn("timeout_seconds=7200", lines[0])
        self.assertEqual(estimate.warnings(works, None, 0, Profile(), ["a", "b"]), [])

    def test_an_out_of_range_duration_still_warns_about_the_timeout(self):
        work = {"weight": 2, "basis": "since"}
        lines = estimate.warnings([work], sys.float_info.max, 1, Profile(), ["the run"])
        self.assertEqual(len(lines), 1)
        self.assertIn("timeout_seconds=7200", lines[0])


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
                                 limits={"max_timeout_seconds": 7200}, selection={"default": ["./..."]},
                                 fixture=(), image_description=None)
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

    def test_explicit_split_rejects_unit_runs_and_mutation_baseline_comparisons(self):
        cases = ((PythonAdapter(), {}), (StrykerJsAdapter(), {"baseline_without": "fix.patch"}))
        for adapter, flags in cases:
            for split in (2, "auto"):
                with self.subTest(adapter=adapter.name, split=split), self.assertRaises(UsageError):
                    cli._plan(self.config, self.profile, adapter, {}, dict(flags, split=split), [], None)

    def test_stryker_splits_one_file_by_mutants_without_cutting_a_mutants_span(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 12)
        name = "large.ts"
        path = self.runs / "previous"
        path.mkdir()
        self.profile.timeout_seconds = 120
        self.profile.options = {}
        selection = {"targets": [name], "split_sources": {name: "%d %d" % posix_cksum(source.read_bytes())}}
        store.write_json(path / "plan.json", {"project": "p", "kind": "m", "adapter": "stryker-js",
                                              "options": {}, "selection": selection})
        report = model.new_report({"seconds": 200})
        stage = model.new_stage("test", "fail", "timeout")
        stage["timeout"] = True
        report["stages"].append(stage)
        mutants = []
        for i, (start, end) in enumerate(((1, 1), (2, 2), (3, 5), (4, 4), (6, 6), (8, 8), (11, 11), (12, 12))):
            mutant = model.new_mutant(str(i), name, "m", "Killed" if i < 4 else "Pending", start)
            mutant["location"]["end"] = {"line": end}
            mutants.append(mutant)
        report["mutation"] = model.new_mutation("stryker-js", mutants, model.PARTIAL, "per-mutant",
                                                plan_size=8, reused=0)
        model.write_report(path / "report.json", report)

        # A previous group can have more parts than the rate window. Narrow parts cannot prove
        # the safety of a cut across an entire file, even when their timings are usable.
        for i in range(6):
            part = self.runs / ("recent-p%d" % i)
            part.mkdir()
            narrowed_selection = dict(selection, targets=[name + ":1-1"])
            store.write_json(part / "plan.json", {"project": "p", "kind": "m", "adapter": "stryker-js",
                                                  "options": {}, "selection": narrowed_selection})
            previous = model.new_report({"seconds": 50})
            previous["mutation"] = model.new_mutation("stryker-js", [mutants[0]], model.COMPLETE, "final", plan_size=1)
            model.write_report(part / "report.json", previous)

        # An interrupted report with only one measured mutant and no plan is not a census.
        partial = self.runs / "recent-z"
        partial.mkdir()
        store.write_json(partial / "plan.json", {"project": "p", "kind": "m", "adapter": "stryker-js",
                                                 "options": {}, "selection": selection})
        report["mutation"] = model.new_mutation("stryker-js", [mutants[0]], model.PARTIAL, "per-mutant")
        model.write_report(partial / "report.json", report)

        with mock.patch("progon.snapshot.snapshot_files", return_value={name: source}):
            adapter = StrykerJsAdapter()
            plan = cli._plan(self.config, self.profile, adapter, {"targets": [name]}, {"split": "auto"}, [name], None)
            narrowed = name + ":8-10"
            small = cli._plan(self.config, self.profile, adapter, {"targets": [narrowed]},
                              {"split": "auto"}, [narrowed], None)
        self.assertEqual(len(plan.selections), 6)
        self.assertEqual(sorted(work["weight"] for work in plan.works), [1, 1, 1, 1, 2, 2])
        selected = [target for part in plan.selections for target in part["targets"]]
        self.assertIn(name + ":3-5", selected)
        self.assertEqual(sorted(selected), [name + ":" + span for span in
                         ("1-1", "11-11", "12-12", "2-2", "3-5", "6-7", "8-10")])
        self.assertFalse(small.grouped)
        self.assertEqual(small.works[0]["weight"], 1)
        self.assertFalse(any("will not finish" in line for line in small.lines))

    def stryker_history(self, name, source, statuses, elapsed, budget=None, *,
                        options=None, plan_size=None, work_comparable=True, first_line=1, target=None,
                        test_seconds=None, phase_timing=None, timed_out=False, kind="m", budget_mutants=None,
                        original_timeout=1800):
        source_name = source.name
        path = self.runs / name
        path.mkdir()
        store.write_json(path / "plan.json", {
            "project": "p", "kind": kind, "adapter": "stryker-js", "options": options or {},
            "timeout_seconds": original_timeout,
            "selection": {"targets": [target or source_name],
                          "split_sources": {source_name: "%d %d" % posix_cksum(source.read_bytes())}},
        })
        report = model.new_report({"seconds": elapsed})
        if test_seconds is not None:
            report["meta"]["mutation_test_seconds"] = test_seconds
        mutants = [model.new_mutant(str(line), source_name, "m", status, line)
                   for line, status in enumerate(statuses, first_line)]
        for line, mutant in enumerate(mutants, first_line):
            mutant["location"]["end"] = {"line": line}
        partial = "Pending" in statuses
        report["mutation"] = model.new_mutation("stryker-js", mutants, model.PARTIAL if partial else model.COMPLETE,
                                               "per-mutant",
                                               plan_size=len(mutants) if plan_size is None else plan_size, reused=0)
        if not work_comparable:
            report["mutation"]["work_comparable"] = False
        if phase_timing is not None:
            setup, execution = phase_timing
            report["mutation"].update(mutation_setup_seconds=setup, mutation_execution_seconds=execution)
        if budget is not None:
            rate, remaining = budget
            report["mutation"]["seconds_per_mutant_estimate"] = rate
            if remaining is not None:
                report["mutation"]["budget_remaining_seconds"] = remaining
            if budget_mutants is not None:
                report["mutation"]["budget_mutants"] = budget_mutants
            report["stages"].append(dict(model.new_stage("test", "fail"), cause="mutation_budget_exceeded"))
        elif partial:
            stopped = "timeout" if timed_out else "cancelled"
            report["stages"].append(dict(model.new_stage("test", "fail"), **{stopped: True}))
        model.write_report(path / "report.json", report)
        return path

    def stryker_plan(self, source, timeout, split="auto", *, targets=None, files=None, **options):
        self.profile.timeout_seconds = timeout
        self.profile.options = {}
        self.profile.workdir = "."
        name = source.name
        targets = targets or [name]
        with mock.patch("progon.snapshot.snapshot_files", return_value={name: source, **(files or {})}):
            return cli._plan(self.config, self.profile, StrykerJsAdapter(), {"targets": targets},
                             dict(options, split=split), targets, None)

    def save_stryker_coverage_inputs(self, run, source):
        adapter = StrykerJsAdapter()
        self.profile.sources = []
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        src = self.root / (run.name + "-snapshot")
        src.mkdir()
        shutil.copy2(source, src / source.name)
        saved = store.read_json(run / "plan.json")
        adapter.snapshot_extras(self.profile, saved["selection"], src)
        store.write_json(run / "plan.json", saved)
        return src

    def test_sparse_stryker_sample_does_not_extrapolate_its_whole_elapsed_time_per_mutant(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("complete", source, ["Killed"] * 10, 2000, test_seconds=300)
        self.stryker_history("recent-partial", source, ["Killed"] + ["Pending"] * 9, 500)

        plan = self.stryker_plan(source, 1800)

        self.assertFalse(plan.grouped)
        self.assertIn("estimated 13m", plan.lines[0])

    def test_stryker_retry_auto_sizes_parts_with_the_time_remaining_after_setup(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("a-old-refusal", source, ["Pending"] * 10, 1300, budget=(105, 500))
        self.stryker_history("z-new-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))

        plan = self.stryker_plan(source, 1800)
        self.assertEqual(len(plan.selections), 2)
        self.assertEqual([work["weight"] for work in plan.works], [5, 5])
        self.assertEqual(self.stryker_plan(source, 1800, split=None).selections, plan.selections)
        single = self.stryker_plan(source, 1800, split=None, no_split=True)
        self.assertFalse(single.grouped)
        self.assertTrue(any(line.startswith("warning:") for line in single.lines))
        # A larger timeout gets the same observed 800s setup estimate and a larger mutation budget.
        self.assertFalse(self.stryker_plan(source, 2800).grouped)

    def test_stryker_warns_for_each_part_when_mutation_and_setup_together_exceed_the_timeout(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("budget-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))

        # Five mutants take 525 s in each part, plus 800 s of setup.
        plan = self.stryker_plan(source, 1200, split=2)

        self.assertEqual(len(plan.selections), 2)
        warned_parts = [int(line.split()[2]) for line in plan.lines if line.startswith("warning: part ")]
        self.assertEqual(warned_parts, [1, 2])

    def test_stryker_implicit_split_warns_when_a_line_has_too_much_work_after_setup(self):
        source = self.root / "large.ts"
        source.write_text("x += y + z;\n" * 2)
        run = self.stryker_history("phase", source, ["Killed"] * 8, 1760, phase_timing=(800, 960))
        path = run / "report.json"
        report = model.read_report(path)
        lines = (1, 1, 1, 1, 2, 2, 2, 2)
        for mutant, line in zip(report["mutation"]["mutants"], lines, strict=True):
            mutant["location"]["start"]["line"] = line
            mutant["location"]["end"]["line"] = line
        model.write_report(path, report)

        plan = self.stryker_plan(source, 1200, split=None)

        # A part cannot split four mutants on the same line. Their 480 s of
        # testing fit by themselves, but exceed the deadline after 800 s setup.
        self.assertEqual([work["weight"] for work in plan.works], [4, 4])
        self.assertEqual([int(line.split()[2]) for line in plan.lines if line.startswith("warning: part ")], [1, 2])

    def test_stryker_counts_overlapping_glob_targets_once_per_part(self):
        source = self.root / "entry.js"
        source.write_text("x++;\n" * 4)

        plan = self.stryker_plan(source, 1200, split=2, targets=["*.js", "entry.*", "*.j?"])

        self.assertEqual([work["weight"] for work in plan.works], [4, 4])
        self.assertCountEqual([target for part in plan.selections for target in part["targets"]],
                              ["*.js", "entry.*", "*.j?"])

    def test_stryker_warns_for_the_part_with_too_many_scheduled_tests(self):
        source = self.root / "large.ts"
        source.write_text("x += y + z;\n" * 3)
        run = self.stryker_history("budget-refusal", source, ["Pending"] * 5 + ["NoCoverage"] * 5,
                                   0, budget=(100, 300), budget_mutants=5, original_timeout=300)
        path = run / "report.json"
        report = model.read_report(path)
        lines = (1, 1, 1, 1, 2, 3, 3, 3, 3, 3)
        for mutant, line in zip(report["mutation"]["mutants"], lines, strict=True):
            mutant["location"]["start"]["line"] = line
            mutant["location"]["end"]["line"] = line
        model.write_report(path, report)
        self.save_stryker_coverage_inputs(run, source)

        plan = self.stryker_plan(source, 300, split=2)

        # Four 100 s tests share the same line. The part with one test and
        # five uncovered mutants costs only 100 s, despite its larger census.
        self.assertEqual([work["weight"] for work in plan.works], [4, 6])
        self.assertEqual([int(line.split()[2]) for line in plan.lines if line.startswith("warning: part ")], [1])

    def test_stryker_retry_does_not_count_completed_parts_initial_test_run_twice(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("a-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))
        for name, first, last, phase_timing in (("b-old-part", 1, 5, None), ("c-timed-part", 6, 10, (800, 525))):
            self.stryker_history(name, source, ["Killed"] * 5, 1325, first_line=first,
                                 target="large.ts:%d-%d" % (first, last), test_seconds=1125, phase_timing=phase_timing)

        plan = self.stryker_plan(source, 1800)

        self.assertEqual([work["weight"] for work in plan.works], [5, 5])
        self.assertFalse(any(line.startswith("warning:") for line in plan.lines))

        self.stryker_history("d-slower-part", source, ["Killed"] * 5, 1500, target="large.ts:1-5",
                             test_seconds=1300, phase_timing=(800, 700))
        plan = self.stryker_plan(source, 1800)
        self.assertEqual(len(plan.selections), 3)

    def test_stryker_retry_uses_the_execution_rate_of_a_timed_out_part(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("a-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))

        self.assertEqual(len(self.stryker_plan(source, 1800).selections), 2)

        # Five results took 1000 s with 800 s setup. The partial rate of 200 s per mutant
        # applies to half the work, and the previous 105 s per mutant estimates the rest.
        self.stryker_history("b-timed-out", source, ["Killed"] * 5 + ["Pending"] * 5, 1800,
                             phase_timing=(800, 1000), timed_out=True)
        self.assertEqual(len(self.stryker_plan(source, 1800).selections), 3)

    def test_stryker_retry_prefers_separate_timing_behind_five_legacy_runs(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        for index in range(5):
            self.stryker_history(f"z-legacy-{index}", source, ["Killed"] * 10, 3000)
        self.assertEqual(len(self.stryker_plan(source, 1800).selections), 3)

        self.stryker_history("a-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))

        plan = self.stryker_plan(source, 1800)
        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_sparse_stryker_phase_timing_uses_more_complete_legacy_history_for_the_rest(self):
        source = self.root / "large.ts"
        cases = ((100, 1000, 60, 1), (100, 1300, 1, 2), (50, 550, 60, 1),
                 (100, 100, 60, 6), (100, 80, 60, 6))
        for index, (measured, legacy_seconds, execution, parts) in enumerate(cases):
            with self.subTest(measured=measured, legacy_seconds=legacy_seconds, execution=execution):
                source.write_text(f"x += {index};\n" * 100)
                legacy = ["Killed"] * measured + ["Pending"] * (100 - measured)
                for run in range(5):
                    self.stryker_history(f"a-legacy-{index}-{run}", source, legacy,
                                         legacy_seconds, test_seconds=legacy_seconds)
                self.stryker_history(f"b-cancelled-{index}", source, ["Killed"] + ["Pending"] * 99,
                                     100 + execution, phase_timing=(100, execution))

                # The measured execution covers one mutant. Legacy history can estimate the other
                # 99 after deducting the 100 s setup, if its elapsed time exceeds that setup.
                plan = self.stryker_plan(source, 1800)
                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_partial_phase_requires_a_larger_legacy_measurement_fraction(self):
        source = self.root / "large.ts"
        half = ["Killed"] * 5 + ["Pending"] * 5
        cases = (
            ("equally partial with more legacy results", ["Killed"] * 10 + ["Pending"] * 10, {}),
            ("projection without verified setup", ["Pending"] * 20, {"budget": (300, 1800)}),
        )
        for index, (case, legacy, options) in enumerate(cases):
            with self.subTest(case=case):
                source.write_text(f"x += {index};\n" * 20)
                self.stryker_history(f"legacy-{index}", source, legacy, 3000, **options)
                self.stryker_history(f"phase-{index}", source, half, 150, phase_timing=(100, 50),
                                     target="large.ts:1-10")

                plan = self.stryker_plan(source, 1800)

                self.assertEqual(plan.works, [{"weight": 20, "basis": "mutants"}])
                self.assertFalse(plan.grouped)

    def test_stryker_legacy_reference_must_measure_more_mutants_than_phase_history(self):
        source = self.root / "large.ts"
        for measured, elapsed, stage, weights in (
            (2, 200, 110, [100]),
            (50, 1880, 1750, [100]),
            (51, 1915, 1785, [50, 50]),
        ):
            with self.subTest(measured=measured):
                source.write_text(f"x += {measured};\n" * 100)
                self.stryker_history(f"legacy-{measured}", source, ["Killed"] * measured, elapsed,
                                     target=f"large.ts:1-{measured}", test_seconds=stage)
                self.stryker_history(f"phase-{measured}", source, ["Killed"] * 50 + ["Pending"] * 50,
                                     380, phase_timing=(130, 250))

                plan = self.stryker_plan(source, 1800)

                self.assertEqual([work["weight"] for work in plan.works], weights)
                self.assertTrue(all(work["basis"] == "mutants" for work in plan.works))

    def test_stryker_legacy_reference_requires_valid_whole_run_seconds(self):
        source = self.root / "large.ts"
        cases = ((None, 1), ("unknown", 1), (True, 1), (float("inf"), 1), (1, 2), (sys.float_info.max, 2))
        for index, (elapsed, parts) in enumerate(cases):
            with self.subTest(elapsed=elapsed):
                source.write_text(f"x += {index};\n" * 4)
                self.stryker_history(f"legacy-{index}", source, ["Killed"] * 4, elapsed, test_seconds=1)
                self.stryker_history(f"phase-{index}", source, ["Killed"] + ["Pending"] * 3,
                                     0.05, phase_timing=(0, 0.05))

                plan = self.stryker_plan(source, 1)

                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 4)

    def test_stryker_prefers_the_qualifying_legacy_timing_that_measured_more_mutants(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-broad-legacy", source, ["Killed"] * 90 + ["Pending"] * 10, 1030)
        self.stryker_history("b-narrow-legacy", source, ["Killed"] * 2, 200, target="large.ts:1-2")
        self.stryker_history("c-phase", source, ["Killed"] + ["Pending"] * 99, 165, phase_timing=(130, 35))

        plan = self.stryker_plan(source, 1800, split=None)

        # After deducting setup, the 90 measured mutants give 10 s each for the unmeasured share.
        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_legacy_only_reference_prefers_the_run_that_measured_more_mutants(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-broad-legacy", source, ["Killed"] * 10 + ["Pending"] * 90, 350)
        self.stryker_history("b-narrow-legacy", source, ["Killed"] * 2, 2, target="large.ts:1-2")

        plan = self.stryker_plan(source, 1800)

        self.assertEqual([work["weight"] for work in plan.works], [25, 25, 25, 25])

    def test_stryker_legacy_projection_without_setup_counts_as_one_full_sample(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-measured", source, ["Killed"] * 100, 600)
        self.stryker_history("b-legacy-budget", source, ["Pending"] * 100, 500, budget=(10, None))

        plan = self.stryker_plan(source, 1800)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_prefers_a_broader_legacy_projection_without_known_setup(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-partial", source, ["Killed"] * 10 + ["Pending"] * 90, 350)
        self.stryker_history("b-legacy-budget", source, ["Pending"] * 100, 500, budget=(10, None))

        plan = self.stryker_plan(source, 1800)

        self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_separate_reference_uses_sample_size_including_projected_mutants(self):
        source = self.root / "large.ts"
        cases = (
            ("small measurement", 2, ["Killed"] * 2, {"phase_timing": (130, 1)}, 4),
            ("small projection", 2, ["Pending"] * 2, {"budget": (0.5, 1670)}, 4),
            ("full projection", 100, ["Pending"] * 100, {"budget": (0.5, 1670)}, 1),
        )
        for index, (case, size, statuses, timing, parts) in enumerate(cases):
            with self.subTest(case=case):
                source.write_text(f"x += {index};\n" * 100)
                self.stryker_history(f"a-partial-{index}", source, ["Killed"] * 10 + ["Pending"] * 90,
                                     480, phase_timing=(130, 350))
                self.stryker_history(f"b-reference-{index}", source, statuses, 131,
                                     target=f"large.ts:1-{size}", **timing)

                plan = self.stryker_plan(source, 1800)

                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_projection_ranks_only_scheduled_work_and_keeps_all_locations(self):
        source = self.root / "large.ts"
        cases = ((10, 1, 4), (10, 2, 4), (2, None, 4), (10, 0, 1))
        for index, (pending, scheduled, parts) in enumerate(cases):
            with self.subTest(pending=pending, scheduled=scheduled):
                source.write_text(f"x += {index};\n" * 100)
                self.stryker_history(f"a-budget-{index}", source, ["Pending"] * pending + ["NoCoverage"] * (100 - pending),
                                     1791, budget=(10, 9), budget_mutants=scheduled)
                self.stryker_history(f"b-phase-{index}", source, ["Killed"] * 10 + ["Pending"] * 90,
                                     480, phase_timing=(130, 350))

                plan = self.stryker_plan(source, 1800)

                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_split_estimate_counts_its_legacy_reference_in_run_evidence(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("legacy-complete", source, ["Killed"] * 10, 1000)
        self.stryker_history("phase-cancelled", source, ["Killed"] + ["Pending"] * 9, 110,
                             phase_timing=(100, 10))
        self.profile.options = {}
        self.profile.timeout_seconds = 1800
        files = {"large.ts": source}
        selection = {"targets": ["large.ts"]}

        _, _, runs, _, _, _, _ = StrykerJsAdapter().refine_split(
            self.profile, selection, files, self.runs, wanted="auto", rate=None, runs=0)

        self.assertEqual(runs, 2)

    def test_stryker_projection_sizes_the_complete_census_using_only_scheduled_work(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 1000)
        statuses = ["Pending"] * 100 + ["NoCoverage"] * 900
        run = self.stryker_history("budget-refusal", source, statuses, 300, budget=(10, 900),
                                   budget_mutants=100, original_timeout=1200)
        fixture = {"name": "db", "image": "test-db:1"}
        self.profile.fixture = [Fixture(fixture)]
        build = {"final": "runner", "folders": [{"name": "runner", "tree": "saved-tree"}]}
        self.profile.image_description = mock.Mock()
        self.profile.image_description.document.return_value = build
        adapter = StrykerJsAdapter()
        src = self.save_stryker_coverage_inputs(run, source)

        # 100 scheduled mutants need 1000 s with 900 s available. Two parts
        # can each test 50 of them while still visiting all 1000 locations.
        self.profile.fixture = [Fixture(fixture)]  # a separately loaded profile has a different object
        plan = self.stryker_plan(source, 1200)
        self.assertEqual([work["weight"] for work in plan.works], [50, 950])
        selected = {target for part in plan.selections for target in part["targets"]}
        self.assertEqual(selected, {"large.ts:1-50", "large.ts:51-1000"})
        self.assertFalse(any(line.startswith("warning:") for line in plan.lines))
        implicit = self.stryker_plan(source, 1200, split=None)
        self.assertEqual(implicit.selections, plan.selections)
        self.assertEqual(implicit.works, plan.works)

        runner = src / script.SCRIPT_DIR
        runner.mkdir()
        (runner / "prepared-input").write_text("generated by progon\n")
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        unchanged = dict(plan.selections[0])
        adapter.snapshot_extras(self.profile, unchanged, src)

        self.profile.fixture = [Fixture(dict(fixture, image="test-db:2"))]
        replanned = self.stryker_plan(source, 1200, split=2)
        self.assertEqual([work["weight"] for work in replanned.works], [500, 500])
        self.profile.fixture = [Fixture(fixture)]

        self.profile.image_description.document.return_value = dict(
            build, folders=[{"name": "runner", "tree": "changed-tree"}])
        replanned = self.stryker_plan(source, 1200, split=2)
        self.assertEqual([work["weight"] for work in replanned.works], [500, 500])
        self.profile.image_description.document.return_value = build

        # A new test can cover the other 900 mutants without changing the source.
        added = self.root / "large.test.ts"
        added.write_text("test('covers the rest', coverTheRest);\n")
        replanned = self.stryker_plan(source, 1200, split=2, files={added.name: added})
        self.assertEqual([work["weight"] for work in replanned.works], [500, 500])

        shutil.copy2(added, src / added.name)
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        with self.assertRaises(UsageError):
            adapter.snapshot_extras(self.profile, plan.selections[0], src)

    def test_stryker_does_not_size_a_retry_from_stale_no_coverage_outcomes(self):
        source = self.root / "large.ts"
        cases = ((["Killed"] * 50 + ["Pending"] * 50, {"phase_timing": (300, 500), "timed_out": True}),
                 (["Killed"] * 100, {"phase_timing": (300, 1000)}),
                 (["Pending"] * 100, {"budget": (10, 900), "budget_mutants": 100, "original_timeout": 1200}))
        for index, (statuses, timing) in enumerate(cases):
            with self.subTest(timing=timing):
                source.write_text(f"x += {index};\n" * 1000)
                run = self.stryker_history(f"past-{index}", source, statuses + ["NoCoverage"] * 900, 800, **timing)
                self.save_stryker_coverage_inputs(run, source)
                self.assertEqual(len(self.stryker_plan(source, 1200).selections), 2)

                added = self.root / "large.test.ts"
                added.write_text("test('covers the rest', coverTheRest);\n")
                # With no usable evidence that the other mutations are still uncovered,
                # the planner allows 1000 tests at 10 s each and 900 s per part after setup.
                replanned = self.stryker_plan(source, 1200, files={added.name: added})
                self.assertEqual(len(replanned.selections), 19)
                self.assertEqual(sum(work["weight"] for work in replanned.works), 1000)

    def test_stryker_stale_coverage_blends_the_partial_measurement_over_the_full_census(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 2130)
        run = self.stryker_history("b-partial", source, ["Killed"] * 8 + ["Pending"] * 2 + ["NoCoverage"] * 90,
                                   410, phase_timing=(130, 280))
        self.save_stryker_coverage_inputs(run, source)
        added = self.root / "large.test.ts"
        added.write_text("test('covers the rest', coverTheRest);\n")
        files = {added.name: added}

        # Eight measured mutants at 35 s and 92 at the 20 s reference give a
        # 21.2 s fit estimate and 2120 s of expected execution.
        tight = self.stryker_plan(source, 151, files=files)
        self.assertFalse(tight.grouped)
        self.assertTrue(any("setup" in line and "raise --timeout" in line for line in tight.lines))
        self.assertTrue(self.stryker_plan(source, 152, files=files).grouped)
        self.assertFalse(self.stryker_plan(source, 3800, files=files).grouped)

    def test_stryker_looks_for_legacy_timing_when_complete_phase_coverage_is_stale(self):
        source = self.root / "large.ts"
        added = self.root / "large.test.ts"
        added.write_text("test('covers the rest', coverTheRest);\n")
        files = {added.name: added}
        for phase_runs in (1, 5):
            with self.subTest(phase_runs=phase_runs):
                source.write_text(f"x += {phase_runs};\n" * 100)
                self.stryker_history(f"a-legacy-{phase_runs}", source, ["Killed"] * 100, 1130)
                for index in range(phase_runs):
                    run = self.stryker_history(f"b-phase-{phase_runs}-{index}", source,
                                               ["Killed"] * 10 + ["NoCoverage"] * 90,
                                               480, phase_timing=(130, 350))
                    self.save_stryker_coverage_inputs(run, source)

                # The phase measured ten mutants in 350 s. The legacy rate of 10 s
                # estimates the remaining ninety for 1250 s of expected execution.
                self.assertEqual([work["weight"] for work in self.stryker_plan(source, 2200, files=files).works],
                                 [50, 50])
                self.assertFalse(self.stryker_plan(source, 2250, files=files).grouped)
                # An observed 35 s mutant still cannot fit into 34 s after setup.
                tight = self.stryker_plan(source, 164, files=files)
                self.assertFalse(tight.grouped)
                self.assertTrue(any("setup" in line and "raise --timeout" in line for line in tight.lines))

    def test_stryker_does_not_reuse_coverage_when_current_inputs_cannot_be_read(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        run = self.stryker_history("phase", source, ["Killed"] * 10 + ["NoCoverage"] * 90,
                                   480, phase_timing=(130, 350))
        self.save_stryker_coverage_inputs(run, source)
        saved = store.read_json(run / "plan.json")
        files = {"missing.test.ts": self.root / "missing.test.ts"}
        # A missing current key cannot confirm a real saved hash or a malformed placeholder.
        for saved_key in (saved["selection"]["split_coverage"], "XXXX"):
            with self.subTest(saved_key=saved_key):
                saved["selection"]["split_coverage"] = saved_key
                store.write_json(run / "plan.json", saved)

                plan = self.stryker_plan(source, 1200, split=2, files=files)

                self.assertEqual([work["weight"] for work in plan.works], [50, 50])
                self.assertCountEqual([target for part in plan.selections for target in part["targets"]],
                                      ["large.ts:1-50", "large.ts:51-100"])

    def test_stryker_keeps_explicit_parts_when_only_one_line_can_run_tests(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        run = self.stryker_history("budget-refusal", source, ["Pending"] + ["NoCoverage"] * 99,
                                   300, budget=(10, 900), budget_mutants=1, original_timeout=1200)
        self.save_stryker_coverage_inputs(run, source)

        plan = self.stryker_plan(source, 1200, split=2)

        self.assertEqual([work["weight"] for work in plan.works], [50, 50])
        self.assertCountEqual([target for part in plan.selections for target in part["targets"]],
                              ["large.ts:1-50", "large.ts:51-100"])

    def test_stryker_split_accumulates_uncovered_mutants_sharing_a_start_line(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 5)
        run = self.stryker_history("budget-refusal", source, ["NoCoverage", "NoCoverage", "Pending", "Pending"],
                                   300, budget=(10, 900), budget_mutants=2, original_timeout=1200)
        path = run / "report.json"
        report = model.read_report(path)
        locations = ((1, 1), (1, 2), (4, 4), (5, 5))
        for mutant, (first, last) in zip(report["mutation"]["mutants"], locations):
            mutant["location"]["start"]["line"] = first
            mutant["location"]["end"]["line"] = last
        model.write_report(path, report)
        self.save_stryker_coverage_inputs(run, source)

        plan = self.stryker_plan(source, 1200, split=2)

        self.assertCountEqual([target for part in plan.selections for target in part["targets"]],
                              ["large.ts:1-4", "large.ts:5-5"])
        self.assertCountEqual([work["weight"] for work in plan.works], [3, 1])

    def test_stryker_uses_the_census_when_no_mutants_can_run_or_no_timing_is_known(self):
        source = self.root / "large.ts"
        for timed in (False, True):
            with self.subTest(timed=timed):
                source.write_text(f"x += {int(timed)};\n" * 8)
                if timed:
                    self.stryker_history("older-phase", source, ["Killed"] * 8, 460, phase_timing=(300, 160))
                statuses = ["NoCoverage"] * 8 if timed else ["Pending"] * 2 + ["NoCoverage"] * 6
                run = self.stryker_history(f"recent-{int(timed)}", source, statuses, 300)
                self.save_stryker_coverage_inputs(run, source)

                plan = self.stryker_plan(source, 1200, split=2)

                self.assertCountEqual([target for part in plan.selections for target in part["targets"]],
                                      ["large.ts:1-4", "large.ts:5-8"])
                self.assertEqual([work["weight"] for work in plan.works], [4, 4])

    def test_stryker_does_not_use_census_boundaries_to_split_one_scheduled_test_automatically(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        run = self.stryker_history("budget-refusal", source, ["Pending"] + ["NoCoverage"] * 9,
                                   300, budget=(70, 50), budget_mutants=1, original_timeout=350)
        self.save_stryker_coverage_inputs(run, source)

        plan = self.stryker_plan(source, 400)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 10, "basis": "mutants"}])

    def test_stryker_treats_a_renamed_test_input_as_changed_coverage(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        helper = self.root / "coverage.test.ts"
        helper.write_text("test('covered', covered);\n")
        run = self.stryker_history("budget-refusal", source, ["Pending"] * 10 + ["NoCoverage"] * 90,
                                   300, budget=(10, 900), budget_mutants=10, original_timeout=1200)
        src = self.save_stryker_coverage_inputs(run, source)
        shutil.copy2(helper, src / helper.name)
        path = run / "plan.json"
        saved = store.read_json(path)
        StrykerJsAdapter().snapshot_extras(self.profile, saved["selection"], src)
        store.write_json(path, saved)

        plan = self.stryker_plan(source, 1200, split=2, files={helper.name: helper})
        self.assertEqual([work["weight"] for work in plan.works], [5, 95])

        renamed = helper.rename(self.root / "other.test.ts")
        replanned = self.stryker_plan(source, 1200, split=2, files={renamed.name: renamed})
        self.assertEqual([work["weight"] for work in replanned.works], [50, 50])

    def test_stryker_treats_changed_runner_settings_as_changed_coverage(self):
        source = self.root / "large.ts"
        cases = (("image", "node:24", "node:26"), ("image_setup", [], ["npm run install-optional"]),
                 ("prepare", [], ["npm run setup-fixtures"]), ("env", {}, {"TEST_ALL": "1"}),
                 ("network", "none", "grant"))
        for index, (option, before, after) in enumerate(cases):
            with self.subTest(option=option):
                source.write_text(f"x += {index};\n" * 100)
                setattr(self.profile, option, before)
                run = self.stryker_history(f"budget-{index}", source, ["Pending"] * 10 + ["NoCoverage"] * 90,
                                           300, budget=(10, 900), budget_mutants=10, original_timeout=1200)
                self.save_stryker_coverage_inputs(run, source)
                plan = self.stryker_plan(source, 1200, split=2)
                self.assertEqual([work["weight"] for work in plan.works], [5, 95])

                setattr(self.profile, option, after)
                replanned = self.stryker_plan(source, 1200, split=2)
                self.assertEqual([work["weight"] for work in replanned.works], [50, 50])

    def test_stryker_partial_execution_does_not_charge_uncovered_mutants_for_tests(self):
        source = self.root / "large.ts"
        for index, timed_out in enumerate((True, False)):
            with self.subTest(timed_out=timed_out):
                source.write_text(f"x += {index};\n" * 1000)
                self.stryker_history(f"interrupted-{index}", source,
                                     ["Killed"] * 50 + ["Pending"] * 50 + ["NoCoverage"] * 900,
                                     800, phase_timing=(300, 500), timed_out=timed_out)

                # The 50 completed tests took 500 s. Another 50 can run, giving two
                # parts at the 60% fill target with 900 s available after setup.
                plan = self.stryker_plan(source, 1200)

                self.assertEqual(len(plan.selections), 2)
                self.assertEqual(sum(work["weight"] for work in plan.works), 1000)
                tight = self.stryker_plan(source, 309)
                self.assertFalse(tight.grouped)
                self.assertTrue(any("setup" in line and "raise --timeout" in line for line in tight.lines))

    def test_stryker_projection_keeps_one_run_when_a_scheduled_mutant_cannot_fit(self):
        source = self.root / "large.ts"
        for index, (remaining, phase_sample) in enumerate(((0, False), (9, False), (9, True))):
            with self.subTest(remaining=remaining, phase_sample=phase_sample):
                source.write_text(f"x += {index};\n" * 100)
                self.stryker_history(f"b-refusal-{index}", source, ["Pending"] + ["NoCoverage"] * 99,
                                     300, budget=(10, remaining), budget_mutants=1,
                                     original_timeout=300 + remaining)
                if phase_sample:
                    # The older run has a higher census rate (20 s over 100 mutants) but
                    # does not make the most recent projected 10 s test fit in 9 s.
                    self.stryker_history(f"a-phase-{index}", source, ["Killed"] * 100, 320, phase_timing=(300, 20))

                plan = self.stryker_plan(source, 300 + remaining)

                self.assertFalse(plan.grouped)
                self.assertEqual(plan.selections[0]["targets"], ["large.ts"])
                self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])
                self.assertTrue(any("setup" in line and "raise --timeout" in line for line in plan.lines))

    def test_stryker_full_plan_projection_needs_no_legacy_rate_for_uncovered_mutants(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 3630)
        self.stryker_history("b-partial", source, ["Killed"] * 5 + ["Pending"] * 95,
                             305, phase_timing=(130, 175))
        self.stryker_history("c-projection", source, ["Pending"] * 50 + ["NoCoverage"] * 50,
                             130, budget=(4, 70), budget_mutants=50, original_timeout=200)

        # The projection covers the full plan, with tests scheduled for 50 mutants.
        # A partial phase can refine that estimate without importing the 35 s legacy rate.
        plan = self.stryker_plan(source, 1800)

        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_projection_without_any_pending_mutants_cannot_supply_a_rate(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("damaged-refusal", source, ["NoCoverage"] * 10, 300, budget=(10, 1500),
                             budget_mutants=1)

        # The retained count is inconsistent with the plan. Auto split can still divide the known census.
        plan = self.stryker_plan(source, 1800)

        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_ignores_saved_rates_without_measured_or_projected_work(self):
        source = self.root / "large.ts"
        for index, phase in enumerate((None, (100, 500))):
            with self.subTest(phase=phase):
                source.write_text(f"x += {index};\n" * 100)
                run = self.stryker_history(f"interrupted-{index}", source, ["Pending"] * 100,
                                           600, phase_timing=phase, timed_out=True)
                path = run / "report.json"
                report = model.read_report(path)
                report["mutation"]["seconds_per_mutant_estimate"] = 100
                model.write_report(path, report)

                # The report identifies all 100 locations but did not measure any
                # mutant or record a budget refusal that could support the rate.
                self.assertFalse(self.stryker_plan(source, 1800, split=None).grouped)
                plan = self.stryker_plan(source, 1800)
                self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_subsecond_mutant_fits_when_setup_leaves_less_than_a_second(self):
        source = self.root / "large.ts"
        for measured, execution in ((10, 5), (5, 2.5)):
            with self.subTest(measured=measured):
                source.write_text(f"x += {measured};\n" * 10)
                self.stryker_history(f"phase-{measured}", source, ["Killed"] * measured + ["Pending"] * (10 - measured),
                                     99.25 + execution, phase_timing=(99.25, execution))

                # A measured 0.5 s mutant still fits in the 0.75 s remaining after setup.
                self.assertTrue(self.stryker_plan(source, 100).grouped)

    def test_stryker_sparse_phase_reference_deducts_setup_from_whole_run_time(self):
        source = self.root / "large.ts"
        cases = (
            # 600 s prepare, 100 s initial tests and 1200 s for mutants. The
            # test-stage duration excludes prepare and cannot fund all 700 s of setup.
            (1900, 1300, 700, 12, [50, 50]),
            # Time outside the runner can make whole-run time much longer than
            # the test stage. The estimate is bounded by the 900 s stage interval.
            (4000, 900, 100, 60, [100]),
        )
        for index, (elapsed, test_seconds, setup, execution, weights) in enumerate(cases):
            with self.subTest(elapsed=elapsed, test_seconds=test_seconds):
                source.write_text(f"x += {index};\n" * 100)
                self.stryker_history(f"legacy-complete-{index}", source, ["Killed"] * 100,
                                     elapsed, test_seconds=test_seconds)
                self.stryker_history(f"phase-cancelled-{index}", source, ["Killed"] + ["Pending"] * 99,
                                     setup + execution, phase_timing=(setup, execution))

                plan = self.stryker_plan(source, 1800)

                self.assertEqual([work["weight"] for work in plan.works], weights)

    def test_stryker_deducts_setup_and_uncovered_work_from_the_legacy_reference(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 10 + ["Pending"] * 40 + ["NoCoverage"] * 50,
                             1100, test_seconds=1000)
        self.stryker_history("b-phase", source, ["Killed"] + ["Pending"] * 99,
                             901, phase_timing=(900, 1))

        # The legacy sample spent up to 200 s on 10 mutants after setup. Half
        # the historical plan has tests, giving a 10 s census estimate.
        plan = self.stryker_plan(source, 2600)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_looks_past_a_full_window_of_sparse_phase_timings(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy-complete", source, ["Killed"] * 100, 1000)
        for index in range(5):
            self.stryker_history(f"b-phase-cancelled-{index}", source, ["Killed"] + ["Pending"] * 99,
                                 160, phase_timing=(100, 60))

        plan = self.stryker_plan(source, 1800)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_legacy_budget_projections_do_not_hide_an_older_measurement(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-measured", source, ["Killed"] * 100, 1000)
        for index in range(5):
            self.stryker_history(f"b-legacy-projection-{index}", source, ["Pending"] * 100,
                                 110, budget=(35, None))

        # Without any separated timings, the five newest projections still give the fallback rate.
        fallback = self.stryker_plan(source, 1800)
        self.assertEqual([work["weight"] for work in fallback.works], [25, 25, 25, 25])

        self.stryker_history("c-phase", source, ["Killed"] + ["Pending"] * 99,
                             160, phase_timing=(100, 60))

        # The older run measured all 100 mutants. After setup, its time estimates
        # the 99 unmeasured mutants at 9 s each, leaving the full selection in one part.
        plan = self.stryker_plan(source, 1800)
        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_separate_phase_uses_only_the_five_newest_legacy_measurements(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-old-outlier", source, ["Killed"] * 100, 3600)
        for index in range(5):
            self.stryker_history(f"b-measured-{index}", source, ["Killed"] * 100, 1000)
        self.stryker_history("c-phase", source, ["Killed"] + ["Pending"] * 99,
                             160, phase_timing=(100, 60))

        plan = self.stryker_plan(source, 1800)

        # The newest legacy measurements supply 9 s per mutant after setup,
        # so the selection fits the 60% target. The much slower sixth is outside the window.
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_looks_for_a_broader_legacy_reference_after_small_complete_phases(self):
        source = self.root / "large.ts"
        for small_runs in (1, 4):
            with self.subTest(small_runs=small_runs):
                source.write_text(f"x += {small_runs};\n" * 100)
                self.stryker_history(f"a-legacy-{small_runs}", source, ["Killed"] * 100, 1130)
                self.stryker_history(f"b-phase-{small_runs}", source, ["Killed"] * 10 + ["Pending"] * 90,
                                     480, phase_timing=(130, 350))
                for index in range(small_runs):
                    self.stryker_history(f"c-complete-{small_runs}-{index}", source, ["Killed"] * 2,
                                         131, phase_timing=(130, 1), target="large.ts:1-2")

                plan = self.stryker_plan(source, 1800)

                self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_can_plan_from_a_full_window_of_complete_phase_timings(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        for index in range(5):
            self.stryker_history(f"phase-{index}", source, ["Killed"] * 10, 1850,
                                 phase_timing=(800, 1050))

        plan = self.stryker_plan(source, 1800)

        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_uses_a_broader_complete_legacy_run_after_complete_phase_subranges(self):
        source = self.root / "large.ts"
        cases = ((1, 1, False), (10, 1, False), (10, 1, True), (10, 5, True))
        for case, (size, phase_runs, partial_sample) in enumerate(cases):
            with self.subTest(size=size, phase_runs=phase_runs, partial_sample=partial_sample):
                source.write_text(f"x += {case};\n" * 100)
                self.stryker_history(f"a-full-{case}", source, ["Killed"] * 100, 1130)
                if partial_sample:
                    self.stryker_history(f"b-partial-{case}", source, ["Killed"] * 5 + ["Pending"] * 95,
                                         305, phase_timing=(130, 175))
                for index in range(phase_runs):
                    self.stryker_history(f"c-subrange-{case}-{index}", source, ["Killed"] * size,
                                         130 + size * 0.5, phase_timing=(130, size * 0.5), target=f"large.ts:1-{size}")

                plan = self.stryker_plan(source, 1200)

                # The larger complete sample measures 100 mutants in 1000 s after setup.
                # That takes two parts at the 60% fill target with 1070 s available per part.
                self.assertEqual([work["weight"] for work in plan.works], [50, 50])
                if size == 10 and phase_runs == 1 and not partial_sample:
                    # Including the ten measured mutants at 0.5 s puts execution at
                    # 905 s, below the 942 s fill target. Legacy speed alone takes 1000 s.
                    self.assertFalse(self.stryker_plan(source, 1700).grouped)

    def test_stryker_warns_when_a_measured_mutant_cannot_fit_after_setup(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 1130)
        self.stryker_history("b-slow-range", source, ["Killed"] * 10, 480,
                             phase_timing=(130, 350), target="large.ts:1-10")

        # A part can spend only 30 s on execution. The measured 35 s per mutant
        # cannot fit, even though the larger selection has a lower average.
        for split in (None, "auto"):
            with self.subTest(split=split):
                plan = self.stryker_plan(source, 160, split=split)

                self.assertFalse(plan.grouped)
                self.assertEqual(plan.selections[0]["targets"], ["large.ts"])
                self.assertTrue(any("setup" in line and "raise --timeout" in line for line in plan.lines))

    def test_stryker_complete_phase_checks_one_tested_mutant_against_the_budget(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        run = self.stryker_history("complete", source, ["Killed"] * 10 + ["NoCoverage"] * 90, 480,
                                   phase_timing=(130, 350))
        self.save_stryker_coverage_inputs(run, source)

        # A tested mutant took 35 s. The unchanged census still costs 350 s, not 3500 s.
        tight = self.stryker_plan(source, 160)
        self.assertFalse(tight.grouped)
        self.assertTrue(any("setup" in line and "raise --timeout" in line for line in tight.lines))
        self.assertFalse(self.stryker_plan(source, 730).grouped)

    def test_stryker_partial_phase_uses_blended_fit_rate_with_or_without_uncovered_mutants(self):
        source = self.root / "large.ts"
        for uncovered in (0, 1):
            with self.subTest(uncovered=uncovered):
                source.write_text(f"x += {uncovered};\n" * 100)
                self.stryker_history(f"legacy-{uncovered}", source, ["Killed"] * 100, 1130)
                self.stryker_history(f"partial-{uncovered}", source,
                                     ["Killed"] * 10 + ["Pending"] * (90 - uncovered) + ["NoCoverage"] * uncovered,
                                     480, phase_timing=(130, 350))

                plan = self.stryker_plan(source, 160)

                self.assertTrue(plan.grouped)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_fit_blends_samples_in_tested_mutant_units(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-sparse", source, ["Killed"] * 10 + ["NoCoverage"] * 90, 480,
                             phase_timing=(130, 350))
        self.stryker_history("b-dense", source, ["Killed"] * 5, 330, phase_timing=(130, 200),
                             target="large.ts:1-5")

        # Even the slower dense sample takes 40 s per tested mutant, within the 270 s left.
        plan = self.stryker_plan(source, 400)

        self.assertTrue(plan.grouped)
        self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_fit_with_legacy_only_uses_its_tested_mutant_share(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 10 + ["NoCoverage"] * 90, 480)
        self.stryker_history("b-partial", source, ["Killed"] * 5 + ["Pending"] * 5 + ["NoCoverage"] * 90, 305,
                             phase_timing=(130, 175))

        # Both samples took 35 s per mutant with tests, over the remaining 30 s.
        plan = self.stryker_plan(source, 160)

        self.assertFalse(plan.grouped)
        self.assertTrue(any("setup" in line and "raise --timeout" in line for line in plan.lines))

    def test_stryker_fit_blends_a_slower_partial_phase_into_its_legacy_reference(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 1130)
        self.stryker_history("b-partial", source, ["Killed"] * 8 + ["Pending"] * 2 + ["NoCoverage"] * 90, 410,
                             phase_timing=(130, 280))

        # A phase at 35 s covers eight of the ten scheduled mutants. Its 30 s
        # blended rate is just above the 29 s left for a test.
        tight = self.stryker_plan(source, 159)
        self.assertFalse(tight.grouped)
        self.assertTrue(any("setup" in line and "raise --timeout" in line for line in tight.lines))
        self.assertTrue(self.stryker_plan(source, 161).grouped)

    def test_stryker_complete_census_with_uncovered_mutants_is_a_full_scope_reference(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 1130)
        self.stryker_history("b-complete", source, ["Killed"] * 10 + ["NoCoverage"] * 90, 480,
                             phase_timing=(130, 350))
        self.stryker_history("c-partial", source, ["Killed"] * 5 + ["Pending"] * 5 + ["NoCoverage"] * 90, 305,
                             phase_timing=(130, 175))

        # The complete phase covers the whole census. Its 350 s fit inside the fill target of 360 s.
        plan = self.stryker_plan(source, 730)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_weights_narrow_phase_timings_by_the_current_selection(self):
        source = self.root / "large.ts"
        cases = (
            ("complete", ["Killed"] * 10, 350, 1200, 2),
            ("partial", ["Killed"] * 9 + ["Pending"], 4.5, 900, 2),
            ("partial with no legacy", ["Killed"] * 9 + ["Pending"], 4.5, 900, 1),
        )
        for index, (case, statuses, execution, timeout, parts) in enumerate(cases):
            with self.subTest(case=case):
                source.write_text(f"x += {index};\n" * 100)
                if index < 2:
                    self.stryker_history(f"a-legacy-{index}", source, ["Killed"] * 100, 1130)
                if index == 0:
                    self.stryker_history("b-broad-phase", source, ["Killed"] * 11 + ["Pending"] * 89,
                                         240, phase_timing=(130, 110))
                self.stryker_history(f"c-narrow-phase-{index}", source, statuses, 130 + execution,
                                     phase_timing=(130, execution), target="large.ts:1-10")

                # The narrow timing covers 10% or 9% of the current selection.
                # With a legacy reference, the rest uses the wider 10 s rate.
                plan = self.stryker_plan(source, timeout)

                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)

    def test_stryker_larger_phase_does_not_cover_more_than_the_current_plan(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 200)
        self.stryker_history("a-legacy", source, ["Killed"] * 200, 2130, original_timeout=2600)
        self.stryker_history("b-phase", source, ["Killed"] * 120 + ["Pending"] * 80,
                             2410, phase_timing=(130, 2280), original_timeout=2600)

        # The wider phase measured 60% of its plan. Its 19 s rate and the
        # 10 s legacy rate estimate 1540 s for this selection, in two parts.
        plan = self.stryker_plan(source, 1500, targets=["large.ts:1-100"])

        self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_combines_a_narrow_budget_projection_with_broader_timing(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 1130)
        self.stryker_history("b-broad-phase", source, ["Killed"] * 11 + ["Pending"] * 89,
                             240, phase_timing=(130, 110))
        self.stryker_history("c-narrow-refusal", source, ["Pending"] * 10, 130, target="large.ts:1-10",
                             budget=(35, 1070), budget_mutants=10, original_timeout=1200)

        # The projected 35 s rate applies to ten of the current 100 mutants.
        # The 10 s broader rate gives 1250 s in total, so the selection fits two parts.
        plan = self.stryker_plan(source, 1200)

        self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_uses_the_census_but_not_the_timing_of_a_sixth_phase_run(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("a-legacy", source, ["Killed"] * 100, 1130)
        self.stryker_history("b-old-phase", source, ["Killed"] * 100, 3630, phase_timing=(130, 3500))
        for index in range(5):
            self.stryker_history(f"c-subrange-{index}", source, ["Killed"] * 10,
                                 135, phase_timing=(130, 5), target="large.ts:1-10")

        plan = self.stryker_plan(source, 1200)

        self.assertEqual([work["weight"] for work in plan.works], [50, 50])

    def test_stryker_full_plan_phase_does_not_take_a_legacy_rate_from_a_larger_selection(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 120)
        target = "large.ts:1-100"
        self.stryker_history("a-legacy", source, ["Killed"] * 120, 3730)
        self.stryker_history("b-partial", source, ["Killed"] * 50 + ["Pending"] * 50,
                             330, phase_timing=(130, 200), target=target)
        self.stryker_history("c-full", source, ["Killed"] * 100, 330, phase_timing=(130, 200), target=target)

        plan = self.stryker_plan(source, 1800, targets=[target])

        self.assertEqual(plan.works, [{"weight": 100, "basis": "mutants"}])

    def test_stryker_complete_census_keeps_a_narrow_tie_from_relying_on_legacy_timing(self):
        source = self.root / "large.ts"
        for narrow_runs in (1, 4):
            with self.subTest(narrow_runs=narrow_runs):
                source.write_text(f"x += {narrow_runs};\n" * 100)
                legacy = self.stryker_history(f"{narrow_runs}-a-legacy", source, ["Killed"] * 100, 5130)
                full = self.stryker_history(f"{narrow_runs}-b-full", source, ["Killed"] * 10 + ["NoCoverage"] * 90,
                                            480, phase_timing=(130, 350))
                self.save_stryker_coverage_inputs(full, source)
                for index in range(narrow_runs):
                    self.stryker_history(f"{narrow_runs}-c-narrow-{index}", source, ["Killed"] * 10,
                                         480, phase_timing=(130, 350), target="large.ts:1-10")

                # Both phase samples measured 35 s per tested mutant, within the 40 s after setup.
                targets = ["large.ts:1-1", "large.ts:2-100"] if narrow_runs == 4 else None
                with mock.patch.object(model, "read_report", wraps=model.read_report) as read_report:
                    plan = self.stryker_plan(source, 170, targets=targets)

                self.assertTrue(plan.grouped)
                self.assertEqual(sum(work["weight"] for work in plan.works), 100)
                if narrow_runs == 4:
                    self.assertNotIn(legacy / "report.json", [call.args[0] for call in read_report.call_args_list])

    def test_stryker_stops_opening_reports_when_timing_windows_are_sufficient(self):
        source = self.root / "large.ts"
        for complete_phase in (False, True):
            with self.subTest(complete_phase=complete_phase):
                source.write_text(f"x += {int(complete_phase)};\n" * 10)
                self.stryker_history(f"{int(complete_phase)}-a-older", source, ["Killed"] * 10, 3000)
                recent = []
                for index in range(5):
                    measured = 10 if complete_phase and index == 0 else 5
                    recent.append(self.stryker_history(
                        f"{int(complete_phase)}-c-phase-{index}", source,
                        ["Killed"] * measured + ["Pending"] * (10 - measured),
                        200, phase_timing=(100, 100)))
                    if not complete_phase:
                        recent.append(self.stryker_history(
                            f"0-b-legacy-{index}", source, ["Killed"] * 10, 300))

                with mock.patch.object(model, "read_report", wraps=model.read_report) as read_report:
                    plan = self.stryker_plan(source, 1800)

                self.assertEqual(plan.works, [{"weight": 10, "basis": "mutants"}])
                self.assertCountEqual([call.args[0] for call in read_report.call_args_list],
                                      [path / "report.json" for path in recent])

    def test_stryker_retry_looks_past_unrelated_runs_to_find_separate_timings(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("p-m-20261229-000002-acde", source, ["Killed"] * 10, 3000)
        self.stryker_history("p-m-20261229-000001-acde", source, ["Pending"] * 10, 800, budget=(105, 1000))
        for index in range(50):
            self.stryker_history(f"p-unit-{index}", source, ["Killed"] * 10, 200, kind="unit")

        plan = self.stryker_plan(source, 1800)
        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_retry_bounds_the_search_for_separate_timings_with_a_known_census(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        for index in range(5):
            self.stryker_history(f"z-legacy-{index}", source, ["Killed"] * 10, 3000)
        self.stryker_history("y-sixth-legacy", source, ["Killed"] * 10, 60_000)
        for index in range(43):
            self.stryker_history(f"b-incomplete-{index}", source, ["Pending"], 10, plan_size=2)
        self.stryker_history("a-phase-timing", source, ["Pending"] * 10, 800, budget=(105, 1000))

        plan = self.stryker_plan(source, 1800)
        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

        self.stryker_history("b-incomplete-extra", source, ["Pending"], 10, plan_size=2)
        self.assertEqual(len(self.stryker_plan(source, 1800).selections), 3)

    def test_stryker_retry_can_fill_its_legacy_fallback_past_the_search_window(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("z-recent-legacy", source, ["Killed"] * 10, 300)
        for index in range(49):
            self.stryker_history(f"b-incomplete-{index}", source, ["Pending"], 10, plan_size=2)
        self.stryker_history("a-older-legacy", source, ["Killed"] * 10, 3000)

        self.assertEqual(len(self.stryker_plan(source, 1800).selections), 3)

    def test_stryker_reuses_setup_when_the_previous_run_had_no_remaining_budget(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("budget-refusal", source, ["Pending"] * 10, 1800, budget=(0.65, 0))

        # A retry has six seconds beyond setup. Ten subsecond mutants need 6.5 seconds.
        plan = self.stryker_plan(source, 1806)

        self.assertEqual(len(plan.selections), 2)
        self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_auto_leaves_the_selection_whole_when_setup_leaves_too_little_time(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("budget-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))
        targets = ["large.ts:1-5", "large.ts:6-10"]
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        (snapshot / "large.ts").write_text("x--;\n" * 10)
        adapter = StrykerJsAdapter()

        for timeout in (600, 800, 850):
            for split in (None, "auto"):
                with self.subTest(timeout=timeout, split=split):
                    plan = self.stryker_plan(source, timeout, split=split, targets=targets)
                    self.assertFalse(plan.grouped)
                    self.assertEqual(plan.selections[0]["targets"], targets)
                    self.assertEqual(plan.works[0], {"weight": 10, "basis": "mutants"})
                    self.assertTrue(any("setup" in line and "raise --timeout" in line for line in plan.lines))
                    self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
                    adapter.snapshot_extras(self.profile, plan.selections[0], snapshot)

        manual = self.stryker_plan(source, 600, split=2)
        self.assertEqual([work["weight"] for work in manual.works], [5, 5])

    def test_stryker_auto_distinguishes_unmeasured_setup_from_a_fractional_observation(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        mutants = ["Killed"] * 10
        self.stryker_history("a-legacy", source, mutants, 1050)

        # A legacy rate of 105 s per mutant still uses the normal split fallback at a 100 s timeout.
        legacy = self.stryker_plan(source, 100)
        self.assertEqual([work["weight"] for work in legacy.works], [1] * 10)

        # With measured setup, 99.75 s per mutant cannot fit into the 99.5 s remaining.
        self.stryker_history("b-timed", source, mutants, 998, phase_timing=(0.5, 997.5))
        timed = self.stryker_plan(source, 100)
        self.assertFalse(timed.grouped)
        self.assertEqual(timed.works, [{"weight": 10, "basis": "mutants"}])

    def test_stryker_implicit_split_keeps_a_one_part_estimate_as_a_plain_run(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 2)
        # Both mutants together exceed the actual 0.25 s remaining, but the one-second
        # planning floor still gives a one-part estimate. Do not start a one-part group.
        self.stryker_history("timed", source, ["Killed"] * 2, 101, phase_timing=(99.75, 0.375))

        plan = self.stryker_plan(source, 100, split=None)

        self.assertFalse(plan.grouped)
        self.assertEqual([part["targets"] for part in plan.selections], [["large.ts"]])

    def test_stryker_auto_caps_parts_when_their_shared_setup_would_dominate(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 100)
        self.stryker_history("budget-refusal", source, ["Pending"] * 100, 800, budget=(105, 1000))

        # A retry has 105 or 106 seconds left for mutation. One mutant fits, but a
        # hundred runs would each spend 800 seconds preparing the same project.
        for timeout in (905, 906):
            with self.subTest(timeout=timeout):
                plan = self.stryker_plan(source, timeout)
                self.assertEqual([work["weight"] for work in plan.works], [25, 25, 25, 25])
                warnings = [line for line in plan.lines if line.startswith("warning:")]
                self.assertEqual(len(warnings), 4)
                self.assertTrue(all("raise --timeout" in line for line in warnings))

        self.assertGreater(len(self.stryker_plan(source, 1600).selections), 4)

    def test_stryker_auto_leaves_a_changed_file_out_of_the_old_budget_plan(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("z-stale-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))
        source.write_text("x--;\n" * 10)

        plan = self.stryker_plan(source, 1800)

        self.assertFalse(plan.grouped)
        self.assertEqual(plan.selections[0]["targets"], ["large.ts"])

        self.stryker_history("a-compatible", source, ["Killed"] * 10, 300)
        plan = self.stryker_plan(source, 1800)
        self.assertFalse(plan.grouped)
        self.assertEqual(plan.works[0]["weight"], 10)
        self.assertNotIn("setup", plan.lines[0])

    def test_stryker_auto_ignores_incompatible_timing_and_census(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("a-compatible", source, ["Pending"] * 10, 800, budget=(105, 1000))
        cases = (
            ("different options", {"options": {"workers": 2}}),
            ("incomplete census", {"plan_size": 10}),
            ("incomparable work", {"work_comparable": False}),
        )
        for index, (case, history_options) in enumerate(cases):
            with self.subTest(case=case):
                self.stryker_history("z-%d" % index, source, ["Pending"], 800,
                                     budget=(400, 1000), **history_options)
                plan = self.stryker_plan(source, 1800)
                self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_auto_skips_census_with_missing_or_invalid_evidence(self):
        source = self.root / "large.ts"
        cases = ("unreadable", "unlisted", "missing targets", "missing checksums", "unknown file",
                 "zero start", "inverted location")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                source.write_text(f"x += {index};\n" * 10)
                self.stryker_history(f"a-valid-{index}", source, ["Killed"] * 10, 300)
                bad = self.stryker_history(f"b-invalid-{index}", source, ["Killed"] * 10, 3600)
                if case in ("missing targets", "missing checksums"):
                    plan = store.read_json(bad / "plan.json")
                    del plan["selection"]["targets" if case == "missing targets" else "split_sources"]
                    store.write_json(bad / "plan.json", plan)
                else:
                    report = model.read_report(bad / "report.json")
                    mutation = report["mutation"]
                    mutant = mutation["mutants"][0]
                    if case in ("unreadable", "unlisted"):
                        mutation[case] = 1
                    elif case == "unknown file":
                        mutant["file"] = "?"
                    elif case == "zero start":
                        mutant["location"]["start"]["line"] = 0
                    else:
                        mutant["location"]["end"]["line"] = 0
                    model.write_report(bad / "report.json", report)

                plan = self.stryker_plan(source, 1800)
                self.assertEqual(plan.works, [{"weight": 10, "basis": "mutants"}])
                self.assertFalse(plan.grouped)

    def test_stryker_census_counts_all_distinct_mutants_inside_each_selected_span(self):
        source = self.root / "large.ts"
        other = self.root / "other.ts"
        source.write_text("x++;\n" * 6)
        other.write_text("y++;\n" * 6)
        prior = self.stryker_history("earlier", source, ["Killed"] * 6, 300)
        plan = store.read_json(prior / "plan.json")
        plan["selection"]["targets"].append("other.ts")
        plan["selection"]["split_sources"]["other.ts"] = "%d %d" % posix_cksum(other.read_bytes())
        store.write_json(prior / "plan.json", plan)
        report = model.read_report(prior / "report.json")
        mutation = report["mutation"]
        rows = (("large.ts", 2, 2, "Killed"), ("large.ts", 2, 2, "Ignored"),
                ("large.ts", 3, 4, "Killed"), ("large.ts", 4, 4, "Killed"),
                ("large.ts", 4, 5, "Killed"), ("other.ts", 4, 4, "Killed"))
        for mutant, (file, first, last, status) in zip(mutation["mutants"], rows):
            mutant.update(file=file, location={"start": {"line": first}, "end": {"line": last}}, status=status)
        mutation["plan_size"] = 5
        model.write_report(prior / "report.json", report)
        targets = ["large.ts:2-2", "large.ts:4-6"]

        plan = self.stryker_plan(source, 1800, split=2, targets=targets, files={"other.ts": other})

        weights = {part["targets"][0]: work["weight"] for part, work in zip(plan.selections, plan.works)}
        self.assertEqual(weights, {"large.ts:2-2": 1, "large.ts:4-6": 2})

    def test_stryker_census_from_separate_runs_keeps_adjacent_line_weights(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 2)
        targets = ["large.ts:1-1", "large.ts:2-2"]
        self.stryker_history("a-first", source, ["Killed"], 30, target=targets[0])
        self.stryker_history("b-second", source, ["Killed"], 30, target=targets[1], first_line=2)

        plan = self.stryker_plan(source, 1800, split=2, targets=targets)

        self.assertEqual([work["weight"] for work in plan.works], [1, 1])

    def test_stryker_preserves_the_first_tested_line_of_an_adjacent_saved_range(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 3)
        lower, upper = "large.ts:1-1", "large.ts:2-3"
        uncovered = self.stryker_history("a-lower", source, ["NoCoverage"], 30, target=lower)
        self.save_stryker_coverage_inputs(uncovered, source)
        self.stryker_history("b-upper", source, ["Killed", "Killed"], 30, first_line=2, target=upper)

        plan = self.stryker_plan(source, 1800, split=2, targets=[lower, upper])

        self.assertEqual(sorted(target for selection in plan.selections for target in selection["targets"]),
                         [lower, "large.ts:2-2", "large.ts:3-3"])
        self.assertEqual(sum(work["weight"] for work in plan.works), 3)

    def test_stryker_complete_phases_for_separate_files_keep_both_censuses(self):
        source = self.root / "large.ts"
        other = self.root / "other.ts"
        source.write_text("x++;\n" * 2)
        other.write_text("y++;\n" * 2)
        self.stryker_history("a-first", source, ["Killed", "Killed"], 190, phase_timing=(130, 60))
        self.stryker_history("b-second", other, ["Killed", "Killed"], 190, phase_timing=(130, 60))

        plan = self.stryker_plan(source, 1800, split=2, targets=[source.name, other.name], files={other.name: other})

        self.assertEqual(sorted(work["weight"] for work in plan.works), [2, 2])
        self.assertEqual({work["basis"] for work in plan.works}, {"mutants"})

    def test_stryker_auto_caps_refinement_by_the_number_of_selected_lines(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 6)
        previous = self.stryker_history("previous", source, ["Killed"] * 6, 900)
        report = model.read_report(previous / "report.json")
        for mutant, line in zip(report["mutation"]["mutants"], (2, 3, 4, 4, 4, 4)):
            mutant["location"] = {"start": {"line": line}, "end": {"line": line}}
        model.write_report(previous / "report.json", report)

        plan = self.stryker_plan(source, 100, targets=["large.ts:2-4"])

        weights = {part["targets"][0]: work["weight"] for part, work in zip(plan.selections, plan.works)}
        self.assertEqual(weights, {"large.ts:2-3": 2, "large.ts:4-4": 4})

    def test_stryker_plan_uses_census_without_timing_only_when_split_is_requested(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("previous", source, ["Pending"] * 4, 0)

        implicit = self.stryker_plan(source, 1800, split=None)
        self.assertFalse(implicit.grouped)
        self.assertEqual(implicit.works, [{"weight": 10, "basis": "file-lines"}])

        for split, expected in (("auto", [2, 2]), (3, [1, 1, 2])):
            with self.subTest(split=split):
                plan = self.stryker_plan(source, 1800, split=split)
                self.assertTrue(plan.grouped)
                self.assertEqual(sorted(work["weight"] for work in plan.works), expected)
                self.assertTrue(all(work["basis"] == "mutants" for work in plan.works))

    def test_stryker_disjoint_ranges_keep_their_own_saved_census(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 11)
        lower, upper = "large.ts:2-4", "large.ts:8-11"
        self.stryker_history("a-upper", source, ["Killed"] * 2, 20, first_line=8, target=upper)
        self.stryker_history("b-lower", source, ["Killed"] * 2, 20, first_line=2, target=lower)

        plan = self.stryker_plan(source, 1800, split=2, targets=[lower, upper])

        self.assertCountEqual(
            [(part["targets"], work["weight"]) for part, work in zip(plan.selections, plan.works, strict=True)],
            [([lower], 2), ([upper], 2)],
        )

    @unittest.skipUnless(shutil.which("git"), "the source is tracked in a git fixture")
    def test_stryker_reuses_split_history_for_a_double_dot_source_name(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        source = checkout / "..entry.js"
        source.write_text("x++;\n" * 4)
        for args in (("init", "-q"), ("add", "--", source.name),
                     ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "source")):
            subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
        src = self.root / "snapshot"
        snapshot.build_snapshot([{"repo": checkout, "dest": ".", "exclude": []}], src, 10)
        outside = self.root / "outside.js"
        outside.write_text("z++;\n")
        adapter = StrykerJsAdapter()
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        for target in ("../outside.js", str(outside)):
            with self.subTest(target=target):
                selection = {"targets": [target]}
                adapter.snapshot_extras(self.profile, selection, src)
                self.assertNotIn("split_sources", selection)
        prior = self.stryker_history("previous", source, ["Killed"] * 4, 80)
        plan = store.read_json(prior / "plan.json")
        selection = {"targets": [source.name]}
        adapter.snapshot_extras(self.profile, selection, src)
        plan["selection"] = selection
        store.write_json(prior / "plan.json", plan)

        retry = self.stryker_plan(source, 1800, split=2)

        self.assertEqual([part["targets"] for part in retry.selections], [["..entry.js:1-2"], ["..entry.js:3-4"]])
        self.assertEqual(retry.works, [{"weight": 2, "basis": "mutants"}] * 2)

    def test_stryker_rejects_a_source_changed_between_planning_and_snapshot(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 4)
        self.stryker_history("previous", source, ["Killed"] * 4, 80)
        plan = self.stryker_plan(source, 1800, split=2)
        self.assertTrue(plan.grouped)

        adapter = StrykerJsAdapter()
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        unchanged = dict(plan.selections[0])
        adapter.snapshot_extras(self.profile, unchanged, self.root)

        source.write_text("x--;\n" * 4)
        with self.assertRaises(UsageError):
            adapter.snapshot_extras(self.profile, plan.selections[0], self.root)

    def test_stryker_accepts_current_source_at_snapshot_when_planning_keeps_one_run(self):
        source = self.root / "large.ts"
        adapter = StrykerJsAdapter()
        for index, (split, timeout, setup) in enumerate(((None, 1800, 0), ("auto", 1800, 0), ("auto", 105, 100))):
            with self.subTest(split=split, timeout=timeout):
                source.write_text(f"x += {index};\n" * 4)
                self.stryker_history(f"phase-{index}", source, ["Killed"] * 4, setup + 80,
                                     phase_timing=(setup, 80))
                plan = self.stryker_plan(source, timeout, split=split)
                self.assertFalse(plan.grouped)

                source.write_text("x--;\n" * 4)
                self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
                selection = plan.selections[0]
                adapter.snapshot_extras(self.profile, selection, self.root)
                self.assertEqual(selection["split_sources"][source.name], "%d %d" % posix_cksum(source.read_bytes()))

    def test_stryker_rejects_missing_sources_only_in_the_parts_that_target_them(self):
        source = self.root / "large.ts"
        other = self.root / "other.ts"
        for file in (source, other):
            file.write_text("x++;\n" * 4)
            self.stryker_history(file.stem, file, ["Killed"] * 4, 80)
        plan = self.stryker_plan(source, 1800, split=2, targets=[source.name, other.name], files={other.name: other})
        self.assertTrue(plan.grouped)
        parts = {selection["targets"][0].split(":")[0]: selection for selection in plan.selections}
        self.assertEqual(parts.keys(), {source.name, other.name})

        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        shutil.copyfile(source, snapshot / source.name)
        adapter = StrykerJsAdapter()
        self.profile.options = adapter.validate_options({}, lambda key, message: self.fail(message))
        adapter.snapshot_extras(self.profile, parts[source.name], snapshot)
        with self.assertRaises(UsageError):
            adapter.snapshot_extras(self.profile, parts[other.name], snapshot)

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("sh", "awk", "cksum")), "the fragment runs in sh")
    def test_stryker_split_stops_before_running_the_tool_when_prepare_changes_a_source(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 4)
        self.stryker_history("previous", source, ["Killed"] * 4, 80)
        plan = self.stryker_plan(source, 1800, split=2)
        self.assertTrue(plan.grouped)

        selection = plan.selections[0]
        adapter = StrykerJsAdapter()
        tool_marker = self.root / "tool-started"
        self.profile.options = adapter.validate_options(
            {"command": ["sh", "-c", 'touch "$1"', "stryker-stub", str(tool_marker)]},
            lambda key, message: self.fail(message))
        self.profile.cpu = 1
        self.profile.memory_mib = 2048
        paths = script.Paths(repo=str(self.root), results=str(self.root / "results"), scratch=str(self.root / "W"))
        ctx = script.test_context(self.profile, "stryker-js", paths)
        Path(paths.progon).mkdir(parents=True)
        adapter.snapshot_extras(self.profile, selection, self.root)
        fragment = adapter.test_fragment(self.profile, selection, ctx)

        # Prepare has finished by the time the test fragment starts.
        source.write_text("x--;\n" * 4)
        runner = "\n".join(["set -u", "progon_progress() { cat; }", *script.PROGON_TOOL, fragment])
        subprocess.run(["sh", "-c", runner], cwd=self.root, check=True, capture_output=True, timeout=60)

        _, failures, mutation = adapter.collect(ctx.report_dir, self.profile.options, selection)
        self.assertEqual([failure.get("cause") for failure in failures], ["mutation_split_source_changed"])
        self.assertEqual(Path(ctx.exit_file).read_text().strip(), "1")
        self.assertFalse(tool_marker.exists())
        self.assertIsNone(mutation)

    def test_stryker_auto_requires_a_valid_remaining_budget_and_refusal_cause_for_setup(self):
        source = self.root / "large.ts"
        cases = ((1800, True), (-1, True), (1000, False))
        for index, (remaining, refused) in enumerate(cases):
            with self.subTest(remaining=remaining, refused=refused):
                source.write_text(f"x += {index};\n" * 10)
                self.stryker_history(f"a-legacy-{index}", source, ["Killed"] * 10, 3000)
                estimated = self.stryker_history(f"b-estimated-{index}", source, ["Pending"] * 10, 800,
                                                  budget=(105, remaining))
                if not refused:
                    report = model.read_report(estimated / "report.json")
                    report["stages"][0].pop("cause")
                    model.write_report(estimated / "report.json", report)

                plan = self.stryker_plan(source, 1800)

                self.assertEqual(len(plan.selections), 3)

    def test_stryker_budget_projection_counts_as_one_full_sample(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        self.stryker_history("a-refusal", source, ["Pending"] * 10, 800, budget=(40, 1000))
        self.stryker_history("b-complete", source, ["Killed"] * 10, 1850, phase_timing=(800, 1050))
        self.stryker_history("c-timed-out", source, ["Killed"] * 5 + ["Pending"] * 5, 1800,
                             phase_timing=(800, 1000), timed_out=True)

        # The projection and completion both cover the full plan. The slower completion
        # estimates the half that the timeout did not measure, so three parts are needed.
        plan = self.stryker_plan(source, 1800)

        self.assertEqual(len(plan.selections), 3)

    def test_stryker_auto_uses_valid_fractional_execution_or_the_legacy_stage_time(self):
        source = self.root / "large.ts"
        for index, (setup, execution, parts) in enumerate((
            (-0.5, 0.5, 3),
            (0, 0.5, 1),
            (80, 0, 3),
            (80, -1, 3),
            (80, "0.5", 3),
        )):
            with self.subTest(setup=setup, execution=execution):
                # Each example is a distinct source revision with ten mutants. A 140 s legacy
                # test stage needs three runs at a 60 s target per part. A 0.5 s execution fits in one.
                source.write_text(f"x += {index};\n" * 10)
                self.stryker_history(f"sample-{index}", source, ["Killed"] * 10, 3000, test_seconds=140,
                                     phase_timing=(setup, execution))

                plan = self.stryker_plan(source, 100)
                self.assertEqual(len(plan.selections), parts)
                self.assertEqual(sum(work["weight"] for work in plan.works), 10)

    def test_stryker_auto_ignores_invalid_rates_from_saved_budget_refusals(self):
        source = self.root / "large.ts"
        for index, rate in enumerate((-1, 0, float("inf"))):
            with self.subTest(rate=rate):
                source.write_text(f"x += {index};\n" * 10)
                pending = ["Pending"] * 10
                self.stryker_history(f"a-refusal-{index}", source, pending, 800, budget=(105, 1000))
                self.stryker_history(f"z-bad-rate-{index}", source, pending, 1800, budget=(rate, 0))

                plan = self.stryker_plan(source, 1800)
                self.assertEqual([work["weight"] for work in plan.works], [5, 5])

    def test_stryker_auto_preserves_files_missing_from_the_previous_mutant_plan(self):
        source = self.root / "large.ts"
        source.write_text("x++;\n" * 10)
        new = self.root / "new.ts"
        new.write_text("y++;\n")
        self.stryker_history("budget-refusal", source, ["Pending"] * 10, 800, budget=(105, 1000))
        self.profile.timeout_seconds = 1800
        self.profile.options = {}
        files = {"large.ts": source, "new.ts": new}
        targets = list(files)

        with mock.patch("progon.snapshot.snapshot_files", return_value=files):
            plan = cli._plan(self.config, self.profile, StrykerJsAdapter(), {"targets": targets},
                             {"split": "auto"}, targets, None)

        self.assertCountEqual([part["targets"] for part in plan.selections], [["large.ts"], ["new.ts"]])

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

    def test_auto_ignores_a_timing_archive_nested_beyond_the_json_decoder_limit(self):
        depth = 100_000
        (self.root / "estimates.json").write_text("[" * depth + "0" + "]" * depth)

        self.assertEqual(len(self.plan("--split", "auto").selections), 2)
        record(self.runs, "old", 100, 3000, basis="default")
        self.assertEqual(len(self.plan("--split", "auto").selections), 3)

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

    def test_a_run_estimated_beyond_the_timeout_is_split_as_auto_would_and_says_why_in_one_line(self):
        record(self.runs, "old", 100, 3000, basis="default")  # 30 s per line: 12000 s for 400 lines, over 7200
        self.profile.quota_wait_seconds = 0
        plan = self.plan()
        self.assertTrue(plan.grouped)
        self.assertEqual(sorted(w["weight"] for w in plan.works), [100, 100, 200])
        self.assertEqual(plan.lines, ["split into 3 parts: the estimate exceeds the timeout (estimated 3h 20m in total, "
                                      "the largest part about 1h 40m); --no-split runs it as one"])
        self.assertTrue(plan.auto)  # stopped, it stops as one run
        # the parts start together: they wait for capacity as the parts of --split do
        self.assertEqual(self.profile.quota_wait_seconds, cli.SPLIT_QUOTA_WAIT)

    def test_a_wait_of_the_profile_or_the_command_line_stays_with_the_parts(self):
        record(self.runs, "old", 100, 3000, basis="default")
        for options, profile_wait in ((("--quota-wait", "0"), 0), ((), 60)):
            with self.subTest(options=options, profile_wait=profile_wait):
                self.profile.quota_wait_seconds = profile_wait
                self.assertTrue(self.plan(*options).grouped)
                self.assertEqual(self.profile.quota_wait_seconds, profile_wait)

    def test_a_run_that_fits_or_has_no_estimate_stays_one_run(self):
        record(self.runs, "old", 100, 18, basis="default")  # 7200 s for 400 lines: exactly the timeout
        plan = self.plan()
        self.assertFalse(plan.grouped)
        self.assertEqual(plan.lines, [])

    def weigh(self, lines):
        """The four packages a..d with these many lines each; timeout_seconds 5000 under a limit of 7200."""
        for name, count in zip("abcd", lines):
            (self.root / (name + ".go")).write_text("package x\n" * count)
        self.profile.timeout_seconds = 5000
        self.profile.quota_wait_seconds = 0

    def test_packages_of_other_weights_are_each_in_one_part(self):
        self.weigh((100, 200, 300, 400))
        record(self.runs, "old", 100, 600, basis="default")  # 6 s per line: 6000 s for 1000 lines, over 5000
        plan = self.plan()
        self.assertTrue(plan.grouped)
        parts = [sorted(s["targets"]) for s in plan.selections]
        self.assertEqual(sorted(t for part in parts for t in part), ["./a", "./b", "./c", "./d"])  # each once
        self.assertEqual((len(parts), len(plan.works)), (2, 2))  # parts aimed at 60% of 5000 s: 3000 s each
        self.assertEqual(sorted(w["weight"] for w in plan.works), [500, 500])
        self.assertEqual([line.startswith("split into 2 parts") for line in plan.lines], [True])  # one line

    def test_an_estimate_of_the_timeout_itself_stays_one_run(self):
        self.weigh((100, 200, 300, 400))
        record(self.runs, "old", 100, 500, basis="default")  # 5 s per line: 5000 s, the timeout itself
        plan = self.plan()
        self.assertEqual((plan.grouped, len(plan.selections), plan.lines), (False, 1, []))

    def test_the_command_starts_the_parts_or_with_no_split_one_run(self):
        self.weigh((100, 200, 300, 400))
        record(self.runs, "old", 100, 600, basis="default")
        adapter = GomutantsAdapter()
        config = mock.Mock(runs_dir=str(self.runs), owner="owner", owner_warnings=[])

        def resolve(config, project, kind, options, narrowing):
            return self.profile, adapter, adapter.parse_narrowing(narrowing, self.profile), None

        for args, split in (([], True), (["--no-split"], False)):
            with self.subTest(args=args):
                with mock.patch.object(cli, "_resolve", side_effect=resolve), \
                        mock.patch.object(cli, "auto_update"), \
                        mock.patch.object(cli, "_clean_cache"), \
                        mock.patch("progon.server.local_transport"), \
                        mock.patch.object(cli, "_run_split", return_value=0) as parts, \
                        mock.patch("progon.orchestrate.prepare", return_value=self.root / "run-1") as prepared, \
                        mock.patch("progon.orchestrate.supervise", return_value=0), \
                        mock.patch.object(cli, "_emit"):
                    self.profile.netrc = False
                    self.assertEqual(cli.cmd_run(config, "p", "m", args), 0)
                if split:
                    self.assertEqual(prepared.call_count, 0)
                    selections = parts.call_args.args[3]
                    self.assertEqual(sorted(t for s in selections for t in s["targets"]),
                                     ["./a", "./b", "./c", "./d"])
                else:
                    self.assertEqual((parts.call_count, prepared.call_count), (0, 1))
                    self.assertEqual(prepared.call_args.args[3]["targets"], ["./..."])

    def test_no_split_keeps_one_run_and_warns(self):
        record(self.runs, "old", 100, 3000, basis="default")
        plan = self.plan("--no-split")
        self.assertFalse(plan.grouped)
        self.assertEqual(len(plan.selections), 1)
        self.assertTrue(plan.lines[0].startswith("warning: the run is estimated at 3h 20m"))

    def test_an_explicit_split_decides_the_parts(self):
        record(self.runs, "old", 100, 3000, basis="default")
        plan = self.plan("--split", "2")
        self.assertEqual(len(plan.selections), 2)
        self.assertFalse(plan.auto)
        self.assertFalse([line for line in plan.lines if line.startswith("split into")])

    def test_a_single_unit_or_a_baseline_without_patch_is_not_split(self):
        record(self.runs, "old", 100, 9000, basis="package-lines")  # 90 s per line: 9000 s for package a's 100
        plan = self.plan("./a")
        self.assertFalse(plan.grouped)
        self.assertTrue(plan.lines[0].startswith("warning: the run is estimated at"), plan.lines)
        record(self.runs, "older", 100, 3000, basis="default")
        plan = self.plan("--baseline-without", "fix.patch")  # --split refuses it: one run
        self.assertFalse(plan.grouped)
        self.assertTrue(plan.lines[0].startswith("warning: the run is estimated at 3h 20m"))

    def test_no_split_is_a_flag_of_mutation_kinds_and_not_with_split(self):
        self.assertEqual(cli._parse_run_args(["--no-split"]), ({"no_split": True}, []))
        with self.assertRaises(UsageError):
            cli._parse_run_args(["--no-split=yes"])
        with self.assertRaisesRegex(UsageError, "give one of them"):
            cli._check_mode_flags(self.profile, GomutantsAdapter(), {"split": "auto", "no_split": True}, [])
        test_adapter = mock.Mock(kind="test")
        test_adapter.name = "go"
        with self.assertRaisesRegex(UsageError, "--no-split applies to mutation adapters"):
            cli._check_mode_flags(self.profile, test_adapter, {"no_split": True}, [])

    def test_a_run_without_history_has_no_estimate_to_warn_with(self):
        self.assertEqual(self.plan().lines, [])
        self.assertEqual(self.plan().works, [{"weight": 400, "basis": "default"}])


if __name__ == "__main__":
    unittest.main()
