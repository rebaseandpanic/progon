"""The baseline comparison: tests green with the patch and red without it."""

import tempfile
import unittest
from pathlib import Path

from progon import baseline, model
from progon.adapters.python import FACTS_FILE, parse_stream, read_facts

FIXTURES = Path(__file__).parent / "fixtures" / "python"


class Adapter:
    name = "python"

    def __init__(self, tests):
        self.tests = tests

    def collect(self, report_dir, options, selection):
        return self.tests, [], None


def passed(name):
    return model.new_test(name, model.PASSED, ["tests.m"], rawStatus="ok")


def failed(name, subtest_of=None):
    return model.new_test(name, model.FAILED, ["tests.m"], rawStatus="FAIL",
                          extra={"subtestOf": subtest_of} if subtest_of else None)


class FailToPassTest(unittest.TestCase):
    def compare(self, with_patch, without_patch):
        with tempfile.TemporaryDirectory() as results:
            return baseline.compare(Adapter(without_patch), Path(results), {"options": {}, "selection": {}},
                                    {"baseline": {"status": "ok"}}, with_patch)

    def test_a_test_that_fails_only_inside_a_subtest_is_fail_to_pass(self):
        result = self.compare(
            [passed("C.test_a"), passed("C.test_b"), passed("C.test_c")],
            [failed("C.test_a"), failed("C.test_b"), failed("C.test_c (products=[1])", "C.test_c"),
             failed("C.test_c (products=[2])", "C.test_c")])
        self.assertTrue(result["holds"])
        self.assertEqual(result["fail_to_pass"], ["tests.m C.test_a", "tests.m C.test_b", "tests.m C.test_c"])

    def test_the_python_stream_marks_subtests_with_their_test(self):
        text = ("PROGON-FILE t\ntest_x (m.C.test_x) ... \n  test_x (m.C.test_x) (i=1) ... FAIL\n"
                "\n" + "-" * 70 + "\nRan 1 test in 0.0s\n\nFAILED (failures=1)\n\nPROGON-EXIT 1\n")
        tests = [t for t in parse_stream(text) if t["name"].startswith("C.test_x")]
        self.assertEqual(tests[0]["extra"], {"subtestOf": "C.test_x"})


class DocstringSubtestTest(unittest.TestCase):
    """Real runs of e2e/projects/python-baseline (--baseline-without fix.patch) in both unittest modes: with the fix
    test_marked_pages, test_noisy_pages and test_plain pass; without it the subtest [b] of the first two fails (both
    have a docstring; test_noisy_pages writes to stderr before its subtest's result)."""

    MODES = (("discover", True, "test_page_review"), ("files", False, "test_page_review.py"))

    def runs(self, mode, discover, facts=True):
        directory = FIXTURES / ("subtest-docstring-" + mode)
        with_patch = parse_stream((directory / "with" / "stream.log").read_text(), by_module=discover)
        without = parse_stream((directory / "without" / "stream.log").read_text(), by_module=discover,
                               facts=read_facts(directory / "without" / FACTS_FILE) if facts else None)
        return with_patch, without

    def test_a_subtest_of_a_test_with_a_docstring_is_named_by_its_test_in_both_modes(self):
        for mode, discover, suite in self.MODES:
            for facts in (True, False):  # the facts progon's runner recorded, or the report's text alone
                with self.subTest(mode=mode, facts=facts):
                    _, without = self.runs(mode, discover, facts)
                    failed = sorted((t["suite"][0], t["name"], t["extra"]["subtestOf"], t["filePath"], t["line"])
                                    for t in without if t["status"] == model.FAILED)
                    self.assertEqual(failed, [
                        (suite, "PageReview.test_marked_pages [b]", "PageReview.test_marked_pages", "test_page_review.py", 12),
                        (suite, "PageReview.test_noisy_pages [b]", "PageReview.test_noisy_pages", "test_page_review.py", 19)])
                    messages = {t["name"]: t["message"] for t in without if t["status"] == model.FAILED}
                    self.assertIn("e2e-sub b", messages["PageReview.test_marked_pages [b]"])
                    self.assertIn("e2e-noisy b", messages["PageReview.test_noisy_pages [b]"])
                    # no test is named by its docstring
                    self.assertFalse([t for t in without if "pages" in t["name"].split(".")[0].lower()])

    def test_the_baseline_holds_with_both_tests_fail_to_pass(self):
        for mode, discover, suite in self.MODES:
            with self.subTest(mode=mode):
                with_patch, without = self.runs(mode, discover)
                result = FailToPassTest.compare(self, with_patch, without)
                self.assertTrue(result["holds"], result["line"])
                self.assertEqual(result["fail_to_pass"], ["%s PageReview.test_marked_pages" % suite,
                                                          "%s PageReview.test_noisy_pages" % suite])
                self.assertEqual(result["without"]["failed"], 2)

    def test_failures_without_the_patch_that_no_test_with_it_answers_for_do_not_hold(self):
        result = FailToPassTest.compare(self, [passed("C.test_a")], [failed("Some docstring line")])
        self.assertFalse(result["holds"])
        self.assertEqual(result["fail_to_pass"], [])
        self.assertIn("DOES NOT HOLD", result["line"])
        self.assertIn("tests.m Some docstring line", result["line"])


if __name__ == "__main__":
    unittest.main()
