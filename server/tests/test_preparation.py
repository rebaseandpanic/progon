"""Image preparation (protocol §5): intent before native work, the flock held to the terminal record, recovery."""

import contextlib
import fcntl
import io
import json
import urllib.parse
import os
import signal
import subprocess
import sys
import tarfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from progon_server import imagestore, preparation
from progon_server.broker.context import process_start_ticks
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import GID, FakeNative, image_id, lock_is_held, make_root, remove_root, write_grant

GIB = 1024**3


def stale_job(root, job_id, *, state="running", kind="pull", pid=None, ticks=None, grant_id=GID, **extra):
    """A job record as an earlier process left it (the documented on-disk record)."""
    directory = Path(root) / "state" / "preparations"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"job_id": job_id, "grant_id": grant_id, "owner": "alice", "kind": kind, "state": state,
              "started_at": "2026-11-16T08:57:57+00:00", "finished_at": None, "pid": pid,
              "pid_start_ticks": ticks, "error_code": None, "image_id": None, **extra}
    (directory / f"{job_id}.json").write_text(json.dumps(record))


def checked(root, reference, epoch=None, digest=None, image="1"):
    """A check of `reference` with its registry as an earlier `image` left it (the documented on-disk record,
    protocol §5): checked now unless `epoch` says otherwise, and it found the image `image_id(image)`."""
    import hashlib
    import time
    epoch = time.time() if epoch is None else epoch
    directory = Path(root) / "state" / "image-checks"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"reference": reference, "image_id": image_id(image), "checked_at": "2026-11-29T00:00:00+00:00",
              "checked_epoch": epoch, "repo_digest": digest}
    (directory / (hashlib.sha256(reference.encode()).hexdigest() + ".json")).write_text(json.dumps(record))


def ids(result):
    return {"image_id": result["image_id"], "pulled": result["pulled"]}


def job_record(root, job_id):
    return json.loads((Path(root) / "state" / "preparations" / f"{job_id}.json").read_text())


def job_state(root, job_id):
    return job_record(root, job_id)["state"]


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def tar_bytes(members):
    """members: list of (name, data bytes | None for a directory | ('symlink', target))."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            elif isinstance(data, tuple):
                info.type = tarfile.SYMTYPE
                info.linkname = data[1]
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class SameSecond:
    """Every job of the block starts and finishes within one second, and each new job id sorts before the last: the
    order whole-second times and the ids would give is the reverse of the jobs' own."""

    def __init__(self):
        from unittest import mock
        ids = iter("%024x" % n for n in range(0xfff, 0, -1))
        real = preparation.secrets.token_hex
        self.patches = [mock.patch.object(preparation, "utc_now", lambda: "2026-11-29T15:00:00Z"),
                        mock.patch.object(preparation.secrets, "token_hex",
                                          lambda size=None: next(ids) if size == 12 else real(size))]

    def __enter__(self):
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in self.patches:
            patch.stop()


class FloatingTagTest(unittest.TestCase):
    """A floating tag in the daemon is checked with its registry at most every `image_check_seconds` (protocol §5);
    a reference pinned by digest never. The registry is the double's: `registry[ref]` the image a pull gets now, and
    the manifest digest the pull reports."""

    REF = "rust:latest"
    D1, D2 = "rust@sha256:" + "1" * 64, "rust@sha256:" + "2" * 64

    def setUp(self):
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, disk_mib=1024)
        self.native = FakeNative()
        self.native._store(self.REF, "1", [self.D1])  # D1 in the daemon
        self.native.registry[self.REF] = "1"
        self.time = 1_000_000.0

    def pull(self, reference=None, check_seconds=3600, record_cache_hit=False, grant=None, **kwargs):
        return preparation.pull(self.root, grant or self.grant, reference or self.REF, native=self.native,
                                record_cache_hit=record_cache_hit, check_seconds=check_seconds,
                                now=lambda: self.time, **kwargs)

    def record(self, reference=None):
        import hashlib
        name = hashlib.sha256((reference or self.REF).encode()).hexdigest() + ".json"
        return json.loads((self.root / "state" / "image-checks" / name).read_text())

    def hold_flock(self):
        fd = os.open(self.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def facts(self, result):
        return (result["image_id"], result["repo_digest"], result["refreshed"], result.get("check_failed"))

    def test_the_last_of_two_pulls_within_a_second_is_the_image_the_grant_pulled(self):
        with SameSecond():
            first = self.pull(check_seconds=0)
            self.native.registry[self.REF] = "2"  # the registry moves the tag between the grant's two pulls
            second = self.pull(check_seconds=0)
        self.assertEqual((first["image_id"], second["image_id"]), (image_id("1"), image_id("2")))
        jobs = preparation.grant_jobs(self.root, GID)
        self.assertEqual(len({job["finished_at"] for job in jobs}), 1)  # one second for both
        self.assertEqual(preparation.pulled_images(self.root, GID),
                         {preparation.canonical_reference(self.REF): image_id("2")})

    def test_a_cached_tag_never_checked_is_checked_and_takes_the_registrys_image(self):
        self.native.registry[self.REF] = "2"  # the registry moved the tag before this server ever checked it
        result = self.pull()
        self.assertEqual(self.facts(result) + (result["pulled"],), (image_id("2"), self.D2, True, None, True))
        self.assertEqual(self.native.pulls, [(self.REF, "linux/amd64")])
        self.assertEqual((self.record()["image_id"], self.record()["checked_epoch"]), (image_id("2"), self.time))
        # checked now: the next `image` is answered at once, without the flock another preparation holds
        self.time += 10
        self.hold_flock()
        again = self.pull(wait_seconds=0.3)
        self.assertEqual(self.facts(again), (image_id("2"), self.D2, False, None))
        self.assertEqual(len(self.native.pulls), 1)

    def test_the_interval_its_boundary_and_a_check_that_finds_nothing_new(self):
        first = self.pull()
        self.assertEqual(self.facts(first) + (first["pulled"],), (image_id("1"), self.D1, False, None, False))
        self.native.registry[self.REF] = "2"
        self.time += 3599  # within the interval: the VM's image, the registry not asked
        self.assertEqual(self.pull()["image_id"], image_id("1"))
        self.assertEqual(len(self.native.pulls), 1)
        self.time += 1  # the interval is over
        late = self.pull()
        self.assertEqual(self.facts(late), (image_id("2"), self.D2, True, None))
        self.assertEqual((len(self.native.pulls), self.record()["checked_epoch"]), (2, self.time))
        # a check that finds the same image starts the interval again
        self.time += 3600
        same = self.pull()
        self.assertEqual((self.facts(same), self.record()["checked_epoch"]), ((image_id("2"), self.D2, False, None),
                                                                             self.time))

    def test_a_newer_manifest_of_the_same_image_is_newer_and_its_digest_is_the_pulled_one(self):
        self.pull()  # checked: D1
        self.native.registry[self.REF] = ("1", "3")  # another manifest (an index) of the same image
        self.time += 3600
        result = self.pull()
        # the image holds both manifests now: the reply's is the one the pull reported
        self.assertEqual(self.facts(result), (image_id("1"), "rust@sha256:" + "3" * 64, True, None))

    def test_an_interval_of_0_checks_on_every_image(self):
        self.pull(check_seconds=0)
        second = self.pull(check_seconds=0)
        self.assertEqual((len(self.native.pulls), second["refreshed"], second["image_id"]), (2, False, image_id("1")))

    def test_floating_and_pinned_references(self):
        cases = {"rust": True, "rust:latest": True, "rust:edge": True, "rust:1.100": True,
                 "rust:1.100.1-bookworm": True, "rust@sha256:" + "1" * 64: False, "sha256:" + "1" * 64: False}
        for reference, floating in cases.items():
            with self.subTest(reference=reference):
                self.native._store(reference, "1", [self.D1])
                self.native.registry[reference] = "1"
                pulls = len(self.native.pulls)
                self.pull(reference, check_seconds=0)
                self.assertEqual(len(self.native.pulls) - pulls, 1 if floating else 0)

    def test_a_pinned_reference_is_never_checked_and_its_digest_is_its_own(self):
        pinned = "rust@sha256:" + "3" * 64
        self.native._store(pinned, "1", [self.D1, pinned])  # an image with two manifests of one repository
        self.native.pull_exit = 1  # a registry that would refuse
        result = self.pull(pinned, check_seconds=0)
        self.assertEqual((result["image_id"], result["repo_digest"], result["checked_at"]), (image_id("1"), pinned,
                                                                                               None))
        self.native._store("sha256:" + "4" * 64, "4", ["a@sha256:" + "5" * 64, "a@sha256:" + "6" * 64])
        result = self.pull("sha256:" + "4" * 64, check_seconds=0)
        self.assertEqual((result["image_id"], result["repo_digest"]), (image_id("4"), None))  # it cannot tell which
        self.assertEqual(self.native.pulls, [])
        self.assertFalse((self.root / "state" / "image-checks").exists())
        # one not in the daemon is pulled, once, and is no check
        self.native.pull_exit = 0
        absent = "redis@sha256:" + "7" * 64
        self.native.registry[absent] = ("7", "7")
        result = self.pull(absent, check_seconds=0)
        self.assertEqual((len(self.native.pulls), result["repo_digest"], result["checked_at"]), (1, absent, None))
        self.assertFalse((self.root / "state" / "image-checks").exists())

    def test_a_registry_that_cannot_be_asked_leaves_the_vms_image_said_so(self):
        self.pull()  # checked: D1
        self.time += 3600
        for stderr, reason in ((b"dial tcp: lookup registry-1.docker.io: no such host", "registry_unreachable"),
                               (b"Error response from daemon: unauthorized: authentication required",
                                "registry_auth_denied"),
                               (b"toomanyrequests: You have reached your pull rate limit", "registry_rate_limited")):
            with self.subTest(reason=reason):
                self.native.pull_exit, self.native.pull_stderr = 1, stderr
                pulls = len(self.native.pulls)
                before = {job["job_id"] for job in preparation.list_jobs(self.root)}
                result = self.pull()
                # the image the daemon has, its digest, why the registry was not asked; the failure is no check:
                # the next `image` asks again
                self.assertEqual(self.facts(result), (image_id("1"), self.D1, False, reason))
                self.assertEqual(len(self.native.pulls), pulls + 1)
                [job] = [j for j in preparation.list_jobs(self.root) if j["job_id"] not in before]
                self.assertEqual((job["state"], job["check_failed"]), ("succeeded", reason))
        # the registry is back: the next `image` takes its image, and the failure is gone
        self.native.pull_exit, self.native.pull_stderr = 0, b""
        self.native.registry[self.REF] = "2"
        result = self.pull()
        self.assertEqual(self.facts(result), (image_id("2"), self.D2, True, None))

    def test_a_failed_pull_keeps_the_image_it_had_by_its_id(self):
        self.pull()  # checked: D1
        self.time += 3600
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: i/o timeout"
        # the tag moved while the pull failed (a partial pull, or another name of it): the reply is D1, by its id
        self.native.during_native = lambda: self.native._store(self.REF, "2", [self.D2])
        result = self.pull()
        self.assertEqual(self.facts(result), (image_id("1"), self.D1, False, "registry_unreachable"))
        # the tag is gone, D1 is still there by its id: the same
        self.native._store(self.REF, "1", [self.D1])
        self.native.during_native = lambda: self.native.images.pop(self.REF, None)
        result = self.pull(check_seconds=0)
        self.assertEqual(self.facts(result), (image_id("1"), self.D1, False, "registry_unreachable"))

    def test_no_image_to_keep_is_a_failed_preparation(self):
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: lookup registry-1.docker.io: no such host"
        with self.assertRaises(BrokerError) as caught:
            self.pull("node:22")
        self.assertEqual((caught.exception.code, caught.exception.details["reason"]),
                         ("image_pull_failed", "registry_unreachable"))
        # a failed pull that took the daemon's image away, by any name
        self.native.during_native = lambda: self.native.images.clear()
        with self.assertRaises(BrokerError) as caught:
            self.pull(check_seconds=0)
        self.assertEqual(caught.exception.code, "image_pull_failed")
        # a pull that exits 0 and leaves no image
        self.native.pull_exit, self.native.during_native = 0, None
        self.native.after_pull = lambda: self.native.images.clear()
        with self.assertRaises(BrokerError) as caught:
            self.pull("node:23", check_seconds=0)
        self.assertEqual((caught.exception.code, caught.exception.details["reason"]),
                         ("image_pull_failed", "absent_after_pull"))

    def test_a_check_past_its_deadline(self):
        from unittest import mock
        self.pull()  # checked: D1
        self.native.pull_seconds = 30  # the registry does not answer
        with mock.patch.object(preparation, "PULL_SECONDS", 0.5):
            # the tag still on D1: the VM's image, said so; the job is done, nothing blocks the VM
            result = self.pull(check_seconds=0)
            self.assertEqual(self.facts(result), (image_id("1"), self.D1, False, "pull_timeout"))
            self.assertEqual(preparation.pending(self.root), [])
            # the tag moved meanwhile (the registry has D2): the pull may have changed the daemon, the job is unknown
            self.native.registry[self.REF] = "2"
            with self.assertRaises(BrokerError) as caught:
                self.pull(check_seconds=0)
        self.assertEqual(caught.exception.code, "image_pull_timeout")
        self.assertEqual([job["state"] for job in preparation.pending(self.root)], ["unknown"])

    def test_a_failure_makes_the_check_stale_whatever_the_interval(self):
        self.pull()  # checked at T: D1
        self.time += 1
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: i/o timeout"
        self.assertEqual(self.pull(check_seconds=0)["check_failed"], "registry_unreachable")
        # the interval is back to an hour: the failure since the last success makes it stale
        self.native.pull_exit, self.native.pull_stderr = 0, b""
        self.time += 1
        pulls = len(self.native.pulls)
        result = self.pull()
        self.assertEqual((len(self.native.pulls) - pulls, "check_failed" in result), (1, False))

    def test_a_clock_set_back_makes_the_check_stale(self):
        self.pull()
        self.time -= 10
        self.pull()
        self.assertEqual(len(self.native.pulls), 2)

    def test_a_tag_another_name_moved_is_checked_again_and_answered_by_one_image(self):
        self.pull()  # rust:latest checked: D1
        # another grant's check of docker.io/library/rust:latest moved the daemon's tag to D2
        self.native._store(self.REF, "2", [self.D2])
        self.native.registry[self.REF] = "2"
        self.time += 10
        result = self.pull()
        self.assertEqual(len(self.native.pulls), 2)  # the check found D1: it does not answer for D2
        self.assertEqual((result["image_id"], result["repo_digest"]), (image_id("2"), self.D2))

    def test_a_failure_while_the_clock_was_back_keeps_the_check_stale_after(self):
        self.pull()  # success at T
        self.time -= 10  # the clock set back: a check, and it fails
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: i/o timeout"
        self.assertEqual(self.pull()["check_failed"], "registry_unreachable")
        self.time += 11  # T+1: within the interval of the success, but a failure came after it
        self.native.pull_exit, self.native.pull_stderr = 0, b""
        pulls = len(self.native.pulls)
        self.assertNotIn("check_failed", self.pull())
        self.assertEqual(len(self.native.pulls), pulls + 1)

    def test_the_names_of_one_tag_share_their_check(self):
        self.pull()  # rust:latest checked: D1
        for name in ("docker.io/library/rust:latest", "index.docker.io/library/rust:latest", "rust"):
            with self.subTest(name=name):
                self.native._store(name, "1", [self.D1])
                pulls = len(self.native.pulls)
                result = self.pull(name)
                self.assertEqual((len(self.native.pulls), result["repo_digest"]), (pulls, self.D1))

    def test_a_stored_digest_the_image_no_longer_holds_is_not_answered(self):
        self.pull()  # D1 checked, with its manifest
        # the same image, another manifest only now (D1's digest reference removed, another index of it pulled)
        self.native._store(self.REF, "1", ["rust@sha256:" + "3" * 64])
        self.time += 10
        self.assertEqual(self.pull()["repo_digest"], "rust@sha256:" + "3" * 64)

    def test_a_first_check_that_finds_another_manifest_of_the_image_is_newer(self):
        self.native.registry[self.REF] = ("1", "3")  # no check yet; the registry's index is another
        result = self.pull()
        self.assertEqual(self.facts(result), (image_id("1"), "rust@sha256:" + "3" * 64, True, None))

    def test_a_digest_the_pull_reported_that_the_image_does_not_hold(self):
        # the pull reports the index; the image holds the platform's manifest: that one digest of the repository
        self.native.registry[self.REF] = ("2", "2")
        self.native.after_pull = lambda: self.native.images[self.REF].update(RepoDigests=["rust@sha256:" + "5" * 64])
        self.assertEqual(self.pull()["repo_digest"], "rust@sha256:" + "5" * 64)

    def test_a_stale_image_of_another_platform_is_pulled_again_for_amd64(self):
        self.native.images[self.REF] = {"Id": image_id("9"), "Os": "linux", "Architecture": "arm64",
                                        "RepoTags": [self.REF], "RepoDigests": []}
        self.native.registry[self.REF] = "2"
        result = self.pull()
        self.assertEqual((result["image_id"], len(self.native.pulls)), (image_id("2"), 1))

    def test_a_failed_pull_names_no_check_time_of_another_image(self):
        self.pull()  # D1 checked
        self.native._store(self.REF, "2", [self.D2])  # the tag on D2 now, by another way
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: i/o timeout"
        result = self.pull(check_seconds=0)
        self.assertEqual((result["image_id"], result["checked_at"], result["check_failed"]),
                         (image_id("2"), None, "registry_unreachable"))

    def test_two_grants_waiting_on_one_stale_tag_pull_it_once(self):
        import threading
        other = write_grant(self.root, disk_mib=1024, gid="f" * 32)
        barrier = threading.Barrier(2, timeout=10)
        seen = threading.local()

        def now():
            if not getattr(seen, "waited", False):  # both read the stale check before either takes the flock
                seen.waited = True
                barrier.wait()
            return self.time
        self.native.registry[self.REF] = "2"
        results, errors = {}, []

        def one(grant):
            try:
                results[grant["grant_id"]] = preparation.pull(self.root, grant, self.REF, native=self.native,
                                                              record_cache_hit=False, check_seconds=3600, now=now)
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)
        threads = [threading.Thread(target=one, args=(grant,)) for grant in (self.grant, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), sorted([GID, "f" * 32]))
        self.assertEqual(len(self.native.pulls), 1)  # the second saw the first's check under the flock
        self.assertEqual({(r["image_id"], r["repo_digest"]) for r in results.values()}, {(image_id("2"), self.D2)})

    def test_the_digest_of_the_references_repository(self):
        cases = [(["other@sha256:" + "9" * 64, "rust@sha256:" + "1" * 64], "rust@sha256:" + "1" * 64),
                 (["docker.io/library/rust@sha256:" + "1" * 64], "docker.io/library/rust@sha256:" + "1" * 64),
                 (["other@sha256:" + "9" * 64], None),  # only another repository's
                 (["rust@sha256:" + "1" * 64, "rust@sha256:" + "3" * 64], None),  # two manifests: which one?
                 ([], None)]  # an image built or loaded here
        for digests, expected in cases:
            with self.subTest(digests=digests):
                self.assertEqual(preparation.repo_digest({"Id": image_id("1"), "RepoDigests": digests}, self.REF),
                                 expected)

    def test_a_check_record_that_cannot_be_read_is_no_check(self):
        import hashlib
        directory = self.root / "state" / "image-checks"
        directory.mkdir(parents=True)
        (directory / (hashlib.sha256(self.REF.encode()).hexdigest() + ".json")).write_text("{not json")
        self.native.registry[self.REF] = "2"
        self.assertEqual(self.pull()["image_id"], image_id("2"))
        self.pull()
        self.assertEqual(len(self.native.pulls), 1)  # checked now, so fresh

    def test_a_broker_pull_follows_the_interval_of_server_toml(self):
        # the broker passes no interval: server.toml's (the default, 3600) applies
        self.native.registry[self.REF] = "2"
        result = preparation.pull(self.root, self.grant, self.REF, native=self.native, now=lambda: self.time)
        self.assertEqual((result["image_id"], len(self.native.pulls)), (image_id("2"), 1))
        self.assertIn(image_id("2"), preparation.grant_image_ids(self.root, GID))


class PullTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, disk_mib=1024)
        self.native = FakeNative()

    def test_cached_image_is_not_pulled_and_reports_its_id(self):
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        checked(self.root, "alpine:3.20")
        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(ids(result), {"image_id": image_id("1"), "pulled": False})
        self.assertEqual(self.native.pulls, [])
        self.assertEqual(preparation.pending(self.root), [])

    def test_missing_image_is_pulled_after_the_intent_and_under_the_flock(self):
        seen = {}

        def during():
            seen["pending"] = [(job["kind"], job["state"], job["reference"]) for job in preparation.pending(self.root)]
            seen["locked"] = lock_is_held(self.root)

        self.native.during_native = during
        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(ids(result), {"image_id": image_id("c"), "pulled": True})
        self.assertEqual(seen["pending"], [("pull", "running", "alpine:3.20")])
        self.assertTrue(seen["locked"])
        self.assertEqual(self.native.pulls, [("alpine:3.20", "linux/amd64")])
        self.assertFalse(lock_is_held(self.root))
        self.assertEqual(preparation.pending(self.root), [])
        self.assertIn(image_id("c"), preparation.grant_image_ids(self.root, GID))

    def test_a_cancelled_pull_reaps_the_cli_while_its_output_pipe_is_still_held_open(self):
        # Keep a writer open as a local credential helper could, independently of the CLI's exit.
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process, \
                ThreadPoolExecutor(max_workers=1) as pool, open(f"/proc/{process.pid}/fd/1", "wb"):
            with mock.patch.object(self.native, "spawn_pull", return_value=process) as spawn:
                running = pool.submit(preparation.pull, self.root, self.grant, "alpine:3.20", native=self.native,
                                      stop=lambda: "cancelled" if spawn.called else None)
                with self.assertRaises(imagestore.Stopped) as caught:
                    running.result(timeout=2)
            self.assertEqual(caught.exception.reason, "cancelled")
            self.assertEqual(process.returncode, -signal.SIGKILL)
            self.assertTrue(process.stdout.closed)
            self.assertTrue(process.stderr.closed)
        self.assertFalse(lock_is_held(self.root))

    def hold_flock(self):
        """Another preparation holds the VM-wide flock (an open file description of its own) for the test."""
        (self.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)

    def test_a_cached_image_without_a_record_is_answered_while_another_preparation_holds_the_flock(self):
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        own = os.getpid()
        stale_job(self.root, "b" * 24, pid=own, ticks=process_start_ticks(own), grant_id="e" * 32)
        checked(self.root, "alpine:3.20")
        self.hold_flock()
        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, wait_seconds=0.3,
                                  record_cache_hit=False)
        self.assertEqual(ids(result), {"image_id": image_id("1"), "pulled": False})
        self.assertEqual(self.native.pulls, [])
        self.assertEqual([job["job_id"] for job in preparation.list_jobs(self.root)], ["b" * 24])
        self.assertEqual(job_state(self.root, "b" * 24), "running")

    def test_a_cached_image_by_config_digest_is_answered_by_the_daemon_id_without_the_flock(self):
        config, daemon_id = image_id("6"), "sha256:" + "a" * 63 + "0"

        class ContainerdStore:
            """Names the image by its manifest digest only; the config digest is in the lookup index."""

            def get_or_none(self, path):
                return {"Id": daemon_id} if urllib.parse.unquote(path.split("/")[2]) == daemon_id else None

            def _image(self, reference):
                if reference == daemon_id:
                    return {"Id": daemon_id, "Os": "linux", "Architecture": "amd64"}
                return None

        native = FakeNative(docker=ContainerdStore())
        (self.root / "state" / "image-config-ids.json").write_text(
            json.dumps({"configs": {config: daemon_id}, "scanned": []}))
        self.hold_flock()
        result = preparation.pull(self.root, self.grant, config, native=native, wait_seconds=0.3,
                                  record_cache_hit=False)
        self.assertEqual(ids(result), {"image_id": daemon_id, "pulled": False})
        self.assertEqual(native.pulls, [])

    def test_a_missing_bare_image_id_fails_without_a_registry_pull(self):
        reference = image_id("6")
        self.native.pull_exit = 1
        self.native.pull_stderr = b"pull access denied for sha256, repository does not exist"

        with mock.patch("socket.gethostname", return_value="test-vm"):
            with self.assertRaises(BrokerError) as caught:
                preparation.pull(self.root, self.grant, reference, native=self.native, record_cache_hit=False)

        error = caught.exception
        self.assertEqual(error.code, "image_pull_failed")
        self.assertEqual(error.exit_code, 12)
        self.assertEqual(error.details["reason"], "local_image_missing")
        self.assertEqual(error.message, f"image {reference} is not present on test-vm; a bare image ID cannot be pulled"
                         " — refer to it as name@sha256:<manifest digest> or name:tag")
        self.assertEqual(self.native.pulls, [])
        jobs = preparation.list_jobs(self.root)
        self.assertEqual([(job["state"], job["error_code"], job["reason"]) for job in jobs],
                         [("failed", "image_pull_failed", "local_image_missing")])

    def test_a_registry_reference_whose_name_and_tag_look_like_a_bare_id_is_pullable(self):
        reference = f"example.org/team/{image_id('6')}"
        result = preparation.pull(self.root, self.grant, reference, native=self.native, record_cache_hit=False)
        self.assertTrue(result["pulled"])
        self.assertEqual(self.native.pulls, [(reference, "linux/amd64")])

    def test_a_missing_image_without_a_record_still_waits_for_the_flock(self):
        self.hold_flock()
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, wait_seconds=0.3,
                             record_cache_hit=False)
        self.assertEqual(caught.exception.code, "preparation_busy")
        self.assertEqual(self.native.pulls, [])

    def test_a_missing_image_without_a_record_is_pulled_and_recorded_like_any_pull(self):
        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, record_cache_hit=False)
        self.assertEqual(ids(result), {"image_id": image_id("c"), "pulled": True})
        self.assertEqual(self.native.pulls, [("alpine:3.20", "linux/amd64")])
        self.assertIn(image_id("c"), preparation.grant_image_ids(self.root, GID))

    def test_a_cached_image_without_a_record_is_refused_to_a_closed_grant_and_for_another_platform(self):
        self.native.images["arm:1"] = {"Id": image_id("2"), "Os": "linux", "Architecture": "arm64"}
        checked(self.root, "arm:1", image="2")
        checked(self.root, "alpine:3.20")
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "arm:1", native=self.native, record_cache_hit=False)
        self.assertEqual(caught.exception.code, "unsupported_image_platform")
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        closed = write_grant(self.root, disk_mib=1024, state="released")
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, closed, "alpine:3.20", native=self.native, record_cache_hit=False)
        self.assertEqual(caught.exception.code, "grant_closed")
        self.assertEqual(preparation.list_jobs(self.root), [])

    def test_registry_refusals_are_classified_as_auth_denied(self):
        for text in (b"Error response from daemon: error from registry: access forbidden",
                     b"Error response from daemon: Head \"https://r/v2/x\": denied"):
            self.native.pull_exit = 1
            self.native.pull_stderr = text
            with self.assertRaises(BrokerError) as caught:
                preparation.pull(self.root, self.grant, "r.example/x:1", native=self.native)
            self.assertEqual(caught.exception.details["reason"], "registry_auth_denied")

    def test_a_refused_anonymous_token_is_auth_denied_and_its_cause_is_reported_without_the_token_query(self):
        # The registry refusing dockerd's anonymous token request (the form dockerd reports it in).
        self.native.pull_exit = 1
        self.native.pull_stderr = (
            b"Error response from daemon: Head \"https://registry.example/v2/team/app/manifests/1\": failed to fetch "
            b"anonymous token: unexpected status from GET request to "
            b"https://registry.example/jwt/auth?scope=repository%3Ateam%2Fapp%3Apull&service=container_registry: "
            b"403 Forbidden\n")
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "registry.example/team/app:1", native=self.native)
        error = caught.exception
        self.assertEqual(error.details["reason"], "registry_auth_denied")
        self.assertEqual(error.details["cause"],
                         "Head \"https://registry.example/v2/team/app/manifests/1\": failed to fetch anonymous token: "
                         "unexpected status from GET request to https://registry.example/jwt/auth?***: 403 Forbidden")
        self.assertEqual(error.message, "docker pull failed (registry_auth_denied): " + error.details["cause"])

    def test_the_pull_cause_is_the_last_line_without_credentials_and_bounded(self):
        cases = [
            ("docker CLI on 29.9 (observed)", b"Error response from daemon: error from registry: access forbidden\n",
             "error from registry: access forbidden"),
            ("last non-empty line", b"Pulling from x\nError response from daemon: manifest unknown\n\n",
             "manifest unknown"),
            ("credentials in a URL", b"Get \"https://bob:s3cret@r.example/v2/\": x509: unknown authority",
             "Get \"https://***@r.example/v2/\": x509: unknown authority"),
            ("bearer token", b"denied: Authorization: Bearer abc.def-123 rejected",
             "denied: Authorization: Bearer *** rejected"),
            ("prose about credentials", b"Error response from daemon: no basic auth credentials",
             "no basic auth credentials"),
            ("token assignment", b"unauthorized: password=hunter2 token=t0k",
             "unauthorized: password=*** token=***"),
            ("jwt and personal token", b"denied for eyJhbGciOi.eyJzdWIi.c2ln and glpat-AbCd_123",
             "denied for *** and ***"),
            ("control characters", b"bad\x1b[31m red\tline", "bad [31m red line"),
            ("empty", b"  \n", ""),
        ]
        for label, stderr, expected in cases:
            with self.subTest(label):
                self.assertEqual(preparation.pull_cause(stderr), expected)
        long_cause = preparation.pull_cause(b"x" * 1000)
        self.assertEqual(len(long_cause), preparation.CAUSE_CHARS)
        self.assertTrue(long_cause.endswith("..."))

    def test_failed_pull_reports_the_classified_reason_and_leaves_nothing_pending(self):
        self.native.pull_exit = 1
        self.native.pull_stderr = b"Error response from daemon: manifest unknown: manifest unknown"
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:9.99", native=self.native)
        self.assertEqual(caught.exception.code, "image_pull_failed")
        self.assertEqual(caught.exception.exit_code, 12)
        self.assertEqual(caught.exception.details["reason"], "reference_not_found")
        self.assertEqual(preparation.pending(self.root), [])
        self.assertFalse(lock_is_held(self.root))

    def test_refusals_before_any_native_work(self):
        cases = [
            ("invalid reference", "-oops", None, "invalid_image"),
            ("url reference", "http://registry/x", None, "invalid_image"),
            ("disk below floor plus budget", "alpine:3.20", 5 * GIB + 1024 * 1024 * 1024 - 1, "insufficient_disk"),
        ]
        for label, reference, free, code in cases:
            with self.subTest(label):
                native = FakeNative(free_bytes=free if free is not None else 100 * GIB)
                with self.assertRaises(BrokerError) as caught:
                    preparation.pull(self.root, self.grant, reference, native=native)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(native.pulls, [])
                if free is not None:  # refused after an eviction that found nothing, with the numbers
                    self.assertEqual(caught.exception.details, {"available_bytes": free,
                                                                "required_bytes": 5 * GIB + 1024 * 1024 * 1024,
                                                                "evictable_bytes": 0})

    def test_closed_grant_cannot_prepare(self):
        write_grant(self.root, state="released")
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(caught.exception.code, "grant_closed")

    def test_a_grant_closed_by_its_release_after_admission_ends_the_job_before_native_work(self):
        grant_path = self.root / "state" / "grants" / f"{GID}.json"

        def release_starts(path):  # the last step of the admission: the release closes the grant right after it
            grant_path.write_text(json.dumps(dict(json.loads(grant_path.read_text()), closing="released")))
            return 100 * GIB

        self.native.disk_free = release_starts
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(caught.exception.code, "grant_closed")
        self.assertEqual(self.native.pulls, [])
        self.assertEqual(preparation.pending(self.root), [])
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual((job["state"], job["error_code"]), ("failed", "grant_closed"))

    def test_non_amd64_image_is_refused(self):
        self.native.images["arm:1"] = {"Id": image_id("2"), "Os": "linux", "Architecture": "arm64"}
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "arm:1", native=self.native)
        self.assertEqual(caught.exception.code, "unsupported_image_platform")

    def test_reference_from_docker_api_query(self):
        cases = [
            ({"fromImage": ["alpine"], "tag": ["3.20"]}, "alpine:3.20"),
            ({"fromImage": ["alpine"], "tag": ["sha256:" + "f" * 64]}, "alpine@sha256:" + "f" * 64),
            ({"fromImage": ["registry.example:5000/team/app"], "tag": ["1"]}, "registry.example:5000/team/app:1"),
        ]
        for query, expected in cases:
            with self.subTest(expected):
                self.assertEqual(preparation.reference_from_query(query), expected)
        with self.assertRaises(BrokerError) as caught:
            preparation.reference_from_query({"fromSrc": ["-"]})
        self.assertEqual(caught.exception.code, "invalid_pull")


class AdmissionEvictionTest(unittest.TestCase):
    """The ordinary steps' threshold (the floor plus the grant's budget on the root's filesystem) is today's whatever
    the other grants' reserves; short of it, what the image store keeps there is evicted first; the image steps' line
    counts the other live reserves of the same filesystem only."""

    def setUp(self):
        from types import SimpleNamespace
        from progon_server import config, diskledger, imagestore, store
        from tests.support import FakeClock, FakeDocker
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, disk_mib=1024)
        self.config = config.load(self.root)
        directory = Path(self.config.image_store)
        directory.mkdir(mode=0o700)
        (directory / "format").write_text("%d\n" % imagestore.FORMAT)
        self.docker = FakeDocker(FakeClock())
        self.docker.info["DockerRootDir"] = str(self.root)  # the daemon's data on the root's filesystem
        (directory / "anchor.json").write_text(json.dumps({"daemon_id": self.docker.info["ID"],
                                                           "path": str(directory)}))
        self.bound = imagestore.Store(directory, self.docker.info["ID"])
        self.native = FakeNative()
        self.native.eviction_docker = self.docker
        self.required = preparation.DISK_FLOOR_BYTES + preparation.Grant.from_record(self.grant).disk_bytes
        untag = self.docker.untag_image

        def freeing(tag, stop=None):  # the daemon's filesystem gets the image's bytes back
            size = (self.docker.images.get(tag) or {}).get("Size", 0)
            done = untag(tag)
            if done:
                self.native.free_bytes += size
            return done
        self.docker.untag_image = freeing
        diskledger.publish(Path(self.config.image_store), self.root, GID, preparation.Grant.from_record(self.grant).disk_bytes)
        store.open_path(self.root, GID).touch()
        self.SimpleNamespace, self.diskledger, self.store = SimpleNamespace, diskledger, store

    def key(self, n, size):
        from progon_server import imagestore
        key, image = ("%x" % n) * 64, "sha256:" + ("%x" % (n + 1)) * 64
        self.docker.images[imagestore.image_reference(key)] = {"Id": image, "Size": size, "Config": {"Labels": {}}}
        self.bound.write_record(key, {"key": key, "image_id": image, "used_at": "2026-01-0%dT00:00:00Z" % n,
                                      "projects": [["demo", "app"]]})
        return key

    def keys(self):
        return sorted(tag for tag in self.docker.images if tag.startswith("progon-image:"))

    def neighbour(self, budget, fs=None):
        """A live ordinary grant of another root of the daemon, its reserve on `fs` (default the root's)."""
        other = self.root / "other-root"
        (other / "state" / "grants").mkdir(parents=True, exist_ok=True)
        self.store.open_path(other, "f" * 32).touch()
        self.diskledger.publish(Path(self.config.image_store), other, "f" * 32, budget)
        if fs is not None:
            path = self.diskledger.reserve_path(self.bound.path, other, "f" * 32)
            path.write_text(json.dumps(dict(json.loads(path.read_text()), fs=fs)))

    def admit(self, free):
        self.native.free_bytes = free
        with preparation.preparation_lock(self.root, self.grant):
            preparation._admit(self.root, preparation.Grant.from_record(self.grant), self.native)

    def room(self, free):
        from progon_server import imagedisk
        statvfs = lambda path: self.SimpleNamespace(f_bavail=self.native.free_bytes, f_frsize=1)  # noqa: E731
        self.native.free_bytes = free
        return imagedisk.Room(self.bound, self.docker, GID, "demo", preparation.DISK_FLOOR_BYTES, statvfs=statvfs)

    def test_on_the_same_data_the_image_line_refuses_and_the_ordinary_threshold_admits_without_eviction(self):
        epsilon = 1024 * 1024
        self.neighbour(preparation.Grant.from_record(self.grant).disk_bytes + 2 * epsilon)  # its unused reserve is more than the slack
        key = self.key(1, 64 * GIB)
        self.admit(self.required + epsilon)  # today's threshold: admitted, nothing evicted
        self.assertEqual(self.keys(), ["progon-image:" + key])
        room = self.room(self.required + epsilon)
        room.require("docker", str(self.root))  # the image step's line: it evicts to reach it
        self.assertEqual(self.keys(), [])
        with self.assertRaises(Exception) as raised:
            self.room(self.required + epsilon).require("docker", str(self.root))  # nothing left to evict
        self.assertEqual(raised.exception.code, "image_insufficient_disk")
        self.assertEqual(raised.exception.details["fs"], "docker")
        self.assertEqual(raised.exception.details["required_bytes"],
                         preparation.DISK_FLOOR_BYTES + preparation.Grant.from_record(self.grant).disk_bytes + 2 * epsilon)
        self.assertEqual(raised.exception.details["evictable_bytes"], 0)

    def test_the_ordinary_threshold_holds_on_both_sides_of_its_boundary(self):
        self.neighbour(500 * GIB)
        self.admit(self.required)  # admitted as today, whatever the other reserves
        with self.assertRaises(BrokerError) as raised:
            self.admit(self.required - 1)  # nothing evictable: refused with the numbers
        self.assertEqual(raised.exception.code, "insufficient_disk")
        self.assertEqual(raised.exception.details, {"available_bytes": self.required - 1,
                                                    "required_bytes": self.required, "evictable_bytes": 0})

    def test_reserves_of_another_filesystem_change_neither_threshold(self):
        self.neighbour(500 * GIB, fs=os.stat(self.root).st_dev + 1)
        self.admit(self.required)
        self.room(preparation.DISK_FLOOR_BYTES).require("docker", str(self.root))

    def test_an_ordinary_pull_short_of_room_evicts_and_goes_on_in_the_same_call(self):
        from progon_server import imagedisk

        self.key(1, GIB)
        self.native.free_bytes = self.required - GIB
        disk_free = self.native.disk_free

        def free_on_root(path):
            self.assertEqual(Path(path), self.root)
            return disk_free(path)

        with mock.patch.object(self.native, "disk_free", side_effect=free_on_root), \
                mock.patch.object(imagedisk, "evictable", wraps=imagedisk.evictable) as inventory:
            result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(disk_free(self.root), self.required)
        inventory.assert_not_called()
        self.assertEqual(self.keys(), [])
        self.assertEqual(len(self.native.pulls), 1)
        self.assertEqual(ids(result), {"image_id": image_id("c"), "pulled": True})
        events = self.store.read_grant(self.root, GID).get("events") or []
        evicted = [event for event in events if event["kind"] == "image_evicted"]
        self.assertEqual(evicted[0]["details"]["evicted"], 1)

    def test_an_ordinary_preparation_stops_eviction_when_the_grant_closes_during_inventory(self):
        from progon_server import imagestore

        tag = imagestore.image_reference(self.key(1, 2 * GIB))
        grant = self.store.read_grant(self.root, GID)
        self.store.write_grant(self.root, dict(grant, open_file=True))
        inventory = self.docker.image_disk_usage

        def released(stop=None):
            self.store.close_grant(self.root, GID)
            if stop is not None:
                imagestore.check_stop(stop)
            return inventory()

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=released):
            with self.assertRaises(BrokerError) as caught:
                self.admit(self.required - GIB)

        self.assertEqual(caught.exception.code, "grant_closed")
        self.assertEqual(self.keys(), [tag])
        for lock in ("evict.lock", "ledger.lock"):
            with imagestore.attempt(self.bound.path / lock, shared=False) as entered:
                self.assertTrue(entered)

    def test_an_ordinary_pull_can_finish_removals_after_a_slow_eviction_lock_wait(self):
        from progon_server import imagedisk

        self.key(1, GIB)
        self.key(2, GIB)
        self.native.free_bytes = self.required - 2 * GIB
        now = 0.0
        lock, inventory = imagestore.Store.evict_lock, self.docker.image_disk_usage

        @contextlib.contextmanager
        def slow_lock(bound, shared, **options):
            nonlocal now
            with lock(bound, shared, **options):
                now += imagedisk.EVICTION_SECONDS - 1
                yield

        def discovery(stop=None):
            nonlocal now
            now += 0.75
            imagestore.check_stop(stop)
            return inventory()

        with mock.patch("time.monotonic", lambda: now), mock.patch.object(imagestore.Store, "evict_lock", slow_lock), \
                mock.patch.object(self.docker, "image_disk_usage", side_effect=discovery):
            result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(ids(result), {"image_id": image_id("c"), "pulled": True})
        self.assertEqual(self.keys(), [])

    def test_an_ordinary_pull_records_partial_eviction_before_docker_discovery_fails(self):
        from progon_server import imageoci
        from progon_server.errors import ProgonError
        from tests.test_imageoci import Image

        key = self.key(1, GIB)
        name = "key:" + key
        image = Image(self.root, "exported", [b"exported image layer"])
        imageoci.add(self.bound, image.path, name)
        before, freed = self.required - GIB, 512
        daemon_info = self.docker.daemon_info

        def discovery(stop=None):
            if name not in imageoci.roots(self.bound):
                raise ProgonError("docker_unavailable", "daemon info unavailable")
            return daemon_info(stop=stop)

        def disk_free(path):
            self.assertEqual(Path(path), self.root)
            return before if name in imageoci.roots(self.bound) else before + freed

        with mock.patch.object(self.docker, "daemon_info", side_effect=discovery), \
                mock.patch.object(self.native, "disk_free", side_effect=disk_free):
            with self.assertRaises(BrokerError) as caught:
                preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(caught.exception.code, "insufficient_disk")
        self.assertNotIn(name, imageoci.roots(self.bound))
        self.assertEqual(self.keys(), ["progon-image:" + key])
        events = self.store.read_grant(self.root, GID).get("events") or []
        evicted = [event["details"] for event in events if event["kind"] == "image_evicted"]
        self.assertEqual([(event["evicted"], event["freed_bytes"]) for event in evicted], [(1, freed)])

    def test_pull_reclaims_only_on_the_configured_docker_image_filesystem(self):
        from progon_server import buildcache

        configured = self.root / "configured-images"
        reported = self.root / "reported-images"
        config_file = self.root / "server.toml"
        config_file.write_text("docker_image_dir = %s\n%s" % (json.dumps(str(configured)), config_file.read_text()))
        self.docker.info["DockerRootDir"] = str(reported)
        root_device = os.stat(self.root).st_dev
        devices = {configured: root_device + 1, reported: root_device + 2}
        configured_image, reported_image, root_image = (image_id(digit) for digit in "456")
        for image in (configured_image, reported_image, root_image):
            self.docker.images[image] = {"Id": image, "Config": {}}
        buildcache.write(self.root, {
            configured_image: {"parent": None, "used_at": 1, "fs": devices[configured]},
            reported_image: {"parent": None, "used_at": 1, "fs": devices[reported]},
            root_image: {"parent": None, "used_at": 1, "fs": root_device},
        })

        stat = os.stat

        def stat_on_device(path, *args, **kwargs):
            if not isinstance(path, int) and Path(path) in devices:
                return self.SimpleNamespace(st_dev=devices[Path(path)])
            return stat(path, *args, **kwargs)

        def available(path):
            if Path(path) == configured and configured_image in self.docker.images:
                return self.required - 1
            return self.required

        with (mock.patch.object(os, "stat", side_effect=stat_on_device),
              mock.patch.object(self.native, "disk_free", side_effect=available)):
            result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertTrue(result["pulled"])
        self.assertNotIn(configured_image, self.docker.images)
        self.assertEqual(set(buildcache.read(self.root)), {reported_image, root_image})
        self.assertIn(reported_image, self.docker.images)
        self.assertIn(root_image, self.docker.images)

    def test_the_steps_measures_and_clock_are_the_doubles_not_the_machines(self):
        from progon_server import sourceroom
        self.native.free_bytes, self.native.free_inodes, self.native.time = 12345, 678, 1_900_000_000.0
        ctx = sourceroom.native_context(self.root, self.native)
        info = ctx.statvfs(self.root)
        self.assertEqual((info.f_bavail * info.f_frsize, info.f_favail, ctx.now()), (12345, 678, 1_900_000_000.0))

    def test_an_ordinary_step_eviction_cannot_help_is_refused_with_the_numbers(self):
        self.key(1, GIB // 2)
        with self.assertRaises(BrokerError) as raised:
            self.admit(self.required - GIB)
        self.assertEqual(raised.exception.code, "insufficient_disk")
        self.assertEqual(raised.exception.details, {"available_bytes": self.required - GIB // 2,
                                                    "required_bytes": self.required, "evictable_bytes": 0})

    def test_an_ordinary_step_reports_remaining_capacity_after_partial_eviction(self):
        from progon_server import imagedisk

        self.key(1, GIB)
        kept = self.key(2, GIB)
        self.neighbour(GIB)
        peer = self.root / "other-root"
        self.diskledger.claim(self.bound.path, peer, "f" * 32, os.stat(self.root).st_dev, GIB)
        config_file = self.root / "server.toml"
        config_file.write_text("docker_image_dir = %s\n%s" % (json.dumps(str(self.root)), config_file.read_text()))
        reported = self.root / "reported-images"
        self.docker.info["DockerRootDir"] = str(reported)
        device = imagedisk.device

        def image_device(path):
            return device(self.root) + 1 if Path(path) == reported else device(path)

        with mock.patch.object(imagedisk, "device", side_effect=image_device), self.assertRaises(BrokerError) as caught:
            self.admit(self.required - 2 * GIB)

        self.assertEqual(caught.exception.code, "insufficient_disk")
        self.assertEqual(caught.exception.details["available_bytes"], self.required - GIB)
        self.assertEqual(caught.exception.details["evictable_bytes"], GIB)
        self.assertEqual(self.keys(), ["progon-image:" + kept])


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root)
        self.native = FakeNative()
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}

    def test_abandoned_jobs_are_failed_by_the_flock_holder(self):
        dead = dead_pid()
        own = os.getpid()
        cases = [
            ("running without pid", {"state": "running"}),
            ("running with a dead pid", {"state": "running", "pid": dead, "ticks": "1"}),
            ("running with a reused pid", {"state": "running", "pid": own, "ticks": "not-the-start-time"}),
            ("build without pid", {"state": "running", "kind": "build"}),
            # An in-process job's request held the flock until its terminal write: a live, matching
            # pid (the long-lived broker) does not keep it running.
            ("in-process build of a live process", {"state": "running", "kind": "build", "pid": own,
                                                    "ticks": process_start_ticks(own), "holder": "inprocess",
                                                    "request_token": "0" * 16}),
            ("in-process commit", {"state": "running", "kind": "commit", "holder": "inprocess",
                                   "request_token": "1" * 16}),
        ]
        for index, (label, fields) in enumerate(cases):
            with self.subTest(label):
                job_id = "a" * 23 + str(index)
                stale_job(self.root, job_id, **fields)
                result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
                self.assertEqual(result["image_id"], image_id("1"))
                self.assertEqual(job_state(self.root, job_id), "failed")

    def test_abandoned_job_fails_with_the_code_of_its_kind(self):
        # A mismatched and a dead pid fail per kind.
        dead = dead_pid()
        for index, (kind, code) in enumerate((("pull", "image_pull_failed"), ("build", "image_build_failed"),
                                              ("commit", "image_commit_failed"))):
            with self.subTest(kind):
                job_id = "f" * 23 + str(index)
                stale_job(self.root, job_id, kind=kind, pid=dead, ticks="1")
                preparation.recover(self.root)
                record = job_record(self.root, job_id)
                self.assertEqual((record["state"], record["error_code"]), ("failed", code))

    def test_unknown_job_whose_process_lives_stays_unknown_and_blocks(self):
        own = os.getpid()
        stale_job(self.root, "9" * 24, state="unknown", pid=own, ticks=process_start_ticks(own), grant_id="e" * 32)
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual((caught.exception.code, caught.exception.details["state"]), ("preparation_pending", "unknown"))
        self.assertEqual(job_state(self.root, "9" * 24), "unknown")

    def test_unknown_job_is_never_rewritten_by_recovery(self):
        dead = dead_pid()
        cases = [("dead pid", {"pid": dead, "ticks": "1"}), ("no pid", {}),
                 ("in-process", {"kind": "build", "holder": "inprocess", "request_token": "2" * 16})]
        for index, (label, fields) in enumerate(cases):
            with self.subTest(label):
                job_id = "5" * 23 + str(index)
                stale_job(self.root, job_id, state="unknown", **fields)
                self.assertEqual(preparation.recover(self.root), [])
                self.assertEqual(job_state(self.root, job_id), "unknown")
                with self.assertRaises(BrokerError) as caught:
                    preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
                self.assertEqual(caught.exception.code, "preparation_pending")
                self.assertEqual(job_state(self.root, job_id), "unknown")
                (self.root / "state" / "preparations" / f"{job_id}.json").unlink()

    def test_running_job_of_a_live_pid_without_stored_ticks_is_left_running(self):
        own = os.getpid()
        stale_job(self.root, "6" * 24, pid=own, ticks=None, grant_id="e" * 32)
        self.assertEqual(preparation.recover(self.root), [])
        self.assertEqual(job_state(self.root, "6" * 24), "running")

    def test_pending_refusal_names_the_blocking_job(self):
        stale_job(self.root, "8" * 24, state="unknown", reference="registry.example/team/app:7", grant_id="e" * 32)
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        details = caught.exception.details
        self.assertEqual({key: details[key] for key in ("job_id", "kind", "image", "grant_id", "state")},
                         {"job_id": "8" * 24, "kind": "pull", "image": "registry.example/team/app:7",
                          "grant_id": "e" * 32, "state": "unknown"})

    def test_live_job_blocks_the_vm_and_is_left_running(self):
        own = os.getpid()
        stale_job(self.root, "b" * 24, pid=own, ticks=process_start_ticks(own), grant_id="e" * 32)
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
        self.assertEqual(caught.exception.code, "preparation_pending")
        self.assertEqual(caught.exception.exit_code, 10)
        self.assertEqual(caught.exception.details["job_id"], "b" * 24)
        self.assertFalse(caught.exception.details["same_grant"])
        self.assertEqual(job_state(self.root, "b" * 24), "running")

    def test_a_request_waits_for_the_lock_of_another_preparation(self):
        import threading
        (self.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        threading.Timer(0.5, lambda: os.close(fd)).start()  # the other preparation ends: closing releases the flock
        self.assertGreater(preparation.REQUEST_WAIT_SECONDS, preparation.WAIT_SECONDS)
        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, wait_seconds=10)
        self.assertIn("image_id", result)  # it waited for the lock instead of failing with preparation_busy

    def test_no_recovery_without_the_flock(self):
        stale_job(self.root, "c" * 24)
        (self.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIsNone(preparation.recover(self.root))
        with self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, wait_seconds=0.3)
        self.assertEqual(caught.exception.code, "preparation_busy")
        self.assertEqual(job_state(self.root, "c" * 24), "running")
        self.assertEqual([job["job_id"] for job in preparation.pending(self.root)], ["c" * 24])

    def test_recover_with_a_free_flock_fails_the_abandoned_job(self):
        stale_job(self.root, "d" * 24)
        recovered = preparation.recover(self.root)
        self.assertEqual([job["job_id"] for job in recovered], ["d" * 24])
        self.assertEqual(preparation.pending(self.root), [])

    def test_terminal_jobs_of_vanished_grants_are_pruned(self):
        stale_job(self.root, "e" * 24, state="succeeded", grant_id="9" * 32)
        preparation.recover(self.root)
        self.assertFalse((self.root / "state" / "preparations" / ("e" * 24 + ".json")).exists())


class UnknownExpiryTest(unittest.TestCase):
    """An `unknown` job ends by itself once its process is gone and it has been unknown for the settle time."""

    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root)
        self.native = FakeNative()
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        self.now = 1_800_000_000.0

    def unknown(self, job_id, since, **fields):
        stale_job(self.root, job_id, state="unknown", error_code="image_pull_timeout", unknown_epoch=since,
                  **dict({"pid": dead_pid(), "ticks": "1"}, **fields))

    def test_a_settled_unknown_job_whose_process_is_gone_fails_and_preparation_resumes(self):
        self.unknown("7" * 24, self.now - preparation.UNKNOWN_SETTLE_SECONDS)
        recovered = preparation.recover(self.root, now=self.now)
        self.assertEqual([job["job_id"] for job in recovered], ["7" * 24])
        record = job_record(self.root, "7" * 24)
        self.assertEqual((record["state"], record["reason"], record["error_code"]),
                         ("failed", "unknown_expired", "image_pull_timeout"))
        self.assertIsNotNone(record["finished_at"])
        from progon_server import store
        events = [e for e in store.read_grant(self.root, GID).get("events") or [] if
                  e["kind"] == "preparation_unknown_expired"]
        self.assertEqual(len(events), 1)
        self.assertIn("7" * 24, events[0]["message"])
        self.assertEqual(preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)["image_id"],
                         image_id("1"))

    def test_a_full_disk_while_a_cleanup_expires_an_unknown_job_lets_the_cleanup_go_on(self):
        import errno
        from unittest import mock
        from progon_server import store
        real_time = preparation.time.time
        preparation.time.time = lambda: self.now
        self.addCleanup(setattr, preparation.time, "time", real_time)
        self.unknown("3" * 24, self.now - preparation.UNKNOWN_SETTLE_SECONDS)
        full = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(preparation, "_write_job", side_effect=full):
            preparation.cleanup_fence(self.root, GID)  # the job is over: the cleanup is not held
        self.assertEqual(job_state(self.root, "3" * 24), "unknown")  # nothing was written
        preparation.cleanup_fence(self.root, GID)  # with room again a later pass ends it, once
        self.assertEqual(job_record(self.root, "3" * 24)["reason"], "unknown_expired")
        preparation.cleanup_fence(self.root, GID)
        events = [e for e in store.read_grant(self.root, GID).get("events") or []
                  if e["kind"] == "preparation_unknown_expired"]
        self.assertEqual(len(events), 1)

    def test_a_cleanup_is_held_by_an_unknown_job_whose_process_lives(self):
        import errno
        from unittest import mock
        own = os.getpid()
        self.unknown("2" * 24, self.now - preparation.UNKNOWN_SETTLE_SECONDS - 10 ** 6,
                     pid=own, ticks=process_start_ticks(own))
        for full in (False, True):
            with self.subTest(full_disk=full):
                patch = mock.patch.object(preparation, "_write_job",
                                          side_effect=OSError(errno.ENOSPC, "No space left on device")) if full \
                    else mock.patch.object(preparation, "_write_job", wraps=preparation._write_job)
                with patch, self.assertRaises(BrokerError) as caught:
                    preparation.cleanup_fence(self.root, GID)
                self.assertEqual(caught.exception.code, "preparation_pending")
                self.assertEqual(job_state(self.root, "2" * 24), "unknown")

    def test_a_pull_past_its_deadline_is_freed_by_a_later_preparation(self):
        # the whole path: the pull that times out records when it became unknown; a preparation after the settle time
        # ends it and goes on
        stale_job(self.root, "6" * 24, state="unknown", error_code="image_pull_timeout",
                  unknown_epoch=self.now - preparation.UNKNOWN_SETTLE_SECONDS - 1)
        real_time = preparation.time.time
        preparation.time.time = lambda: self.now
        self.addCleanup(setattr, preparation.time, "time", real_time)
        self.assertEqual(preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)["image_id"],
                         image_id("1"))
        self.assertEqual(job_record(self.root, "6" * 24)["reason"], "unknown_expired")

    def test_it_stays_unknown_before_its_time_while_its_process_lives_or_with_the_clock_set_back(self):
        own = os.getpid()
        settled = self.now - preparation.UNKNOWN_SETTLE_SECONDS
        cases = [("too early", self.now - preparation.UNKNOWN_SETTLE_SECONDS + 1, {}),
                 ("process lives", settled, {"pid": own, "ticks": process_start_ticks(own)}),
                 ("clock set back", self.now + 60, {})]
        for index, (label, since, fields) in enumerate(cases):
            with self.subTest(label):
                job_id = "4" * 23 + str(index)
                self.unknown(job_id, since, **fields)
                self.assertEqual(preparation.recover(self.root, now=self.now), [])
                self.assertEqual(job_state(self.root, job_id), "unknown")
                with self.assertRaises(BrokerError) as caught:
                    preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)
                self.assertEqual(caught.exception.code, "preparation_pending")
                (self.root / "state" / "preparations" / f"{job_id}.json").unlink()

    def test_a_record_of_an_older_server_is_timed_from_its_last_write(self):
        stale_job(self.root, "5" * 24, state="unknown", pid=dead_pid(), ticks="1")
        path = self.root / "state" / "preparations" / ("5" * 24 + ".json")
        written = path.stat().st_mtime
        self.assertEqual(preparation.recover(self.root, now=written + 60), [])
        self.assertEqual(job_state(self.root, "5" * 24), "unknown")
        os.utime(path, (written - preparation.UNKNOWN_SETTLE_SECONDS, written - preparation.UNKNOWN_SETTLE_SECONDS))
        self.assertEqual([job["job_id"] for job in preparation.recover(self.root, now=written)], ["5" * 24])
        self.assertEqual(job_record(self.root, "5" * 24)["reason"], "unknown_expired")

    def test_the_pull_that_times_out_records_when_it_became_unknown(self):
        from unittest import mock
        self.native.images.pop("alpine:3.20")
        self.native.pull_seconds = 30  # the registry does not answer
        with mock.patch.object(preparation, "PULL_SECONDS", 0.3), self.assertRaises(BrokerError) as caught:
            preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native, now=lambda: self.now)
        self.assertEqual(caught.exception.code, "image_pull_timeout")
        job = preparation.pending(self.root)[0]
        self.assertEqual((job["state"], job["unknown_epoch"]), ("unknown", self.now))


class ClearTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root)
        self.native = FakeNative()
        self.native.images["alpine:3.20"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}

    def test_operator_clears_an_unknown_job_and_preparation_resumes(self):
        stale_job(self.root, "3" * 24, state="unknown", error_code="image_pull_timeout")
        result = preparation.clear(self.root, "3" * 24)
        self.assertEqual((result["job_id"], result["state"], result["reason"]), ("3" * 24, "failed", "operator_cleared"))
        record = job_record(self.root, "3" * 24)
        self.assertEqual((record["state"], record["reason"], record["error_code"]),
                         ("failed", "operator_cleared", "image_pull_timeout"))
        self.assertIsNotNone(record["finished_at"])
        self.assertEqual(preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)["image_id"],
                         image_id("1"))

    def test_clear_refuses_anything_but_an_unknown_job(self):
        own = os.getpid()
        stale_job(self.root, "4" * 24, pid=own, ticks=process_start_ticks(own))
        stale_job(self.root, "2" * 24, state="succeeded")
        cases = [("running", "4" * 24, "job_not_unknown", "running"), ("terminal", "2" * 24, "job_not_unknown", "succeeded"),
                 ("missing", "0" * 24, "unknown_job", None), ("not an id", "../grants/x", "invalid_arguments", None)]
        for label, job_id, code, state in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    preparation.clear(self.root, job_id)
                self.assertEqual(caught.exception.code, code)
                if state is not None:
                    self.assertEqual(job_state(self.root, job_id), state)

    def test_clear_waits_for_the_flock(self):
        stale_job(self.root, "1" * 24, state="unknown")
        (self.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaises(BrokerError) as caught:
            preparation.clear(self.root, "1" * 24, wait_seconds=0.3)
        self.assertEqual(caught.exception.code, "preparation_busy")
        self.assertEqual(job_state(self.root, "1" * 24), "unknown")


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root(cpu=4, memory_mib=4096, disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, cpu=4, memory_mib=4096, disk_mib=1024)
        self.native = FakeNative()
        self.context = tar_bytes([("Dockerfile", b"FROM scratch\n"), ("app", None), ("app/main.py", b"print(1)\n")])

    def test_a_classic_build_reports_progress_during_a_long_lock_wait_and_then_builds(self):
        from progon_server import config
        from tests.support import Site

        peer = Site(self, toml=(self.root / "server.toml").read_text())
        bound = imagestore.bind(config.load(self.root), peer.docker)
        self.native.eviction_docker = peer.docker
        for path in (preparation.lock_path(self.root), bound.path / "builds-admission.lock",
                     bound.path / "builds.lock"):
            with self.subTest(lock=path.name), contextlib.ExitStack() as holder:
                holder.enter_context(imagestore.hold(path, shared=False))
                elapsed, status = 0.0, []

                def advance(seconds):
                    nonlocal elapsed
                    elapsed += seconds
                    if elapsed >= 65:
                        holder.close()

                def output(line):
                    if elapsed < 65 and json.loads(line).get("status"):
                        status.append(elapsed)

                result = preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({}),
                                           native=self.native, caps=lambda: (1.0, GIB), network="pg-net",
                                           on_output=output, monotonic=lambda: elapsed, sleep=advance)

                self.assertIn("image_id", result)
                self.assertGreaterEqual(elapsed, 65)
                samples = [0, *status, 65]
                for before, after in zip(samples, samples[1:]):
                    self.assertLessEqual(round(after - before, 6), 10)

    def test_classic_build_shares_one_wait_budget_between_preparation_and_recovery(self):
        from progon_server import config
        from tests.support import Site

        peer = Site(self, toml=(self.root / "server.toml").read_text())
        bound = imagestore.bind(config.load(self.root), peer.docker)
        self.native.eviction_docker = peer.docker
        elapsed = 0.0
        status = []
        with imagestore.hold(bound.path / "builds-admission.lock", shared=False), contextlib.ExitStack() as holder:
            holder.enter_context(preparation.preparation_lock(self.root, None, 0))

            def advance(seconds):
                nonlocal elapsed
                elapsed += seconds
                if elapsed >= 3:
                    holder.close()

            with self.assertRaises(BrokerError) as caught:
                preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({}),
                                  native=self.native, caps=lambda: (1.0, GIB), network="pg-net",
                                  on_output=lambda line: status.append(json.loads(line)), wait_seconds=5,
                                  monotonic=lambda: elapsed, sleep=advance)

        self.assertEqual(caught.exception.code, "preparation_busy")
        self.assertAlmostEqual(elapsed, 5)
        self.assertEqual(len([line for line in status if "status" in line]), 2)
        self.assertEqual(self.native.builds, [])

    def test_the_last_of_two_builds_of_a_tag_within_a_second_is_its_alias(self):
        options = preparation.parse_build_query({"t": ["myapp:1"]})
        with SameSecond():
            results = [preparation.build(self.root, self.grant, self.context, options, native=self.native,
                                         caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net",
                                         on_output=lambda line: None) for _ in range(2)]
        self.assertNotEqual(results[0]["image_tag"], results[1]["image_tag"])
        self.assertEqual(preparation.image_aliases(self.root, GID), {"myapp:1": results[1]["image_tag"]})
        self.assertEqual(preparation.tag_names(self.root, GID)[results[1]["image_tag"]], ["myapp:1"])

    def test_a_job_record_without_seq_comes_before_every_record_with_one(self):
        # a grant whose first build a server before `seq` recorded: the build after the update is the later one
        options = preparation.parse_build_query({"t": ["myapp:1"]})
        build = lambda: preparation.build(self.root, self.grant, self.context, options, native=self.native,
                                          caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net",
                                          on_output=lambda line: None)
        with SameSecond():
            old = build()
            record = preparation.grant_jobs(self.root, GID)[0]
            record.pop("seq", None)
            preparation._write_job(self.root, record)
            new = build()
        self.assertEqual(preparation.image_aliases(self.root, GID), {"myapp:1": new["image_tag"]})
        self.assertNotEqual(old["image_tag"], new["image_tag"])

    def test_build_holds_its_reservation_while_running_and_registers_the_alias(self):
        seen = {}

        def during():
            seen["reservation"] = preparation.held_reservation(self.root, GID)
            seen["locked"] = lock_is_held(self.root)

        self.native.during_native = during
        options = preparation.parse_build_query({"t": ["myapp:1"]})
        output = []
        result = preparation.build(self.root, self.grant, self.context, options, native=self.native,
                                   caps=lambda: (2.0, 2048 * 1024 * 1024), network="pg-net", on_output=output.append)
        self.assertEqual(seen["reservation"], (2.0, 2048 * 1024 * 1024))
        self.assertTrue(seen["locked"])
        self.assertEqual(preparation.held_reservation(self.root, GID), (0.0, 0))
        self.assertTrue(result["image_tag"].startswith("pg-0123456789ab/build:"))
        self.assertEqual(preparation.image_aliases(self.root, GID), {"myapp:1": result["image_tag"]})
        query = self.native.builds[0]
        self.assertEqual((query["cpuquota"], query["cpuperiod"], query["memory"], query["memswap"]),
                         ("200000", "100000", str(2048 * 1024 * 1024), str(2048 * 1024 * 1024)))
        self.assertEqual(json.loads(query["labels"])["progon.grant"], GID)
        self.assertEqual(query["networkmode"], "pg-net")
        self.assertTrue(output)

    def test_build_protects_peer_cache_while_its_binding_query_is_unanswered(self):
        from progon_server import buildcache, config
        from progon_server.errors import ProgonError
        from tests.support import Site

        peer = Site(self, toml=(self.root / "server.toml").read_text())
        imagestore.bind(config.load(peer.root), peer.docker)
        cached = image_id("e")
        peer.docker.images[cached] = {"Id": cached, "Config": {"Labels": {}}}
        buildcache.write(peer.root, {cached: {"parent": None, "used_at": 0}})
        self.native.eviction_docker = peer.docker
        inspect_volume = peer.docker.inspect_volume
        cache_turns = []

        def during_build():
            with mock.patch.object(peer.docker, "inspect_volume", wraps=inspect_volume):
                cache_turns.append(peer.ok(peer.call("gc"))["build_cache"])

        self.native.during_native = during_build
        with mock.patch.object(peer.docker, "inspect_volume",
                               side_effect=ProgonError("docker_unavailable", "daemon query failed")):
            result = preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({}),
                                       native=self.native, caps=lambda: (1.0, 512 * 1024 * 1024),
                                       network="pg-net", on_output=lambda line: None)
            peer.ok(peer.call("gc"))
            self.assertIn(cached, peer.docker.images)
        self.assertEqual(result["image_id"], image_id("d"))
        self.assertEqual([turn.get("skipped") for turn in cache_turns], ["builds_running"])
        self.assertIn(cached, peer.docker.images)
        peer.ok(peer.call("gc"))
        self.assertNotIn(cached, peer.docker.images)

    def test_a_failed_build_names_its_sanitized_cause_and_releases_the_reservation(self):
        self.native.build_error = "failed to compute cache key:\n  password=hunter2 not found"
        with self.assertRaises(BrokerError) as caught:
            preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({}),
                              native=self.native, caps=lambda: (1.0, 512 * 1024 * 1024), network="n",
                              on_output=lambda _: None)
        error = caught.exception
        self.assertEqual((error.code, error.http_status), ("image_build_failed", 503))
        self.assertEqual(error.details, {"cause": "failed to compute cache key: password=*** not found"})
        self.assertEqual(error.message, "Image build failed: failed to compute cache key: password=*** not found")
        self.assertEqual(preparation.held_reservation(self.root, GID), (0.0, 0))

    def test_a_runner_image_is_the_pulled_image_plus_the_setup_commands_run_as_root(self):
        self.native.images["node:22"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        commands = ["apt-get update && apt-get install -y qpdf", "echo 'it'\"s\"\nok"]
        result = preparation.derive(self.root, self.grant, "node:22", commands, "grant", native=self.native)
        query = self.native.builds[0]
        self.assertTrue(result["image_tag"].startswith("pg-0123456789ab/build:"))
        self.assertEqual((query["networkmode"], query["memory"]), ("default", str(4096 * 1024 * 1024 - 512 * 1024 * 1024)))
        text = preparation.setup_dockerfile("docker.io/library/node:22", commands)
        self.assertEqual(text.splitlines()[:2], ["FROM docker.io/library/node:22", "USER root"])
        self.assertEqual([json.loads(line[4:]) for line in text.splitlines()[2:]],
                         [["/bin/sh", "-c", c] for c in commands])  # a newline or quote stays inside its command
        preparation.derive(self.root, self.grant, "node:22", commands, "none", native=self.native)
        self.assertEqual(self.native.builds[1]["networkmode"], "none")

    def test_setup_commands_are_validated(self):
        for bad in ([], "apt-get", [""], [1], ["x"] * 33, ["a\0b"], ["x" * 70000]):
            with self.subTest(bad=bad), self.assertRaises(BrokerError) as caught:
                preparation.setup_dockerfile("node:22", bad)
            self.assertEqual(caught.exception.code, "invalid_setup")

    def test_build_and_commit_record_an_in_process_holder_not_the_server_pid(self):
        seen = []

        def during():
            seen.extend(preparation.pending(self.root))

        self.native.during_native = during
        preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({}), native=self.native,
                          caps=lambda: (1.0, 512 * 1024 * 1024), network="n", on_output=lambda _: None)
        self.assertEqual(len(seen), 1)
        self.assertEqual((seen[0]["holder"], seen[0]["pid"], seen[0]["pid_start_ticks"]), ("inprocess", None, None))
        self.assertRegex(seen[0]["request_token"], r"^[0-9a-f]{16}$")
        result = preparation.commit(self.root, self.grant, "c" * 64, requested="snap:1", pause=False, comment="",
                                    author="", native=self.native)
        record = job_record(self.root, result["job_id"])
        self.assertEqual((record["holder"], record["pid"], record["state"]), ("inprocess", None, "succeeded"))

    def test_a_commit_whose_image_could_not_be_inspected_still_names_it_for_the_release(self):
        def silent(reference):
            raise TimeoutError("timed out")

        self.native.image_inspect = silent
        with self.assertRaises(BrokerError):
            preparation.commit(self.root, self.grant, "c" * 64, requested="snap:1", pause=False, comment="", author="",
                               native=self.native)
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual((job["state"], job["image_id"]), ("failed", image_id("e")))
        self.assertEqual(preparation.grant_image_ids(self.root, GID), set())  # not an image the run may use

    def test_removed_alias_releases_the_image_tag(self):
        options = preparation.parse_build_query({"t": ["myapp:1"]})
        result = preparation.build(self.root, self.grant, self.context, options, native=self.native,
                                   caps=lambda: (1.0, 512 * 1024 * 1024), network="n", on_output=lambda _: None)
        self.assertTrue(preparation.remove_alias(self.root, GID, "myapp:1", result["job_id"]))
        self.assertEqual(preparation.image_aliases(self.root, GID), {})
        self.assertFalse(preparation.remove_alias(self.root, GID, "myapp:1", result["job_id"]))

    def test_a_name_given_again_is_the_latest_binding_and_its_removal_brings_no_older_back(self):
        options = preparation.parse_build_query({"t": ["myapp:1"]})
        first, second = (preparation.build(self.root, self.grant, self.context, options, native=self.native,
                                           caps=lambda: (1.0, 512 * 1024 * 1024), network="n", on_output=lambda _: None)
                         for _ in range(2))
        self.assertEqual(preparation.image_aliases(self.root, GID), {"myapp:1": second["image_tag"]})
        # The older binding's removal leaves the name where the later build put it.
        self.assertTrue(preparation.remove_alias(self.root, GID, "myapp:1", first["job_id"]))
        self.assertEqual(preparation.image_aliases(self.root, GID), {"myapp:1": second["image_tag"]})
        # The later one's removal takes the name: like a Docker tag, it does not go back to the image it named before.
        self.assertTrue(preparation.remove_alias(self.root, GID, "myapp:1", second["job_id"]))
        self.assertEqual(preparation.image_aliases(self.root, GID), {})

    def test_context_refusals(self):
        cases = [
            ("absolute path", [("Dockerfile", b"x"), ("/etc/passwd", b"x")], "absolute_path"),
            ("traversal", [("Dockerfile", b"x"), ("../up", b"x")], "parent_traversal"),
            ("git directory", [("Dockerfile", b"x"), (".git/config", b"x")], "protected_name"),
            ("netrc", [("Dockerfile", b"x"), ("home/.netrc", b"x")], "protected_name"),
            ("symlink", [("Dockerfile", b"x"), ("link", ("symlink", "/etc"))], "unsupported_member_type"),
            ("no dockerfile", [("main.py", b"x")], "dockerfile_missing"),
        ]
        options = preparation.parse_build_query({})
        for label, members, rule in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    preparation.build(self.root, self.grant, tar_bytes(members), options, native=self.native,
                                      caps=lambda: (1.0, 64 * 1024 * 1024), network="n", on_output=lambda _: None)
                self.assertEqual(caught.exception.code, "invalid_build_context")
                self.assertEqual(caught.exception.details["rule"], rule)
        self.assertEqual(self.native.builds, [])

    def test_a_dockerfile_with_a_label_of_the_servers_namespace_is_refused(self):
        options = preparation.parse_build_query({"dockerfile": ["sub/Dockerfile"]})
        for line in (b"LABEL progon.grant=x", b"LABEL a=b \"progon.owner\"=x", b"ONBUILD LABEL progon.role x"):
            with self.subTest(line):
                context = tar_bytes([("./sub/Dockerfile", b"FROM scratch\n" + line + b"\n")])
                with self.assertRaises(BrokerError) as caught:
                    preparation.build(self.root, self.grant, context, options, native=self.native,
                                      caps=lambda: (1.0, 64 * 1024 * 1024), network="n", on_output=lambda _: None)
                self.assertEqual((caught.exception.code, caught.exception.details), ("invalid_build", {"field": "labels"}))
        self.assertEqual(self.native.builds, [])

    def test_build_query_refusals(self):
        cases = [
            ({"memory": ["1073741824"]}, "build_limits_from_grant"),
            ({"cpuquota": ["50000"]}, "build_limits_from_grant"),
            ({"version": ["2"]}, "buildkit_unsupported"),
            ({"pull": ["1"]}, "unsupported_build_option"),
            ({"networkmode": ["host"]}, "unsafe_build_network"),
            ({"cgroupparent": ["/x"]}, "unsupported_build_option"),
            ({"squash": ["1"]}, "unsupported_build_option"),
            ({"dockerfile": ["../Dockerfile"]}, "invalid_build"),
            ({"labels": [json.dumps({"progon.grant": "x"})]}, "invalid_build"),
        ]
        for query, code in cases:
            with self.subTest(query):
                with self.assertRaises(BrokerError) as caught:
                    preparation.parse_build_query(query)
                self.assertEqual(caught.exception.code, code)

    def test_the_query_of_the_docker_cli_classic_builder_is_accepted(self):
        # Captured from `DOCKER_BUILDKIT=0 docker build -t app:1 ctx` of Docker CLI 29.9.3, the shim's fallback
        # without python3: POST /v1.43/build?dockerfile=Dockerfile&t=app%3A1&version=1, X-Registry-Config: e30=
        query = urllib.parse.parse_qs("dockerfile=Dockerfile&t=app%3A1&version=1", keep_blank_values=True)
        options = preparation.parse_build_query(query)
        self.assertEqual((options.dockerfile, options.tags), ("Dockerfile", ["app:1"]))

    def test_build_caps_leave_room_for_one_default_create(self):
        mib = 1024 * 1024
        self.assertEqual(preparation.build_caps(4, 4096 * mib, 1, 1024 * mib), (2.0, 2560 * mib))
        # Too little for the headroom: the whole remainder builds.
        self.assertEqual(preparation.build_caps(2, 1024 * mib, 1.5, 768 * mib), (0.5, 256 * mib))
        with self.assertRaises(BrokerError) as caught:
            preparation.build_caps(2, 1024 * mib, 2, 512 * mib)
        self.assertEqual(caught.exception.code, "build_budget_exceeded")


    def test_build_caps_refuse_a_remainder_below_the_minimum_memory(self):
        mib = 1024 * 1024
        with self.assertRaises(BrokerError) as caught:
            preparation.build_caps(2, 1024 * mib, 1, 1020 * mib)
        self.assertEqual(caught.exception.code, "build_budget_exceeded")

    def test_reservation_is_held_until_the_build_has_a_known_outcome(self):
        # `unknown` keeps the reservation, terminal states release it.
        mib = 1024 * 1024
        directory = self.root / "state" / "preparations"
        directory.mkdir(parents=True, exist_ok=True)
        cases = [("running", (1.5, 256 * mib)), ("unknown", (1.5, 256 * mib)),
                 ("succeeded", (0.0, 0)), ("failed", (0.0, 0))]
        for state, held in cases:
            with self.subTest(state):
                (directory / ("7" * 24 + ".json")).write_text(json.dumps({
                    "job_id": "7" * 24, "grant_id": GID, "kind": "build", "state": state,
                    "started_at": "2026-11-16T00:00:00+00:00", "reservation": {"cpu": 1.5, "memory_bytes": 256 * mib}}))
                self.assertEqual(preparation.held_reservation(self.root, GID), held)


if __name__ == "__main__":
    unittest.main()
