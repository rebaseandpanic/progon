import unittest


def add(a, b):
    return a + b


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)

    def test_add_wrong(self):
        self.assertEqual(add(2, 2), 5)

    def test_error(self):
        {}["missing"]

    @unittest.skip("not today")
    def test_skipped(self):
        pass

    def test_subtests(self):
        for value in (1, 2):
            with self.subTest(value=value):
                self.assertLess(value, 2)


if __name__ == "__main__":
    unittest.main()
