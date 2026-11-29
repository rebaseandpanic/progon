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
        self.assertEqual(tests[0]["extra"], {"subtestOf": "C.test_x", "key": "m.C.test_x"})  # matched by its full id


class DocstringSubtestTest(unittest.TestCase):
    """Real runs of e2e/projects/python-baseline (--baseline-without fix.patch) in both unittest modes, with the
    records of progon's runner: with the fix every test passes; without it these fail: the subtest [b] of
    PageReview.test_marked_pages and of test_noisy_pages (stderr before it), the subtest [b] of SharedDoc.test_shared_a
    (whose docstring "Reads rows (v2)." test_shared_b, which passes, has too), the subtest [reading ... retry] (item=2)
    of SharedDoc.test_dots, SharedDoc.test_loud (stderr between its docstring line and its result),
    Diagnostics.test_plain (setUpClass prints "refresh (cache.v2)" before it), and the subtests of Labels: a message
    with " ... skipped ", a message over two lines, a parameter with " ... " (all three tests with a docstring)."""

    MODES = (("discover", True, "test_page_review"), ("files", False, "test_page_review.py"))
    FAILED = [("Diagnostics.test_plain", None, 55, "e2e-diag"),
              ("Labels.test_multiline_label [reading\\nretry ... after backoff]", "Labels.test_multiline_label", 70,
               "e2e-multiline"),
              ("Labels.test_param (s='a ... b')", "Labels.test_param", 75, "e2e-param"),
              ("Labels.test_skipped_label [reading ... skipped rows]", "Labels.test_skipped_label", 65,
               "e2e-skiplabel"),
              ("PageReview.test_marked_pages [b]", "PageReview.test_marked_pages", 12, "e2e-sub b"),
              ("PageReview.test_noisy_pages [b]", "PageReview.test_noisy_pages", 19, "e2e-noisy b"),
              ("SharedDoc.test_dots [reading ... retry] (item=2)", "SharedDoc.test_dots", 40, "e2e-dots"),
              ("SharedDoc.test_loud", None, 45, "e2e-loud"),
              ("SharedDoc.test_shared_a [b]", "SharedDoc.test_shared_a", 31, "e2e-shared b")]
    PASSED_WITH = ["Diagnostics.test_other", "Diagnostics.test_plain", "Labels.test_multiline_label",
                   "Labels.test_param", "Labels.test_skipped_label", "PageReview.test_marked_pages",
                   "PageReview.test_noisy_pages", "PageReview.test_plain", "SharedDoc.test_dots",
                   "SharedDoc.test_loud", "SharedDoc.test_shared_a", "SharedDoc.test_shared_b"]

    def side(self, mode, discover, side, facts_text=None):
        directory = FIXTURES / ("subtest-docstring-" + mode) / side
        if facts_text is None:
            facts = read_facts(directory / FACTS_FILE)
        else:
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / FACTS_FILE
                path.write_text(facts_text)
                facts = read_facts(path)
        return parse_stream((directory / "stream.log").read_text(), by_module=discover, facts=facts)

    def facts_lines(self, mode, side):
        return (FIXTURES / ("subtest-docstring-" + mode) / side / FACTS_FILE).read_text().splitlines()

    def test_the_runner_records_name_each_test_and_subtest_by_its_id(self):
        for mode, discover, suite in self.MODES:
            with self.subTest(mode=mode):
                without = self.side(mode, discover, "without")
                failed = sorted((t["name"], (t.get("extra") or {}).get("subtestOf"), t["line"], t["suite"][0])
                                for t in without if t["status"] == model.FAILED)
                self.assertEqual(failed, [(n, of, line, suite) for n, of, line, _ in self.FAILED])
                messages = {t["name"]: t["message"] for t in without if t["status"] == model.FAILED}
                for name, _, _, marker in self.FAILED:
                    self.assertIn(marker, messages[name])
                self.assertFalse([t for t in without if (t.get("extra") or {}).get("unsure")])
                with_patch = self.side(mode, discover, "with")
                self.assertEqual(sorted(t["name"] for t in with_patch), self.PASSED_WITH)
                self.assertEqual({t["status"] for t in with_patch}, {model.PASSED})

    def test_the_baseline_holds_with_the_tests_that_fail_without_the_patch(self):
        for mode, discover, suite in self.MODES:
            with self.subTest(mode=mode):
                result = FailToPassTest.compare(self, self.side(mode, discover, "with"),
                                                self.side(mode, discover, "without"))
                self.assertTrue(result["holds"], result["line"])
                self.assertEqual(result["fail_to_pass"], sorted("%s %s" % (suite, of or name)
                                                                for name, of, _, _ in self.FAILED))
                self.assertEqual(result["without"]["failed"], 9)

    def test_the_place_is_the_recorded_one(self):
        # the records, not the text: a recorded frame elsewhere is the failure's place
        for mode, discover, _ in self.MODES:
            with self.subTest(mode=mode):
                lines = [line.replace('test_page_review.py", 55]', 'pages/review.py", 2]')
                         for line in self.facts_lines(mode, "without")]
                test = next(t for t in self.side(mode, discover, "without", "\n".join(lines) + "\n")
                            if t["name"] == "Diagnostics.test_plain")
                self.assertEqual((test["filePath"], test["line"]), ("pages/review.py", 2))

    def test_without_every_record_the_text_is_read_and_the_baseline_cannot_tell(self):
        for mode, discover, suite in self.MODES:
            for how in ("no records", "no done", "a record lost"):
                with self.subTest(mode=mode, how=how):
                    lines = self.facts_lines(mode, "without")
                    if how == "no records":
                        lines = []
                    elif how == "no done":
                        lines = [line for line in lines if '"kind": "done"' not in line]
                    else:
                        lines = [line for line in lines if "Diagnostics.test_other" not in line]
                    without = self.side(mode, discover, "without", "\n".join(lines) + "\n")
                    unsure = sorted(t["name"] for t in without if (t.get("extra") or {}).get("unsure"))
                    self.assertTrue(unsure)
                    names = {t["name"] for t in without}
                    # a test the text names by its own id is its own, a header-like line before it notwithstanding
                    self.assertIn("Diagnostics.test_other", names)
                    self.assertIn("Diagnostics.test_plain", names)
                    result = FailToPassTest.compare(self, self.side(mode, discover, "with"), without)
                    self.assertFalse(result["holds"])
                    self.assertTrue(result["undecided"])
                    self.assertIn("CANNOT TELL", result["line"])
                    self.assertEqual(result["fail_to_pass"], [])

    def test_failures_without_the_patch_that_no_test_with_it_answers_for_do_not_hold(self):
        result = FailToPassTest.compare(self, [passed("C.test_a")], [failed("C.other")])
        self.assertFalse(result["holds"])
        self.assertEqual(result["fail_to_pass"], [])
        self.assertIn("DOES NOT HOLD", result["line"])
        self.assertIn("tests.m C.other", result["line"])
        # four or more: three named, the count of the others, and where all of them are
        result = FailToPassTest.compare(self, [passed("C.test_a")], [failed("C.x%d" % i) for i in range(5)])
        self.assertIn("tests.m C.x0, tests.m C.x1, tests.m C.x2 and 2 more (all in tests_without)", result["line"])


if __name__ == "__main__":
    unittest.main()
