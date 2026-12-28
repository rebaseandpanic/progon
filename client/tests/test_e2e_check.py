"""scripts/e2e_check.py, the acceptance set's checker: how a finished run is compared with its expectation row, and
that the set refuses to run when it is not whole. The runs themselves are the e2e kind (e2e/README.md).

The references are the rules of the expectation format (the module's docstring and e2e/README.md), the counting rule
of client/docs/model.md and the report formats of the tools; the reports here are written as those describe them.
"""

import contextlib
import email.message
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

CHECKOUT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHECKOUT / "scripts"))

import e2e_check as check  # noqa: E402
from progon import model, orchestrate, server, store  # noqa: E402
from progon import profile as check_profile  # noqa: E402
from progon import images as check_images  # noqa: E402
from progon.summary import image_failure_lines, mutation_line, partial_line  # noqa: E402

SUMMARY = "progon demo unit: %s (vm1, 3s)\n"


def report(tests=(), stages=(), mutants=None, project="demo", kind="unit", vm="vm1", run_id="r1", adapter="go",
           selection="./...", head="abc", cleanup="released"):
    data = model.new_report({"run_id": run_id, "project": project, "kind": kind, "vm": vm, "adapter": adapter,
                             "selection": selection, "grant_id": "g", "cleanup": cleanup,
                             "snapshot": {"repositories": [{"path": ".", "dest": ".", "head": head}]}})
    data["results"]["tests"] = list(tests)
    data["stages"] = list(stages) or [{"name": "test", "status": "ok"}]
    if mutants is not None:
        data["mutation"] = {"tool": "t", "mutants": list(mutants)}
    return data


def test(name, status, suite=("s",), **fields):
    return model.new_test(name, status, list(suite), **fields)


test.__test__ = False  # a helper: pytest (mutmut's runner) would collect it as a test


def mutant(status, line, file="calc/calc.go", ident=None, column=1):
    return {"id": ident or "%s:%d:%s" % (file, line, status), "file": file, "mutatorName": "m", "status": status,
            "location": {"start": {"line": line, "column": column}}}


def mutation_summary(mutants):
    """The summary progon writes for these mutants: the score line, or for data that is not complete (a Pending
    mutant) the partial line."""
    mutation = {"tool": "t", "mutants": list(mutants)}
    line = (mutation_line(mutants) if model.completeness(mutation) == model.COMPLETE
            else partial_line(mutation, "r1"))
    return "progon demo mutation: GREEN (vm1, 3s)\n%s\n" % line


def row(**fields):
    base = {"kind": "unit", "verdict": "FAILED", "exit": 1, "versions": ["go"]}
    base.update(fields)
    return base


MIXED = [test("TestOk", model.PASSED), test("TestBad", model.FAILED, filePath="pkg/a_test.go", line=12,
                                                message="a_test.go:12: got 4, want 5\nmore"),
         test("TestSkip", model.SKIPPED, message="not today")]
MIXED_SUMMARY = ("progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 1 passed, 1 failed, 1 skipped in 1 suite(s)\n"
                 "FAIL s TestBad at pkg/a_test.go:12: got 4, want 5\n")


def compare(expected, data, exit_code=1, summary=MIXED_SUMMARY, versions=("go 1.27.4",)):
    return check.compare(expected, data, exit_code, summary, list(versions))


class CountingTest(unittest.TestCase):
    def test_only_leaves_count_and_a_parent_that_failed_alone_keeps_its_failure(self):
        parent = test("TestSub", model.FAILED, extra={"hasChildren": True, "descendantFailed": True})
        leaves = [test("TestSub/a", model.PASSED, extra={"parent": "TestSub"}),
                  test("TestSub/b", model.FAILED, extra={"parent": "TestSub"})]
        alone = test("TestMain", model.FAILED, extra={"hasChildren": True, "descendantFailed": False})
        child = test("TestMain/x", model.PASSED, extra={"parent": "TestMain"})
        passed_parent = test("TestP", model.PASSED, extra={"hasChildren": True, "descendantFailed": False})
        skipped_children = [test("TestP/a", model.SKIPPED), test("TestP/b", model.SKIPPED)]
        self.assertEqual(check.counts(report([parent, *leaves, alone, child, passed_parent, *skipped_children])),
                         {model.PASSED: 2, model.FAILED: 2, model.SKIPPED: 2})


class CompareTest(unittest.TestCase):
    def test_a_run_that_matches_has_no_mismatch(self):
        expected = row(passed=1, failed=1, skipped=1,
                       failure=[{"name": "TestBad", "file": "pkg/a_test.go", "line": 12, "message": "want 5"}],
                       skip=[{"name": "TestSkip", "reason": "not today"}])
        self.assertEqual(compare(expected, report(MIXED)), [])

    def test_each_field_gives_its_own_mismatch(self):
        cases = {  # field changed in the expectation: the start of the mismatch it must give
            "verdict": (row(verdict="GREEN"), "verdict:"),
            "exit": (row(exit=0), "exit:"),
            "passed": (row(passed=2), "passed:"),
            "failed": (row(failed=0), "failed:"),
            "skipped": (row(skipped=0), "skipped:"),
            "min_passed": (row(min_passed=5), "passed: expected at least"),
            "file": (row(failure=[{"name": "TestBad", "file": "b_test.go"}]), "failure TestBad: file"),
            "line": (row(failure=[{"name": "TestBad", "line": 13}]), "failure TestBad: line"),
            "message": (row(failure=[{"name": "TestBad", "message": "want 6"}]), "failure TestBad: first message"),
            "skip reason": (row(skip=[{"name": "TestSkip", "reason": "some day"}]), "skip TestSkip: reason"),
            "skip missing": (row(skip=[{"name": "TestOk"}]), "skip TestOk: not among"),
            "versions": (row(versions=["go", "gomutants"]), "versions:"),
            "failed stages": (row(failed_stages=["test"]), "failed stages:"),
            "suite minimum": (row(suite_min_passed={"s": 2}), "suite s: expected at least 2"),
            "test status": (row(test=[{"name": "TestOk", "status": "failed"}]), "test TestOk: status"),
            "test attempts": (row(test=[{"name": "TestBad", "status": "failed", "attempts": 2}]),
                              "test TestBad: attempts"),
            "test flaky": (row(test=[{"name": "TestOk", "status": "passed", "flaky": True}]), "test TestOk: flaky"),
            "test missing": (row(test=[{"name": "TestGone", "status": "passed"}]), "test TestGone: expected one"),
        }
        for field, (expected, start) in cases.items():
            with self.subTest(field=field):
                problems = compare(expected, report(MIXED))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(start), problems)

    def test_a_retried_test_and_a_suites_minimum_as_the_report_has_them(self):
        tests = [test("TestFlaky", model.PASSED, extra={"attempts": 2, "flaky": True}),
                 test("TestAlways", model.FAILED, extra={"attempts": 2}), test("TestOther", model.PASSED, suite=("t",))]
        expected = row(test=[{"name": "TestFlaky", "status": "passed", "attempts": 2, "flaky": True},
                             {"name": "TestAlways", "suite": "s", "status": "failed", "attempts": 2, "flaky": False}],
                       suite_min_passed={"s": 1, "t": 1})
        problems = compare(expected, report(tests), summary="progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 2 "
                           "passed, 1 failed in 2 suite(s)\nFAIL s TestAlways\n")
        self.assertEqual([p for p in problems if p.startswith(("test ", "suite "))], [])

    def test_the_verdict_is_read_whole_before_the_selection(self):
        for summary, label in (("progon d k: NOT GREEN (no test executed) (pkg/a.py, vm1, 3s)", "NOT GREEN (no test executed)"),
                               ("progon d k: GREEN (--since HEAD: 1 range(s) in 1 file(s), vm1, 2s)", "GREEN"),
                               ("progon d k: FAILED (vm2, 70s)", "FAILED")):
            with self.subTest(summary=summary):
                self.assertEqual(check.summary_label(summary), label)

    def test_a_file_is_compared_by_whole_path_components(self):
        cases = (("src/math.test.js", "src/math.test.js", True), ("src/math.test.js", "other_src/math.test.js", False),
                 ("math.test.js", "src/math.test.js", True), ("NUnitSample.Tests/C.cs", "MsTestSample.Tests/C.cs", False))
        for wanted, found, same in cases:
            with self.subTest(wanted=wanted, found=found):
                self.assertEqual(check.same_path(wanted, found), same)

    def test_a_failures_file_is_the_path_from_the_repository_root_exactly(self):
        for found in ("/work/repo/sample/sample_test.go", "sample_test.go", "other/sample/sample_test.go"):
            with self.subTest(found=found):
                problems = compare(row(failed=1, failure=[{"name": "TestBad", "file": "sample/sample_test.go"}]),
                                   report([test("TestBad", model.FAILED, filePath=found, line=12)]))
                self.assertIn("failure TestBad: file expected sample/sample_test.go, got %s" % found, problems)
        self.assertNotIn("failure TestBad: file", " ".join(compare(
            row(failed=1, failure=[{"name": "TestBad", "file": "sample/sample_test.go"}]),
            report([test("TestBad", model.FAILED, filePath="sample/sample_test.go", line=12)]))))

    def test_the_message_is_looked_for_on_its_first_line_only(self):
        expected = row(failure=[{"name": "TestBad", "message": "more"}])  # on the second line only
        self.assertTrue(compare(expected, report(MIXED))[0].startswith("failure TestBad: first message"))

    def test_each_expected_failure_takes_a_failed_test_of_its_own(self):
        theories = [test("DivideTheory(4, 2, 3)", model.FAILED), test("DivideTheory(9, 0, 1)", model.FAILED)]
        one = compare(row(failure=[{"name": "DivideTheory*"}]), report(theories), summary="")
        self.assertEqual(one[-1], "failures not expected: DivideTheory(9, 0, 1) (s)")
        two = compare(row(failure=[{"name": "DivideTheory*"}, {"name": "DivideTheory*"}]), report(theories[:1]),
                      summary="")
        self.assertIn("failure DivideTheory*: not among the failed tests", two)
        twins = [test("TestBad", model.FAILED, suite=("a",)), test("TestBad", model.FAILED, suite=("b",))]
        self.assertIn("failures not expected: TestBad (b)",
                      compare(row(failure=[{"name": "TestBad", "suite": "a"}]), report(twins), summary=""))

    def test_a_detail_is_anywhere_in_the_message(self):
        self.assertEqual(compare(row(failure=[{"name": "TestBad", "detail": "more"}]), report(MIXED)), [])
        self.assertTrue(compare(row(failure=[{"name": "TestBad", "detail": "less"}]), report(MIXED))[0]
                        .startswith("failure TestBad: message expected to contain"))

    def test_a_number_in_a_name_pattern_is_a_whole_number(self):
        fourteen = test("DivideTheory(a: 14, b: 2, expected: 3)", model.FAILED)
        four = test("DivideTheory(a: 4, b: 2, expected: 3)", model.FAILED)
        self.assertFalse(check._matches(fourteen, {"name": "DivideTheory*4*2*3*"}))
        self.assertTrue(check._matches(four, {"name": "DivideTheory*4*2*3*"}))
        for other in ("a: -4, b: 2, expected: 3", "a: 40, b: 2, expected: 3", "a: 4, b: 20, expected: 3",
                      "a: 4, b: 2, expected: 30", "a: 4.5, b: 2, expected: 3", "a: 4, b: -2, expected: 3"):
            with self.subTest(other=other):
                self.assertFalse(check._matches(test("DivideTheory(%s)" % other, model.FAILED),
                                                {"name": "DivideTheory*4*2*3*"}))

    def test_a_marker_is_not_part_of_another_failures_message(self):
        theory = test("DivideTheory(4, 2, 3)", model.FAILED, message="System.DivideByZeroException : e2e-divide-by-zero")
        problems = compare(row(failure=[{"name": "DivideTheory*4*2*3*", "message": "e2e-theory"}]), report([theory]),
                           summary="")
        self.assertTrue(any(p.startswith("failure DivideTheory*4*2*3*: first message line") for p in problems), problems)

    def test_a_name_pattern_holds_the_values_of_the_case(self):
        cases = [test("DivideTheory(a: 6, b: 2, expected: 3)", model.FAILED), test("DivideTheory(4,2,3)", model.FAILED)]
        pairs, left = check._assign([{"name": "DivideTheory*4*2*3*"}], cases)
        self.assertEqual((pairs[0][1]["name"], [t["name"] for t in left]),
                         ("DivideTheory(4,2,3)", ["DivideTheory(a: 6, b: 2, expected: 3)"]))
        self.assertTrue(check._matches(test("test_x[1-2]", model.FAILED), {"name": "test_x[1-2]*"}))

    def test_each_reason_pattern_is_found_in_one_failed_stage_whatever_the_prose_between_them(self):
        patterns = [r"\bimage_unusable\b", r"\bimage_unusable \([^)]*\bsh\b", r'"Building the runner image"']
        expected = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[],
                       stage_reason_patterns=patterns)

        def refused(message):  # the image stage's reason as the client makes it of the server's refusal at start
            return orchestrate._server_error("image", server.ServerError("vm1", "start", "image_unusable", message))

        def run(*reasons):
            stages = [{"name": "image", "status": "fail", "reason": reason} for reason in reasons]
            found = compare(expected, report([], stages=stages), exit_code=2, versions=(),
                            summary="progon demo unit: INFRASTRUCTURE FAILURE (vm1, 3s)\n")
            return [p for p in found if p.startswith("stage reason")]
        named = refused("the project image has no sh to run the run's commands")["reason"]
        cases = {
            "the refusal of an image without sh": ((named,), []),
            "other words around the same code, name and hint": (
                (refused("sh is missing from the image; the runner's commands need it")["reason"],), []),
            "another tool named, sh only in the hint": (
                (refused("the project image has no env to run the run's commands")["reason"],),
                ["stage reason: no failed stage matches %r" % patterns[1]]),
            "no hint": (
                ("vm1 start: image_unusable (the project image has no sh to run the run's commands)",),
                ["stage reason: no failed stage matches %r" % patterns[2]]),
            "the code and the hint in two stages": (
                ("vm1 start: image_unusable (no sh)", named.partition("; ")[2]),
                ["stage reason: no one failed stage matches all of %s" % ", ".join(map(repr, patterns))]),
        }
        for case, (reasons, problems) in cases.items():
            with self.subTest(case):
                self.assertEqual(run(*reasons), problems)

    def test_expected_failed_stages_are_exactly_those_and_their_reason_is_the_one_meant(self):
        expected = {"kind": "broken", "verdict": "INFRASTRUCTURE FAILURE", "exit": 2, "failed_stages": ["preparation"],
                    "stage_reason": "failing on purpose", "passed": 0}
        summary = "progon demo unit: INFRASTRUCTURE FAILURE (vm1, 3s)\n"

        def run(stages):
            return compare(expected, report([], stages=stages), exit_code=2, summary=summary, versions=())

        meant = {"name": "preparation", "status": "fail", "reason": "exit 3: failing on purpose"}
        self.assertEqual(run([meant]), [])
        other = {"name": "preparation", "status": "fail", "reason": "exit 1: pip: network unreachable"}
        self.assertEqual([p.split(":")[0] for p in run([other])], ["stage reason"])
        late = {"name": "release", "status": "fail", "reason": "x"}
        self.assertEqual([p.split(":")[0] for p in run([meant, late])], ["failed stages"])
        # the stages that must have ended so, or never started
        staged = dict(expected, stages={"preparation": "fail", "test": "absent"})
        self.assertEqual(compare(staged, report([], stages=[meant]), exit_code=2, summary=summary, versions=()), [])
        tested = compare(staged, report([], stages=[meant, {"name": "test", "status": "ok"}]), exit_code=2,
                         summary=summary, versions=())
        self.assertEqual(tested, ["stage test: expected absent, got ok"])
        for stage in ("collection", "release"):  # an ordinary row: any failed stage, the tests green or not
            with self.subTest(stage=stage):
                green = report([test("TestOk", model.PASSED)], stages=[{"name": "test", "status": "ok"},
                                                                       {"name": stage, "status": "fail"}])
                problems = compare(row(verdict="GREEN", exit=0, passed=1), green, exit_code=0,
                                   summary="progon demo unit: GREEN (vm1, 3s)\ntotal: 1 passed, 0 failed in 1 suite(s)\n")
                self.assertEqual(problems, ["failed stages: expected none, got %s" % stage])

    def test_a_fail_line_keeps_a_place_of_another_file_of_the_same_name(self):
        # the report's place pkg/a_test.go:12; the message's vendor/other/a_test.go:12:8 is another file's
        data = report([test("TestD", model.FAILED, filePath="pkg/a_test.go", line=12,
                            message="vendor/other/a_test.go:12:8: boom"),
                       test("spaced", model.FAILED, filePath="t/with space.test.js", line=5,
                            message="/work/repo/t/with space.test.js:5:3: boom")])
        head = "progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 0 passed, 2 failed in 1 suite(s)\n"
        kept = ("FAIL s TestD at pkg/a_test.go:12: vendor/other/a_test.go:12:8: boom\n"
                "FAIL s spaced at t/with space.test.js:5:3: boom\n")
        self.assertEqual(compare(row(passed=0, failed=2), data, summary=head + kept), [])
        moved = ("FAIL s TestD at pkg/a_test.go:12:8: boom\n"
                 "FAIL s spaced at t/with space.test.js:5:3: boom\n")
        self.assertEqual([p.split(":")[0] for p in compare(row(passed=0, failed=2), data, summary=head + moved)],
                         ["summary FAIL lines differ from the report's failures"])

    def test_an_absolute_place_of_another_root_is_kept_in_the_fail_line(self):
        data = report([test("TestV", model.FAILED, filePath="app/check.go", line=42,
                            message="/work/repo/vendor/app/check.go:42:7: boom")])
        head = "progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 0 passed, 1 failed in 1 suite(s)\n"
        kept = "FAIL s TestV at app/check.go:42: /work/repo/vendor/app/check.go:42:7: boom\n"
        self.assertEqual(compare(row(passed=0, failed=1), data, summary=head + kept), [])
        moved = "FAIL s TestV at app/check.go:42:7: boom\n"
        self.assertEqual([p.split(":")[0] for p in compare(row(passed=0, failed=1), data, summary=head + moved)],
                         ["summary FAIL lines differ from the report's failures"])

    def test_the_failed_subtests_of_one_test_are_one_fail_line(self):
        # client/docs/model.md, "Tests": the failed subtests of a test, one line at the place of the first; a test
        # without subtests alone
        for field, parent, names in (("subtestOf", "T.test_x", "T.test_x (i=%d)"),
                                     ("parentTest", "checkout", "checkout > step %d")):  # Python, Node
            with self.subTest(field):
                subtests = [test(names % i, model.FAILED, filePath="t.py", line=7, message="AssertionError: %d" % i,
                                 extra={field: parent}) for i in range(3)]
                data = report(subtests + [test("T.test_y", model.FAILED, message="boom")])
                head = "progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 0 passed, 4 failed in 1 suite(s)\n"
                grouped = ("FAIL s %s: 3 subtests failed, first: %s at t.py:7: AssertionError: 0\n"
                           "FAIL s T.test_y: boom\n" % (parent, names % 0))
                self.assertEqual(compare(row(passed=0, failed=4), data, summary=head + grouped), [])
                one_each = "".join("FAIL s %s at t.py:7: AssertionError: %d\n" % (names % i, i) for i in range(3))
                self.assertEqual([p.split(":")[0] for p in compare(row(passed=0, failed=4), data,
                                                                   summary=head + one_each + "FAIL s T.test_y: boom\n")],
                                 ["summary FAIL lines differ from the report's failures"])

    def test_node_subtests_are_grouped_by_their_test_s_id_not_its_name(self):
        # two tests named "twice", each with a failed subtest: two lines; two failed subtests of one: one line
        subtests = [test("twice > step", model.FAILED, filePath="t.js", line=line, message="boom %d" % line,
                         extra={"parentTest": "twice", "parentTestId": ident})
                    for line, ident in ((3, "1"), (9, "4"), (10, "4"))]
        data = report(subtests)
        head = "progon demo unit: FAILED (./..., vm1, 3s)\ntotal: 0 passed, 3 failed in 1 suite(s)\n"
        apart = ("FAIL s twice > step at t.js:3: boom 3\n"
                 "FAIL s twice: 2 subtests failed, first: twice > step at t.js:9: boom 9\n")
        self.assertEqual(compare(row(passed=0, failed=3), data, summary=head + apart), [])
        merged = "FAIL s twice: 3 subtests failed, first: twice > step at t.js:3: boom 3\n"
        self.assertEqual([p.split(":")[0] for p in compare(row(passed=0, failed=3), data, summary=head + merged)],
                         ["summary FAIL lines differ from the report's failures"])

    def test_what_the_summary_shows_agrees_with_the_report(self):
        expected = row(passed=1, failed=1, skipped=1, failure=[{"name": "TestBad"}])
        wrong_total = MIXED_SUMMARY.replace("total: 1 passed, 1 failed, 1 skipped", "total: 2 passed, 1 failed, 0 skipped")
        self.assertEqual([p.split(":")[0] for p in compare(expected, report(MIXED), summary=wrong_total)],
                         ["summary total"])
        no_fail_line = "\n".join(l for l in MIXED_SUMMARY.splitlines() if not l.startswith("FAIL"))
        self.assertEqual([p.split(":")[0] for p in compare(expected, report(MIXED), summary=no_fail_line)],
                         ["summary FAIL lines differ from the report's failures"])
        no_total = "\n".join(l for l in MIXED_SUMMARY.splitlines() if not l.startswith("total:"))
        self.assertEqual([p.split(":")[0] for p in compare(expected, report(MIXED), summary=no_total)], ["summary"])
        # the name only in another line's message, the first line of the message lost, or the place the report has
        # not said: not the failure's line
        for shown in ("FAIL s TestOther: TestBad failed before", "FAIL s TestBad",
                      "FAIL s TestBad: a_test.go:12: got 4, want 5"):
            with self.subTest(shown=shown):
                summary = MIXED_SUMMARY.replace("FAIL s TestBad at pkg/a_test.go:12: got 4, want 5", shown)
                self.assertEqual([p.split(":")[0] for p in compare(expected, report(MIXED), summary=summary)],
                                 ["summary FAIL lines differ from the report's failures"])
        # an external row bounds its passed tests only: its total line is still the report's
        bounded = row(min_passed=1)
        self.assertEqual([p.split(":")[0] for p in compare(bounded, report(MIXED), summary=MIXED_SUMMARY.replace(
            "total: 1 passed", "total: 9 passed"))], ["summary total"])
        mutants = [mutant("Killed", 5), mutant("Survived", 16)]
        line = "progon demo mutation: GREEN (vm1, 3s)\nmutation: score 50.0%, 1 killed, 2 survived, 0 timeout\n"
        problems = compare(row(verdict="GREEN", exit=0), report(mutants=mutants), exit_code=0, summary=line)
        self.assertEqual([p.split(":")[0] for p in problems], ["summary mutation"])
        head = "progon demo mutation: GREEN (vm1, 3s)\n"
        right = "mutation: score 50.0%, 1 killed, 1 survived, 0 timeout, 0 no coverage"  # as model.md defines it
        not_run = "mutation: not run, tests failed in the tool's initial test run"
        for case, summary in (("no line", head),
                               ("not run, while mutants were measured", head + not_run + "\n"),
                               ("another score", head + right.replace("50.0%", "75.0%") + "\n"),
                               ("the counts swapped", head + right.replace("1 killed, 1 survived", "1 survived, 1 killed") + "\n"),
                               ("another count", head + right.replace("1 killed", "2 killed") + "\n"),
                               ("the line twice", head + (right + "\n") * 2)):
            with self.subTest(case):
                problems = compare(row(verdict="GREEN", exit=0), report(mutants=mutants), exit_code=0, summary=summary)
                self.assertEqual([p.split(":")[0] for p in problems], ["summary mutation"])
        self.assertEqual(compare(row(verdict="GREEN", exit=0), report(mutants=mutants), exit_code=0,
                                 summary=head + right + "\n"), [])
        # the tool's initial test run failed: "not run" when nothing was measured, also with no mutation section;
        # the counts when mutants were measured all the same
        initial = test("(initial test run)", model.FAILED, rawStatus="initial-run", message="tests failed")
        fail_line = "FAIL s (initial test run): tests failed\n"
        for case, mutation, summary, ok in (
                ("not run, no section", None, head + fail_line + not_run + "\n", True),
                ("no line, no section", None, head + fail_line, False),
                ("counts, no section", None, head + fail_line + right + "\n", False),
                ("measured", mutants, head + fail_line + right + "\n", True),
                ("not run, while measured", mutants, head + fail_line + not_run + "\n", False)):
            with self.subTest(case):
                data = report([initial], mutants=mutation)
                problems = [p for p in compare(row(verdict="GREEN", exit=0), data, exit_code=0, summary=summary)
                            if p.startswith("summary mutation")]
                self.assertEqual(problems == [], ok, problems)

    def test_no_report_is_a_mismatch(self):
        self.assertEqual(check.compare(row(), None, None, "", []), ["no report: the run left no report.json (exit None)"])

    def test_the_baseline_a_row_wants(self):
        data = report(MIXED)
        wanted = row(baseline={"holds": True, "failed_without": 2, "fail_to_pass": ["s TestOk"]})
        self.assertEqual(compare(wanted, data)[-1:], ["baseline: the report has none"])
        data["baseline"] = {"holds": True, "line": "baseline: holds", "fail_to_pass": ["s TestOk"],
                            "without": {"passed": 0, "failed": 2, "skipped": 0}}
        self.assertNotIn("baseline", " ".join(compare(wanted, data)))
        data["baseline"] = {"holds": False, "line": "baseline: DOES NOT HOLD", "fail_to_pass": [],
                            "without": {"passed": 0, "failed": 1, "skipped": 0}}
        self.assertEqual([p for p in compare(wanted, data) if p.startswith("baseline")], [
            "baseline: expected holds = True, got False (baseline: DOES NOT HOLD)",
            "baseline: fail_to_pass expected ['s TestOk'], got []",
            "baseline: expected 2 failed without the patch, got 1"])

    def test_a_pinned_version_exactly_and_no_pre_release_where_stable_is_wanted(self):
        found = ["java 25.0.5.1", "gradle 9.7.1", "junit-jupiter 6.2.0-M1"]
        self.assertEqual(compare(row(versions=["java", "gradle 9.7.1"]), report(MIXED), versions=found), [])
        self.assertEqual(compare(row(versions=["gradle 9.9.2"]), report(MIXED), versions=found),
                         ["versions: the run printed no version of gradle 9.9.2"])
        self.assertEqual(compare(row(versions=["java"], stable=True), report(MIXED), versions=found),
                         ["versions: junit-jupiter 6.2.0-M1 is a pre-release"])
        for version in ("6.1.3", "2.5-groovy-6.0", "25.0.5.1", "v26.13.1"):
            with self.subTest(version=version):
                self.assertEqual(check._pre_releases(["t " + version]), [])
        for version in ("6.2.0-M1", "1.0.0-RC2", "5.0-rc", "9.1.0-beta.2", "26-ea", "1.0-SNAPSHOT", "2.0.0-alpha1"):
            with self.subTest(version=version):
                self.assertEqual(len(check._pre_releases(["t " + version])), 1)

    def test_lines_the_test_console_must_hold(self):
        results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, results)
        (results / "jvm").mkdir()
        (results / "jvm" / "stream.log").write_text("progon: build tool ./gradlew\nBUILD FAILED\n")
        (results / "progon").mkdir()
        (results / "progon" / "preparation.log").write_text("progon: build tool gradle\n")
        self.assertEqual(check.compare_console(row(console=["progon: build tool ./gradlew"]), results), [])
        self.assertEqual(check.compare_console(row(console=["progon: build tool gradle"]), results),
                         ["console: no line 'progon: build tool gradle' in the test console"])

    def test_a_version_is_a_number_printed_for_the_tool(self):
        expected = row(versions=["node", "stryker", "vitest"])
        self.assertTrue(check._has_version("go", ["go go1.27.4"]) and check._has_version("dash", ["dash 0.5.12-2"]))
        cases = {"all": (["node v22.1.0", "stryker 9.1.0", "vitest 3.2.1"], []),
                 "one missing": (["node v22.1.0", "stryker 9.1.0"], ["vitest"]),
                 "an empty version": (["node v22.1.0", "stryker", "vitest 3.2.1"], ["stryker"]),
                 "a diagnostic, not a version": (["node v22.1.0", "stryker command not found", "vitest 3.2.1"],
                                                 ["stryker"]),
                 "a diagnostic that holds a number": (["node supported from 24.0", "stryker 9.1.0",
                                                       "vitest error loading 5.1.2"], ["node", "vitest"]),
                 "versions as tools print them": (["node v22.1.0", "stryker 9.1.0-beta.2", "vitest 3.2.1+abc"], []),
                 "none": ([], ["node", "stryker", "vitest"])}
        for case, (found, missing) in cases.items():
            with self.subTest(case):
                problems = compare(expected, report(MIXED), versions=found)
                self.assertEqual(problems, ["versions: the run printed no version of %s" % t for t in missing])


class MutantsTest(unittest.TestCase):
    MUTANTS = [mutant("Killed", 5), mutant("Survived", 16), mutant("Survived", 19), mutant("Timeout", 8)]
    SUMMARY = "progon demo mutation: GREEN (vm1, 3s)\n"

    def expected(self, **fields):
        base = row(verdict="GREEN", exit=0, statuses={"Killed": {"min": 1}, "Survived": {"min": 1},
                                                        "CompileError": {"max": 0}})
        base.update(fields)
        return base

    def problems(self, expected, mutants=None):
        mutants = self.MUTANTS if mutants is None else mutants
        return compare(expected, report(mutants=mutants), exit_code=0, summary=mutation_summary(mutants))

    def test_a_run_as_designed_matches(self):
        expected = self.expected(killed_lines=["calc.go:5"], timeout_lines=["calc.go:8"], survived_lines=["calc.go:16"],
                                 survived_allowed=["calc.go:16", "calc.go:19"], absent_lines=["calc.go:27"],
                                 absent_files=["calc/other.go"])
        self.assertEqual(self.problems(expected), [])

    def test_each_mutant_rule_gives_its_mismatch(self):
        cases = {
            "a status below its minimum": (self.expected(statuses={"Killed": {"min": 3}}), [],
                                           "mutants Killed: expected at least 3"),
            "an error status": (self.expected(), [mutant("CompileError", 9)], "mutants CompileError: expected at most 0"),
            "a required kill missing": (self.expected(killed_lines=["calc.go:16"]), [], "killed_lines: no Killed"),
            "a timeout is not a kill": (self.expected(killed_lines=["calc.go:8"]), [], "killed_lines: no Killed"),
            "a required timeout missing": (self.expected(timeout_lines=["calc.go:5"]), [], "timeout_lines: no Timeout"),
            "a required survivor missing": (self.expected(survived_lines=["calc.go:5"]), [],
                                            "survived_lines: no Survived"),
            "an undetected mutant where the tests should kill": (self.expected(survived_allowed=["calc.go:16"]), [],
                                                                 "survived_allowed: undetected"),
            "not covered where the tests should kill": (self.expected(survived_allowed=["calc.go:16", "calc.go:19"]),
                                                        [mutant("NoCoverage", 22)], "survived_allowed: undetected"),
            "a mutant outside the selection": (self.expected(absent_lines=["calc.go:8"]), [], "absent_lines: a mutant"),
            "a mutant in a file outside the selection": (self.expected(absent_files=["other.go"]),
                                                         [mutant("Killed", 3, file="calc/other.go")],
                                                         "absent_files: a mutant"),
        }
        for case, (expected, more, start) in cases.items():
            with self.subTest(case):
                problems = self.problems(expected, self.MUTANTS + more)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(start), problems)

    def test_every_mutant_that_ran_is_in_the_rows_scope(self):
        self.assertEqual(self.problems(self.expected(scope=["calc/calc.go:5-19"])), [])
        self.assertEqual(self.problems(self.expected(scope=["calc/calc.go"])), [])
        outside = self.problems(self.expected(scope=["calc/calc.go:5-16"]))
        self.assertEqual(outside, ["scope: mutants outside calc/calc.go:5-16: calc/calc.go:19 Survived"])
        # one the tool left out is not one that ran
        left_out = self.MUTANTS + [mutant("Ignored", 1), mutant("Pending", 2)]
        self.assertEqual(self.problems(self.expected(scope=["calc/calc.go:5-19"]), left_out), [])
        named = [mutant("Killed", 0, file="m.py", ident="m.x_a__mutmut_1"),
                 mutant("Survived", 4, file="m.py", ident="m.x_b__mutmut_1")]
        self.assertEqual(self.problems(self.expected(scope_names=["m.x_a__mutmut_*"]), named),
                         ["scope: mutants outside m.x_a__mutmut_*: m.x_b__mutmut_1 Survived"])

    def test_a_mutant_the_tool_left_out_is_not_on_an_absent_line_or_file(self):
        expected = self.expected(absent_lines=["calc.go:7"], absent_files=["other.go"])
        left_out = [mutant("Ignored", 7), mutant("Ignored", 2, file="calc/other.go")]
        self.assertEqual(self.problems(expected, self.MUTANTS + left_out), [])


class NativeReportTest(unittest.TestCase):
    """Every mutant of the report against the tool's own report of the same run, in each tool's format."""

    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)

    def write(self, relative, text):
        path = self.results / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def located(self, mutants):
        """mutmut's own places (`mutmut show`), as the runner keeps them: here, where the report puts each mutant."""
        self.write("mutmut/located.json", json.dumps({m["id"]: {"file": m["file"], "line": m["location"]["start"]["line"]}
                                                      for m in mutants}))

    def tools(self):
        """(adapter, the tool's report written, the report's mutants as progon would give them)."""
        def start(line, column):
            return {"start": {"line": line, "column": column}}
        mte = {"files": {"src/numbers.js": {"mutants": [
            {"id": "1", "status": "Killed", "location": start(2, 7)},
            {"id": "2", "status": "Killed", "location": start(2, 7)},
            {"id": "3", "status": "Survived", "location": start(12, 7)}]}}}
        net = {"files": {"/work/repo/Calc/Numbers.cs": {"mutants": [
            {"id": "0", "status": "Killed", "location": start(7, 13)},
            {"id": "1", "status": "Killed", "location": start(7, 13)},
            {"id": "2", "status": "Survived", "location": start(20, 13)},
            {"id": "3", "status": "Ignored", "location": start(6, 9)}]}}}
        go = {"files": [{"file_name": "calc.go", "mutations": [
            {"id": "calc/calc.go:Clamp:CONDITIONALS_NEGATION#1", "status": "KILLED", "line": 5, "column": 7},
            {"id": "calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1", "status": "KILLED", "line": 5, "column": 7},
            {"id": "calc/calc.go:Sign:RETURN_ZERO#1", "status": "NOT COVERED", "line": 22, "column": 2}]}]}
        cosmic = [[{"job_id": "a1", "mutations": [{"module_path": "calc/core.py", "start_pos": [2, 9]}]},
                   {"worker_outcome": "normal", "test_outcome": "killed", "output": "F"}],
                  [{"job_id": "a2", "mutations": [{"module_path": "calc/core.py", "start_pos": [2, 9]}]},
                   {"worker_outcome": "normal", "test_outcome": "killed", "output": "F"}],
                  [{"job_id": "a3", "mutations": [{"module_path": "calc/core.py", "start_pos": [20, 4]}]},
                   {"worker_outcome": "normal", "test_outcome": "killed", "output": "timeout"}]]
        return [  # the first two mutants of each: the same place and status, told apart by their ids
            ("stryker-js", "stryker-js/mutation.json", json.dumps(mte),
             [mutant("Killed", 2, file="src/numbers.js", ident="1", column=7),
              mutant("Killed", 2, file="src/numbers.js", ident="2", column=7),
              mutant("Survived", 12, file="src/numbers.js", ident="3", column=7)]),
            ("stryker-net", "stryker-net/stryker/2026-11-29.01-02-03/reports/mutation-report.json", json.dumps(net),
             [mutant("Killed", 7, file="Calc/Numbers.cs", ident="0", column=13),
              mutant("Killed", 7, file="Calc/Numbers.cs", ident="1", column=13),
              mutant("Survived", 20, file="Calc/Numbers.cs", ident="2", column=13),
              mutant("Ignored", 6, file="Calc/Numbers.cs", ident="3", column=9)]),
            # the project's config names the reports (`report-file-name`): Stryker.NET's JSON report is <name>.json
            ("stryker-net", "stryker-net/stryker/reports/custom.json", json.dumps(net),
             [mutant("Killed", 7, file="Calc/Numbers.cs", ident="0", column=13),
              mutant("Killed", 7, file="Calc/Numbers.cs", ident="1", column=13),
              mutant("Survived", 20, file="Calc/Numbers.cs", ident="2", column=13),
              mutant("Ignored", 6, file="Calc/Numbers.cs", ident="3", column=9)]),
            ("gomutants", "gomutants/gomutants.json", json.dumps(go),
             [mutant("Killed", 5, ident="calc/calc.go:Clamp:CONDITIONALS_NEGATION#1", column=7),
              mutant("Killed", 5, ident="calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1", column=7),
              mutant("NoCoverage", 22, ident="calc/calc.go:Sign:RETURN_ZERO#1", column=2)]),
            ("mutmut", "mutmut/results.txt",
             "    calc.core.x_sign__mutmut_1: killed\n    calc.core.x_sign__mutmut_2: killed\n"
             "    calc.core.x_sign__mutmut_3: survived\n",
             [mutant("Killed", 0, file="calc/core.py", ident="calc.core.x_sign__mutmut_1"),
              mutant("Killed", 0, file="calc/core.py", ident="calc.core.x_sign__mutmut_2"),
              mutant("Survived", 10, file="calc/core.py", ident="calc.core.x_sign__mutmut_3")]),
            ("cosmic-ray", "cosmic-ray/dump.jsonl", "".join(json.dumps(e) + "\n" for e in cosmic),
             [mutant("Killed", 2, file="calc/core.py", ident="a1", column=10),
              mutant("Killed", 2, file="calc/core.py", ident="a2", column=10),
              mutant("Timeout", 20, file="calc/core.py", ident="a3", column=5)]),
        ]

    def test_the_report_agrees_with_the_tool_and_a_loss_a_double_or_another_status_does_not(self):
        for adapter, relative, text, mutants in self.tools():
            with self.subTest(adapter=adapter):
                shutil.rmtree(self.results)
                self.write(relative, text)
                if adapter == "mutmut":
                    self.located(mutants)
                self.assertEqual(check.compare_native(adapter, report(mutants=mutants), self.results), [])
                lost = check.compare_native(adapter, report(mutants=mutants[:1]), self.results)
                self.assertEqual([p.split(":")[0] for p in lost], ["mutants not in the report as the tool reported them"])
                doubled = check.compare_native(adapter, report(mutants=mutants + mutants[:1]), self.results)
                self.assertEqual([p.split(":")[0] for p in doubled],
                                 ["mutants in the report the tool did not report so"])
                other = dict(mutants[0], status="Survived" if mutants[0]["status"] != "Survived" else "Killed")
                swapped = check.compare_native(adapter, report(mutants=[other] + mutants[1:]), self.results)
                self.assertEqual(len(swapped), 2, swapped)
                # one lost and its neighbour of the same place and status doubled: the counts by place are the same
                twin = check.compare_native(adapter, report(mutants=[mutants[1]] + mutants[1:]), self.results)
                self.assertEqual(len(twin), 2, twin)

    def test_stryker_net_s_report_is_the_one_the_adapter_reads(self):
        def document(statuses):
            return json.dumps({"files": {"/work/repo/Calc/A.cs": {"mutants": [
                {"id": key, "status": status, "location": {"start": {"line": 1, "column": 1}}}
                for key, status in statuses.items()]}}})
        this = [mutant("Killed", 1, file="Calc/A.cs", ident="1", column=1),
                mutant("Survived", 1, file="Calc/A.cs", ident="2", column=1)]
        right, other = document({"1": "Killed", "2": "Survived"}), document({"1": "Survived", "2": "Killed"})
        # the name the run's config gives, whatever else is there: the default one, or the one it names
        for config, names in (('{"stryker-config": {}}', ("mutation-report.json", "z.json")),
                              ('{"stryker-config": {"report-file-name": "custom.json"}}',
                               ("custom.json", "mutation-report.json")),
                              ('{"stryker-config": {"report-file-name": ".json"}}', (".json", "mutation-report.json")),
                              ('{"stryker-config": {"report-file-name": "...json"}}', ("...json", "z.json")),
                              (None, ("mutation-report.json", "z.json"))):
            with self.subTest(config=config):
                shutil.rmtree(self.results)
                if config is None:  # Stryker.NET without a config: the runner's `none`, the default name
                    self.write("stryker-net/stryker-net-config.txt", "none\n")
                else:
                    self.write("stryker-net/stryker-net-config.txt", 'named "z"\n')  # no name of the reports
                    self.write("stryker-net/stryker-net-config", config)
                self.write("stryker-net/stryker/reports/" + names[0], right)
                self.write("stryker-net/stryker/reports/" + names[1], other)
                self.assertEqual(check.compare_native("stryker-net", report(mutants=this), self.results), [])
        # a name that is no plain file name opens nothing outside the reports: the one report there
        for value in ("../x", "a/b"):
            with self.subTest(value=value):
                shutil.rmtree(self.results)
                self.write("stryker-net/stryker-net-config", '{"stryker-config": {"report-file-name": "%s"}}' % value)
                self.write("stryker-net/stryker/reports/inside.json", right)
                self.write("stryker-net/stryker/x.json", other)
                self.write("stryker-net/stryker/reports/a/b.json", other)
                self.assertEqual(check.compare_native("stryker-net", report(mutants=this), self.results), [])
        shutil.rmtree(self.results)
        self.write("stryker-net/stryker-net-config", '{"stryker-config": {"report-file-name": "custom.json"}}')
        self.write("stryker-net/stryker/reports/custom.json", right)
        self.write("stryker-net/stryker/reports/mutation-report.json", other)
        # the output's reports go first: an empty reports/ folder next to them takes nothing away
        (self.results / "stryker-net" / "stryker" / "z" / "reports").mkdir(parents=True)
        self.assertEqual(check.compare_native("stryker-net", report(mutants=this), self.results), [])
        # without a name known: another reporter's JSON is no report; two of the schema are not told apart
        shutil.rmtree(self.results)
        self.write("stryker-net/stryker/reports/custom.json", right)
        self.write("stryker-net/stryker/reports/gitlab_quality.json", "[]")
        self.assertEqual(check.compare_native("stryker-net", report(mutants=this), self.results), [])
        self.write("stryker-net/stryker/reports/z.json", other)
        problems = check.compare_native("stryker-net", report(mutants=this), self.results)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("mutants: the tool's own report of the run cannot be read"), problems)

    def test_an_older_layout_is_taken_only_where_its_folder_holds_the_report(self):
        net = json.dumps({"files": {"/work/repo/Calc/A.cs": {"mutants": [
            {"id": "1", "status": "Killed", "location": {"start": {"line": 1, "column": 1}}}]}}})
        self.write("stryker-net/stryker/2026-11-29.01-02-03/reports/mutation-report.json", net)
        (self.results / "stryker-net" / "stryker" / "2026-11-30.01-02-03" / "reports").mkdir(parents=True)
        self.assertEqual(check.compare_native("stryker-net", report(mutants=[
            mutant("Killed", 1, file="Calc/A.cs", ident="1", column=1)]), self.results), [])

    def targeted(self, mutants, targets):
        data = report(mutants=mutants)
        data["meta"]["targets"] = list(targets)
        return data

    def test_mutmut_mutants_outside_the_targets_are_left_out_as_the_adapter_leaves_them(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: killed\n    m.x_a__mutmut_2: not checked\n"
                                         "    m.x_b__mutmut_1: not checked\n")
        ran = [mutant("Killed", 0, file="m.py", ident="m.x_a__mutmut_1"),
               mutant("Pending", 0, file="m.py", ident="m.x_a__mutmut_2")]
        self.located(ran)
        self.assertEqual(check.compare_native("mutmut", self.targeted(ran, ["m.x_a*"]), self.results), [])
        # a not-checked mutant of the targets is the run's: the report must keep it
        self.assertEqual([p.split(":")[0] for p in check.compare_native("mutmut", self.targeted(ran[:1], ["m.x_a*"]),
                                                                         self.results)],
                         ["mutants not in the report as the tool reported them"])

    def test_a_mutmut_run_that_mutated_beyond_its_targets_is_a_mismatch(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: killed\n    m.x_b__mutmut_1: killed\n")
        ran = [mutant("Killed", 0, file="m.py", ident="m.x_a__mutmut_1"),
               mutant("Killed", 0, file="m.py", ident="m.x_b__mutmut_1")]
        self.located(ran)
        self.assertEqual(check.compare_native("mutmut", self.targeted(ran, ["m.x_a*"]), self.results),
                         ["mutants: run outside the run's targets m.x_a*: m.x_b__mutmut_1"])

    def test_cosmic_ray_statuses_as_the_adapter_names_them(self):
        dump = [[{"job_id": "j3", "mutations": [{"module_path": "c.py", "start_pos": [3, 0]}]},
                 {"worker_outcome": "no-test"}],
                [{"job_id": "j4", "mutations": [{"module_path": "c.py", "start_pos": [4, 0]}]},
                 {"worker_outcome": "skipped", "output": "Filtered git: not in the diff"}],
                [{"job_id": "j5", "mutations": [{"module_path": "c.py", "start_pos": [5, 0]}]},
                 {"worker_outcome": "normal", "test_outcome": "incompetent", "output": "x"}],
                [{"job_id": "j6", "mutations": [{"module_path": "c.py", "start_pos": [6, 0]}]}, None]]
        self.write("cosmic-ray/dump.jsonl", "".join(json.dumps(e) + "\n" for e in dump))
        ran = [mutant("Ignored", 3, file="c.py", ident="j3"), mutant("RuntimeError", 5, file="c.py", ident="j5"),
               mutant("Pending", 6, file="c.py", ident="j6")]
        self.assertEqual(check.compare_native("cosmic-ray", report(mutants=ran), self.results), [])

    def test_a_report_of_the_tool_that_cannot_be_read_is_a_mismatch_of_the_row(self):
        self.write("cosmic-ray/dump.jsonl", '[{"mutations": [{"module_path": "c.py", "start_pos": [3, 0]}]}, {"wor')
        problems = check.compare_native("cosmic-ray", report(mutants=[mutant("Killed", 3, file="c.py")]),
                                        self.results)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("mutants: the tool's own report of the run cannot be read"), problems)

    def test_a_tools_report_that_cannot_be_read_or_has_a_line_not_understood_is_a_mismatch(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: killed\n    garbled line\n")
        problems = check.compare_native("mutmut", report(mutants=[mutant("Killed", 0, ident="m.x_a__mutmut_1")]),
                                        self.results)
        self.assertEqual([p.split(":")[0] for p in problems], ["mutants"])
        self.write("stryker-js/mutation.json", "{}")
        with mock.patch.object(check, "_read", side_effect=PermissionError("denied")):
            problems = check.compare_native("stryker-js", report(mutants=[mutant("Killed", 2)]), self.results)
        self.assertEqual(problems, ["mutants: the tool's own report of the run cannot be read: PermissionError: denied"])

    def test_mutmut_statuses_as_the_adapter_names_them(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: suspicious\n    m.x_a__mutmut_2: timeout\n"
                                         "    m.x_a__mutmut_3: a status of a newer mutmut\n")
        mutants = [mutant("RuntimeError", 0, ident="m.x_a__mutmut_1"), mutant("Timeout", 0, ident="m.x_a__mutmut_2"),
                   mutant("Pending", 0, ident="m.x_a__mutmut_3")]
        self.located(mutants)
        self.assertEqual(check.compare_native("mutmut", report(mutants=mutants), self.results), [])

    def test_mutmut_places_are_required(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n")
        self.assertEqual(check.compare_native("mutmut", report(mutants=[mutant("Survived", 4, file="m.py",
                                                                               ident="m.x_a__mutmut_1")]), self.results),
                         ["mutmut places: the tool's own places (located.json) are not in the run's results"])

    def test_a_mutmut_mutant_is_inside_its_function_by_the_design(self):
        functions = {"m.x_a": "m.py:1-6", "m.x_b": "m.py:9-14"}
        expected = row(verdict="GREEN", exit=0, functions=functions)
        # the tool's own places and the report agree on line 12, a line of another function
        moved = [mutant("Survived", 12, file="m.py", ident="m.x_a__mutmut_1"),
                 mutant("Killed", 0, file="m.py", ident="m.x_b__mutmut_1")]  # line 0 of its name's file: the known defect
        problems = compare(expected, report(mutants=moved), exit_code=0, summary=mutation_summary(moved))
        self.assertEqual(problems, ["functions: mutants of m.x_a outside m.py:1-6: Survived at m.py:12"])

    def test_mutmut_places_are_the_tools_own(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n    m.x_a__mutmut_2: killed\n"
                                         "    m.x_a__mutmut_3: killed\n")
        self.write("mutmut/located.json", json.dumps({"m.x_a__mutmut_1": {"file": "m.py", "line": 4}}))
        placed = mutant("Survived", 4, file="m.py", ident="m.x_a__mutmut_1")
        lost = [mutant("Killed", 0, file="m.py", ident="m.x_a__mutmut_2"),
                mutant("Killed", 0, file="m.py", ident="m.x_a__mutmut_3")]
        known = "mutmut places: m.x_a Killed mutants the tool gives no place, reported at line 0 of the file its name makes"
        self.assertEqual(check.compare_native("mutmut", report(mutants=[placed] + lost), self.results), [known])
        # renumbered by another mutmut: the same text
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n    m.x_a__mutmut_7: killed\n")
        self.assertEqual(check.compare_native("mutmut", report(mutants=[placed, dict(lost[0], id="m.x_a__mutmut_7")]),
                                              self.results), [known])
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n    m.x_a__mutmut_2: killed\n"
                                         "    m.x_a__mutmut_3: killed\n")
        # one of them given another place, the others still at line 0; a placed mutant moved
        moved = dict(lost[1], location={"start": {"line": 14}})
        self.assertEqual(check.compare_native("mutmut", report(mutants=[placed, lost[0], moved]), self.results),
                         [known, "mutmut places: m.x_a Killed mutants the tool gives no place, reported at m.py:14"])
        survivor = dict(placed, location={"start": {"line": 6}})
        self.assertEqual(check.compare_native("mutmut", report(mutants=[survivor] + lost), self.results),
                         ["mutmut places: m.x_a__mutmut_1 Survived at m.py:6, the tool places it at m.py:4", known])

    def test_a_final_lookup_that_failed_is_compared_with_the_place_taken_while_the_tool_ran(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n")
        # the final lookup lost its line and diff; the live take of the same mutant in the same file has them
        self.write("mutmut/located.json", json.dumps({"m.x_a__mutmut_1": {"file": "m.py"}}))
        self.write("mutmut/located-live.json", json.dumps({"m.x_a__mutmut_1": {"file": "m.py", "line": 4,
                                                                             "diff": "-a\n+b\n"}}))
        placed = mutant("Survived", 4, file="m.py", ident="m.x_a__mutmut_1")
        self.assertEqual(check.compare_native("mutmut", report(mutants=[placed]), self.results), [])
        moved = dict(placed, location={"start": {"line": 6}})
        self.assertEqual(check.compare_native("mutmut", report(mutants=[moved]), self.results),
                         ["mutmut places: m.x_a__mutmut_1 Survived at m.py:6, the tool places it at m.py:4"])
        # a take of another file is no evidence of this place
        self.write("mutmut/located-live.json", json.dumps({"m.x_a__mutmut_1": {"file": "n.py", "line": 4,
                                                                             "diff": "-a\n+b\n"}}))
        self.assertEqual(check.compare_native("mutmut", report(mutants=[placed]), self.results),
                         ["mutmut places: m.x_a__mutmut_1 Survived at m.py:4, the tool places it at m.py:None"])

    def test_killed_names_are_the_tools_own(self):
        self.write("mutmut/results.txt", "    m.x_a__mutmut_1: survived\n")
        mutants = [mutant("Killed", 0, ident="m.x_a__mutmut_1")]  # progon says killed, the tool does not
        self.located(mutants)
        problems = check.compare_native("mutmut", report(mutants=mutants), self.results,
                                        row(killed_names=["m.x_a__mutmut_*"]))
        self.assertIn("killed_names: the tool reports no Killed mutant m.x_a__mutmut_*", problems)

    def test_a_run_without_the_tools_report_is_a_mismatch(self):
        problems = check.compare_native("stryker-js", report(mutants=[mutant("Killed", 2)]), self.results)
        self.assertEqual(problems, ["mutants: the tool's own report of the run is not in its results"])


class DeathRowTest(unittest.TestCase):
    """Rows on runs that die: the tool's own report when there is one, the reclassified, unknown Pending counts."""

    MTE = {"files": {"src/numbers.js": {"mutants": [
        {"id": "1", "status": "Killed", "location": {"start": {"line": 2, "column": 7}}},
        {"id": "2", "status": "Survived", "location": {"start": {"line": 12, "column": 7}}}]}}}

    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)

    def write_native(self):
        path = self.results / "stryker-js" / "mutation.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(self.MTE))

    def ours(self, first):
        return [first, mutant("Survived", 12, file="src/numbers.js", ident="2", column=7)]

    def test_a_death_row_without_a_mutant_is_still_compared_with_the_tool_s_measured_ones(self):
        died = row(cause="timeout")
        self.assertEqual(check.compare_native("stryker-js", report(mutants=[]), self.results, died), [])  # no report
        self.write_native()
        problems = check.compare_native("stryker-js", report(mutants=[]), self.results, died)
        self.assertTrue(problems)
        self.assertTrue(problems[0].startswith("mutants not in the report as the tool reported them"))

    def test_a_reclassified_mutant_matches_only_where_the_row_names_it(self):
        self.write_native()
        pending = dict(mutant("Pending", 2, file="src/numbers.js", ident="1", column=7), pendingReason="signal")
        mutants = self.ours(pending)
        self.assertTrue(check.compare_native("stryker-js", report(mutants=mutants), self.results, row()))
        self.assertEqual(check.compare_native("stryker-js", report(mutants=mutants), self.results,
                                              row(reclassified=["1"])), [])
        # a reason that is no evidence of a killed test process is no reclassification, named or not
        lost = dict(pending, pendingReason="result lost")
        self.assertTrue(check.compare_native("stryker-js", report(mutants=self.ours(lost)), self.results,
                                             row(reclassified=["1"])))

    def test_a_gomutants_infra_error_is_a_runtime_error_a_signal_reclassifies(self):
        # gomutants reports a go test process killed by a signal as INFRA ERROR, its RuntimeError (adapters/gomutants.py)
        path = self.results / "gomutants" / "gomutants.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"files": [{"file_name": "calc.go", "mutations": [
            {"id": "calc/calc.go:Probe:RETURN_ZERO#1", "status": "INFRA_ERROR", "line": 35, "column": 9}]}]}))
        probe = mutant("Pending", 35, ident="calc/calc.go:Probe:RETURN_ZERO#1", column=9)
        self.assertEqual(check.compare_native("gomutants", report(mutants=[dict(probe, pendingReason="signal")]),
                                              self.results, row(reclassified=["calc/calc.go:35"])), [])
        self.assertEqual(check.compare_native("gomutants", report(mutants=[dict(probe, status="RuntimeError")]),
                                              self.results, row()), [])

    def test_a_gomutants_pending_mutant_is_the_report_s_pending(self):
        # a timeout that finds mutants gomutants already wrote as PENDING (gomutants-death mutationslow): the
        # adapter's Pending (adapters/gomutants.py); a row on a run that dies compares only what the tool measured
        path = self.results / "gomutants" / "gomutants.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"files": [{"file_name": "calc.go", "mutations": [
            {"id": "calc/calc.go:Clamp:CONDITIONALS_NEGATION#1", "status": "KILLED", "line": 5, "column": 7},
            {"id": "calc/calc.go:Sign:RETURN_ZERO#1", "status": "PENDING", "line": 22, "column": 2}]}]}))
        killed = mutant("Killed", 5, ident="calc/calc.go:Clamp:CONDITIONALS_NEGATION#1", column=7)
        pending = dict(mutant("Pending", 22, ident="calc/calc.go:Sign:RETURN_ZERO#1", column=2),
                       pendingReason="result lost")
        for case in (row(cause="timeout"), row()):
            with self.subTest(died="cause" in case):
                self.assertEqual(check.compare_native("gomutants", report(mutants=[killed, pending]), self.results,
                                                      case), [])

    def test_a_gomutants_equivalent_mutant_is_the_report_s_ignored(self):
        # gomutants' EQUIVALENT: the adapter's Ignored (adapters/gomutants.py); the report saying Killed is a mismatch
        ident = "calc/calc.go:Sign:RETURN_ZERO#1"
        path = self.results / "gomutants" / "gomutants.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"files": [{"file_name": "calc.go", "mutations": [
            {"id": ident, "status": "EQUIVALENT", "line": 22, "column": 2}]}]}))
        self.assertEqual(check.compare_native("gomutants", report(mutants=[
            mutant("Ignored", 22, ident=ident, column=2)]), self.results, row()), [])
        problems = check.compare_native("gomutants", report(mutants=[mutant("Killed", 22, ident=ident, column=2)]),
                                        self.results, row())
        self.assertEqual(problems, [
            "mutants not in the report as the tool reported them: %s calc/calc.go:22:2 Ignored" % ident,
            "mutants in the report the tool did not report so: %s calc/calc.go:22:2 Killed" % ident])

    def test_pending_counts_of_a_counter_or_no_data_are_not_known(self):
        for completeness in ("counter", "none"):
            with self.subTest(completeness=completeness):
                data = report(mutants=[])
                data["mutation"]["completeness"] = completeness
                problems = check.compare(row(verdict="TIMEOUT", exit=3, versions=["x"], pending_reasons={"signal": 0}),
                                         data, exit_code=3, summary="", found_versions={})
                self.assertTrue(any(p.startswith("pending signal") for p in problems), problems)


class UnboundTest(unittest.TestCase):
    """`unbound`: the kills no evidence binds that the run must say it saw."""

    def test_each_named_kind_must_be_in_the_report(self):
        data = report(mutants=[])
        expected = row(verdict="NOT GREEN (incomplete mutants)", exit=1, versions=["x"], unbound=["oom", "signal"])
        problems = check.compare(expected, data, exit_code=1, summary="", found_versions={})
        self.assertIn("unbound oom: expected, the report does not say so", problems)
        self.assertIn("unbound signal: expected, the report does not say so", problems)
        data["meta"]["unbound_oom"] = True
        data["mutation"]["unbound_signal"] = True
        problems = check.compare(expected, data, exit_code=1, summary="", found_versions={})
        self.assertFalse([p for p in problems if p.startswith("unbound")], problems)


class SummaryLinesTest(unittest.TestCase):
    def test_each_wanted_text_must_be_in_a_line_of_the_summary(self):
        expected = row(verdict="FAILED", exit=1, versions=["x"],
                       summary_lines=["process(es) killed for memory", "may be affected by memory kills"])
        summary = ("progon demo unit: FAILED (vm1, 1s)\n"
                   "runner memory: peak 512 MiB of 512 MiB, 1 process(es) killed for memory\n")
        problems = check.compare(expected, report(), exit_code=1, summary=summary, found_versions={})
        self.assertEqual([p for p in problems if p.startswith("summary:")],
                         ["summary: no line says 'may be affected by memory kills'"])

    def test_a_line_the_row_expects_absent_is_in_no_line_of_the_summary_whole(self):
        # the tail of a failed build the summary shows: its last 20 lines, line 12 to line 30 and the step's last one
        tail = "".join("  | #9 e2e-failing-step line %d\n" % n for n in range(12, 31)) + "  | #9 e2e-failing-step 42\n"
        head = "progon demo unit: INFRASTRUCTURE FAILURE (vm1, 1s)\nimage fail-build: image_build_failed at step 3\n"
        expected = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=[], versions=[],
                       summary_absent_lines=["e2e-failing-step line 1"])
        cases = {
            "a tail that ends before it": (tail, []),
            "the whole output, its first line in it": (
                "  | #9 e2e-failing-step line 1\n" + tail,
                ["summary: a line is 'e2e-failing-step line 1', which the row expects absent: "
                 "'| #9 e2e-failing-step line 1'"]),
            "the line without a step number": (
                "  | e2e-failing-step line 1  \n" + tail,
                ["summary: a line is 'e2e-failing-step line 1', which the row expects absent: "
                 "'| e2e-failing-step line 1'"]),
        }
        for case, (lines, problems) in cases.items():
            with self.subTest(case):
                found = check.compare(expected, report(), exit_code=2, summary=head + lines, found_versions={})
                self.assertEqual([p for p in found if p.startswith("summary:")], problems)

    def test_the_summary_shows_no_more_lines_of_a_failed_build_than_the_row_allows(self):
        # the failing step's output, 30 numbered lines, its attempt token and its last line, then what the build
        # writes after it; the summary renders the tail of the failed stage as progon does (image_failure_lines)
        output = (["#9 e2e-failing-step line %d" % n for n in range(1, 31)]
                  + ["#9 attempt-token %s" % ATTEMPT, "#9 e2e-failing-step 42",
                     "#9 ERROR: process did not complete successfully: exit code: 3", "error: failed to solve"])

        def summary(tail):
            image_build = {"final": "fail-build", "error": {"code": "image_build_failed", "folder": "fail-build",
                                                            "step": 3, "tail": tail}}
            return "\n".join(["progon demo unit: INFRASTRUCTURE FAILURE (vm1, 1s)",
                              *image_failure_lines(image_build, "r1")]) + "\n"
        expected = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[],
                       summary_tail_max=20, summary_absent_lines=["e2e-failing-step line 1", "e2e-failing-step line 12"])
        cases = {
            "the last 20 lines": (summary(output[-20:]), []),
            "the last 21 lines, none of the step's first twelve among them": (
                summary(output[-21:]),
                ["summary_tail_max: the summary shows 21 lines of a failed build, at most 20 expected"]),
            "a failed stage's own log lines after the build's tail": (
                summary(output[-20:]) + "infrastructure failure: stage=image reason=x\n  | a call\n  | another\n", []),
            "no lines of the build": (
                summary([]),
                ["summary_tail_max: the summary shows no lines of a failed build (no line ends with "
                 "', the last lines of its build:')"]),
        }
        for case, (text, problems) in cases.items():
            with self.subTest(case):
                found = check.compare(expected, report(), exit_code=2, summary=text, found_versions={})
                self.assertEqual([p for p in found if p.startswith("summary")], problems)


class NativePlanTest(unittest.TestCase):
    """`plan_native`: M of the report against the plan the tool itself wrote during the run."""

    FIXTURES = Path(__file__).parent / "fixtures" / "mutation"

    def setUp(self):
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)

    def compare(self, adapter, plan_size):
        data = report(mutants=[])
        data["mutation"].update(completeness="partial", plan_size=plan_size)
        return check.compare_native_plan(adapter, data, self.results, {"plan_native": True})

    def test_each_tool_s_own_plan(self):
        sources = {"cosmic-ray": ("cosmic-ray-partial/signal-and-timeout/cosmic-ray-session.sqlite",
                                  "cosmic-ray/cosmic-ray-session.sqlite", 63),
                   "gomutants": ("gomutants-sigterm/stream.log", "gomutants/stream.log", 44),
                   "stryker-net": ("stryker-net-channel/initial.html", "stryker-net/stryker-net-start.html", 48),
                   "mutmut": ("mutmut-meta-partial/acts-3.9.0/meta/calc/core.py.meta",
                              ".progon-export/repo/mutants/calc/core.py.meta", 36),
                   "stryker-js": ("stryker-js-events/cancel/events/00001-onMutationTestingPlanReady.json",
                                  ".progon-export/repo/reports/mutation/events/00001-onMutationTestingPlanReady.json",
                                  27)}
        for adapter, (source, target, plan) in sources.items():
            with self.subTest(adapter=adapter):
                self.assertEqual(self.compare(adapter, plan), ["plan_size: the tool's own plan of the run is not in "
                                                               "its results"])
                (self.results / target).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.FIXTURES / source, self.results / target)
                self.assertEqual(self.compare(adapter, plan), [])
                self.assertEqual(self.compare(adapter, plan - 1),
                                 ["plan_size: expected %d, the tool's own plan, got %d" % (plan, plan - 1)])


    def test_mutmut_s_plan_is_of_the_files_the_runner_recorded_as_mutmut_s(self):
        # a .meta the project's tests keep, copied into mutants/ with them, is no part of mutmut's plan
        for prefix in ("", "py-mutants/", "mutants/py/"):
            with self.subTest(workdir=prefix or "."):
                self.results = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, self.results)
                export = self.results / ".progon-export" / "repo" / prefix / "mutants"
                for source, target in (("acts-3.9.0", "calc/core.py.meta"),
                                       ("sigkill", "tests/fixtures/sigkill/meta/calc/core.py.meta")):
                    (export / target).parent.mkdir(parents=True)
                    shutil.copyfile(self.FIXTURES / "mutmut-meta-partial" / source / "meta/calc/core.py.meta",
                                    export / target)
                (self.results / "mutmut").mkdir()
                (self.results / "mutmut" / "mutmut-meta-dir.txt").write_text(prefix + "mutants/\n")
                (self.results / "mutmut" / "mutmut-sources.json").write_text('["calc/__init__.py", "calc/core.py"]')
                self.assertEqual(self.compare("mutmut", 36), [])


    def mutmut_results(self, sources, meta_dir="mutants/", prefix="", marker=None):
        """A mutmut run's results: its own .meta under `<prefix>mutants/`, the list, mutmut-meta-dir.txt holding
        `meta_dir` (None: not written), and the server's export.json `marker` (None: none)."""
        self.results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.results)
        target = self.results / ".progon-export" / "repo" / prefix / "mutants" / "calc" / "core.py.meta"
        target.parent.mkdir(parents=True)
        shutil.copyfile(self.FIXTURES / "mutmut-meta-partial" / "acts-3.9.0" / "meta" / "calc" / "core.py.meta", target)
        (self.results / "mutmut").mkdir()
        if meta_dir is not None:
            (self.results / "mutmut" / "mutmut-meta-dir.txt").write_text(meta_dir + "\n")
        (self.results / "mutmut" / "mutmut-sources.json").write_text(json.dumps(sources))
        if marker is not None:
            (self.results / ".progon-export" / "export.json").write_text(json.dumps(marker))

    def not_read(self, why):
        [problem] = self.compare("mutmut", 36)
        self.assertTrue(problem.startswith("plan_size: the tool's own plan of the run cannot be read: ValueError:"),
                        problem)
        self.assertIn(why, problem)

    def test_a_mutmut_meta_cut_by_the_stop_wants_the_plan_unknown(self):
        # a stop while mutmut rewrites its .meta leaves it empty or cut: the tool's own M is gone, so the report's M
        # must be unknown too, not a number
        meta = self.FIXTURES / "mutmut-meta-partial" / "acts-3.9.0" / "meta" / "calc" / "core.py.meta"
        for content in ("", meta.read_text(encoding="utf-8")[:100]):
            with self.subTest(size=len(content)):
                self.mutmut_results(["calc/core.py"])
                (self.results / ".progon-export" / "repo" / "mutants" / "calc" / "core.py.meta").write_text(content)
                self.assertEqual(self.compare("mutmut", None), [])
                [problem] = self.compare("mutmut", 36)
                self.assertTrue(problem.startswith("plan_size: expected unknown, the tool's own plan was cut "
                                                   "(mutants/calc/core.py.meta: JSONDecodeError"), problem)
                self.assertTrue(problem.endswith("got 36"), problem)
        # a whole .meta without its exit codes is another format, not a cut: not read
        self.mutmut_results(["calc/core.py"])
        (self.results / ".progon-export" / "repo" / "mutants" / "calc" / "core.py.meta").write_text("{}")
        [problem] = self.compare("mutmut", None)
        self.assertTrue(problem.startswith("plan_size: the tool's own plan of the run cannot be read: KeyError"),
                        problem)
        # a cut .meta does not hide a whole one without its exit codes, wherever it sorts
        for cut, whole in (("a.py", "z.py"), ("z.py", "a.py")):
            with self.subTest(cut=cut, whole=whole):
                self.mutmut_results(["calc/%s" % cut, "calc/%s" % whole])
                mutants = self.results / ".progon-export" / "repo" / "mutants" / "calc"
                (mutants / (cut + ".meta")).write_text("")
                (mutants / (whole + ".meta")).write_text("{}")
                [problem] = self.compare("mutmut", None)
                self.assertTrue(problem.startswith("plan_size: the tool's own plan of the run cannot be read: "
                                                   "KeyError"), problem)

    def test_a_file_mutmut_lists_twice_is_counted_once(self):
        # source_paths = ["src", "src/lib"]: the walk gives a file under both
        for sources in (["calc/core.py", "calc/core.py"], ["calc/core.py", "calc/./core.py", "calc/x/../core.py"]):
            with self.subTest(sources=sources):
                self.mutmut_results(sources)
                self.assertEqual(self.compare("mutmut", 36), [])

    def test_a_path_outside_the_exported_tree_is_refused(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside)
        for sources in (["../../../%s/calc/core.py" % outside.name], ["/etc/calc/core.py"]):
            with self.subTest(sources=sources):
                self.mutmut_results(sources)
                self.not_read("is outside the exported tree")
        # a recorded meta_dir that leaves the tree is no meta_dir: with no declared one, where the .meta are is not known
        for meta_dir in ("/tmp/", "../../", "py/../../mutants/"):
            with self.subTest(meta_dir=meta_dir):
                self.mutmut_results(["calc/core.py"], meta_dir)
                self.not_read("where mutmut's .meta are is not known")

    def test_without_the_recorded_meta_dir_it_is_the_declared_export_s(self):
        # as the adapter: mutmut-meta-dir.txt absent, or changed while exported, gives way to the declared export
        declared = {"declared": ["repo/py-mutants/mutants/**/*.meta"], "skipped": [], "changed": []}
        changed = dict(declared, changed=["results/mutmut/mutmut-meta-dir.txt"])
        for meta_dir, marker in ((None, declared), ("mutants/", changed)):
            with self.subTest(recorded=meta_dir):
                self.mutmut_results(["calc/core.py"], meta_dir, prefix="py-mutants", marker=marker)
                self.assertEqual(self.compare("mutmut", 36), [])
        for meta_dir, marker in ((None, None), (None, {"declared": ["repo/**/*.meta"]}),
                                 ("mutants/", dict(changed, declared=[]))):
            with self.subTest(recorded=meta_dir, marker=marker):
                self.mutmut_results(["calc/core.py"], meta_dir, prefix="py-mutants", marker=marker)
                self.not_read("where mutmut's .meta are is not known")


class KnownTest(unittest.TestCase):
    KNOWN = {"reason": "a filed defect", "mismatches": ["failure TestBad: line expected 99, got 12"]}

    @staticmethod
    def summary(line):
        """The summary of MIXED with TestBad at another line: its FAIL line names that place."""
        return MIXED_SUMMARY.replace("at pkg/a_test.go:12: got", "at pkg/a_test.go:%d: a_test.go:12: got" % line)

    def test_only_the_named_mismatch_is_known_and_a_named_one_not_seen_is_new(self):
        expected = row(failure=[{"name": "TestBad", "line": 99}], known=self.KNOWN)
        problems = compare(expected, report(MIXED))
        self.assertEqual(check.split_known(expected, problems), (self.KNOWN["mismatches"], []))
        moved = [dict(MIXED[1], line=7)] + [MIXED[0], MIXED[2]]  # the same field, another value: not the known defect
        known, new = check.split_known(expected, compare(expected, report(moved), summary=self.summary(7)))
        self.assertEqual(known, [])
        self.assertEqual(new[0], "failure TestBad: line expected 99, got 7")
        self.assertTrue(new[1].startswith("known mismatch not seen"))
        fixed = [dict(MIXED[1], line=99)] + [MIXED[0], MIXED[2]]  # the defect is gone: the expectation must say so
        known, new = check.split_known(expected, compare(expected, report(fixed), summary=self.summary(99)))
        self.assertEqual((known, [n.split(" (")[0] for n in new]), ([], ["known mismatch not seen"]))

    def test_a_known_defect_partly_gone_is_new(self):
        known = {"reason": "r", "mismatches": ["a", "b"]}
        self.assertEqual(check.split_known({"known": known}, ["a"]), (["a"], ["known mismatch not seen (r): b"]))

    def test_the_evidence_of_a_known_failure_must_be_in_the_failed_stage(self):
        expected = {"known": {"reason": "r", "mismatches": ["x"], "evidence": "NuGet-Migrations"}}
        mutex = report([], stages=[{"name": "preparation", "status": "fail", "reason": "exit 1",
                                    "tail": ["System.IO.IOException: ... 'NuGet-Migrations'"]}])
        self.assertEqual(check.known_evidence(expected, mutex), [])
        other = report([], stages=[{"name": "preparation", "status": "fail", "reason": "exit 1: image pull failed"}])
        self.assertEqual(len(check.known_evidence(expected, other)), 1)


class IdentityTest(unittest.TestCase):
    STATE = {"status": "finished", "exit": 1, "vm": "vm1"}
    SHA = "abc1234567" * 4

    def identity(self, data, run_id="r1", adapter="go", source=None, state=None, args=(), selection=None,
                 hosts=("u@h1", "u@h2")):
        expected = row(args=list(args), **({"selection": selection} if selection is not None else {}))
        return check.identity(expected, "demo", run_id, data, state or self.STATE, adapter, source, list(hosts))

    def test_a_run_that_is_the_rows_matches(self):
        self.assertEqual(self.identity(report(MIXED, selection="./calc"), args=["./calc"]), [])
        self.assertEqual(self.identity(report(MIXED, selection="Calc/A.cs{255..442}"), args=["Calc/A.cs:18-29"],
                                       selection="Calc/A.cs{255..442}"), [])
        self.assertEqual(self.identity(report(MIXED, head=self.SHA), source={"commit": self.SHA}), [])

    def test_cli_option_values_are_not_test_selection_terms(self):
        ran = report(MIXED, selection="./calc")
        for option in (["--cpu", "3"], ["--cpu=3"]):
            with self.subTest(option=option):
                self.assertEqual(self.identity(ran, args=[*option, "./calc"]), [])
        self.assertEqual(len(self.identity(ran, args=["--cpu", "3", "./other"])), 1)
        self.assertEqual(len(self.identity(ran, args=["--", "--cpu", "3", "./calc"])), 1)

    def test_each_identity_gives_its_mismatch(self):
        cases = {
            "another run id": (dict(run_id="r0"), {}, "run: the report is of run r0, not r1"),
            "another adapter": ({}, dict(adapter="python"), "run: expected adapter python"),
            "another selection": ({}, dict(args=["./other"]), "run: its selection"),
            "another file of a line range": (dict(selection="Calc/A.cs{255..442}"), dict(args=["Calc/B.cs:18-29"]),
                                             "run: its selection"),
            "a neighbouring range of the file": (dict(selection="Calc/A.cs{1..442}"),
                                                 dict(args=["Calc/A.cs:18-29"], selection="Calc/A.cs{255..442}"),
                                                 "run: its selection is"),
            "a file whose name ends the same": (dict(selection="OtherCalc/A.cs"), dict(args=["Calc/A.cs"]),
                                                "run: its selection"),
            "another commit": (dict(head="def456"), dict(source={"commit": "abc123"}), "run: the snapshot is of"),
            "a commit sharing the pin's start": (dict(head=self.SHA[:12] + "f" * 28), dict(source={"commit": self.SHA}),
                                                 "run: the snapshot is of"),
            "no VM": (dict(vm=None), dict(state={"status": "finished"}), "run: on VM None"),
            "a VM not in the pool": (dict(vm="vm3"), dict(state={"status": "finished", "vm": "vm3"}), "run: on VM vm3"),
            "a run not finished": ({}, dict(state={"status": "running"}), "run: its state is running"),
            "no runner": (dict(stages=[{"name": "quota", "status": "fail"}]), {}, "runner:"),
        }
        for case, (in_report, in_call, start) in cases.items():
            with self.subTest(case):
                problems = self.identity(report(MIXED, **in_report), **in_call)
                self.assertTrue(any(p.startswith(start) for p in problems), problems)

    def test_only_a_started_runner_covers_a_vm(self):
        reached = {"report": report(MIXED, vm="vm1")}
        refused = {"report": report(MIXED, vm="vm2", stages=[{"name": "image", "status": "fail"}])}
        self.assertEqual(check.vm_coverage([reached, refused], ["u@h1", "u@h2"]),
                         ["vm2 (u@h2): no row of the set ran on it"])

    IMAGE_FAILED = [{"name": "image", "status": "fail"}]

    def runner_problems(self, expected, stages):
        problems = check.identity(expected, "demo", "r1", report(MIXED, stages=stages), self.STATE, "go", None,
                                  ["u@h1", "u@h2"])
        return [p for p in problems if p.startswith("runner:")]

    def test_a_refusal_at_stage_image_is_the_run_of_a_row_that_expects_it(self):
        self.assertEqual(self.runner_problems(row(failed_stages=["image"]), self.IMAGE_FAILED), [])

    def test_a_refusal_at_stage_image_fails_a_row_that_expected_tests(self):
        for expected in (row(), row(failed_stages=["test"])):
            with self.subTest(expected.get("failed_stages")):
                self.assertEqual(len(self.runner_problems(expected, self.IMAGE_FAILED)), 1)

    def test_a_row_expecting_the_refusal_still_needs_a_failed_image_stage(self):
        cases = {
            "no stage at all": [{"name": "quota", "status": "fail"}],
            "stage image ok, no runner": [{"name": "image", "status": "ok"}],
        }
        for case, stages in cases.items():
            with self.subTest(case):
                self.assertEqual(len(self.runner_problems(row(failed_stages=["image"]), stages)), 1)

    def test_a_refusal_at_stage_image_covers_no_vm_even_when_expected(self):
        refused = {"report": report(MIXED, vm="vm2", stages=self.IMAGE_FAILED), "row": row(failed_stages=["image"])}
        reached = {"report": report(MIXED, vm="vm1")}
        self.assertEqual(check.vm_coverage([reached, refused], ["u@h1", "u@h2"]),
                         ["vm2 (u@h2): no row of the set ran on it"])

    def test_a_linked_row_covers_no_vm(self):
        linked = {"report": report(MIXED, vm="vm1"), "linked": True}
        self.assertEqual(check.vm_coverage([linked], ["u@h1"]), ["vm1 (u@h1): no row of the set ran on it"])


class SetTest(unittest.TestCase):
    """The set: whole or refused, and the flow with progon and the registry replaced at the edge."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.expect, self.profiles, self.runs = self.root / "expect", self.root / "profiles", self.root / "runs"
        for directory in (self.expect, self.profiles, self.runs):
            directory.mkdir()
        self.matrix = self.root / "matrix.toml"
        self.config = types.SimpleNamespace(root="/srv/staging", runs_dir=self.runs, hosts=["u@h1", "u@h2"])
        self.calls = []

    ROWS = '[[row]]\nkind = "unit"\nverdict = "FAILED"\nexit = 1\nversions = ["go"]\n'

    def project(self, name, adapter="go", rows=ROWS, kinds=""):
        (self.expect / (name + ".toml")).write_text('project = "%s"\n%s' % (name, rows))
        (self.profiles / (name + ".toml")).write_text(
            'schema = 1\nroot = "."\n[defaults]\nadapter = "%s"\nimage = "golang:latest"\n%s' % (adapter, kinds))

    def listed(self, *rows):
        self.matrix.write_text("rows = [%s]\n" % ", ".join('"%s"' % r for r in rows))

    def load(self, names=(), adapters=("go", "shell")):
        return check.load(list(names), self.expect, self.profiles, self.matrix, set(adapters))

    def test_the_whole_set_or_the_named_projects(self):
        self.project("a")
        self.project("b", adapter="shell")
        self.listed("a unit", "b unit")
        self.assertEqual([r[0] for r in self.load()], ["a", "b"])
        self.assertEqual([r[0] for r in self.load(["b"])], ["b"])

    def test_a_set_that_is_not_whole_does_not_run(self):
        cases = {
            "an unknown name": (lambda: None, ["zzz"], "no project named: zzz"),
            "an expectation without a profile": (lambda: (self.profiles / "b.toml").unlink(), [], "one is missing"),
            "a row of the matrix without an expectation": (lambda: self.listed("a unit", "b unit", "c unit"), [],
                                                            "no expectation row: c unit"),
            "an expectation not in the matrix": (lambda: self.listed("a unit"), [], "not in matrix.toml: b unit"),
            "a row listed twice": (lambda: self.listed("a unit", "b unit", "b unit"), [], "listed twice"),
            "an adapter only in an unused kind": (
                lambda: (self.project("b", adapter="go", kinds='[kind.other]\nadapter = "shell"\n'),
                         self.listed("a unit", "b unit")), [], "adapter(s) that no row of the set runs: shell"),
        }
        for case, (change, names, start) in cases.items():
            with self.subTest(case):
                for directory in (self.expect, self.profiles):
                    for path in directory.iterdir():
                        path.unlink()
                self.project("a")
                self.project("b", adapter="shell")
                self.listed("a unit", "b unit")
                change()
                with self.assertRaises(check.SetError) as raised:
                    self.load(names)
                self.assertIn(start, str(raised.exception))

    def test_an_expectation_not_understood_does_not_run(self):
        cases = {
            "an unknown key": self.ROWS + "pased = 1\n",
            "no versions": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\n',
            "an unknown status": self.ROWS + '[row.statuses]\nKiled = { min = 1 }\n',
            "a known without its mismatches": self.ROWS + '[row.known]\nreason = "x"\n',
            "no rows": '',
        }
        for case, rows in cases.items():
            with self.subTest(case):
                self.project("a", rows=rows)
                self.project("b", adapter="shell")
                self.listed("a unit", "b unit")
                with self.assertRaises(check.SetError):
                    self.load()

    def test_a_linked_row_follows_another_row_of_its_project(self):
        self.project("a", rows=self.ROWS + '[[row]]\nkind = "again"\nverdict = "GREEN"\nexit = 0\n'
                                           'versions = ["go"]\nsame_vm_as = "a unit"\n')
        self.project("b", adapter="shell")
        self.listed("a unit", "a again", "b unit")
        self.assertEqual([r[1].get("same_vm_as") for r in self.load(["a"])], [None, "a unit"])

    def test_a_link_to_no_row_that_runs_first_does_not_run(self):
        second = '[[row]]\nkind = "again"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\nsame_vm_as = "%s"\n'
        cases = {
            "an unknown row": (self.ROWS + second % "a other", "a again"),
            "itself": (self.ROWS + second % "a again", "a again"),
            "a row of another project": (self.ROWS + second % "b unit", "a again"),
            "a row that is linked too": (self.ROWS.replace("exit = 1\n", 'exit = 1\nsame_vm_as = "a again"\n')
                                         + second % "a unit", "a again"),
        }
        for case, (rows, key) in cases.items():
            with self.subTest(case):
                self.project("a", rows=rows)
                self.project("b", adapter="shell")
                self.listed("a unit", key, "b unit")
                with self.assertRaises(check.SetError) as raised:
                    self.load()
                self.assertIn("same_vm_as", str(raised.exception))

    def test_a_workspace_names_its_change_or_its_nonce(self):
        cases = {
            "neither": '[workspace]\ncopy = "p"\n',
            "a nonce that is not a folder name": '[workspace]\ncopy = "p"\nnonce = 1\n',
            "a line without its file": '[workspace]\ncopy = "p"\nline = 1\ntext = "x"\n',
        }
        for case, workspace in cases.items():
            with self.subTest(case):
                with self.assertRaises(check.SetError):
                    check.parse_expectations(check.tomllib.loads('project = "a"\n' + workspace + self.ROWS), "a")
        found = check.parse_expectations(check.tomllib.loads('project = "a"\n[workspace]\ncopy = "p"\n'
                                                             'nonce = "base"\n' + self.ROWS), "a")
        self.assertEqual(found[0][3], {"copy": "p", "nonce": "base"})

    def test_a_workspace_of_unique_files_names_a_folder_of_the_tree_and_a_count(self):
        for case, value in (("no count", '{ dir = "many" }'),
                            ("a count of none", '{ dir = "many", count = 0 }'),
                            ("too many", '{ dir = "many", count = 10001 }'),
                            ("not a count", '{ dir = "many", count = "9" }'),
                            ("outside the tree", '{ dir = "../many", count = 9 }'),
                            ("another key", '{ dir = "m", count = 9, size = 1 }')):
            with self.subTest(case):
                with self.assertRaises(check.SetError) as raised:
                    check.parse_expectations(check.tomllib.loads(
                        'project = "a"\n[workspace]\ncopy = "p"\nunique_files = %s\n' % value + self.ROWS), "a")
                self.assertIn("unique_files", str(raised.exception))
        found = check.parse_expectations(check.tomllib.loads(
            'project = "a"\n[workspace]\ncopy = "p"\nunique_files = { dir = "many", count = 600 }\n' + self.ROWS), "a")
        self.assertEqual(found[0][3], {"copy": "p", "unique_files": {"dir": "many", "count": 600}})

    def test_the_edit_of_a_workspace_is_file_line_and_text_together_or_none(self):
        for case, keys in (("file alone", 'file = "a.sh"\n'), ("no text", 'file = "a.sh"\nline = "x"\n'),
                           ("text alone", 'text = "y"\n')):
            with self.subTest(case):
                with self.assertRaises(check.SetError) as raised:
                    check.parse_expectations(check.tomllib.loads(
                        'project = "a"\n[workspace]\ncopy = "p"\nunique = "u.bin"\n' + keys + self.ROWS), "a")
                self.assertIn("`file`, `line` and `text` together", str(raised.exception))

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_unique_files_are_that_many_new_contents_of_256_bytes_committed_and_new_each_time(self):
        (self.root / "proj").mkdir()
        (self.root / "proj" / "a.sh").write_text("exit 0\n")
        trees = []
        with mock.patch.object(check, "E2E", self.root / "e2e"), mock.patch.object(check, "REPO", self.root):
            for _ in range(2):
                check.prepare_workspace("many", {"copy": "proj", "unique_files": {"dir": "data/many", "count": 300}})
                tree = self.root / "e2e" / ".work" / "many"
                files = sorted((tree / "data" / "many").iterdir())
                self.assertEqual([path.name for path in files], ["f%05d.bin" % n for n in range(300)])
                contents = [path.read_bytes() for path in files]
                self.assertEqual({len(data) for data in contents}, {256})
                self.assertEqual(len(set(contents)), 300)  # each its own content
                status = check.subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], capture_output=True,
                                              text=True, check=True).stdout
                self.assertEqual(status, "")
                trees.append(set(contents))
        self.assertEqual(trees[0] & trees[1], set())  # no content of one set's tree in the next

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_nonce_workspace_is_the_scenario_tree_with_a_new_key_each_time(self):
        (self.root / "proj" / "checks").mkdir(parents=True)
        (self.root / "proj" / "checks" / "a.sh").write_text("exit 0\n")
        profiles = self.root / "e2e" / ".progon"
        for folder in ("base", "app"):
            (profiles / "images" / folder).mkdir(parents=True)
            (profiles / "images" / folder / "Dockerfile").write_text("FROM scratch\n")
        (profiles / "ib.toml").write_text('schema = 1\nroot = ".."\n')
        nonces = []
        with mock.patch.object(check, "E2E", self.root / "e2e"), mock.patch.object(check, "REPO", self.root):
            for _ in range(2):
                scenario = check.prepare_workspace("ib", {"copy": "proj", "nonce": "base"}, profiles / "ib.toml")
                tree = self.root / "e2e" / ".work" / "ib"
                self.assertEqual(scenario, tree / ".progon" / "ib.toml")
                listed = check.subprocess.run(["git", "-C", str(tree), "ls-files"], capture_output=True,
                                              text=True, check=True).stdout.split()
                self.assertEqual(sorted(listed), [".progon/ib.toml", ".progon/images/app/Dockerfile",
                                                  ".progon/images/base/Dockerfile", ".progon/images/base/e2e-nonce.txt",
                                                  "checks/a.sh"])
                status = check.subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], capture_output=True,
                                              text=True, check=True).stdout
                self.assertEqual(status, "")
                nonces.append((tree / ".progon" / "images" / "base" / "e2e-nonce.txt").read_text())
            with self.assertRaises(check.SetError):
                check.prepare_workspace("ib", {"copy": "proj", "nonce": "none"}, profiles / "ib.toml")
        self.assertNotEqual(nonces[0], nonces[1])

    # -- the flow ------------------------------------------------------------------------------------------------

    def finished(self, run_id, data, code, summary=MIXED_SUMMARY, versions=("go 1.27.4",)):
        run_dir = self.runs / run_id
        (run_dir / "results" / "progon").mkdir(parents=True)
        model.write_report(run_dir / "report.json", data)
        (run_dir / "summary.txt").write_text(summary)
        (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": code, "vm": data["meta"]["vm"]}))
        (run_dir / "results" / "progon" / "preparation.log").write_text(
            "".join("e2e-version: %s\n" % v for v in versions))

    def fake(self, outputs):
        def run(argv, **kwargs):
            self.calls.append((argv, kwargs.get("env") or {}))
            if "wait" in argv or "cancel" in argv:
                return types.SimpleNamespace(returncode=1 if "wait" in argv else 0, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout=outputs.pop(0), stderr="")
        return run

    def run_set(self, expectations, outputs, whole=True, resolve=lambda reference: "sha256:" + "0" * 64, **kwargs):
        self.project("demo")
        rows = [("demo", e, None, None, self.profiles / "demo.toml") for e in expectations]
        lines = []
        self.clocked(kwargs)
        code = check.run_set(rows, self.config, {}, self.fake(outputs), lines.append, whole, self.root / "work",
                             resolve=resolve, **kwargs)
        return code, lines

    def clocked(self, kwargs):
        """The set's clock is a fake one each sleep moves on (a test's own `sleep` still runs): the set then reads
        its runs as often as on a VM, not once per 5 s of the test's real time."""
        now, given = [0.0], kwargs.pop("sleep", lambda seconds: None)

        def sleep(seconds):
            now[0] += seconds
            given(seconds)
        kwargs["sleep"] = sleep
        kwargs.setdefault("clock", lambda: now[0])

    def table(self, name="table.txt"):
        """The lines of the whole table the set wrote to its work directory."""
        return (self.root / "work" / name).read_text().splitlines()

    def test_at_most_parallel_rows_go_at_once_and_starts_are_spaced(self):
        for n in (1, 2, 3):
            self.finished("r%d" % n, report(MIXED, vm="vm%d" % (1 + n % 2), run_id="r%d" % n), 1)
        events = []
        going = {"r1": 2, "r2": 1}  # polls each run stays going for

        def ended(runs_dir, run_id):
            left = going.get(run_id, 0)
            going[run_id] = left - 1
            return left <= 0

        def start_logged(argv, **kwargs):
            if "wait" not in argv and "cancel" not in argv:
                events.append("start")
            return fake(argv, **kwargs)
        fake = self.fake(self.started("r1", "r2", "r3"))
        self.project("demo")
        rows = [("demo", e, None, None, self.profiles / "demo.toml") for e in (row(failed=1),) * 3]
        code = check.run_set(rows, self.config, {}, start_logged, lambda line: None, True, self.root / "work",
                             resolve=lambda reference: "sha256:" + "0" * 64, parallel=1,
                             sleep=lambda seconds: events.append(seconds), ended=ended)
        self.assertEqual(code, 0)
        poll, gap = check.ENDED_POLL_SECONDS, check.START_GAP_SECONDS
        # r1 holds the one place for two polls, then r2 for one: no second row ever starts while one goes
        self.assertEqual(events, ["start", poll, poll, gap, "start", poll, gap, "start"])

    def test_a_run_holds_its_place_while_its_supervisor_lives(self):
        # what the limit counts: a run whose state says running and whose supervisor is this live process holds a
        # place; finished, or a supervisor gone (a pid no process has now), frees it; a state that cannot be read
        # frees it too (the row's mismatch tells why)
        import os
        from progon import store
        runs = self.root / "runs-places"
        live = {"status": "running", "pid": os.getpid(), "pid_identity": store.process_identity(os.getpid())}
        cases = {"live": (live, False), "finished": (dict(live, status="finished"), True),
                 "gone": (dict(live, pid=2 ** 22 + 7), True), "unreadable": ("[]", True)}
        for name, (state, ended) in cases.items():
            with self.subTest(case=name):
                (runs / name).mkdir(parents=True)
                (runs / name / "state.json").write_text(state if isinstance(state, str) else json.dumps(state))
                self.assertEqual(check._ended(runs, name), ended)

    def test_parallel_is_a_whole_number_of_one_or_more(self):
        self.assertEqual(check._parallel(["go", "--parallel", "4", "shell"]), (["go", "shell"], 4))
        self.assertEqual(check._parallel(["go"]), (["go"], 12))  # the documented default (e2e/README.md)
        for bad in (["--parallel"], ["--parallel", "0"], ["--parallel", "x"], ["--parallel", "\u00b2"],
                    ["--parallel", "-3"]):
            with self.subTest(bad=bad):
                with self.assertRaises(check.SetError):
                    check._parallel(bad)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(check.main(bad), 2)  # one line, no traceback
                self.assertTrue(err.getvalue().startswith("e2e: --parallel"), err.getvalue())

    def started(self, *ids):
        return ["started %s in the background\n" % i for i in ids]

    def test_rows_that_match_as_designed_give_0_even_when_they_are_red(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        code, lines = self.run_set([row(failed=1), row(failed=1)], self.started("r1", "r2"))
        self.assertEqual(code, 0, lines)
        starts = [argv for argv, _ in self.calls if "wait" not in argv]
        profile = Path(starts[0][starts[0].index("--profile") + 1])
        self.assertIn('image = "golang@sha256:%s"' % ("0" * 64), profile.read_text())  # the image as served now
        self.assertEqual(sum(1 for argv, _ in self.calls if "wait" in argv), 1)  # one wait for all

    def test_one_mismatch_among_several_rows_gives_1(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        code, lines = self.run_set([row(failed=1), row(failed=2)], self.started("r1", "r2"))
        self.assertEqual(code, 1)
        self.assertEqual(sum(1 for line in lines if line.startswith("FAIL")), 1)

    def test_a_known_mismatch_fails_nothing_and_a_new_one_does(self):
        known = {"reason": "a filed defect", "mismatches": ["failure TestBad: line expected 99, got 12"]}
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        code, lines = self.run_set([row(failure=[{"name": "TestBad", "line": 99}], known=known), row()],
                                   self.started("r1", "r2"))
        self.assertEqual(code, 0, lines)
        self.assertTrue(self.table()[0].startswith("KNOWN demo"), self.table())

    def test_it_prints_only_the_rows_that_do_not_match_and_the_count_the_whole_table_goes_to_its_files(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        code, lines = self.run_set([row(failed=1), row(failed=2)], self.started("r1", "r2"), whole=False)
        self.assertEqual(code, 1)
        work = self.root / "work"
        self.assertEqual(lines[0], "e2e: 2 row(s), VM root /srv/staging, VMs u@h1 u@h2, at most 12 going at once; "
                                   "runs in %s" % (work / "runs.txt"))
        self.assertEqual(lines[1:-1], [
            "FAIL demo · unit · expected FAILED, failed 2 · got FAILED, passed 1, failed 1, skipped 1 · versions go 1.27.4",
            "       failed: expected 2, got 1",
            "       run r2 on vm2 (u@h2); images golang:latest@sha256:" + "0" * 64])
        self.assertEqual(lines[-1], "e2e: 1 of 2 row(s) match, 1 mismatch; table in %s, runs in %s, JUnit XML in %s, "
                                    "summaries in %s" % (work / "table.txt", work / "runs.txt", work / "junit.xml",
                                                         work / "wait.log"))
        self.assertEqual([line[:4] for line in self.table() if not line.startswith(" ")], ["ok  ", "FAIL"])
        self.assertIn("       run r1 on vm1 (u@h1); images golang:latest@sha256:" + "0" * 64, self.table())
        self.assertEqual((work / "runs.txt").read_text(), "r1 demo unit\nr2 demo unit\n")
        suite = ElementTree.fromstring((work / "junit.xml").read_text())
        self.assertEqual((suite.get("tests"), suite.get("failures")), ("2", "1"))
        cases = suite.findall("testcase")
        self.assertEqual([(c.get("classname"), c.get("name")) for c in cases], [("demo", "unit [r1]"), ("demo", "unit [r2]")])
        self.assertIsNone(cases[0].find("failure"))
        self.assertEqual(cases[1].find("failure").get("message"), "failed: expected 2, got 1")

    def test_a_vm_no_row_ran_on_is_printed_and_is_a_failed_case_of_the_junit_xml(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        code, lines = self.run_set([row(failed=1)], self.started("r1"))
        self.assertEqual(code, 1)
        self.assertEqual(lines[-2], "FAIL vm2 (u@h2): no row of the set ran on it")
        self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match, 1 VM(s) no row ran on; "), lines)
        self.assertEqual(self.table()[-1], "FAIL vm2 (u@h2): no row of the set ran on it")
        suite = ElementTree.fromstring((self.root / "work" / "junit.xml").read_text())
        self.assertEqual((suite.get("tests"), suite.get("failures")), ("2", "1"))
        self.assertEqual(suite.findall("testcase")[-1].find("failure").get("message"),
                         "vm2 (u@h2): no row of the set ran on it")

    def test_each_run_is_compared_once_as_soon_as_it_has_finished(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        order = []
        real = check.collect

        def collect(runs_dir, project, row, run_id, *args):
            order.append(("compare", run_id))
            return real(runs_dir, project, row, run_id, *args)
        with mock.patch.object(check, "collect", collect):
            code, lines = self.run_set([row(failed=1), row(failed=1)], self.started("r1", "r2"))
        self.assertEqual(code, 0, lines)
        # compared while the set waits for its runs to end, before `progon wait` writes their summaries; not again
        self.assertEqual(order, [("compare", "r1"), ("compare", "r2")])

    def waiting_until(self, done, outputs):
        """progon whose `wait` returns once `done` is set, as the real one returns once its runs have ended."""
        fake = self.fake(outputs)

        def run(argv, **kwargs):
            if "wait" in argv:
                self.assertTrue(done.wait(60), "progon wait was never let go")
            return fake(argv, **kwargs)
        return run

    def test_the_set_prints_its_progress_while_a_run_still_goes(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        now, done, compared = [0], threading.Event(), []
        real = check.collect

        def sleep(seconds):
            now[0] += seconds
            if now[0] >= 700 and not done.is_set():
                self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
                done.set()

        def collect(runs_dir, project, row_, run_id, *args):
            compared.append(run_id)
            return real(runs_dir, project, row_, run_id, *args)
        self.project("demo")
        rows = [("demo", e, None, None, self.profiles / "demo.toml") for e in (row(failed=1), row(failed=2))]
        lines = []
        with mock.patch.object(check, "collect", collect):
            code = check.run_set(rows, self.config, {}, self.waiting_until(done, self.started("r1", "r2")),
                                 lines.append, False, self.root / "work", resolve=lambda reference: "sha256:" + "0" * 64,
                                 sleep=sleep, clock=lambda: now[0],
                                 ended=lambda runs_dir, run_id: (self.runs / run_id / "state.json").exists())
        self.assertEqual(code, 1)
        self.assertEqual([line for line in lines if " done, " in line],
                         ["e2e: 1 of 2 row(s) done, 0 mismatch so far (10 min)"])  # r1 compared, r2 going
        self.assertTrue(lines[-1].startswith("e2e: 1 of 2 row(s) match, 1 mismatch; "), lines)
        self.assertEqual(compared, ["r1", "r2"])  # r1 as it finished, its result the table's; r2 once

    def test_progon_wait_starts_as_soon_as_the_runs_have_started_not_once_they_have_ended(self):
        # it releases a grant a run left unreleased, which another run's quota wait may need: here the run ends
        # only once the wait has started
        fake = self.fake(self.started("r1"))

        def run(argv, **kwargs):
            if "wait" in argv:
                self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
            return fake(argv, **kwargs)
        slept = []

        def sleep(seconds):  # 10 ms each: the wait's thread gets its turn; 10 s in all is a failure, not a hang
            slept.append(seconds)
            self.assertLess(len(slept), 1000, "the set waits for a run that ends only once progon wait has started")
            time.sleep(0.01)
        self.project("demo")
        code = check.run_set([("demo", row(failed=1), None, None, self.profiles / "demo.toml")], self.config, {},
                             run, [].append, False, self.root / "work", resolve=lambda reference: "sha256:" + "0" * 64,
                             sleep=sleep, ended=lambda runs_dir, run_id: False)
        self.assertEqual(code, 0)
        self.assertEqual(sum(1 for argv, _ in self.calls if "wait" in argv), 1)

    def test_progon_wait_starts_before_a_run_that_has_finished_already_is_compared(self):
        # r1 has finished as r2 starts: it is compared beside the wait, not between the starts before it
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        waiting, real = threading.Event(), check.collect
        fake = self.fake(self.started("r1", "r2"))

        def run(argv, **kwargs):
            if "wait" in argv:
                waiting.set()
            return fake(argv, **kwargs)

        def collect(*args):
            self.assertTrue(waiting.wait(30), "the comparison came first and held the wait back")
            return real(*args)
        self.project("demo")
        with mock.patch.object(check, "collect", collect):
            code = check.run_set([("demo", row(failed=1), None, None, self.profiles / "demo.toml")] * 2,
                                 self.config, {}, run, [].append, False, self.root / "work",
                                 resolve=lambda reference: "sha256:" + "0" * 64, sleep=lambda seconds: None)
        self.assertEqual(code, 0)

    def test_stopped_by_hand_the_set_stops_at_once_and_leaves_the_wait_to_its_runs(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        released, fake = threading.Event(), self.fake(self.started("r1"))
        self.addCleanup(released.set)

        def run(argv, **kwargs):
            if "wait" in argv:
                released.wait(60)  # a run still going: the wait has not returned
            return fake(argv, **kwargs)

        def collect(*args):
            raise KeyboardInterrupt
        self.project("demo")
        with mock.patch.object(check, "collect", collect), self.assertRaises(KeyboardInterrupt):
            check.run_set([("demo", row(failed=1), None, None, self.profiles / "demo.toml")], self.config, {}, run,
                          [].append, False, self.root / "work", resolve=lambda reference: "sha256:" + "0" * 64,
                          sleep=lambda seconds: None)
        self.assertFalse(released.is_set())  # it did not wait for the wait

    def test_a_new_set_takes_its_files_over_and_leaves_none_of_the_set_before(self):
        work = self.root / "work"
        work.mkdir()
        for name in ("runs.txt", "table.txt", "junit.xml", "wait.log"):
            (work / name).write_text("the set before\n")
        files = check._Files(work)
        self.assertEqual((work / "runs.txt").read_text(), "")
        self.assertEqual([n for n in ("table.txt", "junit.xml", "wait.log") if (work / n).exists()], [])
        self.assertEqual(files.unwritten, {})

    def test_a_run_s_vm_is_its_state_s_label_and_the_host_it_names(self):
        hosts = ["u@h1", "u@h2"]
        meta = {"meta": {"vm": "vm1"}}
        self.assertEqual(check.vm_shown(meta, {"vm": "vm2"}, hosts), "vm2 (u@h2)")  # the state's, where it ran
        self.assertEqual(check.vm_shown(meta, {}, hosts), "vm1 (u@h1)")  # the report's when the state has none
        self.assertEqual(check.vm_shown(None, {"vm": "vm3"}, hosts), "vm3")  # not one of the hosts: the label
        self.assertIsNone(check.vm_shown(None, {}, hosts))

    def test_a_file_of_the_set_that_cannot_be_written_stops_neither_the_rows_nor_the_count(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        work = self.root / "work"
        for name in ("runs.txt", "table.txt", "junit.xml", "wait.log"):
            with self.subTest(name):
                shutil.rmtree(work, ignore_errors=True)
                (work / name).mkdir(parents=True)  # a write to it fails as a full disk's would
                self.calls.clear()
                code, lines = self.run_set([row(failed=1)], self.started("r1"), whole=False)
                self.assertEqual(code, 0, lines)
                self.assertTrue(lines[-2].startswith("e2e: %s could not be written (" % (work / name)), lines)
                self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match; "), lines)

    def test_the_progress_is_a_line_now_and_then_with_the_rows_done_and_the_mismatches_so_far(self):
        now, lines, finished, compared = [0], [], set(), []

        def compare_as(run_id, problems):
            def compare():
                compared.append(run_id)
                return {"run_id": run_id, "problems": problems}
            return compare
        progress = check._Progress(4, lines.append, self.runs, clock=lambda: now[0],
                                   finished=lambda runs_dir, run_id: run_id in finished, every=600)
        progress.watch("r1", compare_as("r1", []))
        progress.watch("r2", compare_as("r2", ["exit: expected 1, got 0"]))
        progress.watch("r3", compare_as("r3", []))
        steps = [(10, {"r1"}), (300, {"r1", "r2"}), (600, {"r1", "r2"}), (900, {"r1", "r2"}),
                 (1260, {"r1", "r2", "r3"})]
        for at, ended in steps:
            now[0] = at
            finished.update(ended)
            progress.poll()
        self.assertEqual(lines, ["e2e: 2 of 4 row(s) done, 1 mismatch so far (10 min)",
                                 "e2e: 3 of 4 row(s) done, 1 mismatch so far (21 min)"])
        self.assertEqual(compared, ["r1", "r2", "r3"])  # each once, as it finished
        self.assertEqual(progress.take("r2"), {"run_id": "r2", "problems": ["exit: expected 1, got 0"]})
        self.assertIsNone(progress.take("r2"))  # the table takes it once
        progress.count([{"problems": []}, {"problems": ["pair: ..."]}])  # a pair's two runs: one row
        now[0] = 1900
        progress.poll()
        self.assertEqual(lines[-1], "e2e: 4 of 4 row(s) done, 2 mismatch so far (31 min)")

    def test_the_whole_set_must_have_run_on_every_vm(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        code, lines = self.run_set([row()], self.started("r1"))
        self.assertEqual(code, 1)
        self.assertIn("FAIL vm2 (u@h2): no row of the set ran on it", lines)
        self.calls.clear()
        self.assertEqual(self.run_set([row()], self.started("r1"), whole=False)[0], 0)

    def test_every_row_starts_fresh(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.run_set([row()], self.started("r1"), whole=False)
        start = next(argv for argv, _ in self.calls if "--profile" in argv)
        self.assertIn("--fresh", start)

    def test_a_linked_row_starts_after_its_first_has_ended_alone_on_its_vm(self):
        self.finished("r1", report(MIXED, vm="vm2", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm1", run_id="r2", kind="again"), 1)
        code, lines = self.run_set([row(), row(kind="again", same_vm_as="demo unit")], self.started("r1", "r2"),
                                   whole=False)
        self.assertEqual(code, 0, lines)
        steps = [("start" if "--profile" in argv else argv[2], env.get("PROGON_VM_HOSTS")) for argv, env in self.calls]
        self.assertEqual(steps, [("start", None), ("wait", None), ("start", "u@h2"), ("wait", None)])
        self.assertTrue(any(line.startswith("ok   demo · again") for line in self.table()), lines)

    def test_a_linked_row_does_not_start_without_confirmed_cleanup(self):
        for index, cleanup in enumerate(("release failed: ssh_failed", None)):
            with self.subTest(cleanup=cleanup):
                self.calls.clear()
                first, second = "builder%d" % index, "successor%d" % index
                self.finished(first, report(MIXED, vm="vm2", run_id=first, cleanup=cleanup), 1)
                self.finished(second, report(MIXED, vm="vm1", run_id=second, kind="again"), 1)
                code, lines = self.run_set([row(), row(kind="again", same_vm_as="demo unit")],
                                           self.started(first, second), whole=False)
                self.assertEqual(code, 1, lines)
                self.assertEqual(sum(1 for argv, _ in self.calls if "--profile" in argv), 1)
                self.assertTrue(any("cleanup" in line for line in lines), lines)

    def test_a_run_its_step_collected_is_compared_once_though_the_next_step_reads_the_progress(self):
        now, moving, compared, polled, slept = [0], [False], [], threading.Event(), threading.Event()
        fake = self.fake(self.started("r1", "r2"))
        real = check.collect

        def run(argv, **kwargs):
            if "wait" in argv and not (self.runs / "r1").exists():  # r1 ends while its step waits, after the
                self.assertTrue(slept.wait(60))                     # progress has read it going: the step
                self.finished("r1", report(MIXED, vm="vm2", run_id="r1"), 1)  # collects it, not the progress
            elif "wait" in argv:  # the next step's wait lasts past a read of the progress
                self.assertTrue(polled.wait(60))
            if "--profile" in argv and any("--profile" in a for a, _ in self.calls):  # the next step starts:
                moving[0] = True                                                     # the clock moves from now
                self.finished("r2", report(MIXED, vm="vm1", run_id="r2", kind="again"), 1)
            return fake(argv, **kwargs)

        def sleep(seconds):
            slept.set()
            if moving[0]:
                now[0] += seconds
            if now[0] >= 2 * check.ENDED_POLL_SECONDS:
                polled.set()

        def collect(runs_dir, project, row_, run_id, *args):
            compared.append(run_id)
            return real(runs_dir, project, row_, run_id, *args)
        self.project("demo")
        rows = [("demo", e, None, None, self.profiles / "demo.toml")
                for e in (row(), row(kind="again", same_vm_as="demo unit"))]
        with mock.patch.object(check, "collect", collect):
            code = check.run_set(rows, self.config, {}, run, [].append, False, self.root / "work",
                                 resolve=lambda reference: "sha256:" + "0" * 64, sleep=sleep, clock=lambda: now[0],
                                 ended=lambda runs_dir, run_id: (self.runs / run_id).exists()
                                 and (run_id != "r2" or polled.is_set()))
        self.assertEqual(code, 0)
        self.assertEqual(compared, ["r1", "r2"])

    def test_a_linked_row_whose_first_reached_no_vm_is_a_mismatch_and_does_not_start(self):
        self.finished("r1", report(MIXED, vm="vm2", run_id="r1", stages=[{"name": "quota", "status": "fail"}]), 2)
        code, lines = self.run_set([row(), row(kind="again", same_vm_as="demo unit")], self.started("r1"),
                                   whole=False)
        self.assertEqual(code, 1)
        self.assertEqual(sum(1 for argv, _ in self.calls if "--profile" in argv), 1)
        self.assertIn("       linked: demo unit did not run on a VM; this row follows it there", lines)

    def test_a_run_file_that_cannot_be_read_is_its_rows_mismatch_and_the_table_is_whole(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
        (self.runs / "r1" / "report.json").write_text("{broken")
        code, lines = self.run_set([row(failed=1), row(failed=1)], self.started("r1", "r2"))
        self.assertEqual(code, 1)
        self.assertTrue(any("report.json cannot be read" in line for line in lines), lines)
        self.assertTrue(any(line.startswith("ok   demo") for line in self.table()), lines)  # the other row is in the table

    def test_run_files_of_another_shape_are_their_rows_mismatch(self):
        def broken(change):
            def text(data):
                change(data)
                return json.dumps(data)
            return text
        cases = (("report.json", "[]"), ("state.json", "[]"),
                 ("report.json", broken(lambda d: d.update(stages=None))),
                 ("report.json", broken(lambda d: d.update(stages=[{"status": "ok"}]))),
                 ("report.json", broken(lambda d: d["results"]["tests"].append({}))),
                 ("report.json", broken(lambda d: d.update(mutation={"mutants": [mutant("Killed", 3)]})
                                        or d["mutation"]["mutants"][0]["location"]["start"].pop("line"))),
                 ("report.json", broken(lambda d: d.update(mutation={"mutants": [mutant("Killed", 3)]})
                                        or d["mutation"]["mutants"][0]["location"]["start"].update(line=None))))
        for name, text in cases:
            with self.subTest(file=name, text=text):
                for run_dir in self.runs.iterdir():
                    shutil.rmtree(run_dir)
                self.calls.clear()
                self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
                self.finished("r2", report(MIXED, vm="vm2", run_id="r2"), 1)
                if callable(text):  # a report with a field of another shape
                    text = text(json.loads((self.runs / "r1" / "report.json").read_text()))
                (self.runs / "r1" / name).write_text(text)
                code, lines = self.run_set([row(failed=1), row(failed=1)], self.started("r1", "r2"))
                self.assertEqual(code, 1)
                self.assertTrue(any("%s cannot be read" % name in line for line in lines), lines)
                self.assertTrue(any(line.startswith("ok   demo") for line in self.table()), lines)

    def test_one_run_id_for_two_rows_or_a_row_not_started_stops_the_set(self):
        with self.assertRaises(check.SetError):
            self.run_set([row(), row()], self.started("r1", "r1"))
        with self.assertRaises(check.SetError):
            self.run_set([row()], ["progon: profile ... not found\n"])
        with self.assertRaises(check.SetError):
            self.run_set([row()], self.started("r1"), resolve=mock.Mock(side_effect=check.SetError("offline")))

    def test_a_row_that_does_not_start_cancels_those_started_and_nothing_starts_before_all_is_prepared(self):
        with self.assertRaises(check.SetError):
            self.run_set([row(), row()], self.started("r1") + ["progon: refused\n"])
        self.assertEqual([argv[-2:] for argv, _ in self.calls if "cancel" in argv], [["cancel", "r1"]])
        self.calls.clear()
        self.project("other")
        rows = [("demo", row(), None, None, self.profiles / "demo.toml"),
                ("other", row(), None, None, self.profiles / "other.toml")]
        offline = mock.Mock(side_effect=["sha256:" + "0" * 64, check.SetError("offline")])
        with self.assertRaises(check.SetError):
            check.run_set(rows, self.config, {}, self.fake(self.started("r1", "r2")), [].append, True,
                          self.root / "work", resolve=offline)
        self.assertEqual(self.calls, [])  # the second image failed before any row started

    def test_each_vm_runs_the_whole_set_on_each_vm_alone_and_needs_one(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        self.finished("r2", report(MIXED, vm="vm1", run_id="r2"), 1)
        self.project("demo")
        rows = [("demo", row(), None, None, self.profiles / "demo.toml")]
        lines = []
        code = check.each_vm(rows, self.config, {}, self.fake(self.started("r1", "r2")), lines.append, self.root / "w",
                             resolve=lambda reference: "sha256:" + "1" * 64)
        hosts = [env.get("PROGON_VM_HOSTS") for argv, env in self.calls if "wait" not in argv]
        self.assertEqual((code, hosts), (0, ["u@h1", "u@h2"]))
        # each VM's set its own files
        self.assertEqual([(self.root / "w" / ("runs-vm%d.txt" % n)).read_text() for n in (1, 2)],
                         ["r1 demo unit\n", "r2 demo unit\n"])
        self.assertTrue((self.root / "w" / "table-vm2.txt").read_text().startswith("ok   demo · unit"))
        with self.assertRaises(check.SetError):
            check.each_vm(rows, types.SimpleNamespace(root="/r", runs_dir=self.runs, hosts=[]), {})

    def test_each_vm_takes_no_project_names(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(check.main(["--each-vm", "go"]), 2)
        self.assertIn("--each-vm", err.getvalue())


def chain(*images):
    """meta.image_build of a report: each image `(folder, result, image_id)` (client/docs/model.md)."""
    return {"final": images[-1][0], "state": "succeeded", "images": [
        {"folder": f, "key": "k-" + f, "result": r, "seconds": 1, "image_id": i, "registry_checked": True}
        for f, r, i in images]}


def run_with_builders(run, runs, builders):
    """Keep simulated builders running from their start until progon wait collects their step."""
    final_states = {}

    def command(argv, **kwargs):
        if "wait" in argv:
            for path, state in final_states.items():
                path.write_text(state)
            final_states.clear()
        reply = run(argv, **kwargs)
        if "--profile" in argv:
            run_id = reply.stdout.split()[1]
            if run_id in builders:
                path = runs / run_id / "state.json"
                final_states[path] = path.read_text()
                pid = os.getpid()
                state = dict(json.loads(final_states[path]), status="running", pid=pid,
                             pid_identity=store.process_identity(pid))
                path.write_text(json.dumps(state))
        return reply
    return command


BASE, APP = "sha256:" + "a" * 64, "sha256:" + "b" * 64


class TwoRootsTest(unittest.TestCase):
    """--also-root (e2e/README.md, "Two roots of one VM"): the second root starts once the first run's live state
    shows it building its image, on that VM; the pair shares one build and one image id per folder."""

    ROOT2 = "/srv/second"
    ROWS = SetTest.ROWS
    setUp, project, listed, load = SetTest.setUp, SetTest.project, SetTest.listed, SetTest.load
    finished, fake, started, table = SetTest.finished, SetTest.fake, SetTest.started, SetTest.table

    def live(self, run_id, activity, phase="image"):
        (self.runs / run_id).mkdir(parents=True, exist_ok=True)
        (self.runs / run_id / "live-state.json").write_text(json.dumps(
            {"updated": "12:00:00", "phase": phase, "activity": activity, "failures": [], "survivors": []}))

    def image_report(self, run_id, vm, *images, kind="unit"):
        data = report(MIXED, vm=vm, run_id=run_id, kind=kind)
        data["meta"]["image_build"] = chain(*images)
        return data

    def test_the_folder_being_built_is_read_from_the_live_state_line_of_the_image_stage(self):
        cases = {"building image base (step 3/7, 1m 05s)": "base", "building image app.v2 (12s)": "app.v2",
                 "waiting for image base: built by another run on this VM (4s)": None,
                 "freeing disk for image base (2s)": None, "image base: present": None,
                 "sending image folder base": None}
        for activity, folder in cases.items():
            with self.subTest(activity=activity):
                self.live("r1", activity)
                self.assertEqual(check.building_folder(self.runs, "r1"), folder)
        self.live("r1", "building image base (3s)", phase="test")
        self.assertIsNone(check.building_folder(self.runs, "r1"))  # not the image stage
        (self.runs / "r1" / "live-state.json").write_text("{cut")
        self.assertIsNone(check.building_folder(self.runs, "r1"))
        self.assertIsNone(check.building_folder(self.runs, "absent"))

    def test_the_second_root_waits_for_the_build_on_the_vm_of_the_first(self):
        (self.runs / "r1").mkdir()
        (self.runs / "r1" / "state.json").write_text(json.dumps({"status": "running", "vm": "vm2"}))
        reads = []

        def sleep(seconds):
            reads.append(seconds)
            if len(reads) == 3:
                self.live("r1", "building image base (step 1/4, 2s)")
        found = check.await_building(self.runs, "r1", self.config.hosts, ended=lambda d, r: False, sleep=sleep,
                                     clock=lambda: 0)
        self.assertEqual(found, ("base", "u@h2"))
        self.assertEqual(reads, [check.BUILDING_POLL_SECONDS] * 3)

    def test_no_build_seen_in_time_or_before_the_run_ends_is_a_reason_not_a_start(self):
        (self.runs / "r1").mkdir()
        now = [0]

        def sleep(seconds):
            now[0] += seconds
        folder, why = check.await_building(self.runs, "r1", self.config.hosts, ended=lambda d, r: False,
                                           sleep=sleep, clock=lambda: now[0], deadline=10)
        self.assertIsNone(folder)
        self.assertIn("within 10 s", why)
        self.assertEqual(now[0], 10)
        folder, why = check.await_building(self.runs, "r1", self.config.hosts, ended=lambda d, r: True,
                                           sleep=sleep, clock=lambda: now[0])
        self.assertIsNone(folder)
        self.assertIn("ended", why)

    def test_building_sample_at_the_deadline_cannot_start_the_second_root(self):
        run = self.runs / "r1"
        self.live("r1", "building image base (9s)")
        (run / "state.json").write_text(json.dumps({"status": "running", "vm": "vm2"}))
        times = iter((0, 10))
        folder, why = check.await_building(self.runs, "r1", self.config.hosts,
                                           ended=lambda d, r: False, clock=lambda: next(times), deadline=10)
        self.assertIsNone(folder)
        self.assertIn("within 10 s", why)

    def test_one_build_one_wait_and_one_image_id_per_folder(self):
        first = self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP))
        shared = self.image_report("r2", "vm1", ("base", "waited", BASE), ("app", "waited", APP))
        self.assertEqual(check.compare_two_roots("base", first, shared), [])
        cases = {
            "the second built it too": (("base", "built", BASE), ("app", "built", APP)),
            "the second found it present": (("base", "present", BASE), ("app", "waited", APP)),
            "another image id": (("base", "waited", BASE), ("app", "waited", "sha256:" + "c" * 64)),
            "no image id": (("base", "waited", None), ("app", "waited", APP)),
            "another chain": (("base", "waited", BASE),),
        }
        for name, images in cases.items():
            with self.subTest(case=name):
                problems = check.compare_two_roots("base", first, self.image_report("r2", "vm1", *images))
                self.assertTrue(problems and all(p.startswith("also-root: ") for p in problems), problems)
        self.assertTrue(check.compare_two_roots("base", first, report(MIXED, run_id="r2")))  # no image stage

    def two_roots(self, outputs, builders=(), **kwargs):
        self.project("demo")
        entry = ("demo", row(failed=1), None, None, self.profiles / "demo.toml")
        lines = []
        run = run_with_builders(self.fake(outputs), self.runs, builders)
        code = check.run_two_roots(entry, self.ROOT2, self.config, {}, run, lines.append,
                                   self.root / "work", resolve=lambda reference: "sha256:" + "0" * 64,
                                   sleep=lambda seconds: None, **kwargs)
        return code, lines

    def test_the_second_root_starts_on_the_first_runs_vm_and_the_pair_is_compared(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "waited", BASE), ("app", "waited", APP)), 1)
        self.live("r1", "building image base (step 2/4, 9s)")
        code, lines = self.two_roots(self.started("r1", "r2"), builders=("r1",))
        self.assertEqual(code, 0, lines)
        steps = [(argv[2] if "--profile" not in argv else "start", env.get("PROGON_VM_ROOT"),
                  env.get("PROGON_VM_HOSTS")) for argv, env in self.calls]
        self.assertEqual(steps, [("start", "/srv/staging", None), ("start", self.ROOT2, "u@h2"),
                                 ("wait", None, None)])
        self.assertEqual(next(argv for argv, _ in self.calls if "wait" in argv)[-2:], ["r1", "r2"])
        self.assertTrue(any(line.startswith("ok   demo · unit (root /srv/second)")
                            for line in self.table("table-also-root.txt")), lines)
        self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match; "), lines)  # its two runs are one row

    def test_a_second_run_that_built_its_own_image_fails_the_row(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "built", "sha256:" + "d" * 64),
                                              ("app", "built", APP)), 1)
        self.live("r1", "building image base (9s)")
        code, lines = self.two_roots(self.started("r1", "r2"), builders=("r1",))
        self.assertEqual(code, 1)
        self.assertTrue(any("also-root: image base of the second run: expected waited, got built" in line
                            for line in lines), lines)
        self.assertTrue(lines[-1].startswith("e2e: 0 of 1 row(s) match, 1 mismatch; "), lines)

    def test_a_first_run_never_seen_building_fails_the_row_and_the_second_root_does_not_start(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "present", BASE), ("app", "present", APP)), 1)
        self.live("r1", "building image base (9s)")  # the previous live sample outlives the finished state
        code, lines = self.two_roots(self.started("r1"))
        self.assertEqual(code, 1)
        self.assertEqual(sum(1 for argv, _ in self.calls if "--profile" in argv), 1)
        self.assertTrue(any("also-root: the first run never was seen building its image" in line
                            and "root /srv/second was not started" in line for line in lines), lines)

    def test_the_mode_takes_one_row_whose_key_is_new_and_another_root(self):
        nonce = '[workspace]\ncopy = "proj"\nnonce = "base"\n'
        self.project("plain")
        self.project("nonced", rows=nonce + self.ROWS + self.ROWS.replace('"unit"', '"again"')
                     + 'same_vm_as = "nonced unit"\n')
        self.listed("plain unit", "nonced unit", "nonced again")

        def load(names):
            return self.load(names, adapters=("go",))
        entry = check._also_root_entry("nonced unit", load)
        self.assertEqual((entry[0], entry[1]["kind"], entry[3]["nonce"]), ("nonced", "unit", "base"))
        for key in ("plain unit", "nonced other", "nonced again", "nonced"):
            # no workspace nonce (a second root could find the image present), no such row, a linked row, no kind
            with self.subTest(key=key):
                with self.assertRaises(check.SetError):
                    check._also_root_entry(key, load)
        for argv in (["--also-root", "relative", "plain unit"], ["--also-root"], ["--also-root", "/r2"],
                     ["--also-root", "/r2", "plain", "unit"], ["--each-vm", "--also-root", "/r2", "plain unit"]):
            # refused before any row is read or any VM is asked
            with self.subTest(argv=argv):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(check.main(argv), 2)
                self.assertIn("--also-root", err.getvalue())



def top_reply(**fields):
    """An `ok` reply of `status` on a root with `pool_status` and `wait_announce`, no drain."""
    payload = {"now": "2026-12-15T12:00:10Z", "features": ["pool_status", "wait_announce"], "draining": None,
               "waiting": [], "waiting_incomplete": False}
    payload.update(fields)
    return 0, json.dumps(dict(payload, ok=True)).encode(), b""


class TopRootTransport:
    """Answers `python3 -c` with the real roots of `real` ({host: {path asked: real path}}) and the commands of
    progon-server from `replies` ({(host, command): reply or a list, one per call, the last one staying})."""

    def __init__(self, real, replies):
        self.real, self.replies, self.calls = real, replies, []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[1] == "-c":
            self.calls.append((host, "realpath", argv[3:]))
            return 0, json.dumps([self.real[host].get(path, path) for path in argv[3:]]).encode(), b""
        self.calls.append((host, argv[2], argv[5:]))
        reply = self.replies[(host, argv[2])]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


ENTRY = {"owner": "agent", "whose": {"text": "agent"}, "project": "shell", "kind": "exit",
         "request_key_hash": check.key_hash("agent", "run-1"), "cpu": 1.5, "memory_mib": 2048, "disk_mib": 10240,
         "waited_seconds": 12, "vms": ["vm1", "vm2"]}
EXPECTED = {"project": "shell", "kind": "exit", "cpu": 1.5, "memory_mib": 2048, "disk_mib": 10240}
LOAD = {"load1": 1.0, "cores": 8, "cpu": 0.125, "memory_total_mib": 16384, "memory_available_mib": 8192,
        "disk_total_mib": 102400, "disk_free_mib": 51200, "disk_available_mib": 51200, "disk_room_mib": 40960,
        "disk_short": False, "drained": True}


def top_document(items, loads=(LOAD, LOAD)):
    return {"format": 1, "vms": [{"vm": "vm%d" % n, "parts": {"load": {"state": "ok" if load else "error"}},
                                  "load": load} for n, load in enumerate(loads, 1)],
            "waiting": {"items": items, "incomplete": []}}


class TopRootTest(unittest.TestCase):
    """--top-root (e2e/README.md, "A root held in drain"): its arguments, the row it takes, what it expects of the
    raw `status` and of `progon top`, the target it refuses, and how it lifts its drain."""

    ROWS = SetTest.ROWS
    setUp, project, listed, load = SetTest.setUp, SetTest.project, SetTest.listed, SetTest.load
    HOSTS = ["u@h1", "u@h2"]

    def servers(self, transport, root="/srv/staging"):
        return [server.Server(transport, host, root, "vm%d" % n) for n, host in enumerate(self.HOSTS, 1)]

    def test_arguments_name_one_row_and_an_absolute_root_and_go_alone(self):
        self.assertEqual(check._top_root(["a", "--top-root", "/srv/staging", "b"]), (["a", "b"], "/srv/staging"))
        self.assertEqual(check._top_root(["a"]), (["a"], None))
        for argv in (["--top-root", "relative", "plain unit"], ["--top-root"], ["--top-root", "/r", "plain", "unit"],
                     ["--each-vm", "--top-root", "/r", "plain unit"],
                     ["--top-root", "/r", "--also-root", "/r2", "plain unit"]):
            # refused before any row is read or any VM is asked
            with self.subTest(argv=argv):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(check.main(argv), 2)
                self.assertIn("--top-root", err.getvalue())

    def test_the_row_runs_alone_in_the_context_set_by_top_root(self):
        self.project("plain", rows=self.ROWS + self.ROWS.replace('"unit"', '"again"') + 'same_vm_as = "plain unit"\n'
                     + self.ROWS.replace('"unit"', '"stored"') + 'root = "source"\n'
                     + self.ROWS.replace('"unit"', '"cpu"') + 'args = ["--cpu", "2"]\n'
                     + self.ROWS.replace('"unit"', '"waits"') + 'args = ["--quota-wait=10"]\n'
                     + self.ROWS.replace('"unit"', '"environment"') + 'env = { SAMPLE_SETTING = "sample" }\n')
        self.project("paired", rows='[workspace]\ncopy = "proj"\nnonce = "base"\n' + self.ROWS + "pair = true\n")
        self.listed("plain unit", "plain again", "plain stored", "plain cpu --cpu 2", "plain waits --quota-wait=10",
                    "plain environment", "paired unit")

        def load(names):
            return self.load(names, adapters=("go",))
        entry = check._top_root_entry("plain unit", load)
        self.assertEqual((entry[0], entry[1]["kind"]), ("plain", "unit"))
        for key in ("plain other", "plain again", "plain stored", "plain cpu --cpu 2", "plain waits --quota-wait=10",
                    "plain environment", "paired unit", "plain"):
            with self.subTest(key=key), self.assertRaises(check.SetError):
                check._top_root_entry(key, load)

    def test_the_expected_request_is_the_runs_budget_with_the_fractional_cpu(self):
        # the grant's budget (orchestrate.build_spec): the runner's CPU as --cpu 1.5 sets it, plus the broker's room
        profile = self.root / "shell.toml"
        profile.write_text('schema = 1\nroot = "."\n[defaults]\nadapter = "shell"\nimage = "alpine:3"\n'
                           'memory_mib = 2048\ndisk_gib = 10\n[kind.exit.selection]\ndefault = ["a.sh"]\n'
                           '[kind.room]\nbroker = true\nbroker_cpu = 0.25\nbroker_memory_mib = 512\n'
                           '[kind.room.selection]\ndefault = ["a.sh"]\n')
        self.assertEqual(check.expected_request(profile, "exit"), EXPECTED)
        self.assertEqual(check.expected_request(profile, "room"), dict(EXPECTED, kind="room", cpu=1.75,
                                                                       memory_mib=2560))

    def test_the_key_hash_is_the_servers_form(self):
        # protocol: request_key_hash = sha256 of owner, a zero byte and the request key (the run id)
        self.assertEqual(check.key_hash("agent", "run-1"), hashlib.sha256(b"agent\x00run-1").hexdigest())

    def test_top_must_show_one_item_seen_on_every_vm_with_the_request_as_it_is_and_a_good_load(self):
        wanted = ENTRY["request_key_hash"]
        self.assertEqual(check.top_waiting_problems(top_document([ENTRY]), "agent", wanted, EXPECTED,
                                                    ["vm1", "vm2"]), [])
        cases = {
            "no item": top_document([]),
            "two items": top_document([ENTRY, dict(ENTRY)]),
            "seen on one VM": top_document([dict(ENTRY, vms=["vm1"])]),
            "cpu rounded": top_document([dict(ENTRY, cpu=2)]),
            "another run of the same request": top_document([dict(ENTRY, request_key_hash="0" * 64)]),
            "no load of vm2": top_document([ENTRY], loads=(LOAD, None)),
            "vm2 omitted": top_document([ENTRY], loads=(LOAD,)),
            "all VMs omitted": top_document([ENTRY], loads=()),
            "unknown waiting": top_document(None),
        }
        for name, document in cases.items():
            with self.subTest(case=name):
                self.assertNotEqual(check.top_waiting_problems(document, "agent", wanted, EXPECTED,
                                                               ["vm1", "vm2"]), [])

    def test_plain_top_must_show_the_fractional_request_and_numbers_for_every_vm_without_escapes(self):
        load_line = "%s  ##                  13%%    1 of 8     8 of 16 GB    50%%   0 runs   drained"
        waiting = "      shell               exit          waits 12s    needs 1.5 CPU 2 GB   agent"
        good = "\n".join([load_line % "vm1", load_line % "vm2", "WAITING FOR QUOTA", waiting]) + "\n"
        self.assertEqual(check.top_plain_problems(good, EXPECTED, ["vm1", "vm2"]), [])
        for name, text in {"cpu rounded": good.replace("1.5 CPU", "2 CPU"),
                           "request printed outside WAITING": waiting + "\n" + good.replace(waiting, ""),
                           "vm2 without numbers": good.replace(load_line % "vm2", "vm2   no answer: ssh_failed"),
                           "an escape": "\x1b[1m" + good}.items():
            with self.subTest(case=name):
                self.assertNotEqual(check.top_plain_problems(text, EXPECTED, ["vm1", "vm2"]), [])

    def test_a_root_that_is_the_configured_one_under_another_path_is_refused_before_any_drain(self):
        real = {"u@h1": {}, "u@h2": {"/srv/staging/bin/progon-server.pyz": "/srv/progon/bin/progon-server.pyz"}}
        replies = {(host, "status"): top_reply() for host in self.HOSTS}
        transport = TopRootTransport(real, replies)
        with self.assertRaises(check.SetError) as raised:
            check.check_top_target(self.servers(transport), transport, "/srv/staging", ["/srv/progon"], "e2e-top-x")
        self.assertIn("u@h2", str(raised.exception))
        self.assertNotIn("drain", [command for _, command, _ in transport.calls])

    def test_a_root_without_the_features_or_already_drained_is_refused(self):
        for name, answer in {"old server": top_reply(features=["pool_status"]),
                             "drained": top_reply(draining={"reason": "r", "since": "s"})}.items():
            with self.subTest(case=name):
                replies = {("u@h1", "status"): top_reply(), ("u@h2", "status"): answer}
                transport = TopRootTransport({"u@h1": {}, "u@h2": {}}, replies)
                with self.assertRaises(check.SetError):
                    check.check_top_target(self.servers(transport), transport, "/srv/staging", ["/srv/progon"], "o")
        transport = TopRootTransport({"u@h1": {}, "u@h2": {}}, {(h, "status"): top_reply() for h in self.HOSTS})
        self.assertEqual(check.check_top_target(self.servers(transport), transport, "/srv/staging", ["/srv/progon"],
                                                "o"), [("u@h1", "/srv/staging"), ("u@h2", "/srv/staging")])

    def test_the_toml_root_is_protected_even_with_an_environment_override(self):
        config_file = self.root / "config.toml"
        config_file.write_text('[vm]\nhosts = ["u@h1", "u@h2"]\nroot = "/srv/progon"\n')
        from progon.config import load_config
        real = {host: {"/srv/alias/bin/progon-server.pyz": "/srv/progon/bin/progon-server.pyz"}
                for host in self.HOSTS}
        transport = TopRootTransport(real, {(host, "status"): top_reply() for host in self.HOSTS})
        env = {"PROGON_VM_ROOT": "/srv/other", "PROGON_OWNER": "agent"}
        prepared = [("shell", {"kind": "exit"}, "shell", None, (self.root / "profile", []))]
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(check, "_prepare", return_value=prepared), \
                mock.patch.object(check, "expected_request", return_value=EXPECTED), \
                self.assertRaises(check.SetError):
            check.run_top_root(None, "/srv/alias", load_config(config_file), env, out=lambda _: None,
                               work=self.root, transport=transport)
        self.assertNotIn("drain", [command for _, command, _ in transport.calls])

    def test_a_missing_working_root_refuses_the_comparison(self):
        transport = TopRootTransport({}, {})
        with self.assertRaises(check.SetError):
            check.check_top_target(self.servers(transport), transport, "/srv/staging", [None], "o")
        self.assertEqual(transport.calls, [])

    def test_mode_options_go_before_the_rows_runner_options(self):
        def run(argv, **kwargs):
            separator = argv.index("--")
            self.assertEqual(argv[separator - 2:separator], ["--cpu", "1.5"])
            self.assertEqual(argv[separator + 1:], ["--cpu", "2"])
            return types.SimpleNamespace(stdout="started run-1 in the background\n")

        row = {"kind": "exit", "args": ["--", "--cpu", "2"]}
        self.assertEqual(check.start("shell", row, self.root / "profile", {}, run=run, extra=["--cpu", "1.5"]),
                         "run-1")

    def test_growth_uses_the_same_pair_and_completed_frames_must_meet_the_deadline(self):
        other = dict(ENTRY, request_key_hash="0" * 64, waited_seconds=100)
        raw = {host: {"features": ["wait_announce"], "waiting": [ENTRY]} for host in self.HOSTS}
        for case, other_next, own_next, late, accepted in (
                ("other pair grows", 101, 12, False, False), ("tested pair grows", 100, 13, False, True),
                ("the frame arrived late", 101, 13, True, False)):
            with self.subTest(case=case):
                now = [0]
                frames = iter([top_document([other, ENTRY]), top_document([
                    dict(other, waited_seconds=other_next), dict(ENTRY, waited_seconds=own_next)])])

                def top_output(env, run, plain=False):
                    if plain:
                        if late:
                            now[0] = 11
                        return ("vm1  ##  13%  1 of 8  8 of 16 GB  50%\n"
                                "vm2  ##  13%  1 of 8  8 of 16 GB  50%\n"
                                "WAITING FOR QUOTA\n      shell exit waits 13s needs 1.5 CPU\n"), None
                    return next(frames), None

                files = types.SimpleNamespace(write=lambda *_: None)
                with mock.patch.object(check, "TOP_ROOT_SEEN_SECONDS", 5 if not late else 10), \
                        mock.patch.object(check, "_raw_statuses", return_value=raw), \
                        mock.patch.object(check, "_top", side_effect=top_output):
                    problems, _ = check._seen(self.servers(None), ["vm1", "vm2"], {}, None, "agent",
                                              ENTRY["request_key_hash"], EXPECTED, files, self.root,
                                              lambda seconds: now.__setitem__(0, now[0] + seconds), lambda: now[0],
                                              lambda: False)
                self.assertEqual(not problems, accepted)

    def test_withdrawal_needs_a_vm_clock_and_can_only_be_confirmed_within_the_deadline(self):
        for case, vm_now, elapsed, accepted in (("missing clock", None, 0, False),
                                                ("late reply", "2026-12-15T12:00:10Z", 31, False),
                                                ("observed before expiry", "2026-12-15T12:00:10Z", 1, True)):
            with self.subTest(case=case):
                now = [0]
                copies = {host: {"expires_at": "2026-12-15T12:01:00Z"} for host in self.HOSTS}

                def read_statuses(*_):
                    now[0] += elapsed
                    return {host: {"features": ["wait_announce"], "waiting": [],
                                   **({"now": vm_now} if vm_now is not None else {})} for host in self.HOSTS}

                with mock.patch.object(check, "_raw_statuses", side_effect=read_statuses), \
                        mock.patch.object(check, "_top", return_value=(top_document([]), None)):
                    problems = check._gone(self.servers(None), "agent", ENTRY["request_key_hash"], copies, {}, None,
                                           types.SimpleNamespace(write=lambda *_: None), self.root,
                                           lambda seconds: now.__setitem__(0, now[0] + seconds), lambda: now[0])
                self.assertEqual(not problems, accepted)

    def test_drain_uses_no_wait_only_when_the_vm_advertises_it(self):
        replies = {
            ("u@h1", "status"): top_reply(features=["pool_status", "wait_announce", "drain_no_wait"]),
            ("u@h2", "status"): top_reply(),
            **{(host, "drain"): top_reply() for host in self.HOSTS},
        }
        transport = TopRootTransport({host: {} for host in self.HOSTS}, replies)
        servers = self.servers(transport)
        check.check_top_target(servers, transport, "/srv/staging", ["/srv/progon"], "e2e-top-x")
        check._drain_all(servers, "e2e-top-x")
        drains = [(host, args) for host, command, args in transport.calls if command == "drain"]
        common = ["--owner", "e2e-top-x", "--reason", "e2e top"]
        self.assertEqual(drains, [("u@h1", [*common, "--no-wait"]), ("u@h2", common)])

    def test_drain_timeout_gives_a_status_command_for_the_unconfirmed_vm(self):
        import subprocess

        transport = TopRootTransport({}, {("u@h1", "drain"): subprocess.TimeoutExpired("ssh", 60)})
        with self.assertRaises(check.SetError) as raised:
            check._drain_all(self.servers(transport), "e2e-top-x")
        message = str(raised.exception)
        self.assertIn("drain state is unknown", message)
        self.assertIn("ssh u@h1 'python3 /srv/staging/bin/progon-server.pyz status --protocol 1 --owner e2e-top-x'",
                      message)
        self.assertEqual(len(transport.calls), 1)

    def test_receiving_a_grant_after_its_deadline_does_not_pass(self):
        for elapsed, accepted in ((300, True), (301, False)):
            with self.subTest(elapsed=elapsed):
                now = [0]

                def status(*args, **kwargs):
                    now[0] += elapsed
                    return types.SimpleNamespace(returncode=0, stdout='{"vm": "vm2"}')

                problems = check._await_grant("run-1", {}, status, lambda: False,
                                               lambda seconds: now.__setitem__(0, now[0] + seconds), lambda: now[0])
                self.assertEqual(not problems, accepted)

    def test_an_observation_error_or_interrupt_still_returns_2_if_undrain_is_unconfirmed(self):
        for index, failure in enumerate((RuntimeError("observation failed"), KeyboardInterrupt())):
            with self.subTest(failure=type(failure).__name__):
                replies = {(host, "status"): [top_reply(), top_reply(draining={})] for host in self.HOSTS}
                replies.update({(host, command): top_reply() for host in self.HOSTS for command in ("drain", "undrain")})
                transport = TopRootTransport({host: {} for host in self.HOSTS}, replies)
                config = types.SimpleNamespace(hosts=self.HOSTS, owner="agent", root="/srv/progon",
                                               configured_root=None)
                row = {"kind": "exit"}
                prepared = [("shell", row, "shell", None, (self.root / "profile", []))]
                cancelled = []
                with contextlib.redirect_stderr(io.StringIO()) as errors, \
                        mock.patch.object(check, "_prepare", return_value=prepared), \
                        mock.patch.object(check, "expected_request", return_value=EXPECTED), \
                        mock.patch.object(check, "_seen", side_effect=failure), \
                        mock.patch.object(check, "_cancel", side_effect=lambda run_id, *_: cancelled.append(run_id)):
                    def run(*args, **kwargs):
                        return types.SimpleNamespace(stdout="started run-1 in the background\n")

                    code = check.run_top_root(None, "/srv/staging", config, {}, run=run, out=lambda _: None,
                                              work=self.root / str(index), transport=transport)
                self.assertEqual(code, 2)
                self.assertEqual(cancelled, ["run-1"])
                self.assertEqual([host for host, command, _ in transport.calls if command == "undrain"], self.HOSTS)
                for host in self.HOSTS:
                    self.assertIn(host, errors.getvalue())

    def record(self):
        files = types.SimpleNamespace(drain=self.root / "drain.json", write=lambda path, text: path.write_text(text))
        return {"owner": "e2e-top-x", "root": "/srv/staging", "lifted": False,
                "vms": [{"host": h, "root": "/srv/staging"} for h in self.HOSTS]}, files

    def test_the_drain_is_lifted_on_every_vm_with_its_own_owner_and_never_forced(self):
        record, files = self.record()
        replies = {}
        for host in self.HOSTS:
            replies[(host, "undrain")] = top_reply(was_draining=True)
            replies[(host, "status")] = top_reply()
        transport = TopRootTransport({}, replies)
        err = io.StringIO()
        self.assertTrue(check.lift_drain(self.servers(transport), "e2e-top-x", record, files, err))
        undrains = [(host, args) for host, command, args in transport.calls if command == "undrain"]
        self.assertEqual(undrains, [(h, ["--owner", "e2e-top-x"]) for h in self.HOSTS])
        self.assertEqual((err.getvalue(), json.loads(files.drain.read_text())["lifted"]), ("", True))

    def test_a_vm_not_confirmed_lifted_gets_the_procedure_and_its_neighbours_are_still_lifted(self):
        import signal
        record, files = self.record()
        replies = {("u@h1", "undrain"): SILENT_REPLY, ("u@h1", "status"): top_reply(),
                   ("u@h2", "undrain"): top_reply(was_draining=True), ("u@h2", "status"): top_reply()}
        transport = TopRootTransport({}, replies)
        err = io.StringIO()
        before = signal.getsignal(signal.SIGINT)
        self.assertFalse(check.lift_drain(self.servers(transport), "e2e-top-x", record, files, err))
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        self.assertIn(("u@h2", "undrain", ["--owner", "e2e-top-x"]), transport.calls)
        text = err.getvalue()
        self.assertIn("ssh u@h1 python3 /srv/staging/bin/progon-server.pyz undrain --protocol 1 --owner e2e-top-x",
                      text)
        self.assertNotIn("u@h2", text)
        self.assertNotIn("--force", text.replace("never --force", ""))
        self.assertFalse(files.drain.exists())  # not marked lifted

    def test_undrain_is_confirmed_only_by_an_explicit_null(self):
        for value in (None, {}, "", False):
            with self.subTest(draining=value):
                record, files = self.record()
                status = json.loads(top_reply()[1])
                if value is None:
                    del status["draining"]
                else:
                    status["draining"] = value
                replies = {(host, "undrain"): top_reply() for host in self.HOSTS}
                replies.update({("u@h1", "status"): (0, json.dumps(status).encode(), b""),
                                ("u@h2", "status"): top_reply()})
                err = io.StringIO()
                self.assertFalse(check.lift_drain(self.servers(TopRootTransport({}, replies)), "e2e-top-x",
                                                  record, files, err))
                self.assertFalse(record["lifted"])
                self.assertIn("u@h1", err.getvalue())


SILENT_REPLY = (255, b"", b"ssh: connect to host h1 port 22: Connection refused\n")

IMAGE_FAILED_SUMMARY = "progon demo unit: INFRASTRUCTURE FAILURE (vm1, 3s)\nimage base: image_build_failed at step 2\n"


def image_failed(run_id, vm, kind="unit"):
    """A report of a run whose image stage failed at folder base: no result and no id of any folder, no runner."""
    data = report(vm=vm, run_id=run_id, kind=kind,
                  stages=[{"name": "image", "status": "fail", "reason": "base failed"}])
    data["meta"]["image_build"] = {"final": "app", "state": "failed", "images": [], "logs": [],
                                   "error": {"code": "image_build_failed", "folder": "base", "step": 2, "tail": []}}
    return data


ATTEMPT, OTHER_ATTEMPT = "1b4e28ba-2fa1-11d2-883f-0016d3cca427", "6fa459ea-ee8a-3ca4-894e-db77e160355e"


def attempt_summary(token):
    """The summary of a run whose image stage failed at base, the last lines of the build with the step's line
    `attempt-token <token>`."""
    return IMAGE_FAILED_SUMMARY + "  | #5 attempt-token %s\n  | #5 ERROR: exit code: 3\n" % token


def attempt_log(token):
    """`progon show <run> --build-log` of that run: the step's command holds the text too, followed by the shell that
    makes the token, and the step's output the token itself."""
    return ("== image base: not built (image_build_failed) ==\n"
            "#5 [2/2] RUN echo attempt-token $(cat /proc/sys/kernel/random/uuid); exit 3\n"
            "#5 attempt-token %s\n#5 ERROR: exit code: 3\n" % token)


def waiting(log):
    """`log` (a `progon show <run> --build-log`) of a run that waited for another run's build of the key: the line
    the image stage writes then follows the folder's heading."""
    heading, _, rest = log.partition("\n")
    return heading + "\nwaiting for the build of this image by another run\n" + rest


class StepsTest(unittest.TestCase):
    """Sequences of rows on one VM, pairs of one key from one root, modes and edits of the scenario tree, folder
    results, image ids of the run followed and build logs (e2e/README.md, "Steps on one VM and pairs",
    "[workspace]")."""

    def test_a_run_its_step_collected_is_not_compared_again_by_a_later_step_s_progress(self):
        finished, compared = set(), []
        now = [0]
        progress = check._Progress(2, [].append, self.runs, clock=lambda: now[0],
                                   finished=lambda runs_dir, run_id: run_id in finished)
        progress.watch("r1", lambda: compared.append("r1") or {"problems": []})
        progress.poll()  # r1 is still going
        finished.add("r1")  # it finishes between this read and the next one, which the step does not wait for
        self.assertIsNone(progress.take("r1"))  # its step compares and counts it itself
        progress.count([{"problems": []}])
        now[0] = 3600
        progress.poll()  # the next step's
        self.assertEqual((compared, progress.done), ([], 1))

    def test_the_junit_xml_holds_a_tool_s_terminal_escapes_as_text(self):
        result = {"project": "demo", "row": row(), "run_id": "r1", "report": None, "summary": "",
                  "versions": ["go \x1b[31m1.27\x1b[0m"], "known": [], "problems": ["versions: \x1b[31mred\x00"]}
        suite = ElementTree.fromstring(check.junit([result], []))
        failure = suite.find("testcase").find("failure")
        self.assertEqual(failure.get("message"), "versions: \\x1b[31mred\\x00")
        self.assertIn("go \\x1b[31m1.27\\x1b[0m", failure.text)

    def test_a_run_list_that_cannot_be_written_stops_nothing_and_the_final_line_says_so(self):
        self.finished("r1", report(MIXED, vm="vm1", run_id="r1"), 1)
        work = self.root / "work"
        real = check._Files.started

        def started(files, *args):
            files.runs.unlink(missing_ok=True)
            files.runs.mkdir(exist_ok=True)  # a write to it fails as a full disk's would
            real(files, *args)
        with mock.patch.object(check._Files, "started", started):
            code, lines = self.run_set([row(failed=1)], self.fake(self.started("r1")))
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines[-2].startswith("e2e: %s could not be written (" % (work / "runs.txt")), lines)
        self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match; "), lines)
        self.assertIn("       run r1 on vm1 (u@h1); images golang:latest@sha256:" + "0" * 64, self.table())  # its id

    ROWS = SetTest.ROWS
    setUp, project, listed, load = SetTest.setUp, SetTest.project, SetTest.listed, SetTest.load
    finished, started, table, clocked = SetTest.finished, SetTest.started, SetTest.table, SetTest.clocked
    live, image_report = TwoRootsTest.live, TwoRootsTest.image_report

    def fake(self, outputs, logs=None, at_start=None, builders=()):
        """progon replaced at the edge: a start takes the next output (and calls `at_start`), `show <run>
        --build-log` answers `logs[run]` (exit code, text)."""
        def run(argv, **kwargs):
            self.calls.append((argv, kwargs.get("env") or {}))
            if "wait" in argv or "cancel" in argv:
                return types.SimpleNamespace(returncode=1 if "wait" in argv else 0, stdout="", stderr="")
            if "show" in argv:
                code, text = (logs or {})[argv[argv.index("show") + 1]]
                return types.SimpleNamespace(returncode=code, stdout=text, stderr="")
            if at_start:
                at_start()
            return types.SimpleNamespace(returncode=0, stdout=outputs.pop(0), stderr="")
        return run_with_builders(run, self.runs, builders)

    def run_set(self, expectations, run, workspace=None, scenario=None, **kwargs):
        """run_set over rows of demo; with `workspace` the rows' project has it, its tree made beforehand (the
        test's, prepare_workspace not called: it gives `scenario`, the profile file of that tree the rows then run
        with, or None)."""
        self.project("demo")
        rows = [("demo", e, None, workspace, self.profiles / "demo.toml") for e in expectations]
        lines = []
        self.clocked(kwargs)
        with mock.patch.object(check, "prepare_workspace", lambda project, workspace, profile: scenario):
            code = check.run_set(rows, self.config, {}, run, lines.append, False, self.root / "work",
                                 resolve=lambda reference: "sha256:" + "0" * 64, **kwargs)
        return code, lines

    def steps(self):
        """(what each progon call was, the VMs it was given) in order."""
        return [("start" if "--profile" in argv else argv[2], env.get("PROGON_VM_HOSTS")) for argv, env in self.calls]

    # -- the rows ----------------------------------------------------------------------------------------------------

    def test_a_row_may_follow_a_row_that_follows_another(self):
        step = '[[row]]\nkind = "%s"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\nsame_vm_as = "%s"\n'
        self.project("a", rows=self.ROWS + step % ("child", "a unit") + step % ("parent", "a child")
                     + step % ("broken", "a parent"))
        self.project("b", adapter="shell")
        self.listed("a unit", "a child", "a parent", "a broken", "b unit")
        rows = {check.row_key(r[0], r[1]): r[1] for r in self.load(["a"])}
        self.assertEqual({key: check.step_of(row, rows) for key, row in rows.items()},
                         {"a unit": 0, "a child": 1, "a parent": 2, "a broken": 3})

    def test_an_edit_at_a_step_another_row_of_the_project_runs_at_does_not_run(self):
        edit = '[[row.edit]]\nfile = "x.txt"\ntext = "2"\n'
        step = '[[row]]\nkind = "%s"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\nsame_vm_as = "a unit"\n'
        self.project("a", rows='[workspace]\ncopy = "p"\nnonce = "base"\n' + self.ROWS + step % "child" + edit
                     + step % "again")
        self.project("b", adapter="shell")
        self.listed("a unit", "a child", "a again", "b unit")
        with self.assertRaises(check.SetError) as raised:
            self.load()
        self.assertIn("a child: its edit is at step 1 of the project, which a again run at too", str(raised.exception))

    def test_a_new_attempt_follows_a_row_that_reads_the_same_attempt_token(self):
        failed = ('[[row]]\nkind = "%s"\nverdict = "INFRASTRUCTURE FAILURE"\nexit = 2\nfailed_stages = ["image"]\n'
                  '%s')
        again = 'same_vm_as = "a broken"\nnew_attempt = true\nattempt_token = "attempt-token"\n'
        cases = {"the same text": ('attempt_token = "attempt-token"\n', None),
                 "another text": ('attempt_token = "attempt"\n', "which needs the same `attempt_token`"),
                 "none": ("", "which needs the same `attempt_token`")}
        for case, (token, said) in cases.items():
            with self.subTest(case):
                self.project("a", rows=failed % ("broken", token) + failed % ("again", again))
                self.project("b", adapter="shell")
                self.listed("a broken", "a again", "b unit")
                if said is None:
                    self.assertEqual([r[1]["kind"] for r in self.load(["a"])], ["broken", "again"])
                    continue
                with self.assertRaises(check.SetError) as raised:
                    self.load()
                self.assertIn("a again: new_attempt compares its attempt token with that of a broken, " + said,
                              str(raised.exception))

    def test_a_step_s_keys_are_refused_when_written_wrong(self):
        follow = 'same_vm_as = "a unit"\n'
        cases = {
            "an edit of a row that follows none": ('[workspace]\ncopy = "p"\nnonce = "base"\n',
                                                   '[[row.edit]]\nfile = "x"\ntext = "y"\n', "same_vm_as"),
            "an edit without a tree": ("", follow + '[[row.edit]]\nfile = "x"\ntext = "y"\n', "[workspace]"),
            "an edit outside the tree": ('[workspace]\ncopy = "p"\nnonce = "base"\n',
                                         follow + '[[row.edit]]\nfile = "../x"\ntext = "y"\n', "inside the tree"),
            "an absolute edit": ('[workspace]\ncopy = "p"\nnonce = "base"\n',
                                 follow + '[[row.edit]]\nfile = "/x"\ntext = "y"\n', "inside the tree"),
            "an edit without its text": ('[workspace]\ncopy = "p"\nnonce = "base"\n',
                                         follow + '[[row.edit]]\nfile = "x"\n', "`text`"),
            "an edit with a key of its own": ('[workspace]\ncopy = "p"\nnonce = "base"\n',
                                              follow + '[[row.edit]]\nfile = "x"\ntext = "y"\nmode = "0600"\n',
                                              "unknown key(s) mode"),
            "a folder result not known": ("", '[row.images]\nbase = "rebuilt"\n', "`images`"),
            "image ids of no run followed": ("", "same_image_ids = true\n", "same_vm_as"),
            "a pair that is not true": ("", "pair = 1\n", "`pair`"),
            "a pair without a nonce": ("", "pair = true\n", "[workspace] with `nonce`"),
            "a build log that is not texts": ("", 'build_log = "image base"\n', "`build_log`"),
            "build log lines that are not texts": ("", 'build_log_lines = ["== image base ==", ""]\n',
                                                   "`build_log_lines`"),
            "a build log sequence that is not a list": ("", 'build_log_sequence = "line 1"\n',
                                                        "`build_log_sequence`"),
            "a build log sequence with a blank line": ("", 'build_log_sequence = ["line 1", " "]\n',
                                                       "`build_log_sequence`"),
            "absent summary lines that are not a list": ("", 'summary_absent_lines = "line 1"\n',
                                                         "`summary_absent_lines`"),
            "an absent summary line that is blank": ("", 'summary_absent_lines = ["  "]\n', "`summary_absent_lines`"),
            "an image reference that is not a text": ("", "image_reference = 1\n", "`image_reference`"),
            "an empty image reference": ("", 'image_reference = ""\n', "`image_reference`"),
            "no image build that is not true": ("", 'no_image_build = "yes"\n', "`no_image_build`"),
            "no image build and folder results": ("", 'no_image_build = true\n[row.images]\nbase = "built"\n',
                                                  "which `images` expects"),
            "no image build and a build log": ("", 'no_image_build = true\nbuild_log_lines = ["x"]\npair = true\n',
                                               "which `pair`, `build_log_lines` expect"),
            "no image build and an image stage that ends well": ("", 'no_image_build = true\n'
                                                                 'stages = { image = "ok" }\n',
                                                                 'which `stages.image = "ok"` expects'),
            "no image build and an image stage that fails": ("", 'no_image_build = true\nstages = { image = "fail" }\n',
                                                             'which `stages.image = "fail"` expects'),
            "no image build and a failed image stage": ("", 'no_image_build = true\nfailed_stages = ["image"]\n',
                                                        "which `failed_stages` naming `image` expects"),
            "an attempt token that is not a text": ("", 'failed_stages = ["image"]\nattempt_token = 1\n',
                                                    "`attempt_token`"),
            "an empty attempt token": ("", 'failed_stages = ["image"]\nattempt_token = " "\n', "`attempt_token`"),
            "an attempt token of a build that does not fail": ("", 'attempt_token = "attempt-token"\n',
                                                               "`failed_stages` must name `image`"),
            "reason patterns that are not a list": ("", 'failed_stages = ["image"]\nstage_reason_patterns = "sh"\n',
                                                    "`stage_reason_patterns`"),
            "a reason pattern that does not compile": ("", 'failed_stages = ["image"]\nstage_reason_patterns = ["("]\n',
                                                       "is not a regular expression"),
            "reason patterns of a row whose stages do not fail": ("", 'stage_reason_patterns = ["sh"]\n',
                                                                  "`failed_stages` names none"),
            "a summary tail of no line": ("", 'failed_stages = ["image"]\nsummary_tail_max = 0\n',
                                          "`summary_tail_max`"),
            "a summary tail that is not a number": ("", 'failed_stages = ["image"]\nsummary_tail_max = "20"\n',
                                                    "`summary_tail_max`"),
            "a summary tail of a build that does not fail": ("", "summary_tail_max = 20\n",
                                                             "`failed_stages` must name `image`"),
            "a new attempt that is not true": ("", follow + 'failed_stages = ["image"]\nattempt_token = "a"\n'
                                               'new_attempt = 1\n', "`new_attempt`"),
            "a new attempt without a token": ("", follow + "new_attempt = true\n", "`new_attempt`"),
            "a new attempt of a row that follows none": ("", 'failed_stages = ["image"]\nattempt_token = "a"\n'
                                                         "new_attempt = true\n", "`new_attempt`"),
            "a mode that is not octal": ('[workspace]\ncopy = "p"\nnonce = "base"\n[workspace.modes]\n"a" = "0800"\n',
                                         "", "octal"),
            "a mode given as a number": ('[workspace]\ncopy = "p"\nnonce = "base"\n[workspace.modes]\n"a" = 384\n',
                                        "", "octal"),
            "a mode outside the tree": ('[workspace]\ncopy = "p"\nnonce = "base"\n[workspace.modes]\n"../a" = "0600"\n',
                                        "", "inside the tree"),
        }
        for case, (head, keys, said) in cases.items():
            with self.subTest(case):
                with self.assertRaises(check.SetError) as raised:
                    check.parse_expectations(check.tomllib.loads('project = "a"\n' + head + self.ROWS + keys), "a")
                self.assertIn(said, str(raised.exception))
        found = check.parse_expectations(check.tomllib.loads(
            'project = "a"\n[workspace]\ncopy = "p"\nnonce = "base"\n[workspace.modes]\n'
            '".progon/images/app/k" = "0600"\n' + self.ROWS + '[[row]]\nkind = "child"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\n' + follow
            + 'same_image_ids = true\npair = true\nbuild_log = ["image base"]\n[row.images]\nbase = "present"\n'
            'app = "built"\n[[row.edit]]\nfile = ".progon/images/app/hello.txt"\ntext = "2"\n'), "a")
        self.assertEqual(found[1][1]["edit"], [{"file": ".progon/images/app/hello.txt", "text": "2"}])
        plain = check.parse_expectations(check.tomllib.loads(
            'project = "a"\n' + self.ROWS + 'no_image_build = true\nstages = { image = "absent", test = "ok" }\n'), "a")
        self.assertEqual(plain[0][1]["stages"], {"image": "absent", "test": "ok"})

    # -- a sequence ----------------------------------------------------------------------------------------------------

    def tree(self):
        """The scenario tree of project demo, committed: e2e/.work/demo with the image folders base and app."""
        tree = self.root / "e2e" / ".work" / "demo"
        for folder, files in (("base", {"Dockerfile": "FROM alpine\n"}),
                              ("app", {"Dockerfile": "FROM base\n", "hello.txt": "1\n"})):
            (tree / ".progon" / "images" / folder).mkdir(parents=True)
            for name, text in files.items():
                (tree / ".progon" / "images" / folder / name).write_text(text)
        for argv in (["init", "--quiet", "--initial-branch=main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "base"]):
            check.subprocess.run(["git", "-C", str(tree), *argv], check=True, capture_output=True)
        return tree

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_each_step_starts_alone_on_the_vm_once_the_one_before_has_ended_on_its_committed_edit(self):
        tree = self.tree()
        app, base = tree / ".progon" / "images" / "app", tree / ".progon" / "images" / "base"
        seen = []

        def at_start():  # the tree as each run starts: the files and the subject of its last commit
            subject = check.subprocess.run(["git", "-C", str(tree), "log", "-1", "--format=%s"], check=True,
                                           capture_output=True, text=True).stdout.strip()
            status = check.subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], check=True,
                                          capture_output=True, text=True).stdout
            seen.append(((app / "hello.txt").read_text(), (base / "Dockerfile").read_text(), subject, status))
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "present", BASE),
                                              ("app", "built", "sha256:" + "c" * 64), kind="child"), 1)
        self.finished("r3", self.image_report("r3", "vm1", ("base", "built", "sha256:" + "d" * 64),
                                              ("app", "built", "sha256:" + "e" * 64), kind="parent"), 1)
        rows = [row(failed=1, images={"base": "built", "app": "built"}),
                row(kind="child", failed=1, same_vm_as="demo unit", images={"base": "present", "app": "built"},
                    edit=[{"file": ".progon/images/app/hello.txt", "text": "2\n"}]),
                row(kind="parent", failed=1, same_vm_as="demo child", images={"base": "built", "app": "built"},
                    edit=[{"file": ".progon/images/base/Dockerfile", "text": "FROM alpine\nRUN true\n"}])]
        with mock.patch.object(check, "E2E", self.root / "e2e"):
            code, lines = self.run_set(rows, self.fake(self.started("r1", "r2", "r3"), at_start=at_start))
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.steps(), [("start", None), ("wait", None), ("start", "u@h2"), ("wait", None),
                                        ("start", "u@h2"), ("wait", None)])
        self.assertEqual(seen, [("1\n", "FROM alpine\n", "base", ""),
                                ("2\n", "FROM alpine\n", "step: demo child", ""),
                                ("2\n", "FROM alpine\nRUN true\n", "step: demo parent", "")])

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_an_edit_that_changes_nothing_stops_the_set_before_its_step(self):
        self.tree()
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        rows = [row(failed=1), row(kind="child", failed=1, same_vm_as="demo unit",
                                   edit=[{"file": ".progon/images/app/hello.txt", "text": "1\n"}])]
        with mock.patch.object(check, "E2E", self.root / "e2e"):
            with self.assertRaises(check.SetError) as raised:
                self.run_set(rows, self.fake(self.started("r1", "r2")))
        self.assertIn("demo child: its edit of .progon/images/app/hello.txt changes nothing", str(raised.exception))
        self.assertEqual(sum(1 for argv, _ in self.calls if "--profile" in argv), 1)

    def test_a_step_follows_a_run_whose_image_stage_failed_on_its_vm(self):
        # the failed build ran on the grant's VM: the next run of the key goes there and builds it again (a run
        # stopped before any VM, the quota's, is a mismatch with no start: SetTest)
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=IMAGE_FAILED_SUMMARY)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "built", BASE), ("app", "built", APP),
                                              kind="again"), 1)
        failed = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[],
                     images={"base": "absent", "app": "absent"})
        code, lines = self.run_set([failed, row(kind="again", failed=1, same_vm_as="demo unit",
                                                images={"base": "built", "app": "built"})],
                                   self.fake(self.started("r1", "r2")))
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.steps(), [("start", None), ("wait", None), ("start", "u@h2"), ("wait", None)])

    def test_a_folder_s_result_as_the_row_expects_it(self):
        ran = self.image_report("r1", "vm1", ("base", "present", BASE), ("app", "built", APP))
        self.assertEqual(check.compare_images(row(images={"base": "present", "app": "built"}), ran), [])
        self.assertEqual(check.compare_images(row(), ran), [])
        cases = {
            "another result": ({"base": "built"}, ran, ["images: image base expected built, got present"]),
            "a folder the stage did not report": ({"lib": "built"}, ran,
                                                  ["images: image lib expected built, got absent"]),
            "a result where none is expected": ({"app": "absent"}, ran,
                                                ["images: image app expected absent, got built"]),
            "no image stage": ({"app": "waited"}, report(MIXED), ["images: image app expected waited, got absent"]),
        }
        for case, (images, data, problems) in cases.items():
            with self.subTest(case):
                self.assertEqual(check.compare_images(row(images=images), data), problems)
        failed = image_failed("r1", "vm1")
        self.assertEqual(check.compare_images(row(images={"base": "absent", "app": "absent"}), failed), [])

    def test_the_run_used_the_image_the_row_names_and_built_none(self):
        def ran(reference="debian:bookworm-slim", build=None):
            data = report(MIXED)
            if reference is not None:
                data["meta"]["image"] = {"reference": reference, "id": "sha256:" + "f" * 64, "digest": None}
            if build is not None:
                data["meta"]["image_build"] = build
            return data
        wanted = row(image_reference="debian:bookworm-slim", no_image_build=True)
        cases = {
            "the image of [defaults], no image stage": (ran(), []),
            "another image": (ran("debian:12"),
                              ["image: expected the run's image debian:bookworm-slim, got debian:12"]),
            "no image": (ran(None), ["image: expected the run's image debian:bookworm-slim, got none"]),
            "an image stage": (ran(build=chain(("base", "built", BASE))),
                               ["image_build: expected none, the run has an image stage (final base)"]),
        }
        for case, (data, problems) in cases.items():
            with self.subTest(case):
                self.assertEqual(check.compare_run_image(wanted, data), problems)
        self.assertEqual(check.compare_run_image(row(), ran("debian:12", chain(("base", "built", BASE)))), [])
        self.assertEqual(check.compare_run_image(wanted, None), [])  # no report: compare says so

    def test_each_folder_s_image_id_is_that_of_the_run_followed(self):
        followed = self.image_report("r1", "vm1", ("base", "built", BASE), ("app", "built", APP))
        wanted = row(same_vm_as="demo unit", same_image_ids=True)
        same = self.image_report("r2", "vm1", ("base", "present", BASE), ("app", "present", APP))
        self.assertEqual(check.compare_image_ids(wanted, same, followed), [])
        cached = self.image_report("r2", "vm1", ("app", "present", APP))
        self.assertEqual(check.compare_image_ids(wanted, cached, followed), [])
        cached["meta"]["image_build"]["images"][0]["key"] = "another-key"
        cases = {
            "another id": self.image_report("r2", "vm1", ("base", "present", BASE), ("app", "built", BASE)),
            "no id": self.image_report("r2", "vm1", ("base", "present", None), ("app", "present", APP)),
            "another chain": self.image_report("r2", "vm1", ("base", "present", BASE)),
            "another key with the same image id": cached,
            "no image stage": report(MIXED, run_id="r2"),
        }
        for case, data in cases.items():
            with self.subTest(case):
                problems = check.compare_image_ids(wanted, data, followed)
                self.assertTrue(len(problems) == 1 and problems[0].startswith("same_image_ids: "), problems)
        no_ids = self.image_report("r1", "vm1", ("base", "built", None), ("app", "built", None))
        self.assertTrue(check.compare_image_ids(wanted, self.image_report("r2", "vm1", ("base", "present", None),
                                                                          ("app", "present", None)), no_ids))
        self.assertTrue(check.compare_image_ids(wanted, same, report(MIXED)))  # the run followed has none
        self.assertEqual(check.compare_image_ids(row(same_vm_as="demo unit"), cases["another id"], followed), [])

    def test_a_step_with_another_image_id_than_the_run_it_follows_fails(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "present", BASE), ("app", "built", BASE),
                                              kind="again"), 1)
        code, lines = self.run_set([row(failed=1), row(kind="again", failed=1, same_vm_as="demo unit",
                                                       same_image_ids=True)], self.fake(self.started("r1", "r2")))
        self.assertEqual(code, 1)
        self.assertTrue(any(line.startswith("FAIL demo · again") for line in lines), lines)
        self.assertTrue(any(line.strip().startswith("same_image_ids: the image ids are not those of the run it "
                                                    "follows") for line in lines), lines)

    # -- a pair --------------------------------------------------------------------------------------------------------

    def test_a_pair_requires_two_parallel_slots(self):
        self.finished("r1", self.image_report("r1", "vm2", ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("app", "waited", APP)), 1)
        self.live("r1", "building image app (9s)")
        with self.assertRaises(check.SetError):
            self.run_set([row(failed=1, pair=True)],
                         self.fake(self.started("r1", "r2"), builders=("r1",)), parallel=1)
        self.assertEqual(self.calls, [])

    def test_a_pair_reserves_its_waiter_slot_and_spaces_its_starts(self):
        self.finished("r0", report(MIXED, vm="vm1", run_id="r0"), 1)
        self.finished("r1", self.image_report("r1", "vm2", ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("app", "waited", APP)), 1)
        self.live("r1", "building image app (9s)")
        now, starts = [0], []

        def sleep(seconds):
            now[0] += seconds

        def ended(runs_dir, run_id):
            if run_id == "r0":
                return now[0] >= 5
            return check._ended(runs_dir, run_id)

        run = self.fake(self.started("r0", "r1", "r2"), at_start=lambda: starts.append(now[0]), builders=("r1",))
        code, lines = self.run_set([row(failed=1), row(failed=1, pair=True)], run,
                                   parallel=2, clock=lambda: now[0], sleep=sleep, ended=ended)
        self.assertEqual(code, 0, lines)
        self.assertGreaterEqual(starts[1], 5)
        self.assertGreaterEqual(starts[2] - starts[1], 1)

    def test_a_pair_s_waiter_starts_on_the_builders_vm_once_it_is_seen_building_and_shares_its_build(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "waited", BASE), ("app", "waited", APP)), 1)
        self.live("r1", "building image base (step 2/4, 9s)")
        code, lines = self.run_set([row(failed=1, pair=True, images={"base": "built", "app": "built"})],
                                   self.fake(self.started("r1", "r2"), builders=("r1",)))
        self.assertEqual(code, 0, lines)
        self.assertEqual(self.steps(), [("start", None), ("start", "u@h2"), ("wait", None)])
        self.assertEqual(next(argv for argv, _ in self.calls if "wait" in argv)[-2:], ["r1", "r2"])
        self.assertTrue(any(line.startswith("ok   demo · unit (waiter)") for line in self.table()), lines)
        self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match; "), lines)  # its two runs are one row

    def test_a_pair_s_waiter_that_waited_and_built_the_key_itself_fails_the_row(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "built", BASE), ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("base", "built", "sha256:" + "d" * 64),
                                              ("app", "built", APP)), 1)
        self.live("r1", "building image base (9s)")
        log = waiting("== image base: built, key k ==\nthe run that built this image left: this run builds it\n")
        code, lines = self.run_set([row(failed=1, pair=True)],
                                   self.fake(self.started("r1", "r2"), {"r2": (0, log)}, builders=("r1",)))
        self.assertEqual(code, 1)
        self.assertIn("       pair: image base of the second run: expected waited, got built", lines)
        self.assertTrue(lines[-1].startswith("e2e: 0 of 1 row(s) match, 1 mismatch; "), lines)
        # the waiter ran on the builder's VM alone: its label is vm1 there, the host says which VM that is
        self.assertTrue(any(line.startswith("       run r2 on vm1 (u@h2)") for line in lines), lines)
        self.assertNotIn("       " + check.NOT_ARRANGED, lines)

    def test_a_pair_of_a_failed_build_compares_both_runs_and_their_build_logs_with_the_row(self):
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=IMAGE_FAILED_SUMMARY)
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=IMAGE_FAILED_SUMMARY)
        self.live("r1", "building image base (step 2/3, 40s)")
        failed = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[], pair=True,
                     summary_lines=["image base: image_build_failed at step 2"],
                     build_log=["== image base: not built (image_build_failed) ==", "step 2: exit 1"])
        log = "== image base: not built (image_build_failed) ==\n#5 step 2: exit 1\n"
        cases = {
            "both logs as the row wants them": ({"r1": (0, log), "r2": (0, waiting(log))}, 0, []),
            "the waiter's log without the step": (
                {"r1": (0, log), "r2": (0, waiting("== image base: not built (image_build_failed) ==\n"))}, 1,
                ["       build_log: no line says 'step 2: exit 1'"]),
            "a show that fails": ({"r1": (2, "progon: no such run r1\n"), "r2": (0, waiting(log))}, 1,
                                  ["       build_log: `progon show --build-log` exited 2: progon: no such run r1"]),
        }
        for case, (logs, wanted_code, problems) in cases.items():
            with self.subTest(case):
                self.calls.clear()
                code, lines = self.run_set([failed], self.fake(self.started("r1", "r2"), logs, builders=("r1",)))
                self.assertEqual(code, wanted_code, lines)
                self.assertEqual([line for line in lines if line.startswith("       ")
                                  and not line.startswith("       run ")], problems)
                shown = [argv[argv.index("show") + 1:] for argv, _ in self.calls if "show" in argv]
                self.assertEqual(shown, [["r1", "--build-log"], ["r2", "--build-log"]])

    def test_a_build_log_line_the_row_names_is_a_whole_line_of_the_log(self):
        heading = "== image fail-build: not built (image_build_failed) ==\n"
        step = "#9 [3/3] RUN i=1; while [ \"$i\" -le 30 ]; do echo \"e2e-failing-step line $i\"; done; exit 3\n"
        output = ["#9 e2e-failing-step line %d\n" % n for n in range(1, 31)] + ["#9 e2e-failing-step 42\n"]
        end = "#9 ERROR: process did not complete successfully: exit code: 3\n"
        wanted = row(build_log_lines=["== image fail-build: not built (image_build_failed) ==",
                                      "e2e-failing-step line 1", "e2e-failing-step 42"])
        cases = {
            "the whole log": ((0, heading + step + "".join(output) + end), []),
            "a line with whitespace after it": ((0, heading + step + "#9 e2e-failing-step line 1  \n"
                                                 + "".join(output[1:]) + end), []),
            "a log cut to its last lines": ((0, heading + "".join(output[11:]) + end),
                                            ["build_log_lines: no line is 'e2e-failing-step line 1'"]),
            "the text only a part of a line": ((0, heading + "#9 e2e-failing-step line 1 of 30\n"
                                                + "".join(output[1:]) + end),
                                               ["build_log_lines: no line is 'e2e-failing-step line 1'"]),
            "a show that fails": ((2, "progon: no such run r1\n"),
                                  ["build_log_lines: `progon show --build-log` exited 2: progon: no such run r1"]),
            "no show": (None, ["build_log_lines: `progon show --build-log` was not run for this run"]),
        }
        for case, (shown, problems) in cases.items():
            with self.subTest(case):
                self.assertEqual(check.compare_build_log(wanted, shown), problems)
        self.assertEqual(check.shown_build_log(wanted, "r1", lambda run_id: (0, run_id)), (0, "r1"))
        self.assertIsNone(check.shown_build_log(row(), "r1", lambda run_id: (0, run_id)))

    def test_a_build_log_sequence_is_whole_lines_of_the_log_in_its_order(self):
        heading = "== image fail-build: not built (image_build_failed) ==\n"
        step = "#9 [3/3] RUN i=1; while [ \"$i\" -le 30 ]; do echo \"e2e-failing-step line $i\"; done; exit 3\n"
        numbered = ["#9 e2e-failing-step line %d\n" % n for n in range(1, 31)]
        last = ["#9 attempt-token %s\n" % ATTEMPT, "#9 e2e-failing-step 42\n"]
        end = "#9 ERROR: process did not complete successfully: exit code: 3\n"
        wanted = row(build_log_sequence=["e2e-failing-step line %d" % n for n in range(1, 31)]
                     + ["e2e-failing-step 42"])
        progress = "#9 0.512 \n#10 [internal] load metadata\n"
        cases = {
            "the whole step": (heading + step + "".join(numbered + last) + end, []),
            "other lines between the step's lines": (
                heading + step + "".join(numbered[:15]) + progress + "".join(numbered[15:] + last) + end, []),
            "a line of the middle lost, both ends there": (
                heading + step + "".join(numbered[:14] + numbered[15:] + last) + end,
                ["build_log_sequence: no line is 'e2e-failing-step line 15' after the line "
                 "'e2e-failing-step line 14'"]),
            "two lines out of their order": (
                heading + step + "".join(numbered[:14] + [numbered[15], numbered[14]] + numbered[16:] + last) + end,
                ["build_log_sequence: no line is 'e2e-failing-step line 16' after the line "
                 "'e2e-failing-step line 15'"]),
            "the first line only a part of a line": (
                heading + "#9 e2e-failing-step line 1 of 30\n" + "".join(numbered[1:] + last) + end,
                ["build_log_sequence: no line is 'e2e-failing-step line 1'"]),
        }
        for case, (log, problems) in cases.items():
            with self.subTest(case):
                self.assertEqual(check.compare_build_log(wanted, (0, log)), problems)
        self.assertEqual(check.compare_build_log(wanted, None),
                         ["build_log_sequence: `progon show --build-log` was not run for this run"])
        self.assertEqual(check.shown_build_log(wanted, "r1", lambda run_id: (0, run_id)), (0, "r1"))

    def test_a_pair_of_a_failed_build_shows_one_build_attempt_in_both_runs(self):
        failed = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[], pair=True,
                     attempt_token="attempt-token")
        one, other = attempt_log(ATTEMPT), attempt_log(OTHER_ATTEMPT)
        no_token = "== image base: not built (image_build_failed) ==\n#5 ERROR: exit code: 3\n"
        cases = {
            "the waiter joined the builder's attempt": (attempt_summary(ATTEMPT), one, 0, []),
            "the waiter waited, then built the key on its own": (
                attempt_summary(OTHER_ATTEMPT), other, 1,
                ["       pair: the waiter's build attempt %s is not the builder's %s: it did not join the builder's "
                 "build" % (OTHER_ATTEMPT, ATTEMPT)]),
            "a summary of another attempt than its log": (
                attempt_summary(OTHER_ATTEMPT), one, 1,
                ["       attempt_token: the summary shows attempt %s, the build log %s" % (OTHER_ATTEMPT, ATTEMPT)]),
            "a log of two attempts": (
                attempt_summary(ATTEMPT), one + "#9 attempt-token %s\n" % OTHER_ATTEMPT, 1,
                ["       attempt_token: the build log shows more than one attempt: %s, %s" % (ATTEMPT, OTHER_ATTEMPT)]),
            "a log without the token": (
                attempt_summary(ATTEMPT), no_token, 1,
                ["       attempt_token: no line of the build log says 'attempt-token' with a token after it"]),
            "a summary without the token": (
                IMAGE_FAILED_SUMMARY, one, 1,
                ["       attempt_token: no line of the summary says 'attempt-token' with a token after it"]),
        }
        for case, (summary, log, wanted_code, problems) in cases.items():
            with self.subTest(case):
                for run_dir in list(self.runs.iterdir()):
                    shutil.rmtree(run_dir)
                self.calls.clear()
                self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
                self.finished("r2", image_failed("r2", "vm1"), 2, summary=summary)
                self.live("r1", "building image base (step 2/2, 40s)")
                logs = {"r1": (0, one), "r2": (0, waiting(log))}
                code, lines = self.run_set([failed], self.fake(self.started("r1", "r2"), logs, builders=("r1",)))
                self.assertEqual(code, wanted_code, lines)
                self.assertEqual([line for line in lines if line.startswith("       ")
                                  and not line.startswith("       run ")], problems)
                shown = [argv[argv.index("show") + 1:] for argv, _ in self.calls if "show" in argv]
                self.assertEqual(shown, [["r1", "--build-log"], ["r2", "--build-log"]])  # once each run

    def test_a_step_that_builds_a_failed_key_again_shows_a_new_build_attempt(self):
        failed = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[],
                     attempt_token="attempt-token")
        again = dict(failed, kind="again", same_vm_as="demo unit", new_attempt=True)
        no_token = "== image base: not built (image_build_failed) ==\n#5 ERROR: exit code: 3\n"
        cases = {
            "built again": (attempt_log(ATTEMPT), OTHER_ATTEMPT, 0, []),
            "the failure replayed": (
                attempt_log(ATTEMPT), ATTEMPT, 1,
                ["       new_attempt: its build attempt %s is the one of the run it follows: the key was not built "
                 "again" % ATTEMPT]),
            "the run followed shows no attempt": (
                no_token, OTHER_ATTEMPT, 1,
                ["       attempt_token: no line of the build log says 'attempt-token' with a token after it",
                 "       new_attempt: the run it follows shows no attempt token to compare with"]),
        }
        for case, (first_log, token, wanted_code, problems) in cases.items():
            with self.subTest(case):
                for run_dir in list(self.runs.iterdir()):
                    shutil.rmtree(run_dir)
                self.calls.clear()
                self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
                self.finished("r2", image_failed("r2", "vm1", kind="again"), 2, summary=attempt_summary(token))
                logs = {"r1": (0, first_log), "r2": (0, attempt_log(token))}
                code, lines = self.run_set([failed, again], self.fake(self.started("r1", "r2"), logs))
                self.assertEqual(code, wanted_code, lines)
                self.assertEqual([line for line in lines if line.startswith("       ")
                                  and not line.startswith("       run ")], problems)
                # the first run's build log, which the second is compared with, is read before the second starts;
                # each run's once, when it is compared (as it finishes or as its step is collected)
                steps = self.steps()
                self.assertEqual((steps[0], steps[3]), (("start", None), ("start", "u@h2")))
                self.assertEqual(sorted(steps[1:3]), [("show", None), ("wait", None)])
                self.assertEqual(sorted(steps[4:]), [("show", None), ("wait", None)])

    def test_a_pair_s_builder_never_seen_building_fails_the_row_and_its_waiter_does_not_start(self):
        self.finished("r1", self.image_report("r1", "vm2", ("base", "present", BASE), ("app", "present", APP)), 1)
        self.live("r1", "building image base (9s)")
        code, lines = self.run_set([row(failed=1, pair=True)], self.fake(self.started("r1")),
                                   ended=lambda runs_dir, run_id: True)
        self.assertEqual(code, 1)
        self.assertEqual(self.steps(), [("start", None), ("wait", None)])
        self.assertIn("       pair: the run never was seen building its image: %s; its waiter was not started"
                      % check.NOT_BUILDING_ENDED, lines)

    def test_a_builder_that_finishes_during_the_start_gap_does_not_get_a_waiter(self):
        self.finished("r1", self.image_report("r1", "vm2", ("app", "built", APP)), 1)
        self.finished("r2", self.image_report("r2", "vm1", ("app", "waited", APP)), 1)
        self.live("r1", "building image app (9s)")
        state = self.runs / "r1" / "state.json"
        finished = state.read_text()

        def finish_during_gap(seconds):
            if seconds == check.START_GAP_SECONDS:
                state.write_text(finished)

        code, lines = self.run_set([row(failed=1, pair=True)],
                                   self.fake(self.started("r1", "r2"), builders=("r1",)), sleep=finish_during_gap)
        self.assertEqual(code, 1, lines)
        self.assertEqual(self.steps(), [("start", None), ("wait", None)])
        self.assertTrue(any("it ended" in line for line in lines), lines)

    def test_a_pair_s_builder_starts_on_the_vm_with_room_for_both_its_runs(self):
        self.finished("r1", image_failed("r1", "vm1"), 2, summary=attempt_summary(ATTEMPT))
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=attempt_summary(ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        asked = []

        def room(prepared, hosts, left):
            asked.append((prepared[1]["kind"], list(hosts)))
            return "u@h2"
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, waiting(attempt_log(ATTEMPT)))}
        code, lines = self.run_set([self.FAILED_PAIR], self.fake(self.started("r1", "r2"), logs, builders=("r1",)),
                                   room=room)
        self.assertEqual(code, 0, lines)
        self.assertEqual(asked, [("unit", ["u@h1", "u@h2"])])
        self.assertEqual([step for step in self.steps() if step[0] == "start"], [("start", "u@h2"), ("start", "u@h2")])
        self.assertTrue(any(line.startswith("ok   demo · unit ·") for line in self.table()), self.table())
        self.assertFalse(any(check.REARRANGED in line for line in lines + self.table()), lines)

    def test_a_pair_waits_for_room_for_both_its_runs_up_to_the_quota_wait_then_starts_as_any_row(self):
        now, slept, answers = [0.0], [], iter([None, None, "u@h1"])

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds
        polled = []
        waiters = types.SimpleNamespace(poll=lambda: polled.append(now[0]))
        self.assertEqual(check.await_room(lambda prepared, hosts, left: next(answers), None, ["u@h1"], waiters, sleep,
                                          lambda: now[0]), "u@h1")
        self.assertEqual((slept, polled), ([check.ROOM_POLL_SECONDS] * 2, [0.0, check.ROOM_POLL_SECONDS]))
        now[0], slept[:] = 0.0, []
        asked = []
        self.assertIsNone(check.await_room(lambda prepared, hosts, left: asked.append((now[0], left)), None, ["u@h1"],
                                           None, sleep, lambda: now[0], wait=40))
        self.assertEqual(slept, [15, 15, 10])  # over at 40 s, the wait
        self.assertEqual(asked, [(0, 40), (15, 25), (30, 10)])  # no round at the end of the wait, each within it

        def late(prepared, hosts, left):  # a round of status calls that answers after the wait has ended
            now[0] += 50
            return "u@h1"
        now[0] = 0.0
        self.assertIsNone(check.await_room(late, None, ["u@h1"], None, sleep, lambda: now[0], wait=40))
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=attempt_summary(ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, waiting(attempt_log(ATTEMPT)))}
        now[0] = 0.0
        code, lines = self.run_set([self.FAILED_PAIR], self.fake(self.started("r1", "r2"), logs, builders=("r1",)),
                                   room=lambda prepared, hosts, left: None, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(code, 0, lines)
        self.assertEqual([step for step in self.steps() if step[0] == "start"], [("start", None), ("start", "u@h2")])

    def test_the_vm_for_a_pair_has_room_for_two_grants_of_its_row_the_most_free_memory_first(self):
        request = {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}

        def status(cpu, memory, disk=10240, draining=None):
            return {"room": {"cpu": cpu, "memory_mib": memory, "disk_mib": disk}, "draining": draining}
        cases = {
            "room for both on one": ([("a", status(3, 8192)), ("b", status(4, 4096))], "b"),
            "the most free memory": ([("a", status(4, 6144)), ("b", status(4, 8192))], "b"),
            "room for one only": ([("a", status(3.9, 8192)), ("b", status(8, 4095))], None),
            "disk for one only": ([("a", status(8, 8192, disk=8191))], None),
            "a drained VM": ([("a", status(8, 8192, draining={"reason": "update", "since": "t"}))], None),
            "a VM that gave no status": ([("a", None), ("b", {"room": {"cpu": 8}})], None),
        }
        for case, (statuses, host) in cases.items():
            with self.subTest(case):
                self.assertEqual(check.room_for_pair(statuses, request), host)

        def builder(state, **kwargs):
            return dict(status(8, 8192 if state == "ready" else 16384, **kwargs), image_build={"state": state})
        outdated = status(8, 16384)  # a server without status.image_build
        building = {
            "the most free memory on a VM that cannot build": ([("a", builder("unavailable")), ("b", builder("ready"))],
                                                               "b"),
            "a server that does not say": ([("a", outdated), ("b", builder("ready"))], "b"),
            "no VM that can build": ([("a", builder("unknown")), ("b", outdated)], None),
        }
        for case, (statuses, host) in building.items():
            with self.subTest(case):
                self.assertEqual(check.room_for_pair(statuses, request, build=True), host)
        self.assertEqual(check.room_for_pair([("a", outdated)], request), "a")  # a row that builds no image

    def test_the_room_for_a_pair_is_asked_with_the_grant_its_row_asks_for_and_what_cannot_be_asked_stops_the_set(self):
        prepared = ("demo", row(pair=True, args=["--cpu", "3", "--memory-mib=1024"]), "go", None,
                    (self.root / "demo.toml", []))
        loaded = types.SimpleNamespace(cpu=1, memory_mib=512, image_build="final", image_build_timeout_seconds=600)
        # the folders the chain of `final` reaches, each with the files git collects of it; `base` is the nonce's
        reached = {"final": types.SimpleNamespace(files={"Dockerfile": 0o644}),
                   "base": types.SimpleNamespace(files={"Dockerfile": 0o644, check.NONCE_FILE: 0o644})}
        overrides, asked, described = [], [], []
        now, slow = [0.0], {}

        def apply_overrides(profile, cpu=None, memory_mib=None):
            overrides.append((cpu, memory_mib))
            profile.cpu, profile.memory_mib = cpu, memory_mib

        def spec(config, profile, run_id):
            return {"budget": {"cpu": profile.cpu, "memory_mib": profile.memory_mib, "disk_mib": 100}}

        def describe(profile_file, final, timeout_seconds):
            described.append((profile_file, final, timeout_seconds))
            return types.SimpleNamespace(folders=dict(reached))
        ready = {"room": {"cpu": 6, "memory_mib": 2048, "disk_mib": 200}, "image_build": {"state": "ready"}}
        answers = {}

        class Server:
            def __init__(self, transport, label, root, host):
                self.host = host

            def status(self, owner, timeout=None):
                asked.append((self.host, owner, timeout))
                now[0] += slow.get(self.host, 0)
                answer = answers[self.host]
                answer = answer.pop(0) if isinstance(answer, list) else answer
                if isinstance(answer, Exception):
                    raise answer
                return answer

        def room(config, hosts, left=100, profile=loaded):
            with mock.patch.object(check_profile, "load_profile", lambda target, kind: profile), \
                    mock.patch.object(check_profile, "apply_overrides", apply_overrides), \
                    mock.patch.object(orchestrate, "build_spec", spec), \
                    mock.patch.object(check_images, "describe", describe), \
                    mock.patch.object(server, "local_transport", lambda config: "ssh"), \
                    mock.patch.object(server, "Server", Server):
                return check.pair_room(config, {"demo": "base"}, clock=lambda: now[0])(prepared, hosts, left)
        config = types.SimpleNamespace(root="/srv", owner="me")

        def failure(code, message, cls=server.ServerError):
            return cls("vm", "status", code, message)
        one_only = dict(ready, room={"cpu": 5, "memory_mib": 2048, "disk_mib": 200})
        cases = {
            "room for twice the row's grant": ({"a": ready}, "a"),
            "room for one only": ({"a": one_only}, None),
            "a VM that cannot build": ({"a": dict(ready, image_build={"state": "unavailable"})}, None),
            "no reply now": ({"a": failure(server.CALL_TIMEOUT, "timed out"), "b": ready}, "b"),
            "ssh that fails for good on one": ({"a": failure(server.SSH_FAILED, "Permission denied (publickey)"),
                                                "b": ready}, "b"),
            "a reply with no room that can be read on one": ({"a": {"room": {"cpu": 6}}, "b": ready}, "b"),
        }
        for case, (statuses, host) in cases.items():
            with self.subTest(case):
                answers.clear()
                answers.update(statuses)
                self.assertEqual(room(config, sorted(statuses)), host)
        self.assertEqual(overrides[0], (3.0, 1024))
        self.assertEqual(described[0], (self.root / "demo.toml", "final", 600))
        self.assertEqual(asked[0], ("a", "me", 60))
        asked.clear()
        answers.update(a=ready)
        room(config, ["a"], left=7)
        self.assertEqual(asked, [("a", "me", 7)])
        with self.subTest("a choice whose reply aged while a later VM was slow is asked again"):
            answers.clear()
            answers.update(a=[ready, one_only], b=failure(server.CALL_TIMEOUT, "timed out"))
            slow.update(b=60)
            asked.clear()
            self.assertIsNone(room(config, ["a", "b"], left=200))
            self.assertEqual([host for host, _, _ in asked], ["a", "b", "a"])
            answers.update(a=[ready, ready])
            self.assertEqual(room(config, ["a", "b"], left=200), "a")
        with self.subTest("a choice that filled while a later VM was slow gives way to that VM"):
            roomy = dict(ready, room={"cpu": 6, "memory_mib": 4096, "disk_mib": 200})  # chosen first: more memory
            answers.clear()
            answers.update(a=[roomy, one_only], b=ready)
            slow.clear()
            slow.update(b=20)
            asked.clear()
            self.assertEqual(room(config, ["a", "b"], left=200), "b")  # b's reply is fresh
            self.assertEqual([host for host, _, _ in asked], ["a", "b", "a"])
        slow.clear()
        stops = {
            "no vm.root": (types.SimpleNamespace(root=None, owner="me"), {"a": ready}, "no vm.root configured"),
            "a client the VM no longer speaks with": (
                config, {"a": failure("client_outdated", "protocol 2", server.ClientOutdated)}, "a pair cannot"),
            "ssh that fails for good on every VM": (
                config, {"a": failure(server.SSH_FAILED, "Host key verification failed.")}, "ssh_failed"),
            "no room that can be read on every VM": (config, {"a": {"ok": True}}, "bad_reply"),
        }
        for case, (where, statuses, text) in stops.items():
            with self.subTest(case):
                answers.clear()
                answers.update(statuses)
                with self.assertRaises(check.SetError) as raised:
                    room(where, ["a"])
                self.assertIn("demo unit --cpu 3 --memory-mib=1024: the room for its pair cannot be asked",
                              str(raised.exception))
                if text != "a pair cannot":
                    self.assertIn(text, str(raised.exception))
        answers.update(a=ready)
        with self.subTest("a kind that builds no image"):
            with self.assertRaises(check.SetError) as raised:
                room(config, ["a"], profile=types.SimpleNamespace(cpu=1, memory_mib=512, image_build=None))
            self.assertIn("its kind builds none", str(raised.exception))
        with self.subTest("a nonce file git does not collect (ignored)"):
            reached["base"] = types.SimpleNamespace(files={"Dockerfile": 0o644})
            with self.assertRaises(check.SetError) as raised:
                room(config, ["a"], profile=types.SimpleNamespace(cpu=1, memory_mib=512, image_build="final",
                                                                   image_build_timeout_seconds=600))
            self.assertIn("the image of final (folders final, base) does not send e2e-nonce.txt of the project's "
                          "nonce folder base", str(raised.exception))
        with self.subTest("an image that does not reach the nonce folder"):
            reached.pop("base")
            with self.assertRaises(check.SetError) as raised:
                room(config, ["a"], profile=types.SimpleNamespace(cpu=1, memory_mib=512, image_build="final",
                                                                   image_build_timeout_seconds=600))
            self.assertIn("the image of final (folders final) does not send e2e-nonce.txt of the project's nonce "
                          "folder base", str(raised.exception))

    # -- a pair whose waiter did not wait -----------------------------------------------------------------------------

    FAILED_PAIR = row(verdict="INFRASTRUCTURE FAILURE", exit=2, failed_stages=["image"], versions=[], pair=True,
                      attempt_token="attempt-token")

    def nonce_tree(self):
        """The scenario tree of demo with the nonce file of its folder base, committed: what prepare_workspace makes
        of a project with a `nonce`."""
        tree = self.tree()
        nonce = tree / ".progon" / "images" / "base" / "e2e-nonce.txt"
        nonce.write_text("0" * 32 + "\n")
        for argv in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m",
                                     "nonce"]):
            check.subprocess.run(["git", "-C", str(tree), *argv], check=True, capture_output=True)
        return tree, nonce

    def first_pair_not_arranged(self):
        """r1 the builder of attempt ATTEMPT; r2 its waiter, admitted after that build ended: its build log has no
        line of a wait, it built the key itself (OTHER_ATTEMPT)."""
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        self.live("r3", "building image base (step 2/2, 40s)")
        return {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, attempt_log(OTHER_ATTEMPT))}

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_pair_whose_waiter_did_not_wait_runs_again_on_a_new_key_and_says_so(self):
        tree, nonce = self.nonce_tree()
        logs = self.first_pair_not_arranged()
        seen = []
        self.finished("r3", image_failed("r3", "vm2"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.finished("r4", image_failed("r4", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        logs.update({"r3": (0, attempt_log(OTHER_ATTEMPT)), "r4": (0, waiting(attempt_log(OTHER_ATTEMPT)))})

        (tree / "other.txt").write_text("not the pair's\n")  # a change of the tree the new key does not commit

        def at_start():  # the committed nonce, the subject of the tree's last commit, what is left uncommitted
            seen.append(tuple(check.subprocess.run(["git", "-C", str(tree), *argv], check=True, capture_output=True,
                                                   text=True).stdout for argv in (
                ["show", "HEAD:.progon/images/base/e2e-nonce.txt"], ["log", "-1", "--format=%s"],
                ["status", "--porcelain"])))
        with mock.patch.object(check, "E2E", self.root / "e2e"):
            code, lines = self.run_set([self.FAILED_PAIR],
                                       self.fake(self.started("r1", "r2", "r3", "r4"), logs, at_start,
                                                 builders=("r1", "r3")),
                                       workspace={"copy": "proj", "nonce": "base"},
                                       scenario=tree / ".progon" / "demo.toml")
        self.assertEqual(code, 0, lines)
        # every run starts with the profile of the scenario tree, whose image folders are beside it: the second
        # pair's runs send the nonce committed before they start (`seen`), the first pair's the one before
        self.assertEqual([argv[argv.index("--profile") + 1] for argv, _ in self.calls if "--profile" in argv],
                         [str(tree / ".progon" / "demo.toml")] * 4)
        self.assertIn("e2e: demo · unit rearranged: pair not arranged (runs r1, r2), runs again on a new key", lines)
        self.assertEqual([step for step in self.steps() if step[0] in ("start", "wait")],
                         [("start", None), ("start", "u@h2"), ("wait", None), ("start", None), ("start", "u@h2"),
                          ("wait", None)])
        self.assertEqual(seen[:2], [("0" * 32 + "\n", "nonce\n", "?? other.txt\n")] * 2)
        self.assertNotEqual(seen[2][0], seen[0][0])
        self.assertEqual(seen[2][0], nonce.read_text())
        self.assertEqual(seen[2:], [(seen[2][0], "pair: demo unit arranged again\n", "?? other.txt\n")] * 2)
        rows = [line for line in self.table() if line.startswith(("ok", "FAIL"))]
        self.assertEqual([line.split(" · ")[1] for line in rows], ["unit rearranged", "unit (waiter) rearranged"])
        self.assertEqual([line.split()[1] for line in self.table() if line.startswith("       run ")], ["r3", "r4"])
        self.assertTrue(lines[-1].startswith("e2e: 1 of 1 row(s) match; "), lines)  # one row, counted once

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_pair_whose_waiter_did_not_wait_twice_is_not_arranged_and_not_a_build_it_did_not_join(self):
        self.nonce_tree()
        logs = self.first_pair_not_arranged()
        self.finished("r3", image_failed("r3", "vm2"), 2, summary=attempt_summary(ATTEMPT))
        self.finished("r4", image_failed("r4", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        logs.update({"r3": (0, attempt_log(ATTEMPT)), "r4": (0, attempt_log(OTHER_ATTEMPT))})
        with mock.patch.object(check, "E2E", self.root / "e2e"):
            code, lines = self.run_set([self.FAILED_PAIR],
                                       self.fake(self.started("r1", "r2", "r3", "r4"), logs, builders=("r1", "r3")),
                                       workspace={"copy": "proj", "nonce": "base"})
        self.assertEqual(code, 1)
        self.assertTrue(any(line.startswith("ok   demo · unit rearranged ·") for line in self.table()), lines)
        self.assertTrue(any(line.startswith("FAIL demo · unit (waiter) rearranged ·") for line in lines), lines)
        self.assertEqual([line for line in lines if line.startswith("       ") and not line.startswith("       run ")],
                         ["       " + check.NOT_ARRANGED + ", and again on a new key"])
        self.assertTrue(check.NOT_ARRANGED.startswith("pair not arranged: "))

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_pair_that_runs_again_waits_for_room_again_and_the_row_after_it_follows_the_second_builder(self):
        self.nonce_tree()
        # r1 builds attempt ATTEMPT pinned to h1 (vm1 of its one VM), r2 did not wait; r3 builds OTHER_ATTEMPT
        # pinned to h2, r4 joins it; r5 builds the key again on h2: a new attempt only against r3's
        self.finished("r1", image_failed("r1", "vm1"), 2, summary=attempt_summary(ATTEMPT))
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.finished("r3", image_failed("r3", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.finished("r4", image_failed("r4", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.finished("r5", image_failed("r5", "vm1", kind="again"), 2, summary=attempt_summary(ATTEMPT))
        for run_id in ("r1", "r3"):
            self.live(run_id, "building image base (step 2/2, 40s)")
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, attempt_log(OTHER_ATTEMPT)),
                "r3": (0, attempt_log(OTHER_ATTEMPT)), "r4": (0, waiting(attempt_log(OTHER_ATTEMPT))),
                "r5": (0, attempt_log(ATTEMPT))}
        hosts = iter(["u@h1", "u@h2"])
        asked = []

        def room(prepared, hosts_asked, left):
            asked.append(list(hosts_asked))
            return next(hosts)
        again = dict(self.FAILED_PAIR, kind="again", same_vm_as="demo unit", new_attempt=True)
        del again["pair"]
        with mock.patch.object(check, "E2E", self.root / "e2e"):
            code, lines = self.run_set([self.FAILED_PAIR, again],
                                       self.fake(self.started("r1", "r2", "r3", "r4", "r5"), logs,
                                                 builders=("r1", "r3")), room=room,
                                       workspace={"copy": "proj", "nonce": "base"})
        self.assertEqual(code, 0, lines)
        self.assertEqual(asked, [["u@h1", "u@h2"]] * 2)
        self.assertEqual([step for step in self.steps() if step[0] == "start"],
                         [("start", "u@h1"), ("start", "u@h1"), ("start", "u@h2"), ("start", "u@h2"),
                          ("start", "u@h2")])
        self.assertTrue(any(line.startswith("ok   demo · again ·") for line in self.table()), self.table())
        self.assertTrue(lines[-1].startswith("e2e: 2 of 2 row(s) match; "), lines)

    def test_a_pair_with_a_mismatch_of_its_own_does_not_run_again_and_keeps_it(self):
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=IMAGE_FAILED_SUMMARY)  # no attempt token
        self.finished("r2", image_failed("r2", "vm1"), 2, summary=attempt_summary(OTHER_ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, attempt_log(OTHER_ATTEMPT))}
        code, lines = self.run_set([self.FAILED_PAIR], self.fake(self.started("r1", "r2"), logs, builders=("r1",)))
        self.assertEqual(code, 1)
        self.assertFalse(any("runs again" in line or check.REARRANGED in line for line in lines), lines)
        self.assertEqual([line for line in lines if line.startswith("       ") and not line.startswith("       run ")],
                         ["       attempt_token: no line of the summary says 'attempt-token' with a token after it",
                          "       " + check.NOT_ARRANGED])
        self.assertEqual([step for step in self.steps() if step[0] == "start"], [("start", None), ("start", "u@h2")])

    def test_a_successor_waits_for_confirmed_cleanup_of_the_predecessors_waiter(self):
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
        waiter = image_failed("r2", "vm1")
        waiter["meta"]["cleanup"] = "release failed: ssh_failed"
        self.finished("r2", waiter, 2, summary=attempt_summary(ATTEMPT))
        self.finished("r3", image_failed("r3", "vm1", kind="again"), 2,
                      summary=attempt_summary(OTHER_ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, waiting(attempt_log(ATTEMPT))),
                "r3": (0, attempt_log(OTHER_ATTEMPT))}
        again = dict(self.FAILED_PAIR, kind="again", same_vm_as="demo unit", new_attempt=True)
        del again["pair"]
        code, lines = self.run_set([self.FAILED_PAIR, again],
                                   self.fake(self.started("r1", "r2", "r3"), logs, builders=("r1",)))
        self.assertEqual(code, 1, lines)
        self.assertEqual([step for step in self.steps() if step[0] == "start"], [("start", None), ("start", "u@h2")])

    def test_a_waiter_whose_report_and_build_log_cannot_tell_whether_it_waited_fails_the_row(self):
        self.finished("r1", image_failed("r1", "vm2"), 2, summary=attempt_summary(ATTEMPT))
        cut = image_failed("r2", "vm1")
        cut["meta"]["image_build"]["log_incomplete"] = ["base"]
        self.finished("r2", cut, 2, summary=attempt_summary(ATTEMPT))
        self.live("r1", "building image base (step 2/2, 40s)")
        logs = {"r1": (0, attempt_log(ATTEMPT)), "r2": (0, attempt_log(ATTEMPT))}
        code, lines = self.run_set([self.FAILED_PAIR], self.fake(self.started("r1", "r2"), logs, builders=("r1",)))
        self.assertEqual(code, 1)
        self.assertEqual([line for line in lines if line.startswith("       ") and not line.startswith("       run ")],
                         ["       " + check.UNTOLD])
        self.assertEqual([step for step in self.steps() if step[0] == "start"], [("start", None), ("start", "u@h2")])

    def test_a_project_with_a_pair_has_only_the_pair_and_the_rows_that_follow_it(self):
        step = '[[row]]\nkind = "%s"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\n%s'
        self.project("a", rows='[workspace]\ncopy = "p"\nnonce = "base"\n' + self.ROWS + "pair = true\n"
                     + step % ("child", 'same_vm_as = "a unit"\n') + step % ("parent", 'same_vm_as = "a child"\n')
                     + step % ("broken", ""))
        self.project("b", adapter="shell")
        self.listed("a unit", "a child", "a parent", "a broken", "b unit")
        with self.assertRaises(check.SetError) as raised:
            self.load()
        self.assertIn("a broken: runs on the scenario tree of the project, which pair a unit gives a new key",
                      str(raised.exception))
        self.assertNotIn("a child: runs", str(raised.exception))
        self.assertNotIn("a parent: runs", str(raised.exception))

    def test_a_waiter_waited_when_a_folder_was_waited_for_or_its_build_log_says_so(self):
        waited_for = self.image_report("r2", "vm1", ("base", "waited", BASE), ("app", "built", APP))
        built = self.image_report("r2", "vm1", ("base", "built", BASE))
        log = attempt_log(ATTEMPT)
        quoted = IMAGE_FAILED_SUMMARY + "  | waiting for the build of this image by another run\n"
        cut = image_failed("r2", "vm1")
        cut["meta"]["image_build"]["log_incomplete"] = ["base"]
        cases = {
            "a folder waited for": (waited_for, None, True),
            "the line in the build log": (built, (0, waiting(log)), True),
            "the line among a failure's last lines": (image_failed("r2", "vm1"), (0, quoted), True),
            "no folder waited for and no such line": (built, (0, log), False),
            "the line only a part of another": (built, (0, log + "#5 echo waiting for the build of this image by "
                                                         "another run\n"), False),
            "no build log": (built, None, None),
            "a show that fails": (built, (2, "progon: no such run r2\n"), None),
            "no image stage": (report(MIXED, run_id="r2"), (0, "run r2 has no image stage\n"), None),
            "a log that did not arrive whole": (cut, (0, log), None),
            "a log that did not arrive": (image_failed("r2", "vm1"), (0, "image base: not built (image_build_failed); "
                                                                         "the full build log did not arrive\n"), None),
        }
        for case, (data, shown, wanted) in cases.items():
            with self.subTest(case):
                self.assertIs(check.waited(data, lambda: shown), wanted)
        kept = image_failed("r2", "vm1")
        kept["meta"]["image_build"]["logs"] = [{"folder": "base", "size": len(log), "kept": len(log), "complete": True}]
        run_dir = self.runs / "r2"
        files = {"the whole file": log, "a file shorter than its record": log[:10], "no file": None}
        for case, text in files.items():
            with self.subTest(case):
                shutil.rmtree(run_dir, ignore_errors=True)
                if text is not None:
                    (run_dir / "image").mkdir(parents=True)
                    (run_dir / "image" / "base.log").write_text(text)
                wanted = False if case == "the whole file" else None
                self.assertIs(check.waited(kept, lambda: (0, log), run_dir), wanted)

    def test_a_pair_is_not_a_row_of_the_two_roots_mode(self):
        self.project("pair", rows='[workspace]\ncopy = "proj"\nnonce = "base"\n' + self.ROWS + "pair = true\n")
        self.listed("pair unit")
        with self.assertRaises(check.SetError) as raised:
            check._also_root_entry("pair unit", lambda names: self.load(names, adapters=("go",)))
        self.assertIn("`pair`", str(raised.exception))

    # -- modes ---------------------------------------------------------------------------------------------------------

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_workspace_gives_files_of_the_tree_their_mode_before_the_commit(self):
        (self.root / "proj" / "checks").mkdir(parents=True)
        (self.root / "proj" / "checks" / "a.sh").write_text("exit 0\n")
        profiles = self.root / "e2e" / ".progon"
        (profiles / "images" / "app").mkdir(parents=True)
        (profiles / "images" / "app" / "Dockerfile").write_text("FROM scratch\n")
        (profiles / "images" / "app" / "key.txt").write_text("k\n")
        (profiles / "ib.toml").write_text('schema = 1\nroot = ".."\n')
        workspace = {"copy": "proj", "nonce": "app", "modes": {".progon/images/app/key.txt": "0600",
                                                               "checks/a.sh": "0755"}}
        with mock.patch.object(check, "E2E", self.root / "e2e"), mock.patch.object(check, "REPO", self.root):
            check.prepare_workspace("ib", workspace, profiles / "ib.toml")
            tree = self.root / "e2e" / ".work" / "ib"
            self.assertEqual((tree / ".progon" / "images" / "app" / "key.txt").stat().st_mode & 0o7777, 0o600)
            self.assertEqual((tree / "checks" / "a.sh").stat().st_mode & 0o7777, 0o755)
            status = check.subprocess.run(["git", "-C", str(tree), "status", "--porcelain"], capture_output=True,
                                          text=True, check=True).stdout
            self.assertEqual(status, "")
            with self.assertRaises(check.SetError) as raised:
                check.prepare_workspace("ib", dict(workspace, modes={".progon/images/app/none.txt": "0600"}),
                                        profiles / "ib.toml")
            self.assertIn("workspace.modes names no file .progon/images/app/none.txt", str(raised.exception))


class DigestTest(unittest.TestCase):
    """The digest a registry serves for a tag, asked the way the registry API v2 does (an anonymous token first)."""

    def response(self, headers=None, body=b""):
        message = email.message.Message()
        for key, value in (headers or {}).items():
            message[key] = value
        response = mock.MagicMock()
        response.headers = message
        response.read.return_value = body
        response.__enter__.return_value = response
        return response

    def test_a_token_is_fetched_when_the_registry_asks_and_the_digest_read(self):
        challenge = email.message.Message()
        challenge["WWW-Authenticate"] = 'Bearer realm="https://auth.example/token",service="reg",scope="repository:library/golang:pull"'
        requests = []

        def opener(request, timeout):
            requests.append(request)
            if "auth.example" in request.full_url:
                return self.response(body=b'{"token": "t"}')
            if request.get_header("Authorization") != "Bearer t":
                raise urllib.error.HTTPError(request.full_url, 401, "no", challenge, None)
            return self.response({"Docker-Content-Digest": "sha256:" + "a" * 64})

        self.assertEqual(check.resolve_digest("golang:latest", opener), "sha256:" + "a" * 64)
        self.assertEqual(requests[0].full_url, "https://registry-1.docker.io/v2/library/golang/manifests/latest")
        self.assertEqual(check._registry("mcr.microsoft.com/dotnet/sdk:10.0"),
                         ("mcr.microsoft.com", "dotnet/sdk", "10.0"))

    def test_a_registry_that_cannot_be_asked_stops_the_set(self):
        def opener(request, timeout):
            raise urllib.error.URLError("unreachable")
        with self.assertRaises(check.SetError):
            check.resolve_digest("python:latest", opener)


if __name__ == "__main__":
    unittest.main()
