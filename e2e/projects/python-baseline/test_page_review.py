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



class SharedDoc(unittest.TestCase):
    def test_shared_a(self):
        """Reads rows (v2)."""
        for name in ("b",):
            with self.subTest(name):
                self.assertTrue(review.readable(name), "e2e-shared " + name)

    def test_shared_b(self):
        """Reads rows (v2)."""
        self.assertTrue(review.readable("a"))

    def test_dots(self):
        """Reads rows."""
        with self.subTest("reading ... retry", item=2):
            self.assertTrue(review.readable("b"), "e2e-dots")

    def test_loud(self):
        """Loud pages are read too."""
        print("e2e-loud", file=sys.stderr)
        self.assertTrue(review.readable("b"), "e2e-loud")



class Diagnostics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        print("refresh (cache.v2)", file=sys.stderr)  # a line that looks like a test's header

    def test_plain(self):
        self.assertTrue(review.readable("b"), "e2e-diag")

    def test_other(self):
        self.assertTrue(review.readable("a"))


class Labels(unittest.TestCase):
    def test_skipped_label(self):
        """Reads rows (v2)."""
        with self.subTest("reading ... skipped rows"):
            self.assertTrue(review.readable("b"), "e2e-skiplabel")

    def test_multiline_label(self):
        """Reads rows (v2)."""
        with self.subTest("reading\nretry ... after backoff"):
            self.assertTrue(review.readable("b"), "e2e-multiline")

    def test_param(self):
        """Reads rows."""
        with self.subTest(s="a ... b"):
            self.assertTrue(review.readable("b"), "e2e-param")

if __name__ == "__main__":
    unittest.main()
