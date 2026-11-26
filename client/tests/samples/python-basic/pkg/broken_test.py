import unittest

import module_that_does_not_exist  # noqa: F401


class BrokenTest(unittest.TestCase):
    def test_never_runs(self):
        pass


if __name__ == "__main__":
    unittest.main()
