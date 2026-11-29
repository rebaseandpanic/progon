import sys
import unittest

from pages import review


class PageReview(unittest.TestCase):
    def test_marked_pages(self):
        """A mark reads only the pages at their marked revision."""
        for name in ("a", "b"):
            with self.subTest(name):
                self.assertTrue(review.readable(name), "e2e-sub " + name)

    def test_noisy_pages(self):
        """Noisy pages are read too."""
        for name in ("b",):
            with self.subTest(name):
                print("e2e-noise", file=sys.stderr)
                self.assertTrue(review.readable(name), "e2e-noisy " + name)

    def test_plain(self):
        self.assertTrue(review.readable("a"))


if __name__ == "__main__":
    unittest.main()
