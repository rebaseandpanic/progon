"""`progon stats` (client): its arguments and window, the poll of the VMs, the pool, the output."""

import calendar
import unittest
from unittest import mock

from progon import stats
from progon.errors import UsageError

NOW = float(calendar.timegm((2026, 12, 8, 13, 30, 15)))


class ArgumentsTest(unittest.TestCase):
    """`--since`, `--full`, `--json` (ФТ-009, SC-005)."""

    def test_every_form_of_since_gives_its_start_in_utc_and_its_own_label(self):
        cases = {"12h": NOW - 12 * 3600, "3d": NOW - 3 * 86400, "2w": NOW - 14 * 86400, "1d": NOW - 86400,
                 "52w": NOW - 364 * 86400, "2026-12-01": float(calendar.timegm((2026, 12, 1, 0, 0, 0)))}
        for text, start in cases.items():
            with self.subTest(since=text):
                for argv in (["--since", text], ["--since=" + text]):
                    options = stats.parse_args(argv, NOW)
                    self.assertEqual((options.since, options.period), (start, text))
        self.assertEqual(stats.parse_args(["--since", "2026-12-01"], NOW).since, 1796083200.0)

    def test_without_since_the_window_is_7_days(self):
        options = stats.parse_args([], NOW)
        self.assertEqual((options.since, options.period, options.full, options.json), (NOW - 7 * 86400, "7d",
                                                                                       False, False))

    def test_any_other_since_is_a_usage_error_before_any_vm(self):
        with mock.patch("progon.server.SshTransport", side_effect=AssertionError("a VM was asked")), \
                mock.patch("progon.server.Server.call", side_effect=AssertionError("a VM was asked")):
            for text in ("0d", "-1d", "1.5d", "3m", "HEAD", "main~1", "2026-13-01", "2026-12-1", "", "2026-02-30",
                         "7 d", "d", "1D"):
                with self.subTest(since=text):
                    with self.assertRaises(UsageError):
                        stats.parse_args(["--since", text], NOW)
            for argv in (["--since"], ["--since", "1d", "--since", "2d"], ["--verbose"], ["1d"]):
                with self.subTest(argv=argv):
                    with self.assertRaises(UsageError):
                        stats.parse_args(argv, NOW)

    def test_json_wins_over_full(self):
        self.assertEqual((stats.parse_args(["--full"], NOW).full, stats.parse_args(["--full"], NOW).json),
                         (True, False))
        both = stats.parse_args(["--full", "--json"], NOW)
        self.assertEqual((both.full, both.json), (False, True))
        both = stats.parse_args(["--json", "--full", "--since", "3d"], NOW)
        self.assertEqual((both.full, both.json, both.period), (False, True, "3d"))


if __name__ == "__main__":
    unittest.main()
