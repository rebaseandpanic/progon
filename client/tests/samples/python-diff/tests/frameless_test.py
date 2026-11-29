"""A module unittest leaves out of its tracebacks (`__unittest`): its failure has no frame, only its message."""
import unittest

__unittest = True


class FramelessTest(unittest.TestCase):
    def test_frameless(self):
        self.assertEqual("e2e-frameless\nsecond\n", "e2e-frameless\nsecomd\n")

    def test_frameless_chain(self):
        # the cause was never raised (no frame), and this module's frames are left out: both sections have none
        raise AssertionError("e2e-last") from KeyError("e2e-first")

    def test_frameless_group(self):
        raise ExceptionGroup("e2e-frameless-group", [KeyError("e2e-group-member")])


if __name__ == "__main__":
    unittest.main()
