import time
import unittest


class HangTest(unittest.TestCase):
    def test_fast(self):
        pass

    def test_hangs(self):
        time.sleep(3600)


if __name__ == "__main__":
    unittest.main()
