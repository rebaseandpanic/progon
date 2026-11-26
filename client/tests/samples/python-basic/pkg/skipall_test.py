import os
import unittest


@unittest.skipUnless(os.environ.get("SAMPLE_DATABASE_URL"), "SAMPLE_DATABASE_URL is not set")
class NeedsDatabaseTest(unittest.TestCase):
    def test_query(self):
        pass


if __name__ == "__main__":
    unittest.main()
