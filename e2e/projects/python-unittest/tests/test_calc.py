import unittest


def add(a, b):
    return a + b


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)

    def test_pair(self):
        self.assertEqual(("e2e-pair", add(2, 2)), ("e2e-pair", 5))  # fails on purpose; a tuple, so a diff follows

    @unittest.skip("not today")
    def test_skipped(self):
        pass

    def test_concat(self):
        self.assertEqual("a" + "b", "ab")


if __name__ == "__main__":
    unittest.main()
