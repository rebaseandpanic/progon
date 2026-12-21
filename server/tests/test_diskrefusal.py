"""A refusal for disk is shown to the VM's operator (protocol §3 `status.disk_refusal`) and written as one warning line
to the host's log through `logger`, whose outcome the record says."""

import subprocess
import unittest
from unittest import mock

from progon_server import diskrefusal, preparation
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import GID, FakeNative, make_root, remove_root, write_grant
from tests.support import Site

GIB = 1024 ** 3


class Logger:
    """`subprocess.run` of the `logger` call: records its arguments, answers with `returncode` or raises `error`."""

    def __init__(self, returncode=0, error=None):
        self.calls, self.returncode, self.error = [], returncode, error

    def __call__(self, arguments, **kwargs):
        self.calls.append(arguments)
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(arguments, self.returncode)


class PreparationRefusalTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = preparation.Grant.from_record(write_grant(self.root, disk_mib=1024))
        self.native = FakeNative()
        self.required = preparation.disk_required(self.grant)
        self.native.free_bytes = self.required - GIB

    def refuse(self, logger):
        with mock.patch("subprocess.run", logger), self.assertRaises(BrokerError) as caught:
            preparation.admit_disk(self.root, self.grant, self.native)
        return caught.exception

    def test_a_refused_step_is_noted_with_its_numbers_and_one_warning_line(self):
        logger = Logger()
        error = self.refuse(logger)
        self.assertEqual(error.code, "insufficient_disk")
        self.assertEqual(diskrefusal.current(self.root), {
            "code": "insufficient_disk", "at": "2027-01-15T08:00:00Z", "fs": "root",
            "available_mib": (self.required - GIB) // (1024 * 1024), "required_mib": self.required // (1024 * 1024),
            "alert": "logged"})
        self.assertEqual(len(logger.calls), 1)
        self.assertEqual(logger.calls[0][:6], ["logger", "-t", "progon-server", "-p", "user.warning", "--"])
        self.assertIn("insufficient_disk", logger.calls[0][6])
        self.assertIn(GID, logger.calls[0][6])

    def test_a_host_without_logger_or_whose_logger_fails_is_said_in_the_record(self):
        for logger, alert in ((Logger(error=FileNotFoundError("logger")), "logger_missing"),
                              (Logger(returncode=1), "logger_failed"),
                              (Logger(error=subprocess.TimeoutExpired("logger", 5)), "logger_failed")):
            with self.subTest(alert=alert):
                self.assertEqual(self.refuse(logger).code, "insufficient_disk")
                self.assertEqual(diskrefusal.current(self.root)["alert"], alert)

    def test_a_step_that_fits_notes_nothing(self):
        self.native.free_bytes = self.required
        logger = Logger()
        with mock.patch("subprocess.run", logger):
            preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual((diskrefusal.current(self.root), logger.calls), (None, []))


class OrderTest(unittest.TestCase):
    def test_a_refusal_noted_late_does_not_replace_a_later_one(self):
        root = make_root()
        self.addCleanup(remove_root, root)
        with mock.patch("subprocess.run", Logger()):
            diskrefusal.note(root, "image_disk_full", {"fs": "docker"}, now=1_800_000_200.5)
            diskrefusal.note(root, "insufficient_disk", {}, now=1_800_000_200.25)  # its logger answered later
            self.assertEqual(diskrefusal.current(root)["code"], "image_disk_full")
            diskrefusal.note(root, "insufficient_disk", {}, now=1_800_000_201.0)
        self.assertEqual(diskrefusal.current(root)["code"], "insufficient_disk")


class StatusTest(unittest.TestCase):
    def test_status_shows_the_last_refusal_and_null_before_any(self):
        site = Site(self)
        self.assertIsNone(site.ok(site.call("status", "--owner", "alice"))["disk_refusal"])
        with mock.patch("subprocess.run", Logger()):
            diskrefusal.note(site.root, "image_disk_full",
                             {"fs": "docker", "available_bytes": 3 * GIB, "required_bytes": 8 * GIB}, "a" * 32,
                             now=site.clock.now)
        self.assertEqual(site.ok(site.call("status", "--owner", "alice"))["disk_refusal"],
                         {"code": "image_disk_full", "at": site.call("status", "--owner", "alice")[1]["now"],
                          "fs": "docker", "available_mib": 3072, "required_mib": 8192, "alert": "logged"})


if __name__ == "__main__":
    unittest.main()
