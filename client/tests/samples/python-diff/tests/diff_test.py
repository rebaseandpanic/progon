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

    def test_nested(self):
        import traceback
        try:
            int("e2e-inner")
        except ValueError:
            self.fail("e2e-outer\n" + traceback.format_exc())

    def test_chained(self):
        try:
            {}["e2e-cause"]
        except KeyError as exc:
            raise AssertionError("e2e-effect") from exc

    def test_group(self):
        raise ExceptionGroup("e2e-group", [KeyError("e2e-member")])

    def test_nested_chain(self):
        import traceback
        try:
            try:
                int("e2e-cause")
            except ValueError as exc:
                raise RuntimeError("e2e-wrapped") from exc
        except RuntimeError:
            self.fail("e2e-outer-chain\n" + traceback.format_exc())

    def test_printed_chain(self):
        import traceback
        try:
            try:
                int("e2e-printed-cause")
            except ValueError as exc:
                raise RuntimeError("e2e-printed") from exc
        except RuntimeError:
            traceback.print_exc(file=__import__("sys").stdout)
        self.assertEqual("e2e-after-print", "other")

    def test_cause_with_traceback(self):
        import traceback
        try:
            try:
                int("e2e-inner-cause")
            except ValueError:
                raise RuntimeError("e2e-cause-text\n" + traceback.format_exc())
        except RuntimeError:
            self.fail("e2e-outer-after-cause")


if __name__ == "__main__":
    unittest.main()
