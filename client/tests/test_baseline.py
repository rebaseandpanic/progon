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
    every test passes; without it these fail, all tests with a docstring: the subtest [b] of PageReview.test_marked_pages
    and of test_noisy_pages (stderr before it), the subtest [b] of SharedDoc.test_shared_a (whose docstring "Reads rows
    (v2)." test_shared_b, which passes, has too), the subtest [reading ... retry] (item=2) of SharedDoc.test_dots, and
    SharedDoc.test_loud (stderr between its docstring line and its result)."""

    MODES = (("discover", True, "test_page_review"), ("files", False, "test_page_review.py"))
    FAILED = [("PageReview.test_marked_pages [b]", "PageReview.test_marked_pages", 12, "e2e-sub b"),
              ("PageReview.test_noisy_pages [b]", "PageReview.test_noisy_pages", 19, "e2e-noisy b"),
              ("SharedDoc.test_dots [reading ... retry] (item=2)", "SharedDoc.test_dots", 40, "e2e-dots"),
              ("SharedDoc.test_loud", None, 45, "e2e-loud"),
              ("SharedDoc.test_shared_a [b]", "SharedDoc.test_shared_a", 31, "e2e-shared b")]

    def runs(self, mode, discover, facts=True):
        directory = FIXTURES / ("subtest-docstring-" + mode)
        with_patch = parse_stream((directory / "with" / "stream.log").read_text(), by_module=discover)
        without = parse_stream((directory / "without" / "stream.log").read_text(), by_module=discover,
                               facts=read_facts(directory / "without" / FACTS_FILE) if facts else None)
        return with_patch, without

    def test_each_test_and_subtest_is_named_by_its_id_whatever_its_docstring_holds(self):
        for mode, discover, suite in self.MODES:
            for facts in (True, False):  # the facts progon's runner recorded, or the report's text alone
                with self.subTest(mode=mode, facts=facts):
                    with_patch, without = self.runs(mode, discover, facts)
                    failed = sorted((t["name"], (t.get("extra") or {}).get("subtestOf"), t["line"], t["suite"][0])
                                    for t in without if t["status"] == model.FAILED)
                    self.assertEqual(failed, [(n, of, line, suite) for n, of, line, _ in self.FAILED])
                    messages = {t["name"]: t["message"] for t in without if t["status"] == model.FAILED}
                    for name, _, _, marker in self.FAILED:
                        self.assertIn(marker, messages[name])
                    # with the patch: seven tests, by their ids, the two of one docstring apart
                    self.assertEqual(sorted(t["name"] for t in with_patch), [
                        "PageReview.test_marked_pages", "PageReview.test_noisy_pages", "PageReview.test_plain",
                        "SharedDoc.test_dots", "SharedDoc.test_loud", "SharedDoc.test_shared_a",
                        "SharedDoc.test_shared_b"])

    def test_the_baseline_holds_with_the_tests_that_fail_without_the_patch(self):
        for mode, discover, suite in self.MODES:
            with self.subTest(mode=mode):
                with_patch, without = self.runs(mode, discover)
                result = FailToPassTest.compare(self, with_patch, without)
                self.assertTrue(result["holds"], result["line"])
                self.assertEqual(result["fail_to_pass"], sorted("%s %s" % (suite, of or name)
                                                                for name, of, _, _ in self.FAILED))
                self.assertEqual(result["without"]["failed"], 5)

    def test_failures_without_the_patch_that_no_test_with_it_answers_for_do_not_hold(self):
        result = FailToPassTest.compare(self, [passed("C.test_a")], [failed("Some docstring line")])
        self.assertFalse(result["holds"])
        self.assertEqual(result["fail_to_pass"], [])
        self.assertIn("DOES NOT HOLD", result["line"])
        self.assertIn("tests.m Some docstring line", result["line"])
        # four or more: three named, the count of the others, and where all of them are
        result = FailToPassTest.compare(self, [passed("C.test_a")], [failed("C.x%d" % i) for i in range(5)])
        self.assertIn("tests.m C.x0, tests.m C.x1, tests.m C.x2 and 2 more (all in tests_without)", result["line"])


if __name__ == "__main__":
    unittest.main()
