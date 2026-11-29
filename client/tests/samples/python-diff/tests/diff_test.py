"""Failures whose unittest message is followed by a diff: the failure's message must start with the exception line."""
import unittest


class DiffTest(unittest.TestCase):
    def test_tuple(self):
        self.assertEqual(("e2e-pair", 2 + 2), ("e2e-pair", 5))

    def test_string(self):
        self.assertEqual("first line\nsecond line\n", "first line\nsecond lime\n")

    def test_list(self):
        self.assertEqual([1, 2, 3], [1, 2, 4])

    def test_plain(self):
        self.assertTrue(1 > 2, "one is not above two")

    def test_error(self):
        {}["missing"]

    def test_passes(self):
        self.assertEqual("ok", "ok")


if __name__ == "__main__":
    unittest.main()
