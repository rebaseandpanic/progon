"""The tests of calc: without sign-fix.patch test_negative fails."""

import unittest

from calc.sign import sign
from calc.twice import twice


class Sign(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(sign(5), 1)

    def test_negative(self):
        self.assertEqual(sign(-5), -1)

    def test_zero(self):
        self.assertEqual(sign(0), 0)


class Twice(unittest.TestCase):
    def test_twice(self):
        self.assertEqual(twice(21), 42)


if __name__ == "__main__":
    unittest.main()
