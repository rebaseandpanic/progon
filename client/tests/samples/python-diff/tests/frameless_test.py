"""A module unittest leaves out of its tracebacks (`__unittest`): its failure has no frame, only its message."""
import unittest

__unittest = True


class FramelessTest(unittest.TestCase):
    def test_frameless(self):
        self.assertEqual("e2e-frameless\nsecond\n", "e2e-frameless\nsecomd\n")


if __name__ == "__main__":
    unittest.main()
