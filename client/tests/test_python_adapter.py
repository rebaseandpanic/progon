"""Python adapter: real output of tests/samples/python-basic (Python 3.12).

`unit/stream.log` is the unittest-files stream over `pkg/` with a 15 s per-file
timeout; `pytest/junit.xml` and `pytest/stream.log` come from `pytest -v` over
`pt/` (pytest 8.3). Line numbers are those of the sample files. `pytest-*/` are the report directories of runs through
progon (pytest 9.2.0, python:latest): `pt -k no_such_test` (also with a warning at collection, and with -qq), a directory without
tests, `--no-such-flag`, and copies
of the sample with a conftest.py that ends the run with exit 5 (pytest.exit before the tests, or in sessionfinish).
`pytest-ids*/stream.log` are runs through progon (pytest 9.2.0, pytest-xdist 3.9.0, Python 3.12) of
tests/samples/python-pytest-ids: `-v` with each console_output_style (progress, count, times, classic), `-vv`,
`-n 2` and `-n 2 -vv`.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.python import FACTS_FILE, PythonAdapter, parse_stream, read_facts
from progon.errors import EXIT_TESTS_FAILED, UsageError
from progon.script import Paths, _progress_function, test_context
from progon.summary import failure_text, verdict

FIXTURES = Path(__file__).parent / "fixtures" / "python"


def index(tests):
    return {(t["suite"][0], t["name"]): t for t in tests}


CHATTY = """PROGON-FILE tests/daemon
test_a (tests.daemon.m.C.test_a) ... warning on stderr
ok
test_b (tests.daemon.m.C.test_b)
Row 51: a docstring line ... ok
test_c (tests.daemon.m.C.test_c)
Another docstring ... FAIL
test_d (tests.daemon.m.C.test_d) ... noise
{ran}
----------------------------------------------------------------------
Ran 4 tests in 0.1s

FAILED (failures=1)

PROGON-EXIT 1
"""


class OutputInsideTheResultLineTest(unittest.TestCase):
    def read(self, tail):
        tests = parse_stream(CHATTY.format(ran=tail), by_module=True)
        return {t["name"]: t for t in tests}

    def test_a_result_on_its_own_line_and_a_docstring_do_not_lose_the_test(self):
        tests = self.read("ok")
        self.assertEqual(tests["C.test_a"]["status"], model.PASSED)
        self.assertEqual(tests["C.test_b"]["status"], model.PASSED)
        self.assertEqual(tests["C.test_b"]["suite"], ["tests.daemon.m"])
        self.assertEqual(tests["C.test_c"]["status"], model.FAILED)
        self.assertNotIn("(unparsed tests)", tests)

    def test_tests_that_were_run_but_not_read_fail_the_run(self):
        tests = self.read("noise")
        lost = tests["(unparsed tests)"]
        self.assertEqual((lost["status"], lost["rawStatus"]), (model.FAILED, "count-mismatch"))
        self.assertEqual(re.findall(r"\d+", lost["message"]), ["4", "3", "1"])
        self.assertIn('"-b"', lost["message"])
        self.assertIn("test_d (tests.daemon.m.C.test_d) ... noise", lost["extra"]["output"].splitlines())

    def test_ellipsis_output_does_not_take_over_a_bare_result(self):
        for output in ("Connecting ... done", "worker (ready)\nConnecting ... ",
                       "Connected (10.0.0.5)\nReceiving ... done", "nginx (1.25.3) ... available",
                       "Loading (config.yaml)\nConnecting ... done"):
            with self.subTest(output=output):
                text = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{output}\nok\n"
                        "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

                result, = parse_stream(text, by_module=True)

                self.assertEqual((result["name"], result["status"]), ("C.test_a", model.PASSED))
                self.assertTrue(result["extra"]["unsure"])

    def test_result_appended_to_unterminated_output_is_still_counted(self):
        for output, word, exit_code, status in (
                ("Connecting", "ok", 0, model.PASSED),
                ("Connecting", "FAIL", 1, model.FAILED),
                ("worker (ready) ... connecting", "ok", 0, model.PASSED)):
            with self.subTest(output=output, word=word):
                text = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{output} ... {word}\n"
                        f"Ran 1 test in 0.0s\nPROGON-EXIT {exit_code}\n")

                result, = parse_stream(text, by_module=True)

                self.assertEqual((result["name"], result["status"]), ("C.test_a", status))
                self.assertNotEqual(result.get("rawStatus"), "count-mismatch")
                self.assertTrue(result["extra"]["unsure"])

    def test_standalone_headers_do_not_take_over_a_bare_result(self):
        for opening, output, name in (
                ("test_a (m.C)", "Loading (config.yaml)", "m.C"),
                ("test_a (m.C.test_a)", "test_b (m.C.test_b)", "C.test_a")):
            with self.subTest(opening=opening, output=output):
                text = (f"PROGON-FILE tests\n{opening} ... starting\n{output}\nok\n"
                        "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

                result, = parse_stream(text, by_module=True)

                self.assertEqual((result["name"], result["status"]), (name, model.PASSED))

    def test_bare_result_takes_precedence_over_result_shaped_output(self):
        text = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \nLoading (config.yaml)\nConnecting ... FAIL\nok\n"
                "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

        passed, = parse_stream(text, by_module=True)

        self.assertEqual((passed["name"], passed["status"]), ("C.test_a", model.PASSED))
        self.assertTrue(passed["extra"]["unsure"])

    def test_legacy_subtest_failure_does_not_inherit_the_next_tests_result(self):
        # Before Python 3.11 an unsuccessful subtest has a failure heading,
        # while the next test can start on the parent's unfinished progress line.
        for opening, following, status in (
                ("test_a (m.A)", "test_b (m.B)\nChecks a row. ... ok", model.PASSED),
                ("test_a (m.A)\nReads a row.", "test_b (m.B)\nChecks a row. ... FAIL", model.FAILED),
                ("test_a (m.A)", "test_b (m.B) ... ok", model.PASSED),
                ("test_a (m.A)", "working\ntest_b (m.B) ... ok", model.PASSED)):
            with self.subTest(opening=opening, following=following):
                text = (f"PROGON-FILE tests\n{opening} ... {following}\n"
                        + "=" * 70 + "\nFAIL: test_a (m.A) [first row] (i=1)\n" + "-" * 70
                        + "\nAssertionError: first row\n" + "-" * 70
                        + "\nRan 2 tests in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

                result, missing = parse_stream(text, by_module=True)

                self.assertEqual((result["name"], result["status"]), ("m.B", status))
                self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_timeout_keeps_a_joined_legacy_header_uncertain(self):
        first = "test_a (m.A)"
        second = " ... test_b (m.B)\n"
        for opening, following, expected, active in (
                (first, "Checks a row. ... ok\ntest_c (m.C) ... waiting\n", [("m.B", None, True)], "m.C.test_c"),
                (first + "\nReads a row.", "Checks a row. ... ok\n", [("m.B", None, True)], None),
                (first, "test_c (m.C.test_c) ... ok\n", [("C.test_c", "m.C.test_c", False)], None),
                (first, "ok\n", [], None),
                (first, "", [], None)):
            with self.subTest(opening=opening, following=following):
                stream = f"PROGON-FILE tests\n{opening}{second}{following}PROGON-EXIT 124\n"
                *results, timeout = parse_stream(stream, by_module=True)

                self.assertEqual([(t["name"], t["extra"].get("key"), t["extra"].get("unsure", False))
                                  for t in results], expected)
                self.assertTrue(all(t["status"] == model.PASSED for t in results))
                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active)

    def test_timeout_attributes_inline_joined_legacy_headers_to_the_tail(self):
        prefix = "PROGON-FILE tests\ntest_a (pkg.mod.A) ... test_b (pkg.mod.B) ... "
        for tail, expected, active in (
                ("ok\ntest_c (pkg.mod.C) ... waiting\n",
                 ("pkg.mod.B", model.PASSED, "pkg.mod.B.test_b"), "pkg.mod.C.test_c"),
                ("waiting\nFAIL\n", ("pkg.mod.B", model.FAILED, None), None),
                ("waiting\n", None, "pkg.mod.B.test_b"),
                ("test_c (pkg.mod.C) ... ok\n", ("pkg.mod.C", model.PASSED, "pkg.mod.C.test_c"), None)):
            with self.subTest(tail=tail):
                *results, timeout = parse_stream(prefix + tail + "PROGON-EXIT 124\n", by_module=True)

                self.assertEqual([(t["name"], t["status"], t["extra"].get("key")) for t in results],
                                 [expected] if expected else [])
                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active)

    def test_interrupted_legacy_stream_attributes_only_a_completed_inline_tail(self):
        prefix = "PROGON-FILE tests\ntest_a (m.A) ... test_b (m.B)"
        for marker in ("PROGON-EXIT 1\n", "PROGON-EXIT 137\n", ""):
            for tail, expected in ((" ... ok\n", [("m.B", "m.B.test_b")]), ("\n", []), ("\nok\n", [])):
                with self.subTest(marker=marker, tail=tail):
                    results = parse_stream(prefix + tail + marker, by_module=True)

                    named = [(t["name"], (t["extra"] or {}).get("key")) for t in results
                             if t["name"] in ("m.A", "m.B")]
                    self.assertEqual(named, expected)
                    self.assertEqual([t["status"] for t in results if t["name"] == "m.B"],
                                     [model.PASSED] if expected else [])

    def test_interrupted_legacy_stream_keeps_an_incomplete_join_without_naming_it(self):
        for earlier, expected_passes in (("", []), ("test_z (m.Z) ... ok\n", ["m.Z"])):
            with self.subTest(earlier=earlier):
                stream = f"PROGON-FILE tests\n{earlier}test_a (m.A) ... test_b (m.B)\n"

                *completed, incomplete = parse_stream(stream, by_module=True)

                self.assertEqual([(t["name"], t["status"]) for t in completed],
                                 [(name, model.PASSED) for name in expected_passes])
                self.assertEqual((incomplete["name"], incomplete["status"], incomplete["rawStatus"]),
                                 ("(test)", model.OTHER, "incomplete"))
                self.assertEqual(incomplete["suite"], ["tests"])
                self.assertNotIn("key", incomplete.get("extra", {}))
                report = model.new_report({})
                report["results"]["tests"] = completed + [incomplete]
                self.assertEqual(verdict(report), (EXIT_TESTS_FAILED, "NOT GREEN (incomplete tests)"))

    def test_interrupted_stream_without_a_test_header_reports_no_tests(self):
        test, = parse_stream("PROGON-FILE tests\nStarting the test runner\n", by_module=True)

        self.assertEqual((test["status"], test["rawStatus"]), (model.SKIPPED, "no-tests"))

    def test_completed_stream_keeps_legacy_header_shaped_output_with_the_open_test(self):
        stream = ("PROGON-FILE tests\ntest_a (m.A) ... worker (pool.main) ... ok\nok\n"
                  "PROGON-EXIT 0\n")

        result, = parse_stream(stream, by_module=True)

        self.assertEqual((result["name"], result["status"]), ("m.A", model.PASSED))

    def test_interrupted_modern_test_keeps_its_bare_failure_after_legacy_shaped_output(self):
        prefix = "PROGON-FILE tests\ntest_a (m.A.test_a) ... \n"
        for marker, expected in (("", []), ("PROGON-EXIT 137\n", ["file-failed"]),
                                 ("PROGON-EXIT 124\n", ["timeout"])):
            for pending in ("", "Connecting ... ok\n"):
                with self.subTest(marker=marker, pending=pending):
                    stream = prefix + pending + "worker (pool.main) ... helper (pool.aux)\nFAIL\n" + marker

                    named, *diagnostics = parse_stream(stream, by_module=True)

                    self.assertEqual((named["name"], named["status"]), ("A.test_a", model.FAILED))
                    self.assertEqual(named["rawStatus"], "FAIL")
                    self.assertEqual([test["rawStatus"] for test in diagnostics], expected)

    def test_interruption_keeps_a_completed_joined_result_after_an_earlier_run_summary(self):
        prefix = ("PROGON-FILE tests\ntest_a (m.A) ... ok\nRan 1 test in 0.0s\nOK\n"
                  "test_b (m.B) ... test_c (m.C) ... ok\n")
        for marker, expected in (("", []), ("PROGON-EXIT 137\n", ["file-failed"]),
                                 ("PROGON-EXIT 124\n", ["timeout"])):
            with self.subTest(marker=marker):
                earlier, joined, *diagnostics = parse_stream(prefix + marker, by_module=True)

                self.assertEqual((earlier["name"], earlier["status"]), ("m.A", model.PASSED))
                self.assertEqual((joined["name"], joined["status"]), ("m.C", model.PASSED))
                self.assertEqual(joined["extra"]["key"], "m.C.test_c")
                self.assertEqual([test["rawStatus"] for test in diagnostics], expected)

    def test_a_later_interrupted_unittest_run_does_not_fill_the_previous_run_count(self):
        stream = ("PROGON-FILE tests\ntest_a (m.A) ... ok\nRan 2 tests in 0.0s\nOK\n"
                  "test_b (m.B) ... ok\n")

        earlier, later, missing = parse_stream(stream, by_module=True)

        self.assertEqual((earlier["name"], earlier["status"]), ("m.A", model.PASSED))
        self.assertEqual((later["name"], later["status"]), ("m.B", model.PASSED))
        self.assertEqual((missing["status"], missing["rawStatus"]), (model.FAILED, "count-mismatch"))

    def test_unittest_does_not_count_an_embedded_summary_as_another_run(self):
        prefix = "PROGON-FILE tests\ntest_a (m.A.test_a) ... ok\n"
        nested_output = ("Ran 1 test in 0.001s\n\nOK\n"
                         "test_b (m.B.test_b) ... ok\ntest_c (m.C.test_c) ... ok\n"
                         "Ran 3 tests in 0.0s\n\nOK\nPROGON-EXIT 0\n")
        quoted_failure = ("test_b (m.B.test_b) ... FAIL\n" + "=" * 70
                          + "\nFAIL: test_b (m.B.test_b)\n" + "-" * 70
                          + "\nAssertionError: child process output:\nRan 1 test in 0.001s\n"
                          + "-" * 70 + "\nRan 2 tests in 0.0s\n\nFAILED (failures=1)\nPROGON-EXIT 1\n")
        for suffix, expected in (
                (nested_output, [("A.test_a", model.PASSED), ("B.test_b", model.PASSED), ("C.test_c", model.PASSED)]),
                ("test_child (helper.C.test_child) ... ok\n" + nested_output,
                 [("A.test_a", model.PASSED), ("C.test_child", model.PASSED),
                  ("B.test_b", model.PASSED), ("C.test_c", model.PASSED)]),
                (quoted_failure, [("A.test_a", model.PASSED), ("B.test_b", model.FAILED)])):
            with self.subTest(expected=expected):
                results = parse_stream(prefix + suffix, by_module=True)

                self.assertEqual([(test["name"], test["status"]) for test in results], expected)

    def test_interruption_reports_the_active_test_of_a_later_run(self):
        prefix = ("PROGON-FILE tests\ntest_a (m.A.test_a) ... ok\nRan 1 test in 0.0s\nOK\n"
                  "test_b (m.B.test_b) ... waiting\n")

        earlier, incomplete = parse_stream(prefix, by_module=True)
        self.assertEqual((earlier["name"], earlier["status"]), ("A.test_a", model.PASSED))
        self.assertEqual((incomplete["name"], incomplete["status"], incomplete["rawStatus"]),
                         ("B.test_b", model.OTHER, "incomplete"))

        earlier, timeout = parse_stream(prefix + "PROGON-EXIT 124\n", by_module=True)
        self.assertEqual((earlier["name"], earlier["status"]), ("A.test_a", model.PASSED))
        self.assertEqual(timeout["rawStatus"], "timeout")
        self.assertEqual(timeout["extra"]["lastActiveTest"], "m.B.test_b")

    def test_timeout_keeps_a_joined_result_before_the_run_summary(self):
        stream = ("PROGON-FILE tests\ntest_a (m.A) ... test_b (m.B) ... ok\n"
                  "Ran 2 tests in 0.0s\n\nOK\nPROGON-EXIT 124\n")

        joined, missing, timeout = parse_stream(stream, by_module=True)

        self.assertEqual((joined["name"], joined["status"], joined["extra"]["key"]),
                         ("m.B", model.PASSED, "m.B.test_b"))
        self.assertEqual((missing["status"], missing["rawStatus"]), (model.FAILED, "count-mismatch"))
        self.assertEqual(timeout["rawStatus"], "timeout")

    def test_inline_legacy_join_settles_the_previous_open_tests_result(self):
        for header, name in (("test_z (m.Z)", "m.Z"), ("test_z (pkg.C.test_z)", "C.test_z")):
            with self.subTest(header=header):
                stream = (f"PROGON-FILE tests\n{header} ... \nConnecting ... ok\n"
                          "test_a (m.A) ... test_b (m.B) ... ok\nPROGON-EXIT 124\n")

                previous, joined, timeout = parse_stream(stream, by_module=True)

                self.assertEqual((previous["name"], previous["status"], previous["extra"]["unsure"]),
                                 (name, model.PASSED, True))
                self.assertEqual((joined["name"], joined["status"], joined["extra"]["key"]),
                                 ("m.B", model.PASSED, "m.B.test_b"))
                self.assertEqual(timeout["rawStatus"], "timeout")

    def test_joined_standalone_header_settles_only_corroborated_results_on_timeout(self):
        prefix = ("PROGON-FILE tests\ntest_z (m.Z) ... \nConnecting ... ok\n"
                  "test_a (m.A) ... test_b (m.B)\n")
        for tail, names in (("", ["m.Z"]), ("ok\n", ["m.Z"]), ("Checks a row. ... ok\n", ["m.Z", "m.B"])):
            with self.subTest(tail=tail):
                *results, timeout = parse_stream(prefix + tail + "PROGON-EXIT 124\n", by_module=True)

                self.assertEqual([(t["name"], t["status"], t["extra"].get("unsure")) for t in results],
                                 [(name, model.PASSED, True) for name in names])
                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertNotIn("lastActiveTest", timeout["extra"])

    def test_bare_result_after_candidate_settlement_does_not_create_an_unnamed_test(self):
        stream = ("PROGON-FILE tests\nReads a row ... waiting\nConnecting ... ok\nok\nok ... FAIL\n"
                  + "=" * 70 + "\nFAIL: ok\n" + "-" * 70 + "\nAssertionError: bad row\n"
                  + "-" * 70 + "\nRan 2 tests in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        results = parse_stream(stream, by_module=True)

        self.assertEqual([(t["name"], t["status"]) for t in results],
                         [("Reads a row", model.PASSED), ("ok", model.FAILED)])

    def test_modern_subtest_keeps_its_parent_when_output_starts_like_the_next_header(self):
        text = ("PROGON-FILE tests\ntest_a (m.A.test_a) ... test_b (m.B.test_b)\n"
                "  test_a (m.A.test_a) (i=1) ... FAIL\n"
                + "=" * 70 + "\nFAIL: test_a (m.A.test_a) (i=1)\n" + "-" * 70
                + "\nAssertionError: first row\n" + "-" * 70
                + "\nRan 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        failed, = parse_stream(text, by_module=True)

        self.assertEqual((failed["name"], failed["status"]), ("A.test_a (i=1)", model.FAILED))
        self.assertEqual(failed["extra"]["subtestOf"], "A.test_a")

    def test_result_shaped_opening_output_can_be_overridden_by_a_subtest_or_bare_result(self):
        prefix = "PROGON-FILE tests\ntest_a (m.A.test_a) ... Connecting ... ok\n"
        for following, name, status, raw in (
                ("  test_a (m.A.test_a) (i=1) ... FAIL\n", "A.test_a (i=1)", model.FAILED, "FAIL"),
                ("FAIL\n", "A.test_a", model.FAILED, "FAIL"),
                ("", "A.test_a", model.PASSED, "ok")):
            with self.subTest(following=following):
                result, = parse_stream(prefix + following + "Ran 1 test in 0.0s\nPROGON-EXIT 0\n", by_module=True)

                self.assertEqual((result["name"], result["status"], result["rawStatus"]), (name, status, raw))
                if "(i=1)" in name:
                    self.assertEqual(result["extra"]["subtestOf"], "A.test_a")
                else:
                    self.assertTrue(result["extra"]["unsure"])

    def test_timeout_keeps_a_possible_appended_result_pending_until_the_next_test(self):
        text = "PROGON-FILE tests\ntest_a (m.C.test_a) ... \nConnecting ... ok\n"
        for following, active, finished in (
                ("", "m.C.test_a", []),
                ("test_b (m.C.test_b) ... waiting\n", "m.C.test_b", [("C.test_a", model.PASSED)]),
                ("test_b (m.C.test_b)\n", "m.C.test_a", []),
                ("test_b (m.C.test_b)\nChecks a row. ... waiting\n", "m.C.test_b",
                 [("C.test_a", model.PASSED)])):
            with self.subTest(following=following):
                *results, timeout = parse_stream(text + following + "PROGON-EXIT 124\n", by_module=True)

                self.assertEqual([(t["name"], t["status"]) for t in results], finished)
                for result in results:
                    self.assertTrue(result["extra"]["unsure"])
                    self.assertNotIn("subtestOf", result["extra"])
                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active)

    def test_conflicting_appended_results_leave_the_open_test_unparsed(self):
        stream = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \nConnecting ... FAIL\nReceiving ... ok\n"
                  "test_b (m.C.test_b) ... ok\nRan 2 tests in 0.0s\nOK\nPROGON-EXIT 0\n")

        passed, missing = parse_stream(stream, by_module=True)

        self.assertEqual((passed["name"], passed["status"]), ("C.test_b", model.PASSED))
        self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_summary_separates_later_custom_results_from_an_unfinished_custom_test(self):
        custom = "custom one ... partialok\n"
        later = [("custom two", True), ("custom three", True)]
        for opening, ran, names, counts in (
                (custom, 3, later, ["3", "2", "1"]),
                ("test_a (m.C.test_a) ... ok\n" + custom, 4, [("C.test_a", False)] + later, ["4", "3", "1"]),
                ("test_a (m.C.test_a) ... partialok\n", 3, [("C.test_a", True)], ["3", "1", "2"])):
            with self.subTest(opening=opening):
                stream = (f"PROGON-FILE tests\n{opening}custom two ... ok\ncustom three ... ok\n"
                          f"Ran {ran} tests in 0.0s\nOK\nPROGON-EXIT 0\n")

                *passed, missing = parse_stream(stream, by_module=True)

                self.assertEqual([(t["name"], t["status"], t["extra"].get("unsure", False)) for t in passed],
                                 [(name, model.PASSED, unsure) for name, unsure in names])
                self.assertTrue(all("subtestOf" not in t["extra"] for t in passed))
                self.assertEqual(missing["rawStatus"], "count-mismatch")
                self.assertEqual(re.findall(r"\d+", missing["message"]), counts)

    def test_summary_does_not_count_an_extra_candidate_when_all_tests_are_accounted_for(self):
        for outcome, expected in (
                ("test_a (m.C.test_a) ... ok\n", ("C.test_a", model.PASSED)),
                ("test_a (m.C.test_a) ... \n  test_a (m.C.test_a) (i=1) ... FAIL\n",
                 ("C.test_a (i=1)", model.FAILED))):
            with self.subTest(outcome=outcome):
                stream = (f"PROGON-FILE tests\n{outcome}test_b (m.C.test_b) ... \nConnecting ... ok\n"
                          "Ran 1 test in 0.0s\nPROGON-EXIT 0\n")

                result, = parse_stream(stream, by_module=True)

                self.assertEqual((result["name"], result["status"]), expected)

    def test_fixture_outcomes_do_not_consume_a_result_from_the_run_count(self):
        prefix = ("PROGON-FILE tests\nsetUpClass (m.D) ... ERROR\n"
                  "test_a (m.C.test_a) ... starting\n")
        for output, expected in (("Connecting ... ok", model.PASSED),
                                 ("Connecting ... done", model.FAILED)):
            with self.subTest(output=output):
                stream = prefix + output + "\nRan 1 test in 0.0s\nPROGON-EXIT 1\n"

                fixture, result = parse_stream(stream, by_module=True)

                self.assertEqual((fixture["name"], fixture["rawStatus"]), ("setUpClass (m.D)", "ERROR"))
                self.assertEqual(result["status"], expected)
                if expected == model.PASSED:
                    self.assertEqual(result["name"], "C.test_a")
                else:
                    self.assertEqual(result["rawStatus"], "count-mismatch")

    def test_text_fixture_errors_keep_their_module_and_do_not_spend_the_test_count(self):
        for header, suite in (("setUpClass (pkg.mod.C)", "pkg.mod"),
                              ("tearDownClass (pkg.mod.C)", "pkg.mod"),
                              ("setUpClass (pkg.mod.setUpClass)", "pkg.mod"),
                              ("tearDownClass (pkg.mod.tearDownClass)", "pkg.mod"),
                              ("setUpModule (pkg.mod.cases)", "pkg.mod.cases"),
                              ("tearDownModule (pkg.mod.cases)", "pkg.mod.cases")):
            with self.subTest(header=header):
                result_line = "test_a (pkg.mod.other.C.test_a) ... "
                if header.startswith("tearDown"):
                    progress = result_line + f"ok\n{header} ... ERROR\n"
                else:
                    progress = f"{header} ... ERROR\n{result_line}working\nWrite ... ok\n"
                failed, passed = sorted(parse_stream(
                    "PROGON-FILE tests\n" + progress + "Ran 1 test in 0.0s\nPROGON-EXIT 1\n",
                    by_module=True), key=lambda test: test["status"])

                self.assertEqual((failed["name"], failed["suite"], failed["rawStatus"]), (header, [suite], "ERROR"))
                self.assertEqual((passed["name"], passed["status"]), ("C.test_a", model.PASSED))

    def test_legacy_and_modern_text_results_keep_their_identity_and_module_suite(self):
        for header, name, key, suite in (
                ("test_a (deep.pkg.mod.C)", "deep.pkg.mod.C", "deep.pkg.mod.C.test_a", "deep.pkg.mod"),
                ("test_a (deep.pkg.mod.C.test_a)", "C.test_a", "deep.pkg.mod.C.test_a", "deep.pkg.mod"),
                ("test_a (pkg.mod.Outer.Inner)", "pkg.mod.Outer.Inner", "pkg.mod.Outer.Inner.test_a", "pkg.mod.Outer"),
                ("test_a (m.C)", "m.C", "m.C.test_a", "m"),
                ("test_a (C.test_a)", "C.test_a", "C.test_a", "tests"),
                ("test_a (C)", "C", "C.test_a", "tests")):
            with self.subTest(header=header):
                result, = parse_stream("PROGON-FILE tests\n" + header + " ... ok\nRan 1 test in 0.0s\n"
                                       "PROGON-EXIT 0\n", by_module=True)

                self.assertEqual((result["name"], result["extra"]["key"]), (name, key))
                self.assertEqual(result["suite"], [suite])

    def test_docstring_failure_section_retains_traceback_and_body_dashes(self):
        heading = "test_write (pkg.mod.C.test_write)"
        separator, dashes = "=" * 70 + "\n", "-" * 70 + "\n"
        trace = ("Traceback (most recent call last):\n"
                 '  File "pkg/mod.py", line 17, in test_write\n'
                 "RuntimeError: write failed\n")
        for docstring in ("", "Writes a row.\n"):
            with self.subTest(docstring=docstring):
                stream = (f"PROGON-FILE tests\n{heading} ... ERROR\n{separator}ERROR: {heading}\n"
                          f"{docstring}{dashes}{trace}{dashes}output after the error\n"
                          f"{dashes}Ran 1 test in 0.0s\nPROGON-EXIT 1\n")

                failed, = parse_stream(stream, by_module=True)

                self.assertEqual((failed["filePath"], failed["line"]), ("pkg/mod.py", 17))
                self.assertEqual(failed["trace"].splitlines()[-2:], [dashes.rstrip(), "output after the error"])

    def test_truncated_legacy_subtest_section_requires_its_body_delimiter(self):
        heading = "test_a (pkg.mod.A)"
        separator, dashes = "=" * 70 + "\n", "-" * 70 + "\n"
        prefix = (f"PROGON-FILE tests\n{heading} ... Connecting ... ok\n"
                  "test_b (pkg.mod.B) ... waiting\n")
        for section, passed in (
                (separator, True),
                (f"{separator}FAIL: {heading} (i=1)\n", True),
                (f"{separator}FAIL: {heading} (i=1)\nChecks a row.\n", True),
                (f"{separator}FAIL: {heading} (i=1)\nChecks a row.\n{dashes}", False),
                (f"{separator}FAIL: {heading} (i=1)\n{dashes}", False),
                (f"{separator}FAIL: {heading} (i=1)\n{dashes}AssertionError: different\n{dashes}", False)):
            with self.subTest(section=section):
                *results, timeout = parse_stream(prefix + section + "PROGON-EXIT 124\n", by_module=True)

                self.assertEqual([(t["name"], t["status"]) for t in results],
                                 [("pkg.mod.A", model.PASSED)] if passed else [])
                self.assertEqual(timeout["extra"].get("lastActiveTest"), "pkg.mod.B.test_b")

    def test_confirmed_appended_result_counts_as_one_test(self):
        prefix = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... ok\n"
                  "test_b (m.C.test_b) ... \nConnecting ... ok\n"
                  "test_c (m.C.test_c) ... ok\n")
        for tail, extra in (
                ("Ran 3 tests in 0.0s\n", []),
                ("test_d (m.C.test_d) ... waiting\nRan 4 tests in 0.0s\n", ["(unparsed tests)"])):
            with self.subTest(tail=tail):
                results = parse_stream(prefix + tail + "PROGON-EXIT 0\n", by_module=True)

                self.assertEqual([t["name"] for t in results], ["C.test_a", "C.test_b", "C.test_c"] + extra)
                self.assertEqual(results[2]["extra"]["key"], "m.C.test_c")

    def test_doctest_retains_its_name_after_confirming_an_appended_result(self):
        stream = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \nConnecting ... ok\n"
                  "add (mymod)\nDoctest: mymod.add ... ok\nRan 2 tests in 0.0s\nPROGON-EXIT 0\n")

        first, doctest = parse_stream(stream, by_module=True)

        self.assertEqual((first["name"], first["status"]), ("C.test_a", model.PASSED))
        self.assertEqual((doctest["name"], doctest["status"]), ("mymod", model.PASSED))

    def test_failed_subtest_evidence_prevents_a_passing_parent_candidate(self):
        legacy = ("test_a (m.C) ... starting\nConnecting ... ok\n", "",
                  "=" * 70 + "\nFAIL: test_a (m.C) (i=1)\n" + "-" * 70 + "\nAssertionError: first row\n")
        modern = ("test_a (m.C.test_a) ... starting\nConnecting ... ok\n",
                  "  test_a (m.C.test_a) (i=1) ... FAIL\n", "")
        explicit_suffix = ("test_a (m.C.test_a) (i=1) ... starting\nConnecting ... ok\n", "",
                           "=" * 70 + "\nFAIL: test_a (m.C.test_a) (i=1)\n" + "-" * 70
                           + "\nAssertionError: first row\n")
        for opening, subtest, details in (legacy, modern, explicit_suffix):
            for following, name in (("test_b (m.C.test_b) ... ok\n", "C.test_b"),
                                    ("add (mymod)\nDoctest: mymod.add ... ok\n", "mymod")):
                with self.subTest(opening=opening, following=following):
                    stream = ("PROGON-FILE tests\n" + opening + subtest + following + details
                              + "-" * 70 + "\nRan 2 tests in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

                    results = parse_stream(stream, by_module=True)

                    self.assertEqual([(t["name"], t["status"]) for t in results if t["status"] == model.PASSED],
                                     [(name, model.PASSED)])
                    if subtest:
                        failed, _ = results
                        self.assertEqual((failed["name"], failed["status"]), ("C.test_a (i=1)", model.FAILED))
                    else:
                        _, missing = results
                        self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_custom_failure_heading_with_an_id_prefix_is_not_a_subtest(self):
        custom = "m.C.test_a custom failure"
        stream = ("PROGON-FILE tests\ntest_a (m.C) ... starting\nConnecting ... ok\n"
                  f"{custom} ... FAIL\n" + "=" * 70 + f"\nFAIL: {custom}\n" + "-" * 70
                  + "\nAssertionError: custom failure\n" + "-" * 70
                  + "\nRan 2 tests in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        passed, failed = parse_stream(stream, by_module=True)

        self.assertEqual((passed["name"], passed["status"]), ("m.C", model.PASSED))
        self.assertEqual((failed["name"], failed["status"]), (custom, model.FAILED))
        self.assertNotIn("subtestOf", failed["extra"])

    def test_next_docstring_can_open_a_test_after_an_unfinished_parent(self):
        for previous, interleaved in (("", ""), ("", "background work done\n"),
                                     ("  test_a (m.C.test_a) (i=1) ... FAIL\n", "")):
            with self.subTest(previous=previous, interleaved=interleaved):
                text = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{previous}"
                        f"test_b (m.C.test_b)\n{interleaved}Load the rows ... worker started\n"
                        "PROGON-EXIT 124\n")

                timeout = parse_stream(text, by_module=True)[-1]

                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), "m.C.test_b")

    def test_nonstandard_unittest_names_still_open_after_a_failing_subtest(self):
        local_name = "test_b (m.make.<locals>.C.test_b)"
        for name, opening, shown in (
                (local_name, " ... printed", local_name),
                (local_name, "\nDocstring ... printed", local_name),
                ("unittest.case.FunctionTestCase (check)", " ... printed", "check"),
                ("case with custom description", " ... printed", "case with custom description")):
            with self.subTest(name=name, opening=opening):
                text = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \n"
                        "  test_a (m.C.test_a) (i=1) ... FAIL\n"
                        f"{name}{opening}\nFAIL\nRan 2 tests in 0.0s\n"
                        "FAILED (failures=2)\nPROGON-EXIT 1\n")

                subtest, following = parse_stream(text, by_module=True)

                self.assertEqual(subtest["extra"]["subtestOf"], "C.test_a")
                self.assertEqual((following["name"], following["status"]), (shown, model.FAILED))
                self.assertTrue(following["extra"]["unsure"])

    def test_function_and_local_class_tests_open_after_a_missing_outcome(self):
        local_name = "test_b (m.make.<locals>.C.test_b)"
        for header, shown in ((local_name, local_name), ("unittest.case.FunctionTestCase (check)", "check")):
            with self.subTest(header=header):
                text = ("PROGON-FILE a_test.py\ntest_a (m.C.test_a) ... no result\n"
                        f"{header} ... printed\nPROGON-EXIT 124\n")

                timeout, = parse_stream(text)

                self.assertEqual((timeout["name"], timeout["rawStatus"]), (shown, "timeout"))

    def test_indented_bare_outcomes_are_output(self):
        for indent in ("  ", "\t"):
            with self.subTest(indent=indent):
                text = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{indent}FAIL\nok\n"
                        "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

                passed, = parse_stream(text, by_module=True)

                self.assertEqual((passed["name"], passed["status"]), ("C.test_a", model.PASSED))

    def test_next_outcomes_keep_their_own_ids_after_result_and_summary(self):
        text = ("PROGON-FILE tests\n"
                "test_a (m.C.test_a)\nFirst case ... ok\nFAIL\n"
                "test_b (m.C.test_b) ... ok\n"
                "worker (ready)\nRan 2 tests in 0.0s\nOK\nFAIL\n"
                "test_c (m.C.test_c) ... ok\nRan 1 test in 0.0s\nOK\n"
                "Finishing ... \n")

        first, second, third = parse_stream(text, by_module=True)

        self.assertEqual((first["name"], first["status"]), ("C.test_a", model.PASSED))
        self.assertTrue(first["extra"]["unsure"])
        self.assertNotIn("key", first["extra"])
        for result, name, key in ((second, "C.test_b", "m.C.test_b"), (third, "C.test_c", "m.C.test_c")):
            with self.subTest(name=name):
                self.assertEqual((result["name"], result["status"]), (name, model.PASSED))
                self.assertEqual(result["extra"]["key"], key)
                self.assertNotIn("subtestOf", result["extra"])
                self.assertNotIn("unsure", result["extra"])

    def test_next_named_outcome_after_an_open_line_has_no_stale_header(self):
        for output in ("", "worker (ready)\nConnecting ... done\n"):
            with self.subTest(output=output):
                text = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{output}"
                        "test_b (m.C.test_b) ... ok\nRan 2 tests in 0.0s\nPROGON-EXIT 0\n")

                passed, missing = parse_stream(text, by_module=True)

                self.assertEqual((passed["status"], passed["extra"]["key"]), (model.PASSED, "m.C.test_b"))
                self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_failing_subtests_are_not_counted_as_lost(self):
        text = ("PROGON-FILE t\ntest_x (m.C.test_x) ... \n  test_x (m.C.test_x) (i=1) ... FAIL\n"
                "\n" + "-" * 70 + "\nRan 1 test in 0.0s\n\nFAILED (failures=1)\n\nPROGON-EXIT 1\n")
        subtest, = parse_stream(text)
        self.assertEqual((subtest["name"], subtest["status"]), ("C.test_x (i=1)", model.FAILED))
        self.assertEqual(subtest["extra"]["subtestOf"], "C.test_x")
        self.assertEqual(subtest["extra"]["key"], "m.C.test_x")

    def test_ellipsis_output_between_subtests_keeps_their_parent(self):
        text = ("PROGON-FILE tests\ntest_x (m.C.test_x) ... \n"
                "  test_x (m.C.test_x) (i=1) ... FAIL\n"
                "Connecting ... done\n"
                "  test_x (m.C.test_x) (i=2) ... FAIL\n"
                "Ran 1 test in 0.0s\nFAILED (failures=2)\nPROGON-EXIT 1\n")

        first, second = parse_stream(text, by_module=True)

        for result, name in ((first, "C.test_x (i=1)"), (second, "C.test_x (i=2)")):
            self.assertEqual((result["name"], result["status"]), (name, model.FAILED))
            self.assertEqual(result["extra"]["key"], "m.C.test_x")

    def test_indented_log_outcomes_do_not_create_subtests(self):
        text = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \n"
                "  step ... FAIL\n  test_b (m.C.test_b) (i=1) ... ERROR\n  Working\nConnecting ... done\nok\n"
                "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

        passed, = parse_stream(text, by_module=True)

        self.assertEqual((passed["name"], passed["status"]), ("C.test_a", model.PASSED))
        self.assertNotIn("subtestOf", passed["extra"])

    def test_subtest_of_a_custom_description_keeps_its_parent(self):
        stream = ("PROGON-FILE tests\ncustom test description ... \n"
                  "  custom test description (label='one (row)') ... FAIL\n"
                  "Ran 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        failed, = parse_stream(stream, by_module=True)

        self.assertEqual((failed["name"], failed["status"]),
                         ("custom test description (label='one (row)')", model.FAILED))
        self.assertEqual(failed["extra"]["subtestOf"], "custom test description")

    def test_chatter_does_not_rename_a_nonstandard_open_test(self):
        for opening, output, expected in (
                ("unittest.case.FunctionTestCase (check)", "Connecting ... done", "check"),
                ("add (mymod)\nDoctest: mymod.add", "Connecting ... done", "mymod"),
                ("Doctest: custom case", "working", "Doctest: custom case")):
            with self.subTest(opening=opening):
                stream = (f"PROGON-FILE tests\n{opening} ... \n{output}\nFAIL\n"
                          "Ran 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

                failed, = parse_stream(stream, by_module=True)

                self.assertEqual((failed["name"], failed["status"]), (expected, model.FAILED))

    def test_local_subtest_docstring_does_not_replace_its_name(self):
        parent = "test_a (m.make.<locals>.C.test_a)"
        for outcome, unsure in ((" ... FAIL", False), ("\nReads (v2) ... FAIL", True)):
            with self.subTest(outcome=outcome):
                text = (f"PROGON-FILE tests\n{parent}\nReads (v2) ... \n"
                        f"  {parent} [case] (i=1){outcome}\n"
                        "Ran 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

                failed, = parse_stream(text, by_module=True)

                self.assertEqual((failed["name"], failed["status"]), (parent + " [case] (i=1)", model.FAILED))
                self.assertEqual(failed["extra"]["subtestOf"], parent)
                self.assertEqual(failed["extra"].get("key"), None if unsure else "m.make.<locals>.C.test_a")

    def test_qualified_next_test_discards_a_subtest_without_a_result(self):
        for pending in ("", "\nReads (v2) ... writing"):
            with self.subTest(pending=pending):
                text = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... \n"
                        f"  test_a (m.C.test_a) (i=1){pending}\n"
                        "test_b (m.C.test_b)\nNext case ... ok\n"
                        "Ran 2 tests in 0.0s\nPROGON-EXIT 0\n")

                passed, missing = parse_stream(text, by_module=True)

                self.assertEqual((passed["name"], passed["status"]), ("C.test_b", model.PASSED))
                self.assertNotIn("subtestOf", passed["extra"])
                self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_subtest_docstrings_keep_their_parent_when_output_interrupts_a_result(self):
        text = ("PROGON-FILE tests\n"
                "test_a (m.C.test_a)\n"
                "First case ... \n"
                "  test_a (m.C.test_a) (i=1)\n"
                "First case ... FAIL\n"
                "test_b (m.C.test_b)\n"
                "Second case ... \n"
                "  test_b (m.C.test_b) (i=2)\n"
                "Second case ... worker printed here\n"
                "FAIL\n"
                "Ran 2 tests in 0.0s\n"
                "FAILED (failures=2)\nPROGON-EXIT 1\n")

        first, second = parse_stream(text, by_module=True)

        for result, name, parent in ((first, "C.test_a (i=1)", "C.test_a"), (second, "C.test_b (i=2)", "C.test_b")):
            with self.subTest(name=name):
                self.assertEqual((result["name"], result["status"]), (name, model.FAILED))
                self.assertEqual(result["extra"]["subtestOf"], parent)
                self.assertTrue(result["extra"]["unsure"])
                self.assertNotIn("key", result["extra"])


class UnittestFilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tests = index(parse_stream((FIXTURES / "unit" / "stream.log").read_text()))

    def test_every_outcome(self):
        outcomes = {key: (t["status"], t.get("rawStatus")) for key, t in self.tests.items()}
        self.assertEqual(outcomes, {
            ("pkg/broken_test.py", "(file)"): (model.FAILED, "file-failed"),
            ("pkg/calc_test.py", "CalcTest.test_add"): (model.PASSED, "ok"),
            ("pkg/calc_test.py", "CalcTest.test_add_wrong"): (model.FAILED, "FAIL"),
            ("pkg/calc_test.py", "CalcTest.test_error"): (model.FAILED, "ERROR"),
            ("pkg/calc_test.py", "CalcTest.test_skipped"): (model.SKIPPED, "skipped"),
            ("pkg/calc_test.py", "CalcTest.test_subtests (value=2)"): (model.FAILED, "FAIL"),
            ("pkg/hang_test.py", "HangTest.test_fast"): (model.PASSED, "ok"),
            ("pkg/hang_test.py", "HangTest.test_hangs"): (model.FAILED, "timeout"),
            ("pkg/skipall_test.py", "NeedsDatabaseTest.test_query"): (model.SKIPPED, "skipped"),
            ("pkg/skipall_test.py", "(file)"): (model.SKIPPED, "no-tests"),
        })

    def test_failure_message_and_location(self):
        test = self.tests[("pkg/calc_test.py", "CalcTest.test_add_wrong")]
        self.assertEqual(test["message"], "AssertionError: 4 != 5")
        self.assertEqual((test["filePath"], test["line"]), ("pkg/calc_test.py", 13))
        self.assertIn("Traceback (most recent call last):", test["trace"])

    def test_subtest_failure_has_its_own_message(self):
        test = self.tests[("pkg/calc_test.py", "CalcTest.test_subtests (value=2)")]
        self.assertEqual(test["message"], "AssertionError: 2 not less than 2")
        self.assertEqual(test["line"], 25)

    def test_file_that_cannot_import_is_a_failure_with_the_cause(self):
        tests = index(parse_stream((FIXTURES / "unit" / "stream.log").read_text()))
        test = tests[("pkg/broken_test.py", "(file)")]
        self.assertEqual((test["status"], test["rawStatus"]), (model.FAILED, "file-failed"))
        self.assertEqual(test["message"], "ModuleNotFoundError: No module named 'module_that_does_not_exist'")
        self.assertEqual((test["filePath"], test["line"]), ("pkg/broken_test.py", 3))
        self.assertIn(test["message"], test["trace"].splitlines())
        self.assertIn(test["message"], test["extra"]["output"].splitlines())

    def test_skip_reason_is_the_message(self):
        self.assertEqual(self.tests[("pkg/skipall_test.py", "NeedsDatabaseTest.test_query")]["message"],
                         "SAMPLE_DATABASE_URL is not set")

    def test_skip_reasons_keep_their_own_quotes_and_spaces(self):
        for reason in ("'service is offline'", '"index is missing"', "not configured"):
            with self.subTest(reason=reason):
                text = (f"PROGON-FILE a_test.py\ntest_a (__main__.T.test_a) ... skipped {reason!r}\n"
                        "Ran 1 test in 0.0s\nOK (skipped=1)\nPROGON-EXIT 0\n")

                skipped, _ = parse_stream(text)

                self.assertEqual((skipped["status"], skipped["rawStatus"]), (model.SKIPPED, "skipped"))
                self.assertEqual(skipped["message"], reason)

    def test_fallback_reads_failure_details_headed_by_the_short_name(self):
        text = ("PROGON-FILE a_test.py\ntest_a (__main__.T.test_a) ... FAIL\n"
                + "=" * 70 + "\nFAIL: T.test_a\n" + "-" * 70
                + '\nTraceback (most recent call last):\n  File "a_test.py", line 7, in test_a\n'
                  "AssertionError: task did not finish\n" + "-" * 70
                + "\nRan 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        failed, = parse_stream(text)

        self.assertEqual((failed["status"], failed["filePath"], failed["line"]), (model.FAILED, "a_test.py", 7))
        self.assertEqual(failed["message"], "AssertionError: task did not finish")
        self.assertIn('  File "a_test.py", line 7, in test_a', failed["trace"].splitlines())

    def test_file_with_only_skipped_tests_does_not_count_as_passed(self):
        _, overall = model.totals(list(self.tests.values()))
        self.assertEqual((overall["passed"], overall["failed"], overall["skipped"]), (2, 5, 3))

    def test_cut_stream_leaves_the_running_test_incomplete(self):
        tests = parse_stream("PROGON-FILE a_test.py\ntest_x (__main__.T.test_x) ... ok\ntest_y (__main__.T.test_y) ... \n")
        passed, incomplete = tests
        self.assertEqual((passed["name"], passed["status"]), ("T.test_x", model.PASSED))
        self.assertEqual((incomplete["name"], incomplete["status"], incomplete["rawStatus"]),
                         ("T.test_y", model.OTHER, "incomplete"))

    def test_bare_output_without_an_open_test_does_not_create_a_result(self):
        text = ("PROGON-FILE matching_test.py\nok\n"
                "test_a (__main__.T.test_a) ... skipped 'offline'\n"
                "Ran 1 test in 0.0s\nOK (skipped=1)\nPROGON-EXIT 0\n")

        skipped, no_tests = parse_stream(text)

        self.assertEqual((skipped["name"], skipped["status"], skipped["message"]),
                         ("T.test_a", model.SKIPPED, "offline"))
        self.assertEqual((no_tests["name"], no_tests["status"], no_tests["rawStatus"]),
                         ("(file)", model.SKIPPED, "no-tests"))
        self.assertTrue((no_tests.get("message") or "").strip())

    def test_nonzero_exit_after_passing_tests_is_attributed_to_its_own_file(self):
        shutdown = ["stale output", *(f"cleanup step {i}" for i in range(1, 50)), "shutdown failed"]
        text = ("PROGON-FILE first_test.py\ntest_a (__main__.T.test_a) ... FAIL\n"
                "Ran 1 test in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n"
                "PROGON-FILE second_test.py\ntest_b (__main__.T.test_b) ... ok\n"
                "Ran 1 test in 0.0s\nOK\n" + "\n \n".join(shutdown) + "\nPROGON-EXIT 7\n")

        failed, passed, aborted = parse_stream(text)

        self.assertEqual((failed["suite"], failed["status"]), (["first_test.py"], model.FAILED))
        self.assertEqual((passed["suite"], passed["status"]), (["second_test.py"], model.PASSED))
        self.assertEqual((aborted["suite"], aborted["name"], aborted["status"], aborted["rawStatus"]),
                         (["second_test.py"], "(file)", model.FAILED, "file-failed"))
        self.assertEqual(re.findall(r"\d+", aborted["message"]), ["7"])
        self.assertEqual(aborted["extra"]["output"].splitlines(), shutdown[1:])

    def test_file_timeout_keeps_the_file_and_any_running_test_as_its_failure(self):
        unknown, = parse_stream("PROGON-FILE a_test.py\nwaiting for setup\nPROGON-EXIT 124\n")
        known, = parse_stream("PROGON-FILE a_test.py\ntest_x (__main__.T.test_x) ... \nPROGON-EXIT 124\n")

        self.assertEqual((unknown["suite"], unknown["name"]), (["a_test.py"], "(file)"))
        self.assertEqual((known["suite"], known["name"]), (["a_test.py"], "T.test_x"))
        self.assertEqual((unknown["extra"]["timeoutScope"], known["extra"]["timeoutScope"]), ("file", "file"))
        self.assertEqual(unknown["extra"]["output"], "waiting for setup")
        self.assertTrue(known["message"].startswith(unknown["message"]))

    def test_file_timeout_without_an_open_test_uses_the_file(self):
        stream = "PROGON-FILE a_test.py\ntest_x (__main__.T.test_x)\nPROGON-EXIT 124\n"

        timeout, = parse_stream(stream)

        self.assertEqual((timeout["name"], timeout["rawStatus"]), ("(file)", "timeout"))


class DiscoverTest(unittest.TestCase):
    def test_suite_is_the_module_in_discover_mode(self):
        stream = ("PROGON-FILE tests\n"
                  "test_a (tests.test_one.OneTest.test_a) ... ok\n"
                  "test_b (tests.test_two.TwoTest.test_b) ... ok\n\n" + "-" * 70 + "\nRan 2 tests in 0.001s\n\nOK\n"
                  "\nPROGON-EXIT 0\n")
        tests = parse_stream(stream, by_module=True)
        self.assertEqual([(t["suite"][0], t["name"]) for t in tests],
                         [("tests.test_one", "OneTest.test_a"), ("tests.test_two", "TwoTest.test_b")])

    def test_discover_timeout_is_a_suite_failure_with_optional_active_test_context(self):
        completed = "PROGON-FILE tests\ntest_b (tests.test_two.TwoTest.test_b) ... ok\n"
        _, no_context = parse_stream(completed + "PROGON-EXIT 124\n", by_module=True)
        for active_output, active_id in (
                ("test_a (tests.test_one.OneTest.test_a) ... ", "tests.test_one.OneTest.test_a"),
                ("test_a (tests.test_one.OneTest.test_a)", "tests.test_one.OneTest.test_a"),
                ("Preparing suite ...\ntest_a (tests.test_one.OneTest.test_a)", "tests.test_one.OneTest.test_a"),
                ("worker (ready)", None),
                ("", None)):
            with self.subTest(active_output=active_output):
                stream = completed + f"{active_output}\nPROGON-EXIT 124\n"
                passed, timeout = parse_stream(stream, by_module=True)

                self.assertEqual(passed["status"], model.PASSED)
                self.assertEqual((timeout["status"], timeout["rawStatus"]), (model.FAILED, "timeout"))
                self.assertEqual(timeout["extra"]["timeoutScope"], "suite")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active_id)
                self.assertEqual(timeout["name"], "(suite)")
                if active_id is not None:
                    self.assertIn(active_id, failure_text(timeout))
                    self.assertTrue(timeout["message"].startswith(no_context["message"]))

    def test_discover_timeout_keeps_the_open_test_after_header_like_output(self):
        active_id = "tests.test_one.OneTest.test_a"
        for output in ("worker (ready)", "retry (3)", "Connecting ... done", "worker (ready)\nconnecting ... ",
                       "Connected (10.0.0.5)\nReceiving ... done", "nginx (1.25.3) ... available",
                       "Loading (config.yaml) ... done", "123 (m.C.test_b) ... retrying",
                       "test_b (m.C.test_bX ... retrying"):
            with self.subTest(output=output):
                stream = (f"PROGON-FILE tests\ntest_a ({active_id}) ... \n"
                          f"{output}\nPROGON-EXIT 124\n")
                timeout, = parse_stream(stream, by_module=True)

                self.assertEqual(timeout["extra"].get("lastActiveTest"), active_id)
                self.assertIn(active_id, failure_text(timeout))

    def test_header_like_output_does_not_replace_an_open_test_with_a_bare_result(self):
        for output in ("Loading (config.yaml) ... done", "123 (m.C.test_b) ... retrying"):
            with self.subTest(output=output):
                stream = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \n{output}\nok\n"
                          "Ran 1 test in 0.0s\nOK\nPROGON-EXIT 0\n")

                passed, = parse_stream(stream, by_module=True)

                self.assertEqual((passed["name"], passed["status"]), ("C.test_a", model.PASSED))

    def test_weak_pending_header_does_not_supply_an_identity(self):
        prefix = "PROGON-FILE tests\nworker (ready)\n"
        timeout, = parse_stream(prefix + "Work item ... waiting\nPROGON-EXIT 124\n", by_module=True)
        self.assertEqual(timeout["rawStatus"], "timeout")
        self.assertNotIn("lastActiveTest", timeout["extra"])

        for outcome in ("Work item ... waiting\nFAIL\n", "Work item ... FAIL\n"):
            with self.subTest(outcome=outcome):
                failed, = parse_stream(prefix + outcome + "Ran 1 test in 0.0s\nPROGON-EXIT 1\n",
                                       by_module=True)
                self.assertEqual((failed["name"], failed["status"]), ("Work item", model.FAILED))
                self.assertTrue(failed["extra"]["unsure"])

    def test_custom_description_does_not_supply_a_modern_class_for_header_checks(self):
        stream = ("PROGON-FILE tests\nworker (ready) (m.C.worker) ... starting\n"
                  "test_b (m.B) ... waiting\nFAIL\nRan 2 tests in 0.0s\nPROGON-EXIT 1\n")

        failed, missing = parse_stream(stream, by_module=True)

        self.assertEqual((failed["name"], failed["status"]), ("m.B", model.FAILED))
        self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_timeout_does_not_invent_an_id_for_nonstandard_test_descriptions(self):
        for opening, active in (
                ("test_a (m.make.<locals>.C.test_a)", "m.make.<locals>.C.test_a"),
                ("unittest.case.FunctionTestCase (check)", None),
                ("custom test description", None)):
            with self.subTest(opening=opening):
                stream = f"PROGON-FILE tests\n{opening} ... \nworker (ready)\nPROGON-EXIT 124\n"

                timeout, = parse_stream(stream, by_module=True)

                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active)

    def test_a_doctest_docstring_identifies_the_next_test_after_a_missing_outcome(self):
        stream = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... waiting\n"
                  "add (mymod)\nDoctest: mymod.add ... waiting\nPROGON-EXIT 124\n")

        timeout, = parse_stream(stream, by_module=True)

        self.assertEqual(timeout["rawStatus"], "timeout")
        self.assertEqual(timeout["extra"]["lastActiveTest"], "mymod.add")

    def test_failure_details_can_identify_a_custom_test_after_a_missing_outcome(self):
        stream = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... waiting\n"
                  "custom worker description ... printing\nFAIL\n"
                  + "=" * 70 + "\nFAIL: custom worker description\n" + "-" * 70
                  + "\nAssertionError: worker stopped\n" + "-" * 70
                  + "\nRan 2 tests in 0.0s\nFAILED (failures=1)\nPROGON-EXIT 1\n")

        failed, missing = parse_stream(stream, by_module=True)

        self.assertEqual((failed["name"], failed["status"]), ("custom worker description", model.FAILED))
        self.assertEqual(missing["rawStatus"], "count-mismatch")

    def test_discover_timeout_recognizes_legacy_and_doctest_headers(self):
        for opening, active in (
                ("test_a (m.C.test_a) ... no result\ntest_b (m.C) ... waiting", "m.C.test_b"),
                ("add (mymod)\nDoctest: mymod.add ... waiting", "mymod.add")):
            with self.subTest(opening=opening):
                timeout, = parse_stream(f"PROGON-FILE tests\n{opening}\nPROGON-EXIT 124\n", by_module=True)

                self.assertEqual(timeout["rawStatus"], "timeout")
                self.assertEqual(timeout["extra"].get("lastActiveTest"), active)

    def test_dotted_loader_failures_keep_their_own_ids_before_details(self):
        test_id = "unittest.loader._FailedTest.tests.test_x"
        for target in (test_id, "unittest.loader._FailedTest"):
            with self.subTest(target=target):
                stream = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... starting\n"
                          f"tests.test_x ({target}) ... ERROR\nPROGON-EXIT 124\n")

                failed, timeout = parse_stream(stream, by_module=True)

                self.assertEqual((failed["name"], failed["status"], failed["rawStatus"]),
                                 ("tests.test_x", model.FAILED, "ERROR"))
                self.assertEqual(failed["extra"]["key"], test_id)
                self.assertEqual(failed["suite"], ["unittest.loader._FailedTest"])
                self.assertNotIn("lastActiveTest", timeout["extra"])

    def test_unexpected_success_has_a_diagnostic_before_unittest_prints_details(self):
        text = ("PROGON-FILE tests\ntest_a (m.C.test_a) ... unexpected success\n"
                "PROGON-EXIT 124\n")

        failed, timeout = parse_stream(text, by_module=True)

        self.assertEqual((failed["name"], failed["status"], failed["rawStatus"]),
                         ("C.test_a", model.FAILED, "unexpected"))
        self.assertTrue((failed.get("message") or "").strip())
        self.assertEqual(timeout["rawStatus"], "timeout")


class PytestTest(unittest.TestCase):
    def test_junit_report(self):
        tests, _, _ = PythonAdapter().collect(FIXTURES / "pytest", {"mode": "pytest"}, {})
        outcomes = {(t["suite"][0], t["name"]): t["status"] for t in tests}
        self.assertEqual(outcomes, {
            ("pt.test_sample", "test_passes"): model.PASSED,
            ("pt.test_sample", "test_fails"): model.FAILED,
            ("pt.test_sample", "test_skipped"): model.SKIPPED,
            ("pt.test_sample.TestGroup", "test_in_class"): model.PASSED,
        })
        failed = [t for t in tests if t["status"] == model.FAILED][0]
        self.assertEqual((failed["filePath"], failed["line"]), ("pt/test_sample.py", 10))
        self.assertIn("assert 4 == 5", failed["message"])

    def test_skip_reason_keeps_the_location_pytest_records(self):
        tests, _, _ = PythonAdapter().collect(FIXTURES / "pytest", {"mode": "pytest"}, {})
        skipped = [t for t in tests if t["status"] == model.SKIPPED][0]
        self.assertEqual(skipped["message"], "pt/test_sample.py:13: not today")


# A stand-in for python: as `python3 -m pytest`, it prints a line and exits FAKE_EXIT.
FAKE_PYTHON = r"""#!/bin/sh
echo "collecting ... collected 4 items / 4 deselected / 0 selected"
exit "$FAKE_EXIT"
"""


class PytestExitTest(unittest.TestCase):
    """pytest's exit 5 (no tests collected) is no test executed only when pytest's report and output show a selection
    of none that ended normally; otherwise, and for any other exit without a failed test, the run fails."""

    class Profile:
        options = {"mode": "pytest", "python": "", "args": [], "timeout_plugin": False}
        selection = {"default": ["pt"], "allow": ["paths", "-k"]}
        workdir = "."
        test_timeout_seconds = 60
        cpu = 2

    @unittest.skipUnless(shutil.which("sh"), "needs sh")
    def test_the_exit_the_runner_gets(self):
        # 5 goes to the runner as 0, and `collect` judges it from the report; pytest's own exit is kept
        for code, expected in (("5", "0"), ("4", "4"), ("2", "2"), ("1", "1"), ("0", "0")):
            with self.subTest(code=code):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root)
                (root / "bin").mkdir()
                (root / "bin" / "python").write_text(FAKE_PYTHON)
                (root / "bin" / "python").chmod(0o755)
                profile = self.Profile()
                profile.options = dict(profile.options, python=str(root / "bin" / "python"))
                ctx = test_context(profile, "python", Paths(repo=str(root), results=str(root / "results"),
                                                            scratch=str(root / "W")))
                (root / "results" / "progon").mkdir(parents=True)
                (root / "results" / "python").mkdir(parents=True)
                (root / "results" / "python" / "junit.xml").write_text("stale")  # an earlier run's: removed
                fragment = PythonAdapter().test_fragment(profile, {"paths": ["pt"], "keyword": None}, ctx)
                result = subprocess.run(["sh", "-c", "progon_progress() { cat; }\n" + fragment], capture_output=True,
                                        text=True, timeout=30, env=dict(os.environ, FAKE_EXIT=code))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(Path(ctx.exit_file).read_text().strip(), expected)
                self.assertEqual((root / "results" / "python" / "pytest-exit.txt").read_text().strip(), code)
                self.assertFalse((root / "results" / "python" / "junit.xml").exists())

    def collect(self, case, directory=None):
        return PythonAdapter().collect(directory or FIXTURES / case, {"mode": "pytest"}, {})

    def test_a_selection_of_none(self):
        # real runs: `-k no_such_test` (4 deselected / 0 selected), a directory without tests (0 items), a selection of
        # none with a warning at collection (an unregistered mark), and the same with -qq (no frame, no collection line)
        for case in ("pytest-none", "pytest-no-files", "pytest-none-warning", "pytest-none-quiet", "pytest-none-color"):
            with self.subTest(case=case):
                self.assertEqual((FIXTURES / case / "pytest-exit.txt").read_text().strip(), "5")
                self.assertEqual(self.collect(case)[:2], ([], []))

    def test_an_exit_5_that_is_not_a_selection_of_none(self):
        # real runs: a plugin's pytest.exit(returncode=5) before the tests, and one that sets 5 after a passed test
        tests, stages, _ = self.collect("pytest-plugin-exit5")
        self.assertEqual((tests, [s["name"] for s in stages]), ([], ["pytest"]))
        self.assertIn("stopped", stages[0]["reason"])
        tests, stages, _ = self.collect("pytest-sessionfinish-exit5")
        self.assertEqual(([t["status"] for t in tests], [s["name"] for s in stages]), (["passed"], ["pytest"]))
        # the report of none, but not one that can be read, or none at all, or an output that ends without a summary
        for change in ("unreadable", "absent", "no summary"):
            with self.subTest(change=change):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                shutil.copytree(FIXTURES / "pytest-none", directory, dirs_exist_ok=True)
                if change == "unreadable":
                    # the JUnit layer refuses it: the runner's collection stage fails with that
                    (directory / "junit.xml").write_text("<testsuites")
                    with self.assertRaises(ValueError):
                        self.collect(None, directory)
                    continue
                if change == "absent":
                    (directory / "junit.xml").unlink()
                else:
                    stream = (directory / "stream.log").read_text()
                    (directory / "stream.log").write_text("".join(l for l in stream.splitlines(True)
                                                                  if "deselected in" not in l))
                self.assertEqual([s["name"] for s in self.collect(None, directory)[1]], ["pytest"])

    def test_the_summary_lines_of_a_run_of_none(self):
        # pytest's summary line, in its forms (its terminal reporter: counts joined by `, `, ` in <seconds>s`, framed by
        # `=` unless quiet): none of a test that ran
        from progon.adapters.python import _ran_none
        for line in ("==== 4 deselected in 0.07s ====", "==== 4 deselected, 1 warning in 0.05s ====",
                     "==== no tests ran in 0.01s ====", "==== no tests ran, 2 warnings in 0.01s ====",
                     "4 deselected, 1 warning in 0.00s", "==== 3 deselected in 61.20s (0:01:01) ===="):
            with self.subTest(line=line):
                self.assertTrue(_ran_none(line))
        for line in ("==== 1 passed, 3 deselected in 0.01s ====", "==== 1 xfailed, 2 deselected in 0.1s ====",
                     "==== 1 xpassed in 0.1s ====", "==== 1 error in 0.1s ====", "==== 1 skipped in 0.1s ====",
                     "collecting ... collected 4 items / 4 deselected / 0 selected", "==== 4 deselected, a story ===="):
            with self.subTest(line=line):
                self.assertFalse(_ran_none(line))

    def test_other_exits_are_not_judged_here(self):
        # a usage error (exit 4) leaves no report: no test, and the runner's rule makes the exit a failed run
        self.assertEqual(self.collect("pytest-usage-error")[:2], ([], []))
        self.assertEqual(self.collect("pytest")[1], [])


class NarrowingTest(unittest.TestCase):
    class Profile:
        options = {"mode": "unittest-files"}
        selection = {"default": [], "allow": ["paths", "-k"]}

    def test_paths(self):
        selection = PythonAdapter().parse_narrowing(["pkg/calc_test.py"], self.Profile())
        self.assertEqual(selection, {"paths": ["pkg/calc_test.py"], "keyword": None})

    def test_keyword_needs_pytest(self):
        with self.assertRaises(UsageError):
            PythonAdapter().parse_narrowing(["-k", "fast"], self.Profile())


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class PythonProgressTest(unittest.TestCase):
    def run_filter(self, name):
        return self.filter((FIXTURES / name / "stream.log").read_bytes(),
                           "pytest" if name.startswith("pytest") else "unittest")

    def filter(self, data, mode):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(PythonAdapter()) + ["progon_progress"])
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True,
                                env=dict(os.environ, PROGON_PYTHON_MODE=mode))
        self.assertEqual(result.stdout, data)
        counts = {l.split("\t")[0]: tuple(l.split("\t")[1:]) for l in (directory / "counts.tsv").read_text().splitlines()}
        failures = directory / "failures.tsv"
        return counts, failures.read_text().splitlines() if failures.exists() else []

    def test_unittest_stream(self):
        counts, failures = self.run_filter("unit")
        self.assertEqual(counts, {
            "pkg/broken_test.py": ("0", "0", "0", "1"),
            "pkg/calc_test.py": ("1", "3", "1", "1"),
            "pkg/hang_test.py": ("1", "0", "0", "1"),
            "pkg/skipall_test.py": ("0", "0", "1", "1"),
        })
        self.assertEqual(len(failures), 3)

    def test_unittest_live_bare_failure_uses_the_corroborated_joined_legacy_header(self):
        prefix = b"PROGON-FILE tests\ntest_a (m.C) ... test_b (m.C)\n"
        for following, expected in ((b"Checks a row. ... waiting\nFAIL\n", ["tests\ttest_b (m.C)"]),
                                    (b"FAIL\n", [])):
            with self.subTest(following=following):
                counts, failures = self.filter(prefix + following + b"PROGON-EXIT 124\n", "unittest")

                self.assertEqual(failures, expected)
                self.assertEqual(counts["tests"], ("0", str(len(expected)), "0", "1"))

    def test_unittest_live_failure_uses_the_last_inline_legacy_header(self):
        for tail, expected in ((b"FAIL\n", "test_b (m.B)"),
                               (b"waiting\nERROR\n", "test_b (m.B)"),
                               (b"test_c (m.C) ... FAIL\n", "test_c (m.C)")):
            with self.subTest(tail=tail):
                stream = b"PROGON-FILE tests\ntest_a (m.A) ... test_b (m.B) ... " + tail + b"PROGON-EXIT 124\n"

                counts, failures = self.filter(stream, "unittest")

                self.assertEqual(counts["tests"], ("0", "1", "0", "1"))
                self.assertEqual(failures, ["tests\t" + expected])

    def test_unittest_live_keeps_bare_failure_after_legacy_shaped_output(self):
        stream = (b"PROGON-FILE tests\ntest_a (m.A.test_a) ... \n"
                  b"worker (pool.main) ... helper (pool.aux)\nFAIL\n")
        for marker, done in ((b"", "0"), (b"PROGON-EXIT 137\n", "1"), (b"PROGON-EXIT 124\n", "1")):
            with self.subTest(marker=marker):
                counts, failures = self.filter(stream + marker, "unittest")

                self.assertEqual(counts["tests"], ("0", "1", "0", done))
                self.assertEqual(failures, ["tests\ttest_a (m.A.test_a)"])

    def test_unittest_ellipsis_output_preserves_the_live_failure_name(self):
        for output, following, expected_name, passed in (
                ("Connecting ... ", "FAIL\n", "test_a (m.C.test_a)", "0"),
                ("Loading (config.yaml) ... done", "FAIL\n", "test_a (m.C.test_a)", "0"),
                ("123 (m.C.test_b) ... retrying", "FAIL\n", "test_a (m.C.test_a)", "0"),
                ("Connecting ... ", "test_b (m.C) ... started\nFAIL\n", "test_b (m.C)", "0"),
                ("Connecting ... ", "test_b (m.C.test_b) ... started\nFAIL\n", "test_b (m.C.test_b)", "0"),
                ("Connecting ... ", "test_b (m.C.test_b)\nDocstring ... started\nFAIL\n", "test_b (m.C.test_b)", "0"),
                ("Connecting ... ", "FAIL\ntest_b (m.C.test_b) ... ok\n", "test_a (m.C.test_a)", "1")):
            with self.subTest(output=output, following=following):
                stream = (f"PROGON-FILE tests\ntest_a (m.C.test_a) ... \nworker (ready)\n"
                          f"{output}\n{following}PROGON-EXIT 1\n")

                counts, failures = self.filter(stream.encode(), "unittest")

                self.assertEqual(counts["tests"], (passed, "1", "0", "1"))
                self.assertEqual(failures, ["tests\t" + expected_name])

    def test_pytest_stream(self):
        counts, failures = self.run_filter("pytest")
        self.assertEqual(counts, {"pt/test_sample.py": ("2", "1", "1", "0")})
        self.assertEqual(failures, ["pt/test_sample.py\ttest_fails"])

    def test_pytest_ids_with_spaces_brackets_and_status_words(self):
        # tests/samples/python-pytest-ids: one stream per console_output_style, and -vv, which wraps a long reason and
        # shows ` <- pt/shared.py` after an inherited test; the sample's own `==== ... ====` header comes before the
        # tests
        for name in ("pytest-ids", "pytest-ids-count", "pytest-ids-times", "pytest-ids-classic", "pytest-ids-vv",
                     "pytest-ids-color"):  # --color=yes
            with self.subTest(name):
                counts, failures = self.run_filter(name)
                # the run's report counts the same: 8 passed (an xpass among them), 8 failed (a test that passed and
                # then failed in its teardown among them, once), 4 skipped (an xfail among them)
                self.assertEqual(counts, {"pt/test_ids.py": ("8", "8", "4", "0")})
                self.assertEqual(failures, ["pt/test_ids.py\t" + n for n in (
                    "test_ipv6[fe80::1 2001:db8::5]", "test_ipv6[::1 127.0.0.1]", "test_block[[Section]\\nOther = 2]",
                    "test_words[was PASSED before]", "test_says", "test_with_broken_fixture[a b]",
                    "test_teardown_fails[c d]", "TestInherited::test_shared")])

    def test_pytest_xdist_stream(self):
        # pytest-xdist writes the status before the id, in the order the workers finish; -vv adds ` <- pt/shared.py`
        for name in ("pytest-ids-xdist", "pytest-ids-xdist-vv", "pytest-ids-color-xdist"):
            with self.subTest(name):
                counts, failures = self.run_filter(name)
                self.assertEqual(counts, {"pt/test_ids.py": ("8", "8", "4", "0")})
                self.assertEqual(sorted(failures), sorted("pt/test_ids.py\t" + n for n in (
                    "test_ipv6[fe80::1 2001:db8::5]", "test_ipv6[::1 127.0.0.1]", "test_says",
                    "test_block[[Section]\\nOther = 2]", "test_words[was PASSED before]",
                    "test_with_broken_fixture[a b]", "TestInherited::test_shared", "test_teardown_fails[c d]")))

    def test_a_test_with_a_line_for_its_body_and_another_for_its_teardown(self):
        # tests/samples/python-pytest-live/pt/test_outcomes.py, serial and on two xdist workers that each run every test
        failed = ["test_passes_then_breaks", "test_skips_then_breaks", "test_fails_then_skips",
                  "test_fails_then_breaks", "test_fails_then_breaks", "test_setup_and_teardown_break"]
        for name, times in (("pytest-outcomes", 1), ("pytest-outcomes-each", 2)):
            with self.subTest(name):
                counts, failures = self.run_filter(name)
                self.assertEqual(counts, {"pt/test_outcomes.py": tuple(str(n * times) for n in (1, 6, 3)) + ("0",)})
                self.assertEqual(sorted(failures), sorted("pt/test_outcomes.py\t" + n for n in failed * times))
                _, overall = model.totals(PythonAdapter().collect(FIXTURES / name, {"mode": "pytest"}, {})[0])
                self.assertEqual([overall[k] for k in ("passed", "failed", "skipped")], [n * times for n in (1, 6, 3)])

    def test_a_bracket_before_a_status_word_that_is_not_the_tests_status(self):
        # tests/samples/python-pytest-live/pt/test_boundary.py: in a parameter, a wrapped reason (-vv), the path of an
        # inherited test's file (-vv) and the short summary
        for name in ("pytest-boundary", "pytest-boundary-vv", "pytest-boundary-xdist-vv"):
            with self.subTest(name):
                counts, failures = self.run_filter(name)
                self.assertEqual(counts, {"pt/test_boundary.py": ("3", "4", "2", "0")})
                self.assertEqual(sorted(failures), sorted("pt/test_boundary.py\t" + n for n in (
                    "test_unpaired[c] d]", "TestInherited::test_shared", "TestInherited::test_shared_param[c <- d]",
                    "test_says")))

    def test_brackets_that_do_not_pair_next_to_a_reason(self):
        for line, expected in (
                # the progress ends the line, so this is no reason that goes on in the next one
                ("t.py::test_x[a] SKIPPED (b] FAILED      [ 50%]", (("0", "1", "0", "0"), ["test_x[a] SKIPPED (b]"])),
                ("t.py::test_x[a] SKIPPED (needs [b] FAILED", (("0", "0", "1", "0"), [])),
                ("t.py::test_x[a] <- b] FAILED      [ 50%]", (("0", "1", "0", "0"), ["test_x[a] <- b]"])),
                ("t.py::test_x[a] b] FAILED", (("0", "1", "0", "0"), ["test_x[a] b]"]))):
            with self.subTest(line):
                counts, failures = self.filter(line.encode() + b"\n", "pytest")
                self.assertEqual((counts, failures), ({"t.py": expected[0]}, ["t.py\t" + n for n in expected[1]]))

    def test_an_arrow_in_the_parameter_of_an_inherited_test_is_not_its_origin(self):
        # -vv; read as the origin's, the second test would be the first one's teardown
        for lines in (("t.py::T::test_x[a] <- pt/shared.py PASSED [ 50%]",
                       "t.py::T::test_x[a] <- b] <- pt/shared.py ERROR [100%]"),
                      ("[gw0] [ 50%] PASSED t.py::T::test_x[a] <- pt/shared.py ",
                       "[gw0] [100%] ERROR t.py::T::test_x[a] <- b] <- pt/shared.py ")):
            with self.subTest(lines[0]):
                counts, failures = self.filter("".join(l + "\n" for l in lines).encode(), "pytest")
                self.assertEqual(counts, {"t.py": ("1", "1", "0", "0")})
                self.assertEqual(failures, ["t.py\tT::test_x[a] <- b]"])

    def test_a_pytest_id_that_ends_like_a_unittest_line(self):
        counts, failures = self.run_filter("pytest-dots")
        self.assertEqual(counts, {"pt/test_dots.py": ("1", "1", "0", "0")})
        self.assertEqual(failures, ["pt/test_dots.py\ttest_dots[c ... ok]"])

    def test_each_mode_reads_its_own_runners_lines_and_the_tests_do_not_see_which(self):
        # the generated test stage with a stand-in for python that prints one line both runners' patterns fit
        line = "t.py::test_x[a ... skipped b] PASSED [100%]"
        for mode, expected in (("pytest", {"t.py": ["1", "0", "0"]}), ("unittest-discover", {"tests": ["0", "0", "1"]}),
                               ("unittest-files", {"a_test.py": ["0", "0", "1"]})):
            with self.subTest(mode=mode):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root)
                (root / "python").write_text("#!/bin/sh\nprintf '%%s' \"${PROGON_PYTHON_MODE-unset}\" > %s/seen\n"
                                             "echo '%s'\n" % (root, line))
                (root / "python").chmod(0o755)
                (root / "a_test.py").write_text("")
                profile = PytestExitTest.Profile()
                profile.options = {"mode": mode, "python": str(root / "python"), "args": [], "timeout_plugin": False,
                                   "start": "tests" if mode == "unittest-discover" else ".", "pattern": "*_test.py"}
                ctx = test_context(profile, "python", Paths(repo=str(root), results=str(root / "results"),
                                                            scratch=str(root / "W")))
                progon = root / "results" / "progon"
                progon.mkdir(parents=True)
                (root / "W").mkdir()
                paths = ["a_test.py"] if mode == "unittest-files" else []
                script = "\n".join(["set -u", "P=%s" % progon, "W=%s" % (root / "W"), "cd %s" % root]
                                   + _progress_function(PythonAdapter())
                                   + [PythonAdapter().test_fragment(profile, {"paths": paths, "keyword": None}, ctx)])
                env = {k: v for k, v in os.environ.items() if k != "PROGON_PYTHON_MODE"}
                subprocess.run(["sh", "-c", script], capture_output=True, check=True, env=env)
                rows = [l.split("\t") for l in (progon / "counts.tsv").read_text().splitlines()]
                self.assertEqual({r[0]: r[1:4] for r in rows}, expected)
                self.assertEqual((root / "seen").read_text(), "unset")


class DiffMessageTest(unittest.TestCase):
    """A failure's message starts with the line of the exception it ends with, whatever follows that line. Real
    output of tests/samples/python-diff in unittest's modes (discover; files; discover with -b, which puts the
    captured output under the traceback; files with an argument unittest refuses); each test is written to fail with a
    value of its own on that line: a diff below it (tuple, string, list), a message that embeds another traceback
    (`traceback.format_exc()`, of one exception and of a chain), a chained exception (`raise ... from`), a chain
    printed to stdout before the failure, an exception group, a module unittest leaves out of its tracebacks (no
    frame, also in a chain), modules that cannot be imported (one prints first)."""

    FIRST_LINES = {  # test: (exception type, a value the test itself puts on the line, its place)
        "DiffTest.test_tuple": ("AssertionError", "e2e-pair", ("tests/diff_test.py", 7)),
        "DiffTest.test_string": ("AssertionError", "second lime", ("tests/diff_test.py", 10)),
        "DiffTest.test_list": ("AssertionError", "[1, 2, 4]", ("tests/diff_test.py", 13)),
        "DiffTest.test_plain": ("AssertionError", "one is not above two", ("tests/diff_test.py", 16)),
        "DiffTest.test_error": ("KeyError", "missing", ("tests/diff_test.py", 19)),
        "DiffTest.test_nested": ("AssertionError", "e2e-outer", ("tests/diff_test.py", 29)),
        "DiffTest.test_chained": ("AssertionError", "e2e-effect", ("tests/diff_test.py", 35)),
        "DiffTest.test_group": ("ExceptionGroup", "e2e-group", ("tests/diff_test.py", 38)),
        "DiffTest.test_nested_chain": ("AssertionError", "e2e-outer-chain", ("tests/diff_test.py", 48)),
        "DiffTest.test_printed_chain": ("AssertionError", "e2e-after-print", ("tests/diff_test.py", 59)),
        "FramelessTest.test_frameless": ("AssertionError", "e2e-frameless", (None, None)),
        "FramelessTest.test_frameless_chain": ("AssertionError", "e2e-last", (None, None)),
        "DiffTest.test_cause_with_traceback": ("AssertionError", "e2e-outer-after-cause", ("tests/diff_test.py", 69)),
        "FramelessTest.test_frameless_group": ("ExceptionGroup", "e2e-frameless-group", (None, None)),
    }
    IMPORTS = {  # the modules that cannot be imported, as each mode reports them: (name, first line, place)
        True: [("_FailedTest.broken_import_test", "ImportError: Failed to import test module: broken_import_test",
                (None, None)),
               ("_FailedTest.print_then_broken_test",
                "ImportError: Failed to import test module: print_then_broken_test", (None, None))],
        False: [("(file)", "ModuleNotFoundError: No module named 'e2e_no_such_module'",
                 ("tests/broken_import_test.py", 2)),
                ("(file)", "ModuleNotFoundError: No module named 'e2e_missing_after_print'",
                 ("tests/print_then_broken_test.py", 3))],
    }
    MODES = (("diff-discover", True), ("diff-files", False), ("diff-buffered", True))

    def failed(self, name, discover, facts=True):
        """The failures as the adapter reads them: with the facts progon's unittest runner recorded, or (facts=False)
        from the report's text alone, as for a file that runs its tests with a runner of its own."""
        tests = parse_stream((FIXTURES / name / "stream.log").read_text(), by_module=discover,
                             facts=read_facts(FIXTURES / name / FACTS_FILE) if facts else None)
        return [t for t in tests if t["status"] == model.FAILED]

    def test_the_first_line_is_the_exception_in_every_mode(self):
        for mode, discover in self.MODES:
            failed = self.failed(mode, discover)
            by_name = {t["name"]: t for t in failed if t["name"] != "(file)"}
            for test, (kind, value, place) in self.FIRST_LINES.items():
                with self.subTest(mode=mode, test=test):
                    self.assertIn(test, by_name)
                    first = by_name[test]["message"].splitlines()[0]
                    self.assertTrue(first.startswith(kind + ":"), first)
                    self.assertIn(value, first)
                    self.assertEqual((by_name[test].get("filePath"), by_name[test].get("line")), place)
            for name, line, place in self.IMPORTS[discover]:
                with self.subTest(mode=mode, test=line):
                    found = [t for t in failed if t["name"] == name and t["message"].splitlines()[0] == line]
                    self.assertEqual(len(found), 1, [t["message"].splitlines()[0] for t in failed if t["name"] == name])
                    self.assertEqual((found[0].get("filePath"), found[0].get("line")), place)

    def test_what_follows_the_exception_line_stays_in_the_message(self):
        failed = {t["name"]: t["message"] for t in self.failed("diff-discover", True)}
        cases = {
            "the diff": ("DiffTest.test_tuple", "+ ('e2e-pair', 5)"),
            "an embedded traceback": ("DiffTest.test_nested", "e2e-inner"),
            "an embedded chain": ("DiffTest.test_nested_chain", "e2e-wrapped"),
            "a group's member": ("DiffTest.test_group", "e2e-member"),
            "an import's cause": ("_FailedTest.broken_import_test", "e2e_no_such_module"),
        }
        for case, (test, value) in cases.items():
            with self.subTest(case):
                self.assertIn(value, failed[test])
        with self.subTest("a chain's cause is not the failure's message"):
            self.assertNotIn("e2e-cause", failed["DiffTest.test_chained"])

    def test_output_captured_under_the_traceback_stays_below_its_exception(self):
        failed = {t["name"]: t for t in self.failed("diff-buffered", True)}
        self.assertTrue(failed["DiffTest.test_printed_chain"]["message"].startswith("AssertionError:"))
        self.assertIn("e2e-printed", failed["DiffTest.test_printed_chain"]["message"])  # below the exception line
        self.assertIn("e2e-printed", failed["DiffTest.test_printed_chain"]["trace"])  # the whole report, as printed

    def test_from_the_text_alone_where_the_runner_is_not_progons(self):
        failed = {t["name"]: t for t in self.failed("diff-discover", True, facts=False)}
        for test in ("DiffTest.test_tuple", "DiffTest.test_nested_chain", "DiffTest.test_chained",
                     "FramelessTest.test_frameless_chain", "FramelessTest.test_frameless_group"):
            kind, value, place = self.FIRST_LINES[test]
            with self.subTest(test=test):
                first = failed[test]["message"].splitlines()[0]
                self.assertTrue(first.startswith(kind + ":") and value in first, first)
                self.assertEqual((failed[test].get("filePath"), failed[test].get("line")), place)
        with self.subTest("a cause whose message holds a traceback: the documented reading, nothing lost"):
            # the text cannot tell the cause's embedded traceback from the chain: the cause is read, and the
            # failure's own exception line stays in the message (client/docs/adapters.md)
            message = failed["DiffTest.test_cause_with_traceback"]["message"]
            self.assertTrue(message.startswith("RuntimeError: e2e-cause-text"), message.splitlines()[0])
            self.assertIn("AssertionError: e2e-outer-after-cause", message)

    def test_a_file_unittest_refuses_to_run_says_why_first(self):
        failed = {t["suite"][0]: t for t in self.failed("diff-badarg", False)}
        for file in ("tests/diff_test.py", "tests/frameless_test.py"):
            with self.subTest(file=file):
                first = failed[file]["message"].splitlines()[0]
                self.assertIn("--e2e-no-such-option", first)
                self.assertIsNone(failed[file].get("filePath"))


class UnittestRunnerTest(unittest.TestCase):
    """progon's unittest runner (adapters/python_unittest_runner.py), run as the runner runs it, on small projects of
    its own: its facts never change the run, and each is the failing test's own."""

    RUNNER = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "python_unittest_runner.py"

    def project(self, files):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        return root

    def run_runner(self, root, args, facts, cwd=None, file=""):
        import os
        env = dict(os.environ, PROGON_UNITTEST_FACTS=str(facts), PROGON_UNITTEST_FILE=file)
        return subprocess.run([sys.executable, str(self.RUNNER)] + args, cwd=str(cwd or root), env=env,
                              capture_output=True, text=True)

    def test_discover_interruption_after_complete_records_keeps_outcomes(self):
        root = self.project({"test_example.py": (
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        pass\n"
        )})
        run = self.run_runner(root, ["discover", "-v"], root / FACTS_FILE)
        self.assertEqual(run.returncode, 0)
        # A runner can stop after unittest finished but before writing an ordinary exit marker.
        for marker, scope in (("", None), ("PROGON-EXIT 124\n", "suite")):
            with self.subTest(marker=marker):
                (root / "stream.log").write_text(f"PROGON-FILE .\n{run.stderr}\n{marker}")

                passed, *diagnostics = PythonAdapter().collect(root, {"mode": "unittest-discover"}, {})[0]

                self.assertEqual((passed["status"], passed["extra"]["key"]),
                                 (model.PASSED, "test_example.Example.test_ok"))
                self.assertEqual([(t["status"], t["rawStatus"]) for t in diagnostics],
                                 [(model.FAILED, "timeout")] if scope else [])
                if scope:
                    self.assertEqual(diagnostics[0]["extra"]["timeoutScope"], scope)
                    self.assertNotIn("lastActiveTest", diagnostics[0]["extra"])

    def test_repeated_file_blocks_use_their_own_records_and_exit(self):
        name = "example_test.py"
        root = self.project({name: (
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_fail(self):\n"
            "        self.fail('first process')\n"
            "    def test_pass(self):\n"
            "        pass\n"
            "    @unittest.skip('offline')\n"
            "    def test_skip(self):\n"
            "        pass\n"
            "if __name__ == '__main__':\n"
            "    unittest.main()\n"
        )})
        facts = root / FACTS_FILE
        blocks = []
        for case, runner_exit, block_exit, tail in (
                ("test_fail", 1, 1, ""), ("test_pass", 0, 7, "shutdown failed\n"),
                ("test_skip", 0, 0, "")):
            run = self.run_runner(root, ["--file", name, "Example." + case, "-v"], facts, file=name)
            self.assertEqual(run.returncode, runner_exit)
            # The marker for the second process reflects a failure outside the finished unittest run.
            blocks.append(f"PROGON-FILE {name}\n{run.stderr}\n{tail}PROGON-EXIT {block_exit}\n")
        (root / "stream.log").write_text("".join(blocks))

        tests, _, _ = PythonAdapter().collect(root, {"mode": "unittest-files"}, {})
        failed, passed, aborted, skipped, empty = tests

        self.assertEqual([(t["extra"]["key"], t["status"]) for t in (failed, passed, skipped)], [
            ("__main__.Example.test_fail", model.FAILED),
            ("__main__.Example.test_pass", model.PASSED),
            ("__main__.Example.test_skip", model.SKIPPED),
        ])
        self.assertEqual((aborted["suite"], aborted["status"], aborted["rawStatus"]),
                         ([name], model.FAILED, "file-failed"))
        self.assertEqual(aborted["extra"]["output"].splitlines()[-1], "shutdown failed")
        self.assertEqual((empty["suite"], empty["status"], empty["rawStatus"]),
                         ([name], model.SKIPPED, "no-tests"))

    AGGREGATE = (
        "import unittest\n"
        "class Aggregate(Exception):\n"
        "    exceptions = 3  # a count, not a group's members\n"
        "class T(unittest.TestCase):\n"
        "    def test_a_raises(self):\n"
        "        raise Aggregate('e2e-aggregate')\n"
        "    def test_b_runs(self):\n"
        "        self.assertEqual(1, 2, 'e2e-second')\n")

    def test_a_fact_that_cannot_be_written_or_made_does_not_change_the_run(self):
        root = self.project({"agg_test.py": self.AGGREGATE})
        plain = subprocess.run([sys.executable, "-m", "unittest", "discover", "-p", "*_test.py", "-v"], cwd=str(root),
                               capture_output=True, text=True)
        for case, facts in (("unwritable", root), ("written", root / "facts.jsonl")):
            with self.subTest(case):
                run = self.run_runner(root, ["discover", "-p", "*_test.py", "-v"], facts)
                self.assertEqual(run.returncode, plain.returncode)
                for marker in ("Ran 2 tests", "ERROR: test_a_raises", "FAIL: test_b_runs", "FAILED (failures=1, errors=1)"):
                    self.assertIn(marker, run.stderr)
        facts = [json.loads(line) for line in (root / "facts.jsonl").read_text().splitlines()]
        facts = [f for f in facts if f["kind"] == "outcome" and f["outcome"] in ("fail", "error")]
        self.assertEqual([f["text"].rstrip("\n").splitlines()[-1] for f in facts],
                         ["agg_test.Aggregate: e2e-aggregate", "AssertionError: 1 != 2 : e2e-second"])

    def test_each_fact_is_its_tests_and_its_frames_absolute(self):
        same = ("import unittest\n"
                "class TestAPI(unittest.TestCase):\n"
                "    def test_create(self):\n"
                "        \"\"\"A docstring, on the report's next line.\"\"\"\n"
                "        self.fail('e2e-%s')\n"
                "    def test_values(self):\n"
                "        for value in (1, 2):\n"
                "            with self.subTest(value=value):\n"
                "                self.assertEqual(value, 0, 'e2e-%s-%%d' %% value)\n")
        root = self.project({"src/tests/one_test.py": same % ("one", "one"), "src/tests/two_test.py": same % ("two", "two")})
        facts = root / "facts.jsonl"
        run = self.run_runner(root, ["discover", "-s", "tests", "-p", "*_test.py", "-v"], facts, cwd=root / "src")
        self.assertEqual(run.returncode, 1, run.stderr)
        stream = "PROGON-FILE tests\n" + run.stderr + "\nPROGON-EXIT 1\n"
        tests = parse_stream(stream, by_module=True, facts=read_facts(facts))
        failed = {(t["suite"][0], t["name"]): t["message"].splitlines()[0] for t in tests if t["status"] == model.FAILED}
        for module in ("one", "two"):
            with self.subTest(module=module):
                self.assertIn("e2e-%s" % module, failed[("%s_test" % module, "TestAPI.test_create")])
                for value in (1, 2):
                    self.assertIn("e2e-%s-%d" % (module, value),
                                  failed[("%s_test" % module, "TestAPI.test_values (value=%d)" % value)])
        for fact in map(json.loads, facts.read_text().splitlines()):
            if fact["kind"] != "outcome" or fact["outcome"] not in ("fail", "error"):
                continue
            with self.subTest(fact=fact["id"]):
                self.assertTrue(all(Path(frame[0]).is_absolute() for frame in fact["frames"]), fact["frames"])
                self.assertTrue(any(frame[0] == str(root / "src" / "tests" / fact["id"].split(".")[0]) + ".py"
                                    for frame in fact["frames"]), fact["frames"])

    def test_a_spawned_child_runs_its_target_and_not_the_tests_again(self):
        # multiprocessing's "spawn" imports the main module again by its path: the runner must run nothing then
        spawn = ("import multiprocessing, os, unittest\n"
                 "def mark(path):\n"
                 "    open(path, 'w').write('ran')\n"
                 "class T(unittest.TestCase):\n"
                 "    def test_child(self):\n"
                 "        path = os.path.abspath('child.mark')\n"
                 "        child = multiprocessing.get_context('spawn').Process(target=mark, args=(path,))\n"
                 "        child.start()\n"
                 "        child.join(60)\n"
                 "        self.assertEqual(child.exitcode, 0)\n"
                 "        self.assertEqual(open(path).read(), 'ran')\n")
        for case, args in (("discover", ["discover", "-p", "*_test.py", "-v"]),
                           ("names", ["sp_test.T.test_child", "-v"])):
            with self.subTest(case):
                root = self.project({"sp_test.py": spawn})
                facts = root / "facts.jsonl"
                run = self.run_runner(root, args, facts)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stderr.count("Ran 1 test"), 1, run.stderr)
                records = [json.loads(line) for line in facts.read_text().splitlines()]
                self.assertEqual([r["kind"] for r in records], ["start", "outcome", "done"])
                self.assertEqual(records[1]["outcome"], "pass")

    def test_each_outcome_is_recorded_and_a_run_says_how_many(self):
        root = self.project({"o_test.py": (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        pass\n"
            "    @unittest.skip('e2e-why')\n"
            "    def test_skip(self):\n"
            "        pass\n"
            "    @unittest.expectedFailure\n"
            "    def test_xfail(self):\n"
            "        self.fail()\n"
            "    @unittest.expectedFailure\n"
            "    def test_xpass(self):\n"
            "        pass\n"
            "    def test_error(self):\n"
            "        raise KeyError('e2e')\n"
            "    def test_subs(self):\n"
            "        for i in (1, 2):\n"
            "            with self.subTest(i=i):\n"
            "                self.assertEqual(i, 1)\n")})
        facts = root / "facts.jsonl"
        run = self.run_runner(root, ["discover", "-p", "*_test.py", "-v"], facts)
        self.assertEqual(run.returncode, 1, run.stderr)
        records = [json.loads(line) for line in facts.read_text().splitlines()]
        outcomes = sorted((r["id"], r["outcome"], r["parent"], r["reason"]) for r in records if r["kind"] == "outcome")
        self.assertEqual(outcomes, [
            ("o_test.T.test_error", "error", None, None), ("o_test.T.test_ok", "pass", None, None),
            ("o_test.T.test_skip", "skip", None, "e2e-why"), ("o_test.T.test_subs (i=2)", "fail", "o_test.T.test_subs", None),
            ("o_test.T.test_xfail", "xfail", None, None), ("o_test.T.test_xpass", "xpass", None, None)])
        done = [r for r in records if r["kind"] == "done"]
        self.assertEqual([(d["records"], d["testsRun"]) for d in done], [(6, 6)])
        stream = "PROGON-FILE .\n" + run.stderr + "\nPROGON-EXIT 1\n"
        tests = {t["name"]: t for t in parse_stream(stream, by_module=True, facts=read_facts(facts))}
        self.assertEqual({n: (t["status"], t["rawStatus"]) for n, t in tests.items()}, {
            "T.test_ok": (model.PASSED, "ok"), "T.test_skip": (model.SKIPPED, "skipped"),
            "T.test_xfail": (model.PASSED, "expected"), "T.test_xpass": (model.FAILED, "unexpected"),
            "T.test_error": (model.FAILED, "ERROR"), "T.test_subs (i=2)": (model.FAILED, "FAIL")})
        self.assertEqual(tests["T.test_subs (i=2)"]["extra"], {"subtestOf": "T.test_subs", "key": "o_test.T.test_subs"})
        self.assertEqual(tests["T.test_skip"]["message"], "e2e-why")
        self.assertEqual(tests["T.test_xpass"]["message"], "unexpected success")
        self.assertIn("KeyError: 'e2e'", tests["T.test_error"]["message"])

        # Older streams can lack outcome records. They still distinguish expected failures and unexpected passes.
        from_text = {t["name"]: t for t in parse_stream(stream, by_module=True)}
        self.assertEqual((from_text["T.test_xfail"]["status"], from_text["T.test_xfail"]["rawStatus"]),
                         (model.PASSED, "expected"))
        self.assertEqual((from_text["T.test_xpass"]["status"], from_text["T.test_xpass"]["rawStatus"]),
                         (model.FAILED, "unexpected"))
        self.assertTrue((from_text["T.test_xpass"].get("message") or "").strip())

    # tests that see any call unittest itself would not make: an id() that sets a flag a later test reads, an
    # exception whose __str__ counts its calls (and fails the first), a subtest parameter whose repr counts its calls
    TOUCHY = (
        "import unittest\n"
        "class Count(Exception):\n"
        "    calls = 0\n"
        "    def __str__(self):\n"
        "        Count.calls += 1\n"
        "        return 'e2e-str-%d' % Count.calls\n"
        "class First(Exception):\n"
        "    calls = 0\n"
        "    def __str__(self):\n"
        "        First.calls += 1\n"
        "        if First.calls == 1:\n"
        "            raise RuntimeError('first-str')\n"
        "        return 'second-str'\n"
        "class Seen:\n"
        "    calls = 0\n"
        "    def __repr__(self):\n"
        "        Seen.calls += 1\n"
        "        return 'seen%d' % Seen.calls\n"
        "class A(unittest.TestCase):\n"
        "    flag = False\n"
        "    def id(self):\n"
        "        A.flag = True\n"
        "        return super().id()\n"
        "    def test_a(self):\n"
        "        pass\n"
        "    def test_b(self):\n"
        "        self.assertFalse(A.flag, 'e2e-id-called')\n"
        "    def test_count(self):\n"
        "        raise Count()\n"
        "    def test_first(self):\n"
        "        raise First()\n"
        "    def test_repr(self):\n"
        "        with self.subTest(v=Seen()):\n"
        "            self.fail('e2e-sub')\n"
        "        self.assertEqual(Seen.calls, -1, 'calls %d' % Seen.calls)\n"
        "    @unittest.skip('why')\n"
        "    def test_skip(self):\n"
        "        pass\n"
        "    @unittest.expectedFailure\n"
        "    def test_xfail(self):\n"
        "        self.fail('e2e-xfail')\n"
        "class B(unittest.TestCase):\n"
        "    @classmethod\n"
        "    def setUpClass(cls):\n"
        "        raise ValueError('e2e-class')\n"
        "    def test_never(self):\n"
        "        pass\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n")

    @staticmethod
    def same_text(text):
        return re.sub(r"^Ran (\d+) tests? in [0-9.]+s$", r"Ran \1 tests", text, flags=re.MULTILINE)

    def test_the_runner_changes_nothing_of_the_run(self):
        import os
        root = self.project({"touchy_test.py": self.TOUCHY})
        facts = root / "facts.jsonl"
        for mode, plain, ours in (
                ("discover", [sys.executable, "-m", "unittest", "discover", "-p", "*_test.py", "-v"],
                 ["discover", "-p", "*_test.py", "-v"]),
                ("files", [sys.executable, "touchy_test.py", "-v"], ["--file", "touchy_test.py", "-v"])):
            with self.subTest(mode=mode):
                alone = subprocess.run(plain, cwd=str(root), capture_output=True, text=True,
                                       env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
                run = self.run_runner(root, ours, facts, file="touchy_test.py" if mode == "files" else "")
                self.assertEqual(run.returncode, alone.returncode)
                self.assertEqual(self.same_text(run.stderr), self.same_text(alone.stderr))
                self.assertEqual(run.stdout, alone.stdout)
                self.assertIn("e2e-str-1", alone.stderr)  # the tests saw their calls as unittest makes them
                self.assertNotIn("e2e-id-called", alone.stderr)

    def recorded(self, files, args, mode="discover"):
        root = self.project(files)
        facts = root / "facts.jsonl"
        name = next(iter(files))
        run = self.run_runner(root, args, facts, file=name if mode == "files" else "")
        stream = ("PROGON-FILE %s\n" % ("." if mode == "discover" else name)) + run.stderr + \
                 "\nPROGON-EXIT %d\n" % run.returncode
        return parse_stream(stream, by_module=mode == "discover", facts=read_facts(facts))

    def test_a_test_whose_own_attribute_is_named_test_case_is_no_subtest(self):
        source = ("import unittest\n"
                  "class C(unittest.TestCase):\n"
                  "    def test_real(self):\n"
                  "        self.test_case = C('test_other')\n"
                  "        self.fail('e2e-real')\n"
                  "    def test_other(self):\n"
                  "        pass\n")
        tests = self.recorded({"tc_test.py": source}, ["discover", "-p", "*_test.py", "-v"])
        real = next(t for t in tests if t["status"] == model.FAILED)
        self.assertEqual(real["name"], "C.test_real")
        self.assertNotIn("subtestOf", real.get("extra") or {})

    def test_a_run_unittest_reported_without_records_leaves_the_block_to_the_text(self):
        # a file runs its own TextTestRunner with a result class of its own first, then unittest's: the first run's
        # failure has no record, so the block's records do not answer for it
        source = ("import unittest, sys\n"
                  "class Own(unittest.TextTestResult):\n"
                  "    pass\n"
                  "class First(unittest.TestCase):\n"
                  "    def test_always_fails(self):\n"
                  "        self.fail('e2e-first')\n"
                  "class Second(unittest.TestCase):\n"
                  "    def test_target(self):\n"
                  "        pass\n"
                  "if __name__ == '__main__':\n"
                  "    unittest.TextTestRunner(resultclass=Own, verbosity=2).run(\n"
                  "        unittest.defaultTestLoader.loadTestsFromTestCase(First))\n"
                  "    unittest.main(defaultTest='Second')\n")
        tests = self.recorded({"two_test.py": source}, ["--file", "two_test.py", "-v"], mode="files")
        self.assertIn(("First.test_always_fails", model.FAILED), [(t["name"], t["status"]) for t in tests])

    def compare(self, with_patch, without):
        from progon import baseline
        import types as _types
        adapter = _types.SimpleNamespace(name="python", collect=lambda *a: (without, [], None))
        return baseline.compare(adapter, Path("/nonexistent"), {"options": {}, "selection": {}},
                                {"baseline": {"status": "done"}}, with_patch)

    def plain(self, files, mode):
        """The stream of plain unittest (no runner of progon's: its text alone) over a project, in one mode."""
        import os
        root = self.project(files)
        name = next(iter(files))
        argv = ([sys.executable, "-m", "unittest", "discover", "-p", "*_test.py", "-v"] if mode == "discover"
                else [sys.executable, name, "-v"])
        run = subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                             env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        return parse_stream("PROGON-FILE %s\n%s\nPROGON-EXIT %d\n" % ("." if mode == "discover" else name, run.stderr,
                                                                    run.returncode), by_module=mode == "discover")

    def test_a_docstring_like_a_tests_line_read_from_the_text_cannot_tell(self):
        # with the patch only test_other runs and passes; without it only test_real, whose docstring looks like
        # test_other's line (or "Return (None) on a miss."), fails
        for doc in ("test_other (case_test.C.test_other)", "test_other (__main__.C.test_other)",
                    "Return (None) on a miss."):
            for mode in ("discover", "files"):
                with self.subTest(doc=doc, mode=mode):
                    make = lambda which: ("import unittest\nclass C(unittest.TestCase):\n"
                                          "    def test_real(self):\n        \"\"\"%s\"\"\"\n        self.fail('e2e')\n"
                                          "    def test_other(self):\n        pass\n"
                                          "def load_tests(loader, tests, pattern):\n"
                                          "    return unittest.TestSuite([C('%s')])\n"
                                          "if __name__ == '__main__':\n    unittest.main()\n" % (doc, which))
                    with_patch = self.plain({"case_test.py": make("test_other")}, mode)
                    without = self.plain({"case_test.py": make("test_real")}, mode)
                    result = self.compare(with_patch, without)
                    self.assertFalse(result["holds"], result["line"])
                    self.assertEqual(result["fail_to_pass"], [])

    def test_only_named_text_outcomes_can_confirm_a_baseline(self):
        header = "PROGON-FILE tests\ntest_a (m.C.test_a) ... "
        passed = parse_stream(header + "ok\nRan 1 test in 0.0s\nPROGON-EXIT 0\n", by_module=True)
        for description, lines, matches, undecided in (
                ("named test", header + "FAIL", ["m C.test_a"], False),
                ("indented subtest", header + "\n  test_a (m.C.test_a) (i=1) ... FAIL", ["m C.test_a"], False),
                ("unindented subtest suffix", "PROGON-FILE tests\ntest_a (m.C.test_a) [case] (i=2) ... FAIL",
                 ["m C.test_a"], False),
                ("unindented suffix after the parent opens", header + "\ntest_a (m.C.test_a) (i=1) ... FAIL",
                 ["m C.test_a"], False),
                ("bare result", header + "worker printed\nFAIL", [], True)):
            with self.subTest(description=description):
                failed = parse_stream(lines + "\nRan 1 test in 0.0s\nPROGON-EXIT 1\n",
                                      by_module=True)

                report = self.compare(passed, failed)

                self.assertEqual(report["holds"], bool(matches))
                self.assertEqual(report.get("undecided", False), undecided)
                self.assertEqual(report["fail_to_pass"], matches)

    def test_baseline_matches_a_function_local_class_in_text_and_recorded_results(self):
        source = ("import unittest\n"
                  "def make():\n"
                  "    class Case(unittest.TestCase):\n"
                  "        def test_a(self):\n"
                  "            {body}\n"
                  "    return Case('test_a')\n"
                  "def load_tests(loader, tests, pattern):\n"
                  "    return unittest.TestSuite([make()])\n")
        with_patch = self.recorded({"case_test.py": source.format(body="pass")},
                                   ["discover", "-p", "*_test.py", "-v"])
        for body in ("self.fail('missing patch')",
                     "with self.subTest(value='row.with.dots'):\n                self.fail('missing patch')"):
            with self.subTest(body=body):
                without = self.plain({"case_test.py": source.format(body=body)}, "discover")

                report = self.compare(with_patch, without)

                self.assertTrue(report["holds"], report["line"])
                self.assertEqual(report["fail_to_pass"], ["case_test.make.<locals> Case.test_a"])

    def test_two_tests_of_one_short_name_are_two_in_files_mode(self):
        # load_tests picks left.T.test_same with the patch, right.T.test_same without: one short name, two tests
        source = ("import os, unittest\n"
                  "import left, right\n"
                  "def load_tests(loader, tests, pattern):\n"
                  "    module = right if os.environ.get('E2E_WITHOUT') else left\n"
                  "    return unittest.TestSuite([module.T('test_same')])\n"
                  "if __name__ == '__main__':\n    unittest.main()\n")
        sides = []
        for without in (False, True):
            root = self.project({"case_test.py": source,
                                 "left.py": "import unittest\nclass T(unittest.TestCase):\n    def test_same(self):\n        pass\n",
                                 "right.py": "import unittest\nclass T(unittest.TestCase):\n    def test_same(self):\n"
                                             "        self.fail('e2e-right')\n"})
            import os
            env_before = os.environ.get("E2E_WITHOUT")
            os.environ["E2E_WITHOUT"] = "1" if without else ""
            try:
                facts = root / "facts.jsonl"
                run = self.run_runner(root, ["--file", "case_test.py", "-v"], facts, file="case_test.py")
            finally:
                if env_before is None:
                    os.environ.pop("E2E_WITHOUT", None)
                else:
                    os.environ["E2E_WITHOUT"] = env_before
            sides.append(parse_stream("PROGON-FILE case_test.py\n%s\nPROGON-EXIT %d\n" % (run.stderr, run.returncode),
                                      facts=read_facts(facts)))
        self.assertEqual([t["name"] for t in sides[0] + sides[1]], ["T.test_same", "T.test_same"])
        result = self.compare(sides[0], sides[1])
        self.assertFalse(result["holds"], result["line"])
        self.assertIn("DOES NOT HOLD", result["line"])

    def test_a_fixtures_failure_keeps_its_phase_and_module(self):
        tests = self.recorded({"touchy_test.py": self.TOUCHY}, ["discover", "-p", "*_test.py", "-v"])
        fixture = [t for t in tests if "setUpClass" in t["name"]]
        self.assertEqual([(t["name"], t["suite"][0], t["status"]) for t in fixture],
                         [("setUpClass (touchy_test.B)", "touchy_test", model.FAILED)])

    def test_a_place_is_from_the_snapshots_root_with_a_workdir_too(self):
        # the text read (no "done": the run's records are not whole), the failure's place from its own record
        root = self.project({"facts.jsonl": json.dumps({"kind": "start", "proc": "1.1", "file": "tests/a_test.py"})
                             + "\n" + json.dumps(
            {"kind": "outcome", "proc": "1.1", "run": 1, "file": "tests/a_test.py", "id": "__main__.T.test_x",
             "parent": None, "outcome": "fail", "reason": None,
             "text": "Traceback (most recent call last):\n  File \"tests/a_test.py\", line 9, in test_x\n"
                     "AssertionError: recorded reason\n",
             "frames": [["/work/repo/src/tests/a_test.py", 9]]}) + "\n"})
        stream = ("PROGON-FILE ./tests/a_test.py\ntest_x (__main__.T.test_x) ... FAIL\n\n" + "=" * 70 +
                  "\nFAIL: test_x (__main__.T.test_x)\n" + "-" * 70 + "\nTraceback (most recent call last):\n"
                  '  File "tests/a_test.py", line 9, in test_x\n    self.fail("e2e")\nAssertionError: e2e\n\n'
                  + "-" * 70 + "\nRan 1 test in 0.001s\n\nFAILED (failures=1)\n\nPROGON-EXIT 1\n")
        for outcome, message, path in (("FAIL", "AssertionError: recorded reason", "src/tests/a_test.py"),
                                       ("printed output\nFAIL", "AssertionError: e2e", "tests/a_test.py")):
            with self.subTest(outcome=outcome):
                text = stream.replace(" ... FAIL", " ... " + outcome)
                failed, = parse_stream(text, facts=read_facts(root / "facts.jsonl"))

                self.assertEqual((failed["name"], failed["status"]), ("T.test_x", model.FAILED))
                self.assertEqual((failed["filePath"], failed["line"]), (path, 9))
                self.assertEqual(failed["message"], message)
                self.assertIn('  File "tests/a_test.py", line 9, in test_x', failed["trace"].splitlines())


if __name__ == "__main__":
    unittest.main()
