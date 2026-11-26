"""The baseline comparison: tests green with the patch and red without it."""

import tempfile
import unittest
from pathlib import Path

from progon import baseline, model
from progon.adapters.python import parse_stream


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


if __name__ == "__main__":
    unittest.main()
