"""A refusal for disk is shown to the VM's operator (protocol §3 `status.disk_refusal`) and written as one warning line
to the host's log through `logger`, whose outcome the record says."""

import subprocess
import unittest
from unittest import mock

from progon_server import diskrefusal, preparation
from progon_server.broker.docker_api import DockerError
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import GID, FakeNative, make_root, remove_root, tar_bytes, write_grant
from tests.support import Site, host_sample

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


class NativeFailureTest(unittest.TestCase):
    """A step the daemon fails for lack of space after it was admitted."""

    def setUp(self):
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, disk_mib=1024)
        self.native = FakeNative()

    def pull(self, text):
        self.native.pull_exit, self.native.pull_stderr = 1, text.encode()
        preparation.pull(self.root, self.grant, "redis:7", native=self.native)

    def build(self, text):
        self.native.build_error = text
        preparation.build(self.root, self.grant, tar_bytes([("Dockerfile", "file", b"FROM scratch\n")]),
                          preparation.parse_build_query({}), native=self.native,
                          caps=lambda: (1.0, 512 * 1024 * 1024), network="n", on_output=lambda chunk: None)

    def commit(self, text):
        def full(*arguments):
            raise DockerError(500, text)
        self.native.commit = full
        preparation.commit(self.root, self.grant, "c" * 64, requested="", pause=False, comment="", author="",
                           native=self.native)

    def test_it_is_noted_by_its_own_code_without_a_filesystem_or_numbers(self):
        for step, code in ((self.pull, "image_pull_failed"), (self.build, "image_build_failed"),
                           (self.commit, "image_commit_failed")):
            with self.subTest(code):
                logger = Logger()
                with mock.patch.object(diskrefusal.subprocess, "run", logger), self.assertRaises(BrokerError) as caught:
                    step("write /var/lib/docker/tmp/x: no space left on device")
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(diskrefusal.current(self.root), {
                    "code": code, "at": "2027-01-15T08:00:00Z", "fs": None, "available_mib": None,
                    "required_mib": None, "alert": "logged"})
                self.assertIn("no space left", logger.calls[0][6])

    def test_a_pull_that_falls_back_on_the_image_it_had_is_noted_too(self):
        preparation.pull(self.root, self.grant, "python:3.12", native=self.native)
        with mock.patch.object(diskrefusal.subprocess, "run", Logger()):
            self.native.pull_exit, self.native.pull_stderr = 1, b"write /var/lib/docker/tmp/x: no space left on device"
            reply = preparation.pull(self.root, self.grant, "python:3.12", native=self.native, check_seconds=0)
        self.assertIn("check_failed", reply)
        self.assertEqual(diskrefusal.current(self.root)["code"], "image_pull_failed")

    def test_another_failure_of_the_daemon_is_not(self):
        for step in (self.pull, self.build, self.commit):
            with self.subTest(step.__name__), self.assertRaises(BrokerError):
                step("connection refused")
        self.assertIsNone(diskrefusal.current(self.root))


class AcquireRefusalTest(unittest.TestCase):
    """An acquire refused for disk alone is noted when no live grant's end could free any, once an hour."""

    def setUp(self):
        self.site = Site(self)
        self.logger = Logger()
        patched = mock.patch.object(diskrefusal.subprocess, "run", self.logger)
        patched.start()
        self.addCleanup(patched.stop)

    def refuse(self, key, **sample):
        self.site.sample = host_sample(**sample)
        code, document = self.site.acquire(key=key, disk="1024")
        self.assertEqual(code, 10, document)

    def test_on_a_root_without_live_grants_it_is_noted_once_an_hour(self):
        self.refuse("r1", disk_free_mib=5120 + 500)
        noted = diskrefusal.current(self.site.root)
        self.assertEqual({key: noted[key] for key in ("code", "fs", "available_mib", "required_mib", "alert")},
                         {"code": "acquire_disk_short", "fs": "root", "available_mib": 500, "required_mib": 1024,
                          "alert": "logged"})
        self.site.clock.advance(3599)
        self.refuse("r2", disk_free_mib=5120 + 500)
        self.assertEqual(len(self.logger.calls), 1)
        self.site.clock.advance(1)
        self.refuse("r3", disk_free_mib=5120 + 500)
        self.assertEqual(len(self.logger.calls), 2)

    def test_with_a_live_grant_or_another_shortage_it_is_not(self):
        self.refuse("r1", disk_free_mib=5120 + 500, memory_available_mib=0)
        self.site.sample = host_sample()
        self.assertEqual(self.site.acquire(key="holder")[0], 0)
        self.refuse("r2", disk_free_mib=5120 + 500)
        self.assertEqual((diskrefusal.current(self.site.root), self.logger.calls), (None, []))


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
