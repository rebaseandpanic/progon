"""Verdict, exit codes and the summary contract."""

import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from progon import death, model, summary
from progon.adapters.go import GoAdapter
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT
from progon.summary import error_lines, infra_lines, skipped_lines, summary_lines, survivor_lines, timeout_lines, verdict

GO_FIXTURES = Path(__file__).parent / "fixtures" / "go"


def report(tests=(), stages=(), mutation=None, baseline=None):
    data = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit", "selection": "./...",
                             "vm": "vm1", "seconds": 12})
    data["results"]["tests"] = list(tests)
    data["stages"] = list(stages)
    data["mutation"] = mutation
    data["baseline"] = baseline
    return data


def passing(n, suite="pkg/a"):
    return [model.new_test("Test%d" % i, model.PASSED, [suite]) for i in range(n)]


class VerdictTest(unittest.TestCase):
    def test_green(self):
        self.assertEqual(verdict(report(passing(3)))[0], EXIT_GREEN)

    def test_no_test_executed_is_not_green(self):
        skipped = [model.new_test("TestX", model.SKIPPED, ["p"])]
        self.assertEqual(verdict(report(skipped)), (EXIT_TESTS_FAILED, "NOT GREEN (no test executed)"))
        self.assertEqual(verdict(report())[0], EXIT_TESTS_FAILED)

    def test_failure(self):
        tests = passing(2) + [model.new_test("TestBad", model.FAILED, ["pkg/a"], message="x")]
        self.assertEqual(verdict(report(tests))[0], EXIT_TESTS_FAILED)

    def test_test_timeout_wins_over_failure(self):
        tests = [model.new_test("TestBad", model.FAILED, ["p"]),
                 model.new_test("TestHang", model.FAILED, ["p"], rawStatus="timeout")]
        self.assertEqual(verdict(report(tests))[0], EXIT_TIMEOUT)

    def test_group_part_failure_names_the_counted_timeout_after_passed_and_parent_tests(self):
        tests = passing(1) + [
            model.new_test("TestParent", model.FAILED, ["p"], extra={"hasChildren": True, "descendantFailed": True}),
            model.new_test("TestHang", model.OTHER, ["p"], rawStatus="timeout", filePath="timeouts.py", line=10),
        ]
        reason = summary.part_failure(report(tests))
        self.assertIn("TestHang", reason)
        self.assertIn("timeouts.py:10", reason)

    def test_group_part_failure_carries_the_recorded_no_work_reason(self):
        data = report()
        data["meta"]["nothing_to_mutate"] = "No changed source in app.py"
        self.assertEqual(summary.part_failure(data), "No changed source in app.py")

    def test_infrastructure_wins(self):
        tests = [model.new_test("TestHang", model.FAILED, ["p"], rawStatus="timeout")]
        stages = [model.new_stage("fixture", "fail", "pg not ready")]
        self.assertEqual(verdict(report(tests, stages))[0], EXIT_INFRASTRUCTURE)

    def test_run_timeout_stage(self):
        stage = model.new_stage("test", "fail", "run exceeded timeout")
        stage["timeout"] = True
        self.assertEqual(verdict(report(passing(1), [stage]))[0], EXIT_TIMEOUT)

    def test_baseline_not_confirmed(self):
        baseline = {"holds": False, "line": "baseline: DOES NOT HOLD"}
        self.assertEqual(verdict(report(passing(1), baseline=baseline))[0], EXIT_TESTS_FAILED)


class MutationVerdictTest(unittest.TestCase):
    def test_run_without_a_measured_mutant_is_not_green(self):
        mutants = [model.new_mutant(str(i), "a.py", "mutmut", "Pending", 0) for i in range(3)]
        data = report(mutation={"mutants": mutants})
        self.assertEqual(verdict(data), (EXIT_TESTS_FAILED, "NOT GREEN (no mutant measured)"))
        lines, _ = summary_lines(data)
        # Pending mutants: the data is partial, said with N of M (docs/model.md, "Partial results")
        line = next(l for l in lines if l.startswith("mutation:"))
        self.assertIn("measured 0 of 3", line)
        self.assertIn("not measured 3", line)
        self.assertIn("data partial", line)

    def test_survivors_alone_do_not_fail_the_run(self):
        mutants = [model.new_mutant("1", "a.go", "X", "Survived", 3)]
        self.assertEqual(verdict(report(mutation={"mutants": mutants}))[0], EXIT_GREEN)

    def test_complete_mutation_data_explains_why_none_ran_in_a_group_part(self):
        mutant = model.new_mutant("1", "a.go", "X", "NoCoverage", 3)
        mutation = model.new_mutation("t", [mutant], model.COMPLETE, "final")
        reason = summary.part_failure(report(mutation=mutation))
        self.assertIsInstance(reason, str)
        self.assertIn("NoCoverage", reason)

    PLAN_WITH_PENDING = [model.new_mutant("1", "a.go", "X", "Killed", 3), model.new_mutant("2", "a.go", "X", "Survived", 4),
                         model.new_mutant("3", "a.go", "X", "Pending", 5, pending_reason="result lost")]

    def test_a_pending_mutant_of_the_plan_is_incomplete_mutants(self):
        self.assertEqual(verdict(report(mutation={"mutants": self.PLAN_WITH_PENDING})),
                         (EXIT_TESTS_FAILED, "NOT GREEN (incomplete mutants)"))
        # a mutant of the plan known only by count is not measured either
        unlisted = model.new_mutation("t", self.PLAN_WITH_PENDING[:2], model.PARTIAL, "per-mutant", plan_size=3,
                                      unlisted=1)
        self.assertEqual(verdict(report(mutation=unlisted))[1], "NOT GREEN (incomplete mutants)")
        # an Ignored mutant is not of the plan
        ignored = self.PLAN_WITH_PENDING[:2] + [model.new_mutant("4", "a.go", "X", "Ignored", 6)]
        self.assertEqual(verdict(report(mutation={"mutants": ignored}))[0], EXIT_GREEN)

    def test_incomplete_data_without_a_pending_mutant_is_not_green(self):
        # data the adapter says is partial (a channel lost on the way) with only measured records, and data said to
        # be complete whose known M the records do not add up to: neither is complete (docs/model.md, a partial result never looks complete)
        killed = [model.new_mutant("1", "a.go", "X", "Killed", 3)]
        for name, mutation in (("partial, measured only", model.new_mutation("t", killed, model.PARTIAL, "per-mutant")),
                               ("complete, one of two", model.new_mutation("t", killed, model.COMPLETE, "final",
                                                                          plan_size=2))):
            with self.subTest(case=name):
                data = report(mutation=mutation)
                self.assertEqual(verdict(data), (EXIT_TESTS_FAILED, "NOT GREEN (incomplete mutants)"))
                line = next(l for l in summary_lines(data)[0] if l.startswith("mutation:"))
                self.assertIn("data partial", line)

    def test_data_said_complete_with_a_pending_mutant_shows_the_partial_line(self):
        mutation = model.new_mutation("t", self.PLAN_WITH_PENDING, model.COMPLETE, "final", plan_size=3)
        line = next(l for l in summary_lines(report(mutation=mutation))[0] if l.startswith("mutation:"))
        self.assertIn("measured 2 of 3", line)
        self.assertNotIn("score", line)

    def test_heavier_verdicts_go_before_incomplete_mutants(self):
        mutation = {"mutants": self.PLAN_WITH_PENDING}
        timeout = model.new_stage("test", "fail", "run exceeded timeout_seconds")
        timeout["timeout"] = True
        cancelled = model.new_stage("test", "fail", "cancelled")
        cancelled["cancelled"] = True
        infra = model.new_stage("test", "fail", "the runner exited during stage test")
        failed = [model.new_test("TestA", model.FAILED, ["p"])]
        for stages, tests, expected in (([timeout], [], (EXIT_TIMEOUT, "TIMEOUT")),
                                        ([cancelled], [], (EXIT_INFRASTRUCTURE, "CANCELLED")),
                                        ([infra], [], (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE")),
                                        ([], failed, (EXIT_TESTS_FAILED, "FAILED"))):
            with self.subTest(expected=expected):
                self.assertEqual(verdict(report(tests, stages, mutation=mutation)), expected)

    def test_kills_no_evidence_binds_make_it_incomplete_without_a_pending_mutant(self):
        for flag in ("unbound_oom", "unbound_signal"):
            with self.subTest(flag=flag):
                mutation = model.new_mutation("t", self.PLAN_WITH_PENDING[:2], model.COMPLETE, "final", plan_size=2)
                mutation[flag] = True
                data = report(mutation=mutation)
                self.assertEqual(verdict(data), (EXIT_TESTS_FAILED, "NOT GREEN (incomplete mutants)"))
                self.assertEqual([m["status"] for m in data["mutation"]["mutants"]], ["Killed", "Survived"])


def labelled(line, label):
    """The value written before `label` (`3 killed`) or after it (`measured 3`, `errors 0`) in a summary line."""
    import re
    match = re.search(r"(\S+) %s\b" % re.escape(label), line) if label in ("killed", "survived", "timeout",
                                                                         "no coverage") else None
    if match:
        return match.group(1)
    match = re.search(r"\b%s ([^\s,;:()]+)" % re.escape(label), line)
    return match.group(1) if match else None


class PartialResultLineTest(unittest.TestCase):
    """US-1: what a run that died says of its mutants: N of M with each status, and how complete that is."""

    def died(self, mutation):
        data = report(mutation=mutation)
        data["meta"]["death"] = model.new_death("tool killed by signal 9", ["stop requested (timeout)"])
        return data

    def test_the_line_of_a_partial_result_names_n_of_m_each_status_and_the_completeness(self):
        mutants = [model.new_mutant("k1", "a.go", "X", "Killed", 1), model.new_mutant("k2", "a.go", "X", "Killed", 2),
                   model.new_mutant("s", "a.go", "X", "Survived", 3), model.new_mutant("t", "a.go", "X", "Timeout", 4),
                   model.new_mutant("n", "a.go", "X", "NoCoverage", 5),
                   model.new_mutant("e", "a.go", "X", "RuntimeError", 6),
                   model.new_mutant("p", "a.go", "X", "Pending", 7, pending_reason="not reached")]
        mutation = model.new_mutation("t", mutants, model.PARTIAL, "per-mutant", plan_size=9, reused=2, unlisted=2,
                                      incomplete_reason="the channel broke")
        lines, _ = summary_lines(self.died(mutation))
        self.assertTrue(any(l.startswith("cause of death: tool killed by signal 9") for l in lines))
        line = next(l for l in lines if l.startswith("mutation:"))
        expected = {"measured": "5", "of": "9", "reused": "2", "killed": "2", "survived": "1", "timeout": "1",
                    "no coverage": "1", "errors": "1", "not measured": "3", "data": "partial"}
        self.assertEqual({label: labelled(line, label) for label in expected}, expected)
        self.assertIn("the channel broke", line)
        self.assertIn("progon show demo-unit-1 --survived", line)

    def test_unknown_numbers_are_question_marks_and_a_counter_says_done_k_of_m(self):
        counter = model.new_mutation("t", [], model.COUNTER, "counter", plan_size=10, done=4)
        line = next(l for l in summary_lines(self.died(counter))[0] if l.startswith("mutation:"))
        self.assertEqual((labelled(line, "done"), labelled(line, "of"), labelled(line, "data")), ("4", "10", "counter"))
        self.assertIsNone(labelled(line, "measured"))  # N is not known from a counter
        nothing = model.new_mutation("t", [], model.NONE, "final")
        line = next(l for l in summary_lines(self.died(nothing))[0] if l.startswith("mutation:"))
        self.assertEqual((labelled(line, "measured"), labelled(line, "of"), labelled(line, "data")), ("?", "?", "none"))

    def test_a_counter_no_data_or_pending_killed_tests_make_up_no_reason_why_none_ran(self):
        # no list of mutants is no "the tool generated 0 mutants"; a Pending mutant whose tests died did run
        cases = [model.new_mutation("t", [], model.COUNTER, "counter", plan_size=8, done=3),
                 model.new_mutation("t", [], model.NONE, "final")]
        cases += [model.new_mutation("t", [model.new_mutant("m", "a.go", "X", "Pending", 1, pending_reason=reason)],
                                     model.PARTIAL, "per-mutant", plan_size=1)
                  for reason in ("memory", "signal", "result lost")]
        for mutation in cases:
            with self.subTest(completeness=mutation["completeness"], mutants=len(mutation["mutants"])):
                report = self.died(mutation)
                lines = summary_lines(report)[0]
                self.assertFalse([l for l in lines if l.startswith("no mutant measured:")], lines)
                self.assertIsNone(summary.part_failure(report))  # the independent part has no inferred reason either

    def test_a_run_that_died_before_its_first_attempt(self):
        # the plan written: N = 0 of a known M; not written: M is not known
        for plan_size, of in ((5, "5"), (None, "?")):
            with self.subTest(plan_size=plan_size):
                pending = [model.new_mutant(str(i), "a.go", "X", "Pending", i, pending_reason="not reached")
                           for i in range(plan_size or 0)]
                mutation = model.new_mutation("t", pending, model.PARTIAL, "per-mutant", plan_size=plan_size)
                line = next(l for l in summary_lines(self.died(mutation))[0] if l.startswith("mutation:"))
                self.assertEqual((labelled(line, "measured"), labelled(line, "of")), ("0", of))


MIB = 1024 * 1024


class RunnerMemoryLineTest(unittest.TestCase):
    """US-3: the runner's memory in the summary only when the kernel killed for memory, in --infra always."""

    def data(self, runner_memory, death=None, advice=None):
        data = report(passing(1))
        data["meta"]["runner_memory"] = runner_memory
        if death:
            data["meta"]["death"] = model.new_death(death)
        if advice:
            data["meta"]["memory_advice"] = advice
        return data

    def memory_lines(self, lines):
        return [l for l in lines if "runner memory" in l or summary.MEMORY_UNAVAILABLE in l]

    def test_kills_give_one_line_with_the_cgroup_s_numbers(self):
        lines, _ = summary_lines(self.data(model.new_runner_memory("final", 1500 * MIB, 2048 * MIB, 3, 2)))
        self.assertEqual(self.memory_lines(lines), ["runner memory: peak 1500 MiB of 2048 MiB, 3 process(es) killed for memory"])

    def test_without_kills_no_line_in_the_summary_and_one_in_infra(self):
        data = self.data(model.new_runner_memory("final", 1500 * MIB, 2048 * MIB, 0, 0))
        self.assertEqual(self.memory_lines(summary_lines(data)[0]), [])
        infra = self.memory_lines(infra_lines(data))
        self.assertEqual(len(infra), 1)
        self.assertIn("1500 MiB", infra[0])

    def test_a_last_known_reading_has_its_peak_marked_and_no_count(self):
        lines = self.memory_lines(summary_lines(self.data(model.new_runner_memory("last_known", 900 * MIB,
                                                                                  2048 * MIB)))[0])
        self.assertEqual(len(lines), 1)
        self.assertIn("900 MiB", lines[0])
        self.assertIn("last known", lines[0])
        self.assertNotIn("killed", lines[0])

    def test_unavailable_only_next_to_a_cause_of_death(self):
        unavailable = model.new_runner_memory("unavailable")
        self.assertEqual(self.memory_lines(summary_lines(self.data(unavailable))[0]), [])
        lines = summary_lines(self.data(unavailable, death="undetermined (exit 137)"))[0]
        self.assertEqual(self.memory_lines(lines), [summary.MEMORY_UNAVAILABLE])
        self.assertTrue(any(l.startswith("cause of death:") for l in lines))

    def test_no_cgroup_says_nothing_in_the_summary_and_is_in_infra(self):
        data = self.data(model.new_runner_memory("none"))
        self.assertEqual(self.memory_lines(summary_lines(data)[0]), [])
        self.assertEqual(len(self.memory_lines(infra_lines(data))), 1)

    def test_no_limit_reads_unlimited(self):
        lines = self.memory_lines(summary_lines(self.data(model.new_runner_memory("final", 1500 * MIB, "max", 1,
                                                                                  1)))[0])
        self.assertIn("of unlimited", lines[0])


class MemoryAdviceTest(unittest.TestCase):
    def test_mutmut_advises_forkserver_and_no_other_adapter_says_the_same(self):
        from progon.adapters import get_adapter
        advice = get_adapter("mutmut").memory_advice({}, None)
        self.assertIn("forkserver", advice)
        for name in ("gomutants", "cosmic-ray", "stryker-js", "stryker-net"):
            self.assertNotEqual(get_adapter(name).memory_advice({}, None), advice, name)

    def test_mutmut_advises_by_the_isolation_its_run_used(self):
        # what the runner recorded from mutmut's own config after the preparation (mutmut-isolation.txt), not the
        # snapshot's config: a `prepare` may write or change it
        import shutil
        import tempfile
        from pathlib import Path
        from progon.adapters import get_adapter
        from progon.adapters.mutmut import ISOLATION_FILE
        cases = (  # recorded → the advice to set forkserver, or that it is set already; None: no such file
            ("forkserver\n", "already runs with process_isolation = \"forkserver\""),
            ("spawn\n", "already runs with process_isolation = \"spawn\""),
            ("fork\n", "mutmut forks every mutant from its grown process: set process_isolation = \"forkserver\""),
            (None, "if mutmut ran with process_isolation = \"fork\" (its default; the run did not say)"),
            ("\n", "if mutmut ran with"),  # nothing recorded: not known
            ("threads\n", "if mutmut ran with"),  # none of mutmut's values: not known
        )
        for recorded, expected in cases:
            with self.subTest(recorded=recorded):
                report = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, report)
                if recorded is not None:
                    (report / ISOLATION_FILE).write_text(recorded)
                advice = get_adapter("mutmut").memory_advice({}, report)
                self.assertIn(expected, advice)
                self.assertIn("memory_mib", advice)
        self.assertIn("if mutmut ran with", get_adapter("mutmut").memory_advice({}, None))

    def test_the_advice_goes_with_the_memory_line(self):
        data = report(passing(1))
        data["meta"]["runner_memory"] = model.new_runner_memory("final", 1500 * MIB, 2048 * MIB, 1, 1)
        data["meta"]["memory_advice"] = "use forkserver"
        line = next(l for l in summary_lines(data)[0] if "runner memory" in l)
        self.assertIn("use forkserver", line)
        # without kills, no advice either
        data["meta"]["runner_memory"] = model.new_runner_memory("final", 1500 * MIB, 2048 * MIB, 0, 0)
        self.assertFalse([l for l in summary_lines(data)[0] if "use forkserver" in l])


class ThreeLinesTest(unittest.TestCase):
    """SC-005: a run that died, with unbound kills, the runner's memory and an incomplete channel says at most three
    lines more than the same report without the new fields; the warnings and the memory share one line."""

    def mutants(self):
        return [model.new_mutant("k", "a.go", "X", "Killed", 1), model.new_mutant("s", "a.go", "X", "Survived", 2),
                model.new_mutant("p", "a.go", "X", "Pending", 3, pending_reason="result lost")]

    def died(self):
        data = report(mutation=model.new_mutation("t", self.mutants(), model.PARTIAL, "per-mutant", plan_size=3,
                                                  incomplete_reason="the event channel broke"))
        data["stages"] = [dict(model.new_stage("test", "fail", "run exceeded timeout_seconds=60"), timeout=True)]
        data["meta"]["death"] = model.new_death("timeout", [death.MEMORY_OBSERVATION])
        data["meta"]["runner_memory"] = model.new_runner_memory("final", 1500 * MIB, 2048 * MIB, 2, 2)
        data["mutation"]["unbound_oom"] = True
        data["mutation"]["unbound_signal"] = True
        return data

    def before(self):
        """The same run as a report without the new fields reads: the mutants, and the score line."""
        data = report(mutation={"tool": "t", "mutants": [m for m in self.mutants() if m["status"] != "Pending"]})
        data["stages"] = [dict(model.new_stage("test", "fail", "run exceeded timeout_seconds=60"), timeout=True)]
        return data

    def test_at_most_three_lines_more_and_the_warnings_with_the_memory(self):
        lines = summary_lines(self.died())[0]
        self.assertLessEqual(len(lines) - len(summary_lines(self.before())[0]), 3)
        partial = next(l for l in lines if l.startswith("mutation:"))
        self.assertIn("the event channel broke", partial)  # the reason of the incompleteness, in that line
        memory = [l for l in lines if "runner memory" in l]
        self.assertEqual(len(memory), 1)
        self.assertIn("memory kills", memory[0])
        self.assertIn("signal kills", memory[0])
        self.assertFalse([l for l in lines if ("memory kills" in l or "signal kills" in l) and l not in memory])


class PartialViewsTest(unittest.TestCase):
    """What the views of a mutation run carry about its death, memory and incomplete data."""

    @staticmethod
    def mutant(ident, status, line=1, reason=None, replacement="r", source="x = 1"):
        m = model.new_mutant(ident, "a.go", "X", status, line, replacement=replacement, source_line=source,
                             pending_reason=reason)
        return m

    def mutation(self, *mutants, **fields):
        fields.setdefault("completeness", model.PARTIAL)
        return model.new_mutation("t", list(mutants), fields.pop("completeness"), "per-mutant",
                                  incomplete_reason=fields.pop("incomplete_reason", "records cut off"), **fields)

    def test_infra_data_lines_carry_the_death_the_test_kills_and_the_incomplete_data(self):
        data = report(mutation=self.mutation(self.mutant("p", "Pending", reason="result lost")))
        data["meta"]["death"] = model.new_death("timeout", ["stop requested (timeout)"])
        data["meta"]["runner_memory"] = model.new_runner_memory("final", peak=1 << 20, limit=2 << 20, oom_kills=2,
                                                                oom_kills_test=1)
        lines = summary.data_lines(data)
        self.assertEqual(lines[0], "cause of death: timeout; stop requested (timeout)")
        self.assertTrue(lines[1].endswith("2 process(es) killed for memory, 1 of them during the tests"), lines)
        self.assertIn("data incomplete: partial (records cut off)", lines)
        # a runner that died: its last reading, no count of the tests' kills
        data["meta"]["runner_memory"] = model.new_runner_memory("last_known", peak=1 << 20, limit=2 << 20,
                                                                oom_kills_test=1)
        self.assertFalse(any("during the tests" in l for l in summary.data_lines(data)))

    def test_a_server_without_exports_is_said_once_not_as_a_cut_export(self):
        data = report(mutation=self.mutation(self.mutant("k", "Killed"), completeness=model.COMPLETE))
        data["meta"]["export"] = model.new_export(["repo/a"], server_unsupported=True)
        lines = summary.data_lines(data)
        self.assertFalse(any(l.startswith("declared export incomplete") for l in lines), lines)
        self.assertTrue(any(l.startswith("declared export not sent") for l in lines), lines)

    def test_the_warning_and_the_advice_follow_the_kills(self):
        def line(memory, **mutation_fields):
            data = report(mutation=dict(self.mutation(self.mutant("k", "Killed")), **mutation_fields))
            data["meta"]["runner_memory"] = memory
            data["meta"]["memory_advice"] = "ADVICE"
            return summary.memory_line(data) or ""
        quiet = model.new_runner_memory("final", peak=1 << 20, limit=2 << 20, oom_kills=0, oom_kills_test=0)
        self.assertTrue(line(None, unbound_oom=True).startswith("WARNING: "))
        self.assertIn("ADVICE", line(None, unbound_oom=True))
        self.assertTrue(line(quiet, unbound_signal=True).startswith("WARNING: "))
        self.assertNotIn("ADVICE", line(quiet, unbound_signal=True))  # no kill for memory: no memory advice

    def test_the_json_view_names_why_the_data_is_incomplete(self):
        view = summary.view_object(summary.mutation_view(self.mutation()), [])
        self.assertEqual((view["completeness"], view["incomplete_reason"]), ("partial", "records cut off"))

    def test_new_survivors_against_an_earlier_run(self):
        row = self.mutant("s", "Survived")
        def kind(*earlier):
            previous = {"mutation": self.mutation(*earlier, completeness=model.COMPLETE, incomplete_reason=None)}
            compared = summary.compare_survivors([row], previous)
            return next(k for k, rows in compared.items() if rows)
        self.assertEqual(kind(self.mutant("s", "Timeout")), summary.NEW)  # detected then, a survivor now
        self.assertEqual(kind(self.mutant("s", "Ignored"), self.mutant("o", "Killed", source="y")), summary.NEW)
        self.assertEqual(kind(self.mutant("s", "Killed"), self.mutant("t", "Survived")), summary.NOTHING_TO_COMPARE)

    def test_the_timeouts_and_errors_of_incomplete_data_start_with_it(self):
        header = summary.incomplete_line("partial", "records cut off")
        timeout = self.mutant("t", "Timeout")
        error = self.mutant("e", "RuntimeError")
        self.assertEqual(timeout_lines([timeout], incomplete=header)[0], header)
        self.assertEqual(error_lines([error], incomplete=header)[0], header)


class InfraDataTest(unittest.TestCase):
    """show --infra of a mutation run's data: incomplete data, an export not whole, a server without exports,
    unreadable records, in this order."""

    def infra(self, export):
        mutation = model.new_mutation("t", [model.new_mutant("p", "a.go", "X", "Pending", 1,
                                                             pending_reason="result lost")],
                                      model.PARTIAL, "per-mutant", plan_size=1, unreadable=2,
                                      incomplete_reason="records cut off")
        data = report(mutation=mutation)
        data["meta"]["export"] = export
        return infra_lines(data)

    def order(self, lines, *needles):
        found = [next((i for i, l in enumerate(lines) if needle in l), None) for needle in needles]
        self.assertNotIn(None, found, lines)
        return found

    def test_an_incomplete_export_follows_the_incomplete_data(self):
        marker = {"declared": ["repo/**"], "exported": 1, "skipped": [], "skipped_total": 0, "changed": [],
                  "limit_hit": None, "failed": None}
        for case, export in (("skipped", dict(marker, skipped=[{"path": "repo/x", "reason": "symlink"}],
                                              skipped_total=1)),
                             ("failed", dict(marker, failed="OSError: no space")),
                             ("limit", dict(marker, limit_hit="bytes")),
                             ("no marker", None)):
            with self.subTest(case=case):
                lines = self.infra(model.new_export(["repo/**"], marker=export))
                first, second, third = self.order(lines, "records cut off", "export", "unreadable")
                self.assertLess(first, second)
                self.assertLess(second, third)

    def test_a_server_without_declared_exports_comes_between(self):
        lines = self.infra(model.new_export(["repo/**"], server_unsupported=True))
        first, second, third = self.order(lines, "records cut off", "does not take declared exports", "unreadable")
        self.assertLess(first, second)
        self.assertLess(second, third)
        self.assertIn("2", lines[third])

    def test_patterns_that_matched_nothing_are_a_note_not_an_incomplete_export(self):
        marker = {"declared": ["repo/a/**", "repo/b/*.meta"], "exported": 1, "unmatched": ["repo/b/*.meta"],
                  "skipped": [], "skipped_total": 0, "changed": [], "limit_hit": None, "failed": None}
        lines = self.infra(model.new_export(["repo/a/**", "repo/b/*.meta"], marker=marker))
        self.assertTrue(any("repo/b/*.meta" in l for l in lines))
        self.assertFalse([l for l in lines if "export incomplete" in l])

    def test_a_whole_export_adds_no_line(self):
        marker = {"declared": ["repo/**"], "exported": 1, "skipped": [], "skipped_total": 0, "changed": [],
                  "limit_hit": None, "failed": None}
        lines = self.infra(model.new_export(["repo/**"], marker=marker))
        self.assertFalse([l for l in lines if "export" in l])


class SurvivorViewTest(unittest.TestCase):
    def mutants(self, shift=0):
        return [model.new_mutant("1", "a.go", "Boundary", "Survived", 7 + shift, replacement="<=", source_line="if v < lo {"),
                model.new_mutant("2", "a.go", "Negation", "Killed", 7 + shift),
                model.new_mutant("3", "pkg/b.go", "Remove", "Survived", 3, replacement="{}", source_line="return x")]

    def test_grouped_by_file_with_the_source_line(self):
        lines = survivor_lines(report(mutation={"mutants": self.mutants()}))
        # each file's header, then its mutants: the fields of a row, whatever comes before them (a handle)
        self.assertEqual([line for line in lines if not line.startswith("  ")],
                         ["a.go: 1 survived", "pkg/b.go: 1 survived"])
        self.assertEqual(len(lines), 4)
        self.assertEqual(survivor_fields(lines[1]), ("7", "Boundary", "if v < lo {", '"<="'))
        self.assertEqual(survivor_fields(lines[3]), ("3", "Remove", "return x", '"{}"'))

    def test_file_filter(self):
        lines = survivor_lines(report(mutation={"mutants": self.mutants()}), file_filter="pkg/")
        self.assertEqual(lines[0], "pkg/b.go: 1 survived")
        self.assertEqual(len(lines), 2)

    def mutmut(self, status, line, diff):
        mutant = model.new_mutant("calc.core.x_f__mutmut_%d" % line, "calc/core.py", "mutmut", status, line,
                                  replacement=next((l[1:].strip() for l in diff.splitlines()
                                                    if l.startswith("+") and not l.startswith("+++")), None),
                                  source_line="source %d" % line)
        body = diff.split("\n")[:-1]
        mutant["diff"] = "--- calc/core.py\n+++ calc/core.py\n@@ -1,%d +1,%d @@\n" % (
            sum(1 for l in body if not l.startswith("+")), sum(1 for l in body if not l.startswith("-"))) + diff
        return mutant

    def test_a_change_the_line_does_not_say_whole_is_listed_under_it(self):
        # client/docs/model.md, "Mutants": the lines a mutmut diff removes and adds, under a mutant whose
        # `source -> replacement` is not all of it; one line for one line stays one line
        mutants = [self.mutmut("Survived", 2, " keep\n-    a = 1\n+    a = 2\n keep\n"),
                   self.mutmut("Survived", 5, "-    if x:\n-        y()\n+    if not x:\n+        y()\n"),
                   self.mutmut("NoCoverage", 9, "-    return v\n"),
                   self.mutmut("Killed", 12, "-    a\n-    b\n+    c\n")]
        lines = survivor_lines(report(mutation={"mutants": mutants}))
        self.assertEqual(lines, [
            "calc/core.py: 2 survived, 1 no coverage",
            "  2 mutmut: source 2 -> \"a = 2\"",
            "  5 mutmut: source 5 -> \"if not x:\"",
            "      -    if x:", "      -        y()", "      +    if not x:", "      +        y()",
            "  9 mutmut (no coverage): source 9",
            "      -    return v"])

    def test_a_long_change_is_bounded_in_the_text(self):
        long = "".join("-    a%d\n+    b%d\n" % (i, i) for i in range(6))  # 12 changed lines
        lines = survivor_lines(report(mutation={"mutants": [self.mutmut("Survived", 3, long)]}))
        self.assertEqual(lines[2:10], [
            "      -    a0", "      +    b0", "      -    a1", "      +    b1",
            "      -    a2", "      +    b2", "      -    a3", "      +    b3"])
        self.assertEqual(len(lines), 11)  # and one line that says more are left out of the text

    def test_the_body_of_a_hunk_is_its_lines_whatever_they_start_with(self):
        # a removed `-- note` is `--- note` in the diff, an added `++ x` is `+++ x`: lines of the body, not headers;
        # trailing blanks kept, a control character or a line separator escaped, not split at
        mutant = self.mutmut("Survived", 4, " keep\n--- note\n+++ x  \n-    s = '\x1b[31m\u2028'\n keep\n")
        self.assertEqual(survivor_lines(report(mutation={"mutants": [mutant]}))[2:], [
            "      --- note", "      +++ x  ", "      -    s = '\\x1b[31m\\u2028'"])

    def changes(self, diff):
        """The lines listed under a survivor whose mutmut diff is `diff`, as it is (its own headers)."""
        mutant = self.mutmut("Survived", 3, "")
        mutant["diff"] = diff
        return [line.strip() for line in survivor_lines(report(mutation={"mutants": [mutant]}))[2:]]

    def test_a_hunk_is_as_long_as_its_header_counts(self):
        # context before and between the changes counts on both sides; lines past the counts are no hunk's, a second
        # header starts one again
        diff = ("--- a.py\n+++ a.py\n@@ -1,4 +1,4 @@\n c1\n-a\n c2\n+b\n c3\n-outside\n+outside\n"
                "@@ -9,2 +9,1 @@\n c4\n-d\n+not counted\n")
        self.assertEqual(self.changes(diff), ["-a", "+b", "-d"])

    def test_a_header_without_a_count_counts_one_line(self):
        self.assertEqual(self.changes("--- a.py\n+++ a.py\n@@ -3 +3 @@\n-a\n+b\n-past\n+past\n-x\n"),
                         [])  # one for one: the line says it
        self.assertEqual(self.changes("--- a.py\n+++ a.py\n@@ -3 +3,2 @@\n-a\n+b\n+c\n-past\n"),
                         ["-a", "+b", "+c"])
        # a context line counts one on each side: the added lines after it are still the hunk's
        self.assertEqual(self.changes("--- a.py\n+++ a.py\n@@ -1,1 +1,3 @@\n c\n+a\n+b\n+past\n"), ["+a", "+b"])

    def test_a_no_newline_mark_is_no_line_of_the_hunk(self):
        diff = ("--- a.py\n+++ a.py\n@@ -1,2 +1,2 @@\n-a\n-b\n\\ No newline at end of file\n+c\n+d\n"
                "\\ No newline at end of file\n")
        self.assertEqual(self.changes(diff), ["-a", "-b", "+c", "+d"])

    def test_only_control_characters_and_line_separators_are_escaped(self):
        kept = "\tX~\xa0\xff\u2027"
        diff = "--- a.py\n+++ a.py\n@@ -1,2 +1,1 @@\n-%s\n-\x1f\x7f\x9f\u2028\u2029\n+c\n" % kept
        self.assertEqual(self.changes(diff), ["-" + kept, "-\\x1f\\x7f\\x9f\\u2028\\u2029", "+c"])

    def test_as_many_changed_lines_as_shown_need_no_more_line(self):
        for count, more in ((8, None), (9, 1), (12, 4)):
            with self.subTest(count=count):
                diff = "".join("-    a%d\n" % i for i in range(count))
                lines = survivor_lines(report(mutation={"mutants": [self.mutmut("Survived", 3, diff)]}))[2:]
                self.assertEqual(len(lines), 8 + (more is not None))
                if more is not None:
                    self.assertEqual(re.findall(r"\d+", lines[-1]), [str(more)])

    def test_a_list_of_data_not_complete_starts_with_it_and_an_empty_one_is_no_none(self):
        partial = model.new_mutation("t", [model.new_mutant("k", "a.go", "X", "Killed", 1)], model.PARTIAL,
                                     "per-mutant", incomplete_reason="cut")
        self.assertEqual(survivor_lines(report(mutation=partial)), [summary.incomplete_line(model.PARTIAL, "cut")])
        partial["mutants"] += self.mutants()
        self.assertEqual(survivor_lines(report(mutation=partial))[0], summary.incomplete_line(model.PARTIAL, "cut"))
        complete = model.new_mutation("t", [model.new_mutant("k", "a.go", "X", "Killed", 1)], model.COMPLETE,
                                      "final")
        self.assertEqual(len(survivor_lines(report(mutation=complete))), 1)  # a line that says there are none
        self.assertEqual(len(survivor_lines(report(mutation=complete), file_filter="nowhere/")), 1)

    def test_a_timed_out_mutant_lists_its_change_too(self):
        mutant = self.mutmut("Timeout", 36, "-        n -= 1\n-        log(n)\n+        n = 1\n")
        self.assertEqual(timeout_lines([mutant])[2:], ["      -        n -= 1", "      -        log(n)",
                                                       "      +        n = 1"])

    def test_new_survivors_ignore_moved_lines(self):
        previous = report(mutation={"mutants": self.mutants()[:2]})
        current = report(mutation={"mutants": self.mutants(shift=4)})
        compared = summary.compare_survivors(summary.survivors_of(current), previous)
        self.assertEqual([m["id"] for m in compared[summary.KNOWN]], ["1"])  # the same mutant, moved 4 lines
        lines = survivor_lines(current, compared=compared, previous_id="demo-1")
        self.assertEqual(lines[0], "1 new survivor(s) compared with demo-1 (2 in total, 1 known, "
                                   "0 with nothing to compare)")
        self.assertEqual((len(lines), lines[1]), (3, "pkg/b.go: 1 survived"))
        self.assertEqual(survivor_fields(lines[2]), ("3", "Remove", "return x", '"{}"'))


def survivor_fields(line):
    """(line, mutator, source or None, replacement or None) of a survivor's row: `[handle] line mutator[ (no
    coverage)][: source][ -> replacement]`, a handle (hex digits) before them or not."""
    found = re.fullmatch(r"  (?:[0-9a-f]{6,} )?(\d+) (\S+)(?: \(no coverage\))?(?:: (.*?))?(?: -> (.*))?", line)
    if found is None:
        raise AssertionError("no survivor's row: %r" % line)
    return found.groups()


class SummaryTest(unittest.TestCase):
    def test_green_summary_is_short_even_with_many_suites(self):
        tests = []
        for index in range(40):
            tests += passing(5, suite="pkg/s%d" % index)
        lines, code = summary_lines(report(tests))
        self.assertEqual(code, EXIT_GREEN)
        self.assertLessEqual(len(lines), 10)
        self.assertIn("total: 200 passed, 0 failed in 40 suite(s)", lines)

    def test_failed_summary_names_every_failure_without_raw_output(self):
        tests = passing(2) + [
            model.new_test("TestA", model.FAILED, ["pkg/a"], message="a_test.go:3: want 1\nsecond line",
                           extra={"output": "RAW OUTPUT LINE"}),
            model.new_test("TestB", model.FAILED, ["pkg/b"], message="b_test.go:9: boom"),
        ]
        lines, code = summary_lines(report(tests))
        text = "\n".join(lines)
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn("FAIL pkg/a TestA: a_test.go:3: want 1", lines)
        self.assertIn("FAIL pkg/b TestB: b_test.go:9: boom", lines)
        self.assertNotIn("RAW OUTPUT LINE", text)
        self.assertNotIn("second line", text)

    def test_build_failure_shows_the_compiler_output_once_per_distinct_output(self):
        output = "dep/d.go:3:27: cannot use x\ndep/d.go:4:1: missing return"
        tests = [model.new_test("(build)", model.FAILED, ["m/dep"], message=output, rawStatus="build-failed"),
                 model.new_test("(build)", model.FAILED, ["m/user"], message=output, rawStatus="build-failed")]
        lines, _ = summary_lines(report(tests))
        start = lines.index("FAIL m/dep (build) [build-failed]: dep/d.go:3:27: cannot use x")
        self.assertEqual(lines[start + 1:start + 4], [
            "  | dep/d.go:4:1: missing return",
            "FAIL m/user (build) [build-failed]: dep/d.go:3:27: cannot use x",
            "  | (the same build output as above)"])

    def test_a_fail_line_names_the_place_the_report_has(self):
        # real output of tests/samples/go-work (test_go_adapter.WorkspacePlaceTest): go test prints each place as it
        # was built (/work/repo/...), the report keeps it from the repository root; the line says it once, the column
        # of a compiler error kept
        tests, _, _ = GoAdapter().collect(GO_FIXTURES / "work-report", {}, {})
        lines, _ = summary_lines(report(tests))
        for line in ('FAIL example.com/svc/handler TestGreetFails at svc/handler/handler_test.go:18: '
                     'Greet(bob) = "hello, bob", want "hi, bob"',
                     "FAIL example.com/svc/handler TestTable/bad at svc/handler/handler_test.go:24: sub failure",
                     "FAIL example.com/lib/broken (build) [build-failed] at lib/broken/broken_test.go:6:2: "
                     "undefined: undefinedFunction"):
            self.assertIn(line, lines)

    def test_a_fail_line_keeps_a_message_that_does_not_start_with_the_place(self):
        tests = [model.new_test("T.test_a", model.FAILED, ["t.py"], filePath="pkg/t.py", line=9,
                                message="AssertionError: 4 != 5"),
                 # another line's place in front of the message: the message as it is
                 model.new_test("TestB", model.FAILED, ["pkg/b"], filePath="pkg/b/b_test.go", line=12,
                                message="helper.go:3: boom"),
                 # a place alone on the first line: the message's next line
                 model.new_test("TestC", model.FAILED, ["pkg/c"], filePath="pkg/c/c_test.go", line=5,
                                message="c_test.go:5:\n    got 1\n    want 2"),
                 # no line, no place
                 model.new_test("(file)", model.FAILED, ["a.test.js"], filePath="a.test.js", message="SyntaxError"),
                 # a file of the same name and line in another directory: another place, kept whole in the message
                 model.new_test("TestD", model.FAILED, ["pkg"], filePath="pkg/a_test.go", line=12,
                                message="vendor/other/a_test.go:12:8: boom"),
                 # a path with a blank, the snapshot's absolute one: the same place
                 model.new_test("spaced", model.FAILED, ["t"], filePath="test/with space.test.js", line=5,
                                message="/work/repo/test/with space.test.js:5:3: boom")]
        lines, _ = summary_lines(report(tests))
        self.assertEqual([l for l in lines if l.startswith("FAIL ")], [
            "FAIL t.py T.test_a at pkg/t.py:9: AssertionError: 4 != 5",
            "FAIL pkg/b TestB at pkg/b/b_test.go:12: helper.go:3: boom",
            "FAIL pkg/c TestC at pkg/c/c_test.go:5: got 1",
            "FAIL a.test.js (file): SyntaxError",
            "FAIL pkg TestD at pkg/a_test.go:12: vendor/other/a_test.go:12:8: boom",
            "FAIL t spaced at test/with space.test.js:5:3: boom"])

    def test_a_place_is_the_same_file_only_by_its_path(self):
        same = (("a_test.go", "pkg/a_test.go"), ("pkg/a_test.go", "pkg/a_test.go"), ("./pkg/a.go", "pkg/a.go"),
                ("/work/repo/pkg/a.go", "pkg/a.go"), ("pkg\\a.go", "pkg/a.go"), ("x y.go", "d/x y.go"))
        other = (("lib/check.go", "app/check.go"), ("vendor/other/a_test.go", "pkg/a_test.go"),
                 ("b_a.go", "pkg/a.go"), ("lib/a.go", "a.go"),
                 # an absolute path is the file only under the snapshot's root
                 ("/work/repo/vendor/app/check.go", "app/check.go"), ("/tmp/vendor/app/check.go", "app/check.go"),
                 ("/tmp/app/check.go", "app/check.go"), ("/work/repo/app/check.go", "check.go"))
        self.assertEqual([summary.same_file(s, p) for s, p in same], [True] * len(same))
        self.assertEqual([summary.same_file(s, p) for s, p in other], [False] * len(other))

    def test_an_absolute_place_of_another_root_keeps_the_message_whole(self):
        tests = [model.new_test("TestV", model.FAILED, ["app"], filePath="app/check.go", line=42,
                                message="/work/repo/vendor/app/check.go:42:7: boom"),
                 model.new_test("TestW", model.FAILED, ["app"], filePath="app/check.go", line=42,
                                message="/work/repo/app/check.go:42:7: boom")]
        lines, _ = summary_lines(report(tests))
        self.assertEqual([l for l in lines if l.startswith("FAIL ")], [
            "FAIL app TestV at app/check.go:42: /work/repo/vendor/app/check.go:42:7: boom",
            "FAIL app TestW at app/check.go:42:7: boom"])

    def test_a_test_whose_name_has_a_slash_is_no_subtest_without_a_parent(self):
        tests = [model.new_test("t/%s" % case, model.FAILED, ["m"], message=case) for case in ("a", "b")]
        lines, _ = summary_lines(report(tests))
        self.assertEqual(len([l for l in lines if l.startswith("FAIL ")]), 2)

    def test_the_failed_subtests_of_one_test_are_one_line(self):
        # as the adapters mark them: a Python subTest by its test (extra.subtestOf), a Go subtest by its parent
        python = [model.new_test("C.test_x (i=%d)" % i, model.FAILED, ["m"], filePath="m.py", line=7,
                                 message="AssertionError: %d != 0" % i, extra={"subtestOf": "C.test_x"})
                  for i in (1, 2, 3)]
        go = [model.new_test("TestT/%s" % case, model.FAILED, ["pkg"], filePath="pkg/t_test.go", line=20,
                             message="t_test.go:20: %s" % case, extra={"parent": parent})
              for case, parent in (("a", "TestT"), ("b/deep", "TestT/b"))]
        go.append(model.new_test("TestT", model.FAILED, ["pkg"], extra={"hasChildren": True, "descendantFailed": True}))
        lone = [model.new_test("C.test_y (i=1)", model.FAILED, ["m"], message="boom", extra={"subtestOf": "C.test_y"}),
                model.new_test("C.test_x (i=4)", model.FAILED, ["other"], message="other suite",
                               extra={"subtestOf": "C.test_x"})]
        lines, _ = summary_lines(report(python[:2] + lone + go + python[2:]))
        self.assertEqual([l for l in lines if l.startswith("FAIL ")], [
            "FAIL m C.test_x: 3 subtests failed, first: C.test_x (i=1) at m.py:7: AssertionError: 1 != 0",
            "FAIL m C.test_y (i=1): boom",
            "FAIL other C.test_x (i=4): other suite",
            "FAIL pkg TestT: 2 subtests failed, first: TestT/a at pkg/t_test.go:20: a"])
        self.assertIn("total: 0 passed, 7 failed in 3 suite(s)", lines)

    def test_the_limit_counts_lines_and_the_rest_counts_tests(self):
        # 30 lines (client/docs/model.md), each a test of three failed subtests
        def lines_of(count):
            tests = [model.new_test("C.test_%02d (i=%d)" % (t, i), model.FAILED, ["m"], message="x",
                                    extra={"subtestOf": "C.test_%02d" % t}) for t in range(count) for i in range(3)]
            lines, _ = summary_lines(report(tests))
            return [l for l in lines if l.startswith("FAIL ")], [l for l in lines if l.startswith("... ")]
        fails, rest = lines_of(30)
        self.assertEqual((len(fails), rest), (30, []))
        fails, rest = lines_of(31)
        self.assertEqual(len(fails), 30)
        self.assertEqual([l.split(" more failure(s)")[0] for l in rest], ["... 3"])  # the 31st test's 3 subtests

    def test_skipped_warning(self):
        tests = passing(1) + [model.new_test("TestS", model.SKIPPED, ["pkg/a"])]
        lines, _ = summary_lines(report(tests))
        self.assertIn("WARNING: 1 test(s) skipped; details: progon show demo-unit-1 --skipped", lines)

    def test_green_summary_with_skips_in_many_suites_stays_short_and_names_the_top_skippers(self):
        tests = []
        for index in range(40):
            tests += passing(2, suite="pkg/s%d" % index)
            tests += [model.new_test("TestSkip%d" % i, model.SKIPPED, ["pkg/s%d" % index]) for i in range(index % 4)]
        lines, code = summary_lines(report(tests))
        self.assertEqual(code, EXIT_GREEN)
        self.assertLessEqual(len(lines), 10)
        warning = [l for l in lines if l.startswith("WARNING")][0]
        self.assertTrue(warning.startswith("WARNING: 60 test(s) skipped (most in pkg/s"), warning)

    def test_many_suites_show_only_the_failing_ones(self):
        tests = []
        for index in range(10):
            tests += passing(2, suite="pkg/s%d" % index)
        tests.append(model.new_test("TestBad", model.FAILED, ["pkg/s7"], message="x_test.go:1: bad"))
        lines, _ = summary_lines(report(tests))
        self.assertEqual([l for l in lines if l.startswith("  ")], ["  pkg/s7: 2 passed, 1 failed"])

    def test_infrastructure_line_names_stage_and_log(self):
        stages = [model.new_stage("fixture", "fail", "exit 1: pg not ready", "/runs/x/fixture.log")]
        lines, code = summary_lines(report(stages=stages))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("infrastructure failure: stage=fixture reason=exit 1: pg not ready log=/runs/x/fixture.log "
                      "(not on disk)", lines)

    def test_infrastructure_line_names_a_log_that_is_there_as_it_is(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        log = root / "fixture.log"
        log.write_text("pg\n")
        stages = [model.new_stage("fixture", "fail", "exit 1: pg not ready", str(log))]
        lines, _ = summary_lines(report(stages=stages))
        self.assertIn("infrastructure failure: stage=fixture reason=exit 1: pg not ready log=%s" % log, lines)

    def test_infrastructure_failure_is_self_contained(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg is not running: exited, exit code 3",
                                "/runs/x/fixture.log")
        stage["tail"] = ["early line", "last lines of the pg log:", "FATAL: simulated startup failure",
                         "a", "b", "c", "fixture pg is not running: exited, exit code 3"]
        data = report(stages=[stage])
        data["meta"]["grant_id"] = "g-1"
        data["meta"]["broker"] = {"refused": 3, "by": [["docker_api_error", 409, 2], ["broker_error", 503, 1]],
                                  "dropped": False, "containers": []}
        lines, _ = summary_lines(data)
        start = lines.index("infrastructure failure: stage=fixture reason=exit 1: fixture pg is not running: exited, "
                            "exit code 3 log=/runs/x/fixture.log (not on disk)")
        self.assertEqual(lines[start + 1:], [
            "  | last lines of the pg log:", "  | FATAL: simulated startup failure", "  | a", "  | b", "  | c",
            "broker refused 3 request(s): docker_api_error 409 \u00d72, broker_error 503 \u00d71",
            "where: vm1, grant g-1",
            "details: progon show demo-unit-1 --infra",
        ])

    def test_repeated_log_lines_are_shown_once_with_a_count(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg not ready after 75 s", "/runs/x/fixture.log")
        stage["tail"] = ["container-id"] + ["waiting for the schema marker"] * 12 + ["fixture pg not ready after 75 s"]
        lines, _ = summary_lines(report(stages=[stage]))
        self.assertEqual([l for l in lines if l.startswith("  |")],
                         ["  | container-id", "  | waiting for the schema marker  \u00d712"])

    def test_failed_tests_and_infrastructure_point_to_both_views(self):
        tests = [model.new_test("TestA", model.FAILED, ["p"], message="boom")]
        lines, _ = summary_lines(report(tests, stages=[model.new_stage("collection", "fail", "x")]))
        self.assertEqual(lines[-1], "details: progon show demo-unit-1 --failed, progon show demo-unit-1 --infra")

    def test_cancelled_run_has_its_own_verdict(self):
        stage = model.new_stage("test", "fail", "cancelled after the tests had completed (stage test, 80s)")
        stage["cancelled"] = True
        lines, code = summary_lines(report(passing(3), stages=[stage]))
        self.assertEqual((code, lines[0].split(": ", 1)[1].split(" (")[0]), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertIn("cancelled: stage=test reason=cancelled after the tests had completed (stage test, 80s)", lines)

    def test_tail_keeps_the_error_line_before_the_most_recent_lines(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg is not running: exited, exit code 1",
                                "/runs/x/fixture.log")
        stage["tail"] = ["last lines of the pg log:",
                         "Error: Database is uninitialized and superuser password is not specified.",
                         "       You must specify POSTGRES_PASSWORD to a non-empty value for the",
                         "       superuser. For example, \"-e POSTGRES_PASSWORD=password\" on \"docker run\".",
                         "       You may also use \"POSTGRES_HOST_AUTH_METHOD=trust\" to allow all",
                         "       connections without a password. This is *not* recommended.",
                         "       See PostgreSQL documentation about \"trust\":",
                         "       https://www.postgresql.org/docs/current/auth-trust.html",
                         "fixture pg is not running: exited, exit code 1"]
        lines, _ = summary_lines(report(stages=[stage]))
        tail = [l for l in lines if l.startswith("  | ")]
        self.assertEqual(tail[0], "  | Error: Database is uninitialized and superuser password is not specified.")
        self.assertEqual(len(tail), 5)
        self.assertEqual(tail[-1], "  |        https://www.postgresql.org/docs/current/auth-trust.html")

    def test_initial_test_run_failure_of_a_mutation_tool_is_a_test_failure(self):
        test = model.new_test("zone self-check", model.FAILED, ["initial test run"],
                              message="expected +0 to be 600 // Object.is equality", rawStatus="initial-run")
        lines, code = summary_lines(report([test]))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn("FAIL initial test run zone self-check [initial-run]: expected +0 to be 600 // Object.is "
                      "equality", lines)
        self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)

    def test_many_timeouts_warn_that_the_score_may_be_inflated(self):
        mutants = [model.new_mutant(str(n), "w.ts", "ConditionalBoundary", "Timeout", n) for n in range(24)]
        mutants += [model.new_mutant(str(100 + n), "w.ts", "BlockRemoval", "Killed", n) for n in range(6)]
        mutants += [model.new_mutant(str(200 + n), "w.ts", "BlockRemoval", "Survived", n) for n in range(5)]
        lines, _ = summary_lines(report(mutation={"mutants": mutants}))
        self.assertIn("WARNING: 24 of 35 mutants timed out; the score counts them as detected and may be inflated: "
                      "check the workers per CPU and the tool's timeout; list: progon show demo-unit-1 --timeouts", lines)
        few = mutants[22:]  # 2 of 13 time out: below the 20 % share
        self.assertFalse([l for l in summary_lines(report(mutation={"mutants": few}))[0] if "timed out" in l])
        self.assertEqual(timeout_lines(mutants[:2] + mutants[-1:]),
                         ["w.ts: 2 timed out", "  0 ConditionalBoundary", "  1 ConditionalBoundary"])

    def test_the_tool_adapters_notes_follow_the_mutation_line(self):
        mutants = [model.new_mutant("1", "Calc/Numbers.cs", "Equality", "Ignored", 7,
                                    status_reason="Removed by mutate filter")]
        note = "stryker-net: the --mutate patterns matched no source file"
        lines, code = summary_lines(report(mutation={"mutants": mutants, "notes": [note]}))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertEqual(lines[lines.index(note) - 1][:len("no mutant measured")], "no mutant measured")

    def test_initial_failure_with_no_mutant_measured_says_not_run(self):
        test = model.new_test("test_zone", model.FAILED, ["tests/test_core.py"], message="assert 0 == 600",
                              rawStatus="initial-run")
        mutants = [model.new_mutant("m1", "calc/core.py", "mutmut", "Pending", 3)]
        lines, _ = summary_lines(report([test], mutation={"mutants": mutants}))
        self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)
        self.assertFalse([l for l in lines if l.startswith("mutation: score")])

    def test_infra_view(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        log = os.path.join(directory, "fixture.log")  # the run's log, still on disk
        with open(log, "w") as handle:
            handle.write("l59\n")
        stage = model.new_stage("fixture", "fail", "exit 1: not ready", log)
        stage["tail"] = ["l%d" % n for n in range(60)]
        data = report(stages=[stage])
        data["meta"].update(grant_id="g-1", cleanup="released",
                            broker={"refused": 0, "by": [], "dropped": False,
                                    "containers": [{"name": "run", "image": "golang:1", "state": "exited",
                                                    "exit_code": 3, "oom_killed": False, "removed": True}]})
        lines = infra_lines(data)
        self.assertEqual(lines[:3], ["run demo-unit-1: vm1, grant g-1, cleanup released",
                                     "infrastructure failure: stage=fixture reason=exit 1: not ready",
                                     "log %s, its last 60 line(s):" % log])
        self.assertEqual(lines[3], "  l10")
        self.assertEqual(lines[-3:], ["broker refused no request", "containers of the grant, last recorded state: 1",
                                      "  run (golang:1): exited 3, removed"])
        self.assertEqual(infra_lines(report(passing(1)))[1:],
                         ["no failed stage", "no grant diagnostics (the server keeps them only for a run that got a "
                                             "grant)"])
        os.remove(log)  # the raw results removed: the tail kept in the report is still shown, the path marked
        self.assertEqual(infra_lines(data)[2:4], ["log %s (not on disk), its last 60 line(s):" % log, "  l10"])

    def test_infra_view_names_the_latest_refusal_of_each_code(self):
        data = report(passing(1))
        message = "POST /build: Image build failed: The command '/bin/sh -c exit 3' returned a non-zero code: 3"
        data["meta"].update(grant_id="g-1", broker={
            "refused": 2, "by": [["image_build_failed", 503, 2]], "dropped": False, "containers": [],
            "latest": [{"code": "image_build_failed", "http_status": 503, "message": message, "at": None}]})
        self.assertEqual(infra_lines(data)[-2:], ["broker refused 2 request(s): image_build_failed 503 \u00d72",
                                                  "  image_build_failed 503, latest: " + message])

    def test_infra_view_keeps_the_stage_log_reason_and_routine_refusals(self):
        stage = model.new_stage("fixture", "fail", "database offline", "fixture.log")
        stage["tail"] = ["connecting", "database offline"]
        data = report(stages=[stage])
        data["meta"]["broker"] = {"refused": 0, "benign": [["client_gone", 499, 2]]}

        lines = infra_lines(data)

        self.assertIn("database offline", [line.strip() for line in lines])
        refusal = next(line for line in lines if "client_gone" in line)
        self.assertIn("499", refusal)
        self.assertIn("\u00d72", refusal)

    def test_infra_view_names_the_details_of_the_latest_refusal(self):
        data = report(passing(1))
        message = "POST /containers/create: The grant's containers would exceed its CPU or memory"
        data["meta"].update(grant_id="g-1", broker={
            "refused": 1, "by": [["budget_exceeded", 403, 1]], "dropped": False, "containers": [],
            "latest": [{"code": "budget_exceeded", "http_status": 403, "message": message, "at": None,
                        "details": {"used_cpu": 1.5, "requested_cpu": 1.0, "limit_cpu": 2.0}}]})
        self.assertEqual(infra_lines(data)[-1], "  budget_exceeded 403, latest: " + message
                         + " (used_cpu=1.5, requested_cpu=1.0, limit_cpu=2.0)")

    def test_mutation_score_and_survivors(self):
        mutants = [model.new_mutant("1", "a.go", "ConditionalBoundary", "Killed", 3),
                   model.new_mutant("2", "a.go", "ConditionalBoundary", "Survived", 7, replacement="<"),
                   model.new_mutant("3", "b.go", "BlockRemoval", "NoCoverage", 2),
                   model.new_mutant("4", "b.go", "Negation", "Timeout", 5)]
        data = report(mutation={"mutants": mutants})
        lines, code = summary_lines(data)
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("mutation: score 50.0%, 1 killed, 1 survived, 1 timeout, 1 no coverage", lines)
        lines = survivor_lines(data)
        self.assertEqual([line for line in lines if not line.startswith("  ")],
                         ["a.go: 1 survived", "b.go: 0 survived, 1 no coverage"])
        self.assertEqual(len(lines), 4)
        self.assertEqual(survivor_fields(lines[1]), ("7", "ConditionalBoundary", None, '"<"'))
        self.assertEqual(survivor_fields(lines[3])[:2], ("2", "BlockRemoval"))
        self.assertTrue(lines[3].endswith(" (no coverage)"))




class SinceCoverageTest(unittest.TestCase):
    def mutants(self, *files):
        return [model.new_mutant(str(i), f, "x", "Killed", 1) for i, f in enumerate(files)]

    def test_changed_files_without_a_mutant_are_named(self):
        text = summary.since_uncovered(["a.go", "b/c.go", "d.go"], self.mutants("a.go", "b/c.go"))
        self.assertIn("no mutant in 1 of 3 changed source file(s): d.go", text)
        self.assertTrue(text.startswith("WARNING: --since"))

    def test_nothing_is_said_when_every_changed_file_has_mutants_or_the_run_is_not_a_since_run(self):
        self.assertIsNone(summary.since_uncovered(["a.go"], self.mutants("sub/a.go")))  # module-relative paths match
        self.assertIsNone(summary.since_uncovered(None, self.mutants("a.go")))

    def test_a_long_list_is_cut(self):
        names = ["f%d.go" % i for i in range(12)]
        self.assertIn("(+4 more)", summary.since_uncovered(names, []))


class ErrorLinesTest(unittest.TestCase):
    def test_lists_the_tools_error_of_each_unmeasured_mutant(self):
        reason = "\n".join(["Error: Cannot convert object to primitive value"] + ["  at frame %d" % n for n in range(20)])
        mutants = [model.new_mutant("184", "a/B.tsx", "StringLiteral", "RuntimeError", 162, status_reason=reason),
                   model.new_mutant("185", "a/B.tsx", "BlockStatement", "CompileError", 170),
                   model.new_mutant("1", "a/B.tsx", "StringLiteral", "Killed", 5)]
        lines = error_lines(mutants)
        self.assertEqual(lines[0], "a/B.tsx: 2 with an error")
        self.assertIn("      Error: Cannot convert object to primitive value", lines)
        self.assertIn("      (the tool gave no reason)", lines)
        self.assertTrue(any("more line(s)" in l for l in lines))
        self.assertEqual(error_lines(mutants, "zzz"), ["no mutant ended with an error in files matching 'zzz'"])
        out, _ = summary_lines(report(mutation={"mutants": mutants}))
        self.assertTrue(any("2 not measured (the tool's errors: progon show demo-unit-1 --errors)" in l or
                            "2 not measured (the tool's errors: progon show <run> --errors)" in l for l in out))

    def test_mutants_whose_tests_died_are_listed_with_their_reason(self):
        mutants = [model.new_mutant("m", "a.py", "X", "Pending", 3, pending_reason="memory"),
                   model.new_mutant("s", "a.py", "X", "Pending", 4, pending_reason="signal"),
                   model.new_mutant("n", "a.py", "X", "Pending", 5, pending_reason="not reached"),
                   model.new_mutant("l", "a.py", "X", "Pending", 6, pending_reason="result lost")]
        self.assertEqual([m["id"] for m in summary.errors_of(mutants)], ["m", "s"])
        lines = error_lines(mutants)
        self.assertTrue(any("memory" in l and "mutant m" in l for l in lines))
        self.assertTrue(any("signal" in l and "mutant s" in l for l in lines))
        self.assertFalse(any("mutant n" in l or "mutant l" in l for l in lines))


def skipped(name, suite, message=None):
    return model.new_test(name, model.SKIPPED, [suite], message=message)


class SkippedLinesTest(unittest.TestCase):
    def test_one_line_per_test_grouped_by_suite_with_the_first_line_of_the_reason(self):
        tests = passing(1) + [
            skipped("TestMeasure", "cmd/api", "measure_test.go:84: set MEASURE=1 to run\nsecond line"),
            skipped("TestB", "pkg/b"),
            skipped("TestOther", "cmd/api", "x_test.go:3: later"),
        ]
        self.assertEqual(skipped_lines(report(tests)), [
            "3 skipped test(s) in 2 suite(s)",
            "cmd/api TestMeasure  measure_test.go:84: set MEASURE=1 to run",
            "cmd/api TestOther  x_test.go:3: later",
            "pkg/b TestB  no reason recorded",
        ])

    def test_container_of_skipped_subtests_is_not_listed(self):
        parent = model.new_test("TestParent", model.SKIPPED, ["p"], extra={"hasChildren": True})
        self.assertEqual(skipped_lines(report([parent, skipped("TestParent/a", "p", "s_test.go:6: no a")])),
                         ["1 skipped test(s) in 1 suite(s)", "p TestParent/a  s_test.go:6: no a"])

    def test_many_skips_are_grouped_by_reason_without_the_callers_line(self):
        tests = []
        for index in range(40):
            # A skipping helper with t.Helper reports a different caller line for each test.
            tests.append(skipped("TestDb%d" % index, "pkg/db" if index < 30 else "pkg/store",
                                 "db_test.go:%d: DATABASE_URL is not set" % (10 + index)))
        tests += [skipped("TestSlow%d" % i, "pkg/slow", "slow_test.go:5: slow") for i in range(3)]
        tests.append(skipped("TestJs", "src/a.test.js"))
        self.assertEqual(skipped_lines(report(tests)), [
            "44 skipped test(s) in 4 suite(s), 3 distinct reason(s); the tests of one suite: "
            "progon show demo-unit-1 --skipped <suite>",
            "DATABASE_URL is not set  \u00d740 (pkg/db 30, pkg/store 10)",
            "slow_test.go:5: slow  \u00d73 (pkg/slow 3)",
            "no reason recorded  \u00d71 (src/a.test.js 1)",
        ])

    def test_grouped_lines_are_bounded(self):
        tests = [skipped("T%d" % i, "s%d" % (i % 7), "reason %d" % (i // 2)) for i in range(200)]
        lines = skipped_lines(report(tests))
        self.assertEqual(len(lines), 32)
        self.assertEqual(lines[1], "reason 0  \u00d72 (s0 1, s1 1)")
        self.assertEqual(lines[-1], "... 70 more reason(s) of 140 test(s)")
        many = [skipped("T%d" % i, "s%02d" % i, "same") for i in range(40)]
        self.assertEqual(skipped_lines(report(many))[1],
                         "same  \u00d740 (s00 1, s01 1, s02 1, s03 1, s04 1, 35 more suite(s))")

    def test_suite_filter_lists_the_tests(self):
        tests = [skipped("TestDb%d" % i, "pkg/db", "db_test.go:%d: no db" % i) for i in range(40)]
        tests.append(skipped("TestX", "pkg/x", "x_test.go:1: no x"))
        lines = skipped_lines(report(tests), "db")
        self.assertEqual(lines[0], "40 skipped test(s) in 1 suite(s)")
        self.assertEqual(lines[1], "pkg/db TestDb0  db_test.go:0: no db")
        self.assertEqual(len(lines), 41)
        self.assertEqual(skipped_lines(report(tests), "nothing"), ["no skipped tests in suites matching 'nothing'"])
        self.assertEqual(skipped_lines(report(passing(2))), ["no skipped tests"])


def image_build(stage, logs=()):
    return model.new_image_build("ci", stage, [dict({"error": None}, **log) for log in logs])


class ImageBuildSummaryTest(unittest.TestCase):
    """The image stage in the summary: a line per folder of the chain, the block of a failed build."""

    def lines(self, stage, logs=(), stages=()):
        data = report(passing(1), stages=stages)
        data["meta"]["image_build"] = image_build(stage, logs)
        return summary_lines(data)[0]

    def test_each_folder_of_the_chain_has_its_own_line(self):
        stage = {"state": "succeeded", "seconds": 700, "images": [
            {"folder": "base", "key": "a" * 64, "result": "built", "seconds": 600, "registry_checked": True},
            {"folder": "tools", "key": "b" * 64, "result": "waited", "seconds": 42, "registry_checked": True},
            {"folder": "ci", "key": "c" * 64, "result": "present", "seconds": 0, "registry_checked": False}]}
        lines = [l for l in self.lines(stage) if l.startswith("image ")]
        self.assertEqual(lines, ["image base: built aaaaaaaaaaaa in 600s", "image tools: waited bbbbbbbbbbbb 42s",
                                 "image ci: present cccccccccccc, registry not checked"])

    def test_a_missing_or_unrecognized_folder_result_is_unknown(self):
        stage = {"state": "succeeded", "images": [
            {"folder": "base", "key": "a" * 64},
            {"folder": "ci", "key": "c" * 64, "result": "other"}]}
        lines = [line for line in self.lines(stage) if line.startswith("image ")]
        self.assertEqual(lines, ["image base: unknown aaaaaaaaaaaa", "image ci: unknown cccccccccccc"])

    def test_a_failed_build_names_the_folder_the_step_and_at_most_20_lines_of_its_output(self):
        stage = {"state": "failed", "error": {"code": "image_build_failed", "message": "step 3 exited 1",
                                              "details": {"folder": "base", "step": 3,
                                                          "tail": ["line %d " % n + "x" * 300 for n in range(25)]}}}
        lines = self.lines(stage, [{"folder": "base", "size": 9, "kept": 9, "complete": True}],
                          stages=[model.new_stage("image", "fail", "image_build_failed: step 3 exited 1")])
        self.assertIn("image base: image_build_failed at step 3, the last lines of its build:", lines)
        tail = [l for l in lines if l.startswith("  | ")]
        self.assertEqual(len(tail), 20)
        self.assertTrue(tail[0].startswith("  | line 5 "))
        self.assertTrue(all(len(l) <= 200 + 4 for l in tail))
        self.assertIn("build log: progon show demo-unit-1 --build-log", lines)

    def test_a_log_that_did_not_arrive_whole_is_said(self):
        stage = {"state": "failed",
                 "error": {"code": "image_build_timeout", "details": {"folder": "ci", "mode": "wait"}}}
        lines = self.lines(stage, [{"folder": "ci", "size": 100, "kept": 40, "complete": True}])
        self.assertIn("image ci: the full build log did not arrive (40 of 100 bytes kept)", lines)

    def test_a_failure_that_names_no_folder_names_the_final_one(self):
        stage = {"state": "failed", "error": {"code": "docker_error", "message": "x", "details": {}}}
        failure = [l for l in self.lines(stage) if l.startswith("image ")]
        self.assertEqual(failure, ["image ci: docker_error"])

    def test_a_cancelled_stage_says_so_and_no_other_failure_does(self):
        """`image <folder>: image_grant_closed (the run was cancelled)` only for a closed grant whose stage was
        cancelled: not for a grant closed otherwise, nor for another code whose message speaks of a cancel."""
        for code, message, line in (
                ("image_grant_closed", "the image stage was cancelled",
                 "image base: image_grant_closed (the run was cancelled)"),
                ("image_grant_closed", "the grant was released", "image base: image_grant_closed"),
                ("image_build_failed", "step cancelled", "image base: image_build_failed")):
            with self.subTest(code=code, message=message):
                stage = {"state": "failed", "error": {"code": code, "message": message, "details": {"folder": "base"}}}
                self.assertEqual([l for l in self.lines(stage) if l.startswith("image ")], [line])

    def test_a_run_without_the_stage_has_none_of_these_lines(self):
        self.assertFalse([l for l in summary_lines(report(passing(1)))[0] if l.startswith(("image ", "build log"))])


if __name__ == "__main__":
    unittest.main()
