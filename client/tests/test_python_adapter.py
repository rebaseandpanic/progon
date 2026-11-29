"""Python adapter: real output of tests/samples/python-basic (Python 3.12).

`unit/stream.log` is the unittest-files stream over `pkg/` with a 15 s per-file
timeout; `pytest/junit.xml` and `pytest/stream.log` come from `pytest -v` over
`pt/` (pytest 8.3). Line numbers are those of the sample files.
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.python import FACTS_FILE, PythonAdapter, parse_stream, read_facts
from progon.errors import UsageError
from progon.script import _progress_function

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
        self.assertEqual(lost["status"], model.FAILED)
        self.assertIn("ran 4 tests", lost["message"])

    def test_failing_subtests_are_not_counted_as_lost(self):
        text = ("PROGON-FILE t\ntest_x (m.C.test_x) ... \n  test_x (m.C.test_x) (i=1) ... FAIL\n"
                "\n" + "-" * 70 + "\nRan 1 test in 0.0s\n\nFAILED (failures=1)\n\nPROGON-EXIT 1\n")
        self.assertNotIn("(unparsed tests)", {t["name"] for t in parse_stream(text)})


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
        test = self.tests[("pkg/broken_test.py", "(file)")]
        self.assertEqual(test["message"], "ModuleNotFoundError: No module named 'module_that_does_not_exist'")
        self.assertEqual((test["filePath"], test["line"]), ("pkg/broken_test.py", 3))

    def test_skip_reason_is_the_message(self):
        self.assertEqual(self.tests[("pkg/skipall_test.py", "NeedsDatabaseTest.test_query")]["message"],
                         "SAMPLE_DATABASE_URL is not set")

    def test_file_with_only_skipped_tests_does_not_count_as_passed(self):
        _, overall = model.totals(list(self.tests.values()))
        self.assertEqual((overall["passed"], overall["failed"], overall["skipped"]), (2, 5, 3))

    def test_cut_stream_leaves_the_running_test_incomplete(self):
        tests = parse_stream("PROGON-FILE a_test.py\ntest_x (__main__.T.test_x) ... ok\ntest_y (__main__.T.test_y) ... \n")
        self.assertEqual([(t["name"], t["status"]) for t in tests], [("T.test_x", model.PASSED), ("T.test_y", model.OTHER)])


class DiscoverTest(unittest.TestCase):
    def test_suite_is_the_module_in_discover_mode(self):
        stream = ("PROGON-FILE tests\n"
                  "test_a (tests.test_one.OneTest.test_a) ... ok\n"
                  "test_b (tests.test_two.TwoTest.test_b) ... ok\n\n" + "-" * 70 + "\nRan 2 tests in 0.001s\n\nOK\n"
                  "\nPROGON-EXIT 0\n")
        tests = parse_stream(stream, by_module=True)
        self.assertEqual([(t["suite"][0], t["name"]) for t in tests],
                         [("tests.test_one", "OneTest.test_a"), ("tests.test_two", "TwoTest.test_b")])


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
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(PythonAdapter()) + ["progon_progress"])
        data = (FIXTURES / name / "stream.log").read_bytes()
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        counts = {l.split("\t")[0]: tuple(l.split("\t")[1:]) for l in (directory / "counts.tsv").read_text().splitlines()}
        return counts, (directory / "failures.tsv").read_text().splitlines()

    def test_unittest_stream(self):
        counts, failures = self.run_filter("unit")
        self.assertEqual(counts, {
            "pkg/broken_test.py": ("0", "0", "0", "1"),
            "pkg/calc_test.py": ("1", "3", "1", "1"),
            "pkg/hang_test.py": ("1", "0", "0", "1"),
            "pkg/skipall_test.py": ("0", "0", "1", "1"),
        })
        self.assertEqual(len(failures), 3)

    def test_pytest_stream(self):
        counts, failures = self.run_filter("pytest")
        self.assertEqual(counts, {"pt/test_sample.py": ("2", "1", "1", "0")})
        self.assertEqual(failures, ["pt/test_sample.py\ttest_fails"])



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
        failed = self.failed("diff-badarg", False)
        refused = [t for t in failed if t.get("filePath") is None]
        self.assertEqual(len(refused), 2)  # diff_test.py and frameless_test.py; the two others fail at import
        for test in refused:
            with self.subTest(file=test["suite"]):
                self.assertIn("unrecognized arguments: --e2e-no-such-option", test["message"].splitlines()[0])


if __name__ == "__main__":
    unittest.main()
