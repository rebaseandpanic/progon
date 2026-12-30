"""Grant lifecycle through the command line: acquire, idempotency, admission, deadlines, status, gc."""

import contextlib
import errno
import fcntl
import json
import math
import os
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import grants, history, store
from progon_server.errors import ProgonError
from tests.support import (START, HistoryLockGuard, Site, failing_open, fd_path, held_history_lock, host_sample,
                           make_tar)

MIB = 1024 * 1024
REFUSAL_KEYS = {"v", "kind", "at", "owner", "project", "cpu", "memory_mib", "disk_mib", "refusal", "resources"}


def refusal_lines(root):
    lines = []
    directory = history.history_dir(root)
    if directory.is_dir():
        for path in sorted(directory.glob("*" + history.SUFFIX)):
            lines.extend(line for line in history.read_file(path)[0] if line.get("kind") == "refusal")
    return lines


def with_sampler(site, sampler):
    """Every context of `site` samples the host with `sampler` (the seam between acquire's two looks at the drain)."""
    make = site.context

    def context(root, config):
        ctx = make(root, config)
        ctx.sampler = sampler
        return ctx

    site.context = context


class AcquireTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_acquire_creates_an_offered_grant_with_its_workdir(self):
        code, document = self.site.acquire()
        self.assertEqual(code, 0)
        gid = document["grant_id"]
        self.assertRegex(gid, r"^[0-9a-f]{32}$")
        self.assertEqual(document["workdir"], str(self.site.root / "runs" / gid))
        self.assertEqual(document["activation_deadline"], store.iso(START + 900))
        marker = json.loads((self.site.root / "runs" / gid / ".owner").read_text())
        self.assertEqual(marker, {"grant_id": gid, "owner": "alice"})
        stored = self.site.stored(document)
        self.assertEqual(stored["state"], "offered")
        self.assertNotIn(document["token"], json.dumps(stored))

    def test_same_request_key_returns_the_same_grant_with_a_new_token(self):
        first = self.site.grant()
        code, second = self.site.acquire()
        self.assertEqual(code, 0)
        self.assertEqual(second["grant_id"], first["grant_id"])
        self.assertTrue(second["replayed"])
        old_code, old_document, _ = self.site.call("diagnostics", *self.site.cred(first))
        self.assertEqual((old_code, old_document["error"]["code"]), (3, "invalid_credential"))
        new_code, _, _ = self.site.call("diagnostics", *self.site.cred(second))
        self.assertEqual(new_code, 0)

    def test_same_request_key_with_another_budget_is_a_conflict(self):
        self.site.grant()
        code, document = self.site.acquire(cpu="3")
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_request_over_host_capacity_is_refused_with_details(self):
        self.site.sample = host_sample(cpu_total=8)
        code, document = self.site.acquire(cpu="20")
        self.assertEqual(code, 10)
        error = document["error"]
        self.assertEqual(error["code"], "insufficient_capacity")
        self.assertEqual(error["details"]["kind"], "exceeds_static_cap")
        self.assertEqual(error["details"]["requested"]["cpu"], 20.0)

    def test_unstarted_grants_hold_their_budget_against_the_next_acquire(self):
        self.site.sample = host_sample(cpu_total=8)
        first = self.site.grant(key="one", cpu="4", task="first-task")
        code, document = self.site.acquire(key="two", cpu="4")
        self.assertEqual(code, 10)
        details = document["error"]["details"]
        self.assertEqual(details["kind"], "transient_shortage")
        self.assertEqual(details["room"]["cpu"], 2.0)
        self.assertEqual(details["holders"], [{"grant_id": first["grant_id"], "task": "first-task", "cpu": 4.0,
                                               "memory_mib": 2048}])

    def test_tokens_can_be_passed_as_a_separate_command_line_value(self):
        # `--token T` breaks for a T that starts with "-": argparse reads it as an option.
        self.site.sample = host_sample(cpu_total=1000, memory_available_mib=10 ** 7)
        for number in range(100):
            grant = self.site.grant(key="key-%d" % number, cpu="1", memory="64", disk="1")
            self.assertFalse(grant["token"].startswith("-"))
        code, _, _ = self.site.call("diagnostics", *self.site.cred(grant))
        self.assertEqual(code, 0)

    def test_invalid_budget_is_a_usage_error(self):
        for option, field, value in (("cpu", "cpu", "0"), ("memory", "memory_mib", "5"), ("disk", "disk_mib", "0")):
            with self.subTest(field=field):
                code, document = self.site.acquire(**{option: value})
                self.assertEqual(code, 2)
                self.assertEqual(document["error"]["code"], "invalid_arguments")
                self.assertEqual(document["error"]["details"]["field"], field)

    def test_acquire_names_the_invalid_request_field(self):
        valid = {"owner": "alice", "request_key": "request-1", "project": "demo", "task": "unit"}
        cases = [("owner", ""), ("request_key", ""), ("project", ""), ("task", ""), ("request_key", "k" * 257)]
        for field, value in cases:
            with self.subTest(field=field, length=len(value)):
                supplied = dict(valid, **{field: value})
                text = [f"--{name.replace('_', '-')}={argument}" for name, argument in supplied.items()]
                code, document, _ = self.site.call("acquire", *text, "--cpu", "2", "--memory-mib", "2048",
                                                   "--disk-mib", "1024")
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]["field"]),
                                 (2, "invalid_arguments", field))
        status = self.site.ok(self.site.call("status", "--owner", "alice"))
        self.assertEqual(status["active_grants"], 0)
        self.assertFalse(self.site.grant(key="k" * 256)["replayed"])


class RepositoryTest(unittest.TestCase):
    """`acquire --repository` (protocol §3): kept in the grant's record, shown in `status`, no part of a replay's
    comparison; `status` names the feature for a client to know before it asks."""

    URL = "https://git.example.org/team/demo.git"

    def setUp(self):
        self.site = Site(self)

    def test_the_repository_is_kept_in_the_record_and_shown_with_the_callers_grant_in_status(self):
        named = self.site.grant(key="named", repository=self.URL)
        unnamed = self.site.grant(key="unnamed")
        self.assertEqual(self.site.stored(named)["repository"], self.URL)
        self.assertNotIn("repository", self.site.stored(unnamed))
        own = {g["grant_id"]: g for g in self.site.ok(self.site.call("status", "--owner", "alice"))["own"]}
        self.assertEqual((own[named["grant_id"]]["repository"], own[unnamed["grant_id"]]["repository"]),
                         (self.URL, None))

    def test_status_and_hello_name_the_feature(self):
        self.assertIn("repository", self.site.ok(self.site.call("status", "--owner", "alice"))["features"])
        self.assertIn("repository", self.site.ok(self.site.call("hello"))["features"])

    def test_a_replay_with_another_or_no_repository_returns_the_grant_as_it_was_recorded(self):
        first = self.site.grant(repository=self.URL)
        for repository in ("https://git.example.org/other.git", None):
            with self.subTest(repository=repository):
                code, again = self.site.acquire(repository=repository)
                self.assertEqual((code, again["grant_id"], again["replayed"]), (0, first["grant_id"], True))
                self.assertEqual(self.site.stored(first)["repository"], self.URL)

    def test_a_repository_outside_the_limits_is_a_usage_error_and_makes_no_grant(self):
        for repository in ("", "r" * 257, "line\nbreak", "next\x85line", "line\u2028separator", "para\u2029graph"):
            with self.subTest(repository=repository[:8]):
                code, document = self.site.acquire(repository=repository)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]["field"]),
                                 (2, "invalid_arguments", "repository"))
                self.assertIsInstance(document["error"]["message"], str)
                self.assertTrue(document["error"]["message"])
        self.assertEqual(self.site.ok(self.site.call("status", "--owner", "alice"))["active_grants"], 0)
        for repository in ("r", "r" * 256):
            with self.subTest(length=len(repository)):
                grant = self.site.grant(key=f"repository-{len(repository)}", repository=repository)
                self.assertEqual(self.site.stored(grant)["repository"], repository)

    def test_a_printable_unicode_name_and_one_that_starts_with_a_dash_are_taken(self):
        # an unassigned code point is taken: an older Unicode than the client's must not refuse a new character
        for key, repository in (("request-2", "git.example.org:команда/демо.git"), ("request-3", "-demo"),
                                ("request-4", "repo-\U000e0080")):
            with self.subTest(repository=repository):
                code, document, _ = self.site.call(
                    "acquire", "--owner", "alice", "--request-key", key, "--project", "demo", "--task", "unit",
                    "--cpu", "1", "--memory-mib", "512", "--disk-mib", "256", "--repository=" + repository)
                self.assertEqual(code, 0, document)
                self.assertEqual(self.site.stored(document)["repository"], repository)


class AcquireReserveTest(unittest.TestCase):
    """A grant's reserve in the daemon's disk ledger (protocol §4): one per grant, whatever its replays."""

    def setUp(self):
        self.site = Site(self)

    def reserves(self):
        directory = self.site.image_store / "reserves"
        return sorted(os.listdir(directory)) if directory.is_dir() else []

    def acquire(self, *extra):
        code, document, _ = self.site.call("acquire", "--owner", "alice", "--request-key", "request-1", "--project",
                                           "demo", "--task", "unit", "--cpu", "2", "--memory-mib", "2048",
                                           "--disk-mib", "1024", *extra)
        return code, document

    def test_an_acquire_publishes_the_grants_whole_budget_on_its_roots_filesystem(self):
        code, document = self.acquire()
        self.assertEqual(code, 0, document)
        names = self.reserves()
        self.assertEqual(len(names), 1)
        self.assertTrue(names[0].endswith("-%s.json" % document["grant_id"]))
        reserve = json.loads((self.site.image_store / "reserves" / names[0]).read_text())
        self.assertEqual((reserve["grant_id"], reserve["budget_bytes"], reserve["used_bytes"]),
                         (document["grant_id"], 1024 * 1024 * 1024, 0))
        self.assertEqual(reserve["fs"], os.stat(self.site.root).st_dev)
        self.assertEqual(reserve["marker_path"], str(store.open_path(self.site.root, document["grant_id"])))
        self.assertEqual(reserve["updated_at"], store.iso(START))

    def test_a_replay_with_or_without_the_image_build_flag_writes_no_second_reserve(self):
        code, first = self.acquire()
        self.assertEqual(code, 0, first)
        code, document = self.acquire("--image-build")  # the flag changed: not the same request
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))
        self.assertEqual(len(self.reserves()), 1)
        code, document = self.acquire()  # the same request again: the same grant
        self.assertEqual((code, document["grant_id"], document["replayed"]), (0, first["grant_id"], True))
        self.assertEqual(len(self.reserves()), 1)
        self.assertEqual(len(store.list_grants(self.site.root)), 1)  # no grant of the other flag was made


class EvictableAdmissionTest(unittest.TestCase):
    """Admission counts what the image store could evict on the root's filesystem (protocol §4): two roots of one
    daemon and one filesystem, the claim of a grant that fits only with it, from its acquire to its release."""

    def setUp(self):
        from progon_server import buildkit, imagestore
        from tests.test_buildkit import BUILDKIT_TOML
        from tests.test_imageready import SUBIDS
        files = Path(tempfile.mkdtemp(prefix="progon-subid-"))
        self.addCleanup(shutil.rmtree, files, True)
        for name in ("subuid", "subgid"):  # the runner has subordinate ids: `status.image_build` is ready
            (files / name).write_text(SUBIDS)
            patcher = mock.patch.object(buildkit, "SUB%s_FILE" % name[3:].upper(), str(files / name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.a = Site(self, toml=BUILDKIT_TOML)
        self.b = Site(self, toml="image_store = %s\n%s" % (json.dumps(str(self.a.image_store)), BUILDKIT_TOML))
        self.b.docker, self.b.clock, self.b.elapsed = self.a.docker, self.a.clock, self.a.elapsed  # one daemon
        self.docker, self.clock = self.a.docker, self.a.clock
        self.docker.info["DockerRootDir"] = str(self.a.root)  # its images on the roots' filesystem
        directory = self.a.image_store
        (directory / "format").write_text("%d\n" % imagestore.FORMAT)
        (directory / "anchor.json").write_text(json.dumps({"daemon_id": self.docker.info["ID"],
                                                           "path": str(directory)}))
        self.bound = imagestore.Store(directory, self.docker.info["ID"])
        self.free = (5120 + 1024) * MIB  # the reserve of server.toml plus 1 GiB: each root's room is 1024 MiB
        self.fact = {}  # tag -> the bytes its removal really frees (default: its Size)
        self.samples = 0
        untag = self.docker.untag_image

        def freeing(tag, stop=None):
            size = self.fact.get(tag, (self.docker.images.get(tag) or {}).get("Size", 0))
            done = untag(tag, stop=stop)
            if done:
                self.free += size
            return done
        self.docker.untag_image = freeing
        self.statvfs = lambda path: SimpleNamespace(f_bavail=self.free, f_frsize=1, f_favail=1_000_000)
        for site in (self.a, self.b):
            self.wire(site)

    def wire(self, site):
        make = site.context

        def sample(ctx, grants):
            self.samples += 1
            return host_sample(disk_free_mib=self.free / MIB)

        def context(root, config):
            ctx = make(root, config)
            ctx.sampler, ctx.statvfs = sample, self.statvfs
            return ctx
        site.context = context

    def key(self, n, size_mib):
        from progon_server import imagestore
        key = ("%x" % n) * 64
        image = "sha256:" + ("%x" % (n + 1)) * 64
        self.docker.images[imagestore.image_reference(key)] = {"Id": image, "Size": size_mib * MIB,
                                                               "Config": {"Labels": {}}}
        self.bound.write_record(key, {"key": key, "image_id": image, "used_at": "2026-01-0%dT00:00:00Z" % n,
                                      "projects": [["demo", "app"]]})
        return imagestore.image_reference(key)

    def step(self, gid, extra_mib):
        """An image step of grant `gid` on the roots' filesystem that adds `extra_mib` (imagedisk.Room)."""
        from progon_server import imagedisk
        room = imagedisk.Room(self.bound, self.docker, gid, "demo", 5120 * MIB, statvfs=self.statvfs,
                              device=lambda path: os.stat(path).st_dev, clock=self.clock)
        room.require("docker", str(self.a.root), extra_mib * MIB)

    def acquire(self, site, disk_mib, key="request-1"):
        return site.acquire(key=key, disk=str(disk_mib))

    def status(self, site):
        return site.ok(site.call("status", "--owner", "alice"))

    def claims(self):
        directory = self.a.image_store / "claims"
        return {json.loads(path.read_text())["grant_id"]: json.loads(path.read_text())["bytes"] // MIB
                for path in sorted(directory.glob("*.json"))} if directory.is_dir() else {}

    def test_another_roots_claim_is_counted_once(self):
        self.key(1, 8192)
        code, first = self.acquire(self.a, 4096)
        self.assertEqual(code, 0, first)
        self.assertEqual(self.claims(), {first["grant_id"]: 3072})
        self.assertEqual(self.status(self.b)["room"]["disk_mib"], 5120)
        code, second = self.acquire(self.b, 3072)
        self.assertEqual(code, 0, second)

    def test_acquire_claims_the_last_byte_from_an_image(self):
        self.a.spawned = []  # leave the snapshot missing so acquire measures the one-byte shortage under the lock
        reference = self.key(1, 1)
        self.docker.images[reference]["Size"] = 1
        self.free = 6144 * MIB - 1
        code, document = self.acquire(self.a, 1024)
        self.assertEqual(code, 0, document)
        paths = list((self.a.image_store / "claims").glob("*.json"))
        self.assertEqual(len(paths), 1)
        claim = json.loads(paths[0].read_text())
        self.assertEqual((claim["grant_id"], claim["bytes"]), (document["grant_id"], 1))

    def test_acquire_rechecks_folder_backing_when_the_docker_image_directory_becomes_unknown(self):
        from progon_server import imagecontext, imagedisk

        self.a.spawned = []
        key = self.key(1, 1)
        tree = imagecontext.TREE_PREFIX + "a" * 64
        folder = imagecontext.content_path(self.bound, tree)
        folder.mkdir(parents=True)
        (folder / "Dockerfile").write_bytes(b"x" * (2 * MIB))
        self.step("0" * 32, 0)  # healthy snapshot before the directory becomes unavailable
        self.assertGreater(self.status(self.a)["room"]["disk_mib"], 1025)
        self.free = 6144 * MIB
        fs = imagedisk.device(self.a.root)

        with mock.patch.dict(self.docker.info, DockerRootDir=""):
            code, document = self.acquire(self.a, 1025)
            self.assertEqual((code, document.get("error", {}).get("code")), (10, "insufficient_capacity"))
            self.assertEqual(self.claims(), {})
            self.assertEqual(self.status(self.a)["room"]["disk_mib"], 1024)
            with self.assertRaises(ProgonError) as caught:
                imagedisk.evict(self.bound, self.docker, imagedisk.device, fs, lambda: self.free, self.free + 1, "demo")

        self.assertEqual(caught.exception.code, "docker_error")
        self.assertEqual(caught.exception.details["cause"], "docker_image_dir_missing")
        self.assertTrue(folder.is_dir())
        self.assertIn(key, self.docker.images)

    def test_acquire_with_enough_free_bytes_leaves_image_inventory_unmeasured(self):
        self.a.spawned = []  # the detached GC pass may measure inventory later
        image = self.key(1, 2048)
        code, document = self.acquire(self.a, 1024)
        self.assertEqual(code, 0, document)
        self.assertIsNone(self.inventory())
        self.assertIn(image, self.docker.images)
        self.assertEqual(self.claims(), {})

    def test_acquire_rechecks_shortage_after_measuring_images_with_the_ledger_available(self):
        from progon_server import imagestore

        self.a.spawned = self.b.spawned = []
        self.key(1, 1024)
        inventory = self.docker.image_disk_usage
        admitted = []

        def during_inventory(stop=None):
            with imagestore.attempt(self.bound.path / "ledger.lock", shared=False) as entered:
                self.assertTrue(entered)
            admitted.append(self.acquire(self.b, 1024))
            return inventory(stop=stop)

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=during_inventory):
            code, refusal = self.acquire(self.a, 2048)

        self.assertEqual(len(admitted), 1)
        self.assertEqual(admitted[0][0], 0, admitted[0][1])
        self.assertEqual((code, refusal["error"]["code"]), (10, "insufficient_capacity"))
        self.assertEqual(self.claims(), {})

    def test_only_acquire_that_needs_an_image_claim_waits_for_eviction(self):
        self.a.spawned = self.b.spawned = []
        self.a.control_time()
        self.key(1, 4096)

        with self.bound.evict_lock(shared=False):
            code, refused = self.acquire(self.a, 2048)
            self.assertEqual((code, refused["error"]["details"]["cause"]), (10, "disk_ledger_busy"))
            code, free_only = self.acquire(self.b, 1024)
            self.assertEqual(code, 0, free_only)

        self.assertEqual(self.claims(), {})
        self.assertTrue(self.a.sleeps)

    def test_acquire_leaves_no_image_claim_when_docker_inventory_expires(self):
        from progon_server import imagestore

        self.a.spawned = []
        self.a.control_time()
        self.key(1, 4096)
        inventory = self.docker.image_disk_usage

        def delayed(stop=None):
            self.clock.advance(30)
            if stop is not None:
                imagestore.check_stop(stop)
            return inventory()

        with mock.patch.object(self.docker, "image_disk_usage", side_effect=delayed):
            code, refused = self.acquire(self.a, 2048)
        self.assertEqual((code, refused["error"]["code"]), (10, "insufficient_capacity"))
        self.assertEqual(self.claims(), {})
        self.assertIsNone(self.inventory())
        with imagestore.attempt(self.bound.path / "evict.lock", shared=False) as entered:
            self.assertTrue(entered)

    def test_acquire_excludes_a_foreign_store_and_leaves_its_ledger_untouched(self):
        self.key(1, 8192)
        self.step("0" * 32, 0)
        inventory = self.a.image_store / "inventory.json"
        original = inventory.read_bytes()
        self.docker.info["ID"] = "other-daemon"
        self.assertEqual(self.status(self.b)["room"]["disk_mib"], 9216)
        code, refused = self.acquire(self.b, 2048)
        self.assertEqual((code, refused.get("error", {}).get("code")), (10, "insufficient_capacity"))
        code, accepted = self.acquire(self.b, 1024, key="free-only")
        self.assertEqual(code, 0, accepted)
        self.assertEqual(inventory.read_bytes(), original)
        self.assertEqual(list((self.a.image_store / "reserves").glob("*.json")), [])
        self.assertEqual(self.claims(), {})

    def test_one_claim_from_acquire_through_its_step_to_its_release(self):
        self.key(1, 8192)
        self.key(2, 8192)
        self.step("0" * 32, 0)  # a step that needs nothing: the snapshot is written all the same
        # (a) the room counts the evictable space: 1024 MiB free beyond the reserve, 16384 MiB evictable
        self.assertEqual(self.status(self.a)["room"]["disk_mib"], 1024 + 16384)
        # (b) two roots at once count on the same bytes: b is admitted on the snapshot, a claims first, and b's
        # claim, measured again under ledger.lock, would be more than is left
        real, made = grants._secure, {}

        def a_first(*arguments):
            if not made:  # b's reserve, right after its admission: a's whole acquire comes in between
                made["started"] = True
                made["a"] = self.acquire(self.a, 3072)
            return real(*arguments)
        with mock.patch.object(grants, "_secure", a_first):
            code, refused = self.acquire(self.b, 16384)
        code_a, first = made["a"]
        self.assertEqual(code_a, 0, first)
        self.assertEqual(code, 10, refused)
        self.assertEqual((refused["error"]["code"], refused["error"]["details"]["kind"],
                          refused["error"]["details"]["resources"]),
                         ("insufficient_capacity", "transient_shortage", ["disk_mib"]))
        self.assertEqual(store.list_grants(self.b.root), [])
        self.assertEqual(self.claims(), {first["grant_id"]: 3072 - 1024})  # b left no claim
        # (a) the grant's step goes on: it evicts the older key, which frees 1024 MiB instead of its 8192 estimate
        reference = "progon-image:" + "1" * 64
        self.fact[reference] = 1024 * MIB
        self.step(first["grant_id"], 1536)
        self.assertNotIn(reference, self.docker.images)
        # (c) the claim is smaller by what was freed as measured, not by the estimate: the other root sees that rest
        self.assertEqual(self.claims(), {first["grant_id"]: 2048 - 1024})
        room_b = self.status(self.b)["room"]["disk_mib"]
        self.assertEqual(room_b, 2048 + 8192 - 3072)  # a's claim is part of its unused reserve
        code, refused = self.acquire(self.b, 10240)
        self.assertEqual((code, refused["error"]["code"]), (10, "insufficient_capacity"))
        # (d) the grant is released before any other step: its claim and reserve go, the other root gets that volume
        self.a.ok(self.a.call("release", *self.a.cred(first)))
        self.assertEqual(self.claims(), {})
        self.assertEqual(self.status(self.b)["room"]["disk_mib"], 2048 + 8192)
        code, second = self.acquire(self.b, 10240)
        self.assertEqual(code, 0, second)
        self.assertEqual(self.claims(), {second["grant_id"]: 10240 - 2048})

    def test_the_snapshot_is_written_by_a_step_and_by_a_claiming_acquire_and_status_only_reads_it(self):
        from tests.test_imageready import CountingDocker
        self.a.spawned = []  # the gc pass status or acquire starts is recorded, not run: only their own writes count
        self.key(1, 4096)
        field = self.status(self.a)["image_build"]
        self.assertEqual((field["state"], field["evictable_mib"], field["measured_at"]), ("ready", 0, None))
        self.step("0" * 32, 0)  # no eviction: written all the same
        stepped = store.iso(self.clock())
        field = self.status(self.a)["image_build"]
        self.assertEqual((field["evictable_mib"], field["measured_at"]), (4096, stepped))
        self.clock.advance(10)
        code, document = self.acquire(self.a, 2048)  # fits only with the evictable space: measured again
        self.assertEqual(code, 0, document)
        claimed = store.iso(self.clock())
        self.assertEqual(self.claims(), {document["grant_id"]: 1024})
        counting = CountingDocker(self.docker)
        self.a.docker = counting
        samples = self.samples
        reply = self.status(self.a)
        self.assertEqual((reply["image_build"]["evictable_mib"], reply["image_build"]["measured_at"]),
                         (4096, claimed))
        self.assertEqual(counting.calls, [])  # status asks Docker nothing for it
        self.assertEqual(self.samples, samples + 1)  # and samples the host once, as before
        room = reply["room"]["disk_mib"]
        self.clock.advance(300)  # 300 s after the snapshot: still fresh
        self.assertEqual(self.status(self.a)["room"]["disk_mib"], room)
        self.clock.advance(1)  # 301 s: stale, nothing added
        self.assertEqual(self.status(self.a)["room"]["disk_mib"], room - (4096 - 1024))
        self.assertEqual(self.status(self.a)["image_build"]["evictable_mib"], 0)

    def inventory(self):
        path = self.a.image_store / "inventory.json"
        return json.loads(path.read_text()) if path.exists() else None

    def write_inventory(self, seconds_ago, evictable_bytes):
        store.write_json(self.a.image_store / "inventory.json", {
            "measured_at": store.iso(self.clock() - seconds_ago),
            "filesystems": [{"st_dev": os.stat(self.a.root).st_dev, "evictable_bytes": evictable_bytes}]})

    def counted_status(self):
        """`status` of root a with every Docker call recorded: (reply, the calls)."""
        from tests.test_imageready import CountingDocker
        counting = CountingDocker(self.docker)
        self.a.docker = counting
        try:
            return self.status(self.a), counting.calls
        finally:
            self.a.docker = self.docker

    def test_a_disk_refusal_on_a_missing_or_stale_snapshot_measures_again_and_admits_with_a_claim(self):
        self.a.spawned = []  # no gc pass in acquire: nothing else refreshes the snapshot
        for n, (label, seconds_ago) in enumerate((("missing", None), ("older than 300 s", 301))):
            with self.subTest(label):
                self.free = (5120 + 1024) * MIB
                reference = self.key(1, 4096)
                if seconds_ago is not None:
                    self.step("0" * 32, 0)  # the snapshot counts the key...
                    self.clock.advance(seconds_ago)  # ...until it is stale
                self.assertEqual(self.status(self.a)["image_build"]["evictable_mib"], 0)  # the room counts nothing
                code, document = self.acquire(self.a, 2048, key="request-%d" % n)  # 1024 MiB beyond the free room
                self.assertEqual(code, 0, document)
                self.assertEqual(self.claims(), {document["grant_id"]: 1024})
                self.assertEqual(self.inventory(), {
                    "measured_at": store.iso(self.clock()),
                    "filesystems": [{"st_dev": os.stat(self.a.root).st_dev, "evictable_bytes": 4096 * MIB}]})
                # an ordinary step of the grant then evicts the key and settles its claim
                self.step(document["grant_id"], 1536)
                self.assertNotIn(reference, self.docker.images)
                self.assertEqual(self.claims(), {})
                self.a.ok(self.a.call("release", *self.a.cred(document)))

    def test_a_disk_refusal_on_a_missing_or_stale_snapshot_with_nothing_evictable_stands_on_the_fresh_numbers(self):
        self.a.spawned = []
        for n, (label, seconds_ago) in enumerate((("missing", None), ("older than 300 s", 301))):
            with self.subTest(label):
                (self.a.image_store / "inventory.json").unlink(missing_ok=True)
                if seconds_ago is not None:
                    self.write_inventory(seconds_ago, 4096 * MIB)  # what it counted is gone since
                reply, calls = self.counted_status()
                self.assertEqual((reply["image_build"]["evictable_mib"], calls), (0, []))  # status measures nothing
                code, refused = self.acquire(self.a, 2048, key="request-%d" % n)
                self.assertEqual(code, 10, refused)
                details = refused["error"]["details"]
                self.assertEqual((refused["error"]["code"], details["kind"], details["resources"],
                                  details["room"]["disk_mib"]),
                                 ("insufficient_capacity", "transient_shortage", ["disk_mib"], 1024))
                self.assertEqual(self.inventory(), {"measured_at": store.iso(self.clock()), "filesystems": []})
                self.assertEqual(store.list_grants(self.a.root), [])
                self.assertEqual(self.claims(), {})
                self.clock.advance(1)

    def test_a_disk_refusal_on_a_fresh_snapshot_is_not_measured_again(self):
        self.a.spawned = []
        self.key(1, 4096)  # evictable now, but the fresh snapshot says nothing is
        self.write_inventory(10, 0)
        written = self.inventory()
        code, refused = self.acquire(self.a, 2048)
        self.assertEqual((code, refused["error"]["details"]["resources"]), (10, ["disk_mib"]))
        self.assertEqual(self.inventory(), written)
        self.assertEqual(self.claims(), {})

    def test_gc_writes_the_snapshot_after_its_lifecycle_and_a_failure_to_write_it_does_not_fail_the_pass(self):
        from progon_server.errors import ProgonError
        self.a.spawned = []  # only the test's own passes run
        self.key(1, 4096)
        self.assertIsNone(self.inventory())
        document = self.a.ok(self.a.call("gc"))
        self.assertIsNotNone(document["image_store"]["removed"])
        self.assertEqual(self.inventory(), {
            "measured_at": store.iso(self.clock()),
            "filesystems": [{"st_dev": os.stat(self.a.root).st_dev, "evictable_bytes": 4096 * MIB}]})
        reply, calls = self.counted_status()
        self.assertEqual((reply["image_build"]["evictable_mib"], calls), (4096, []))
        written = self.inventory()
        self.clock.advance(301)

        def unanswered():
            raise ProgonError("docker_unavailable", "the daemon does not answer")
        with mock.patch.object(self.docker, "image_disk_usage", unanswered):
            document = self.a.ok(self.a.call("gc"))
        self.assertIsNotNone(document["image_store"]["removed"])
        self.assertEqual(self.inventory(), written)  # left to the next pass
        self.assertEqual(self.status(self.a)["image_build"]["evictable_mib"], 0)
        self.a.ok(self.a.call("gc"))
        self.assertEqual(self.inventory()["measured_at"], store.iso(self.clock()))

    def test_status_on_a_missing_or_stale_snapshot_starts_the_gc_pass_and_a_later_status_counts_what_it_measured(self):
        """A VM whose room for the budget exists only through evictable images, with nothing that refreshed the
        snapshot: clients choose VMs by `status`, so `status` starts the detached gc pass that measures it."""
        self.a.spawned = []  # a started pass is recorded; the test runs it as the detached process would
        for n, (label, seconds_ago) in enumerate((("missing", None), ("older than 300 s", 301))):
            with self.subTest(label):
                self.a.spawned.clear()
                self.key(1, 4096)
                (self.a.image_store / "inventory.json").unlink(missing_ok=True)
                if seconds_ago is not None:
                    self.write_inventory(seconds_ago, 4096 * MIB)
                reply, calls = self.counted_status()
                self.assertEqual((reply["room"]["disk_mib"], reply["image_build"]["evictable_mib"]), (1024, 0))
                self.assertEqual(calls, [])  # its own answer asks Docker nothing
                self.assertEqual(self.a.spawned, [self.a.root])  # the pass is started, not waited for
                self.a.ok(self.a.call("gc", "--detached"))  # that pass
                self.clock.advance(300)  # what it wrote is still fresh
                reply, calls = self.counted_status()
                self.assertEqual((reply["room"]["disk_mib"], reply["image_build"]["evictable_mib"], calls),
                                 (1024 + 4096, 4096, []))
                self.assertEqual(self.a.spawned, [self.a.root])  # a fresh snapshot starts no pass
                code, document = self.acquire(self.a, 2048, key="request-%d" % n)  # 1024 MiB beyond the free room
                self.assertEqual(code, 0, document)
                self.assertEqual(self.claims(), {document["grant_id"]: 1024})
                self.a.ok(self.a.call("release", *self.a.cred(document)))
                self.clock.advance(1)

    def test_status_starts_no_gc_pass_without_a_bound_image_store(self):
        self.a.spawned = []
        (self.a.image_store / "anchor.json").unlink()
        self.status(self.a)
        self.assertEqual(self.a.spawned, [])


class SourceStoreAdmissionTest(unittest.TestCase):
    """A root of this version counts what the source store may evict (protocol §4 "Source store room"): read from the
    store itself, without a gc pass; the part of a budget the free space does not hold promised in `source-claims/`
    under ledger.lock on the free space measured there, the image store's own records left as they are."""

    LIVE_PID, LIVE_TICKS = 4242, "7"  # the writer of a `fill` operation that still runs

    @staticmethod
    def inodes(free, *sites):
        """The host of `sites` has `free` inodes from now on (set after the contents are received)."""
        import dataclasses
        sample = dataclasses.replace(sites[0].sample, inodes_free=free)
        for site in sites:
            site.sample = sample

    def make_site(self, disk_free_mib, inodes_free=1_000_000, other=None):
        """A root with the source store on (sharing `other`'s image store, source store, daemon, clock and host when
        given); no gc pass is run."""
        from tests.support import SERVER_TOML
        toml = SERVER_TOML if other is None else "image_store = %s\nsource_store = %s\n%s" % (
            json.dumps(str(other.image_store)), json.dumps(str(other.source_store)), SERVER_TOML)
        site = Site(self, toml=toml)
        site.enable_source_store()
        site.control_time()
        site.spawned = []
        site.sample = host_sample(disk_free_mib=disk_free_mib, inodes_free=inodes_free)
        if other is not None:
            site.docker, site.clock, site.elapsed, site.sample = other.docker, other.clock, other.elapsed, other.sample
            site.source_store = other.source_store
        site.ticks[self.LIVE_PID] = self.LIVE_TICKS
        return site

    def ctx(self, site):
        from progon_server import config
        return site.context(site.root, config.load(site.root))

    def test_a_grants_reserve_names_the_filesystem_the_context_measures(self):
        from progon_server import diskledger
        site = self.make_site(5120 + 64)
        site.use_devices({site.root: 4242, site.image_store: 4242})
        code, document = site.acquire(disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual([(entry["grant_id"], entry["fs"]) for entry in diskledger.reserves(site.image_store)],
                         [(document["grant_id"], 4242)])

    def make_store(self, site):
        from progon_server import sourcestore
        path = sourcestore.create(self.ctx(site))
        self.assertIsInstance(path, Path)
        return path

    def contents(self, site, gid, op, count, kind="ask", pid=None, pin=True, size=MIB):
        """`count` contents of `size` bytes each received by operation `op` of grant `gid` (pinned by it with `pin`): their
        shas."""
        import hashlib
        import io
        from progon_server import sourcestore
        ctx = self.ctx(site)
        name = sourcestore.op_begin(ctx, site.root, gid, op, kind, store.open_path(site.root, gid),
                                    store.grant_path(site.root, gid), pid, None if pid is None else self.LIVE_TICKS)
        shas = []
        for _ in range(count):
            data = os.urandom(size)  # incompressible: its blocks are its size on any filesystem
            digest = hashlib.sha256(data).hexdigest()
            sourcestore.incoming_begin(ctx, name, op)
            sourcestore.receive(ctx, name, op, digest, len(data), io.BytesIO(data))
            shas.append(digest)
        if pin:
            self.assertEqual(sourcestore.pin(ctx, name, op, shas), [])  # as `source-ask` pins what it found
        return shas

    @staticmethod
    def object_info(path, digest):
        return os.lstat(path / "objects" / digest[:2] / digest)

    def blocks(self, path, shas):
        return sum(self.object_info(path, digest).st_blocks * 512 for digest in shas)

    def evictable_on_disk(self, path):
        """What eviction may free, counted from the disk: the blocks and number of the contents no pin links."""
        found = [os.lstat(os.path.join(base, name)) for base, _, names in os.walk(path / "objects") for name in names]
        return (sum(info.st_blocks * 512 for info in found if info.st_nlink == 1),
                sum(1 for info in found if info.st_nlink == 1))

    def room(self, site):
        return site.ok(site.call("status", "--owner", "alice"))["room"]["disk_mib"]

    def records(self, site, directory):
        """{grant id: (bytes, inodes)} of the records in the image store's `directory`."""
        found = {}
        for path in sorted((site.image_store / directory).glob("*.json")):
            document = json.loads(path.read_text())
            found[document["grant_id"]] = (document["bytes"], document.get("inodes"))
        return found

    def refusal(self, result, resources):
        code, document = result
        self.assertEqual(code, 10, document)
        self.assertEqual((document["error"]["code"], document["error"]["details"]["kind"],
                          document["error"]["details"]["resources"]),
                         ("insufficient_capacity", "transient_shortage", resources))

    def bind(self, site):
        from progon_server import imagestore
        (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
        (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                  "path": str(site.image_store)}))

    def test_an_idle_root_counts_the_pins_of_a_grant_past_its_activation_without_a_gc_pass(self):
        from tests.support import force_remove
        for image_store in ("absent", "not bound", "bound"):
            with self.subTest(image_store=image_store):
                site = self.make_site(5120 + 2048 + 1)
                expired = site.grant(key="expired")["grant_id"]  # offered, never started
                running = site.grant(key="running")["grant_id"]
                path = self.make_store(site)
                pinned = self.contents(site, expired, "op1", 3)
                live = self.contents(site, running, "op1", 2, kind="fill", pid=self.LIVE_PID)
                free = self.contents(site, running, "op2", 1, kind="fill", pid=self.LIVE_PID, pin=False)
                if image_store == "absent":
                    force_remove(site.image_store)
                elif image_store == "bound":
                    self.bind(site)
                site.clock.advance(901)  # past the activation deadline of both; nothing expired them
                evictable = self.blocks(path, pinned + free)
                # the room: 1 MiB beyond the reserve and both budgets, plus the expired pins and the unpinned content
                self.assertEqual(self.room(site), math.floor(1 + evictable / MIB))
                self.assertEqual(self.evictable_on_disk(path), (evictable, 4))  # what a gc pass would leave
                code, document = site.acquire(key="fits-with-the-store", disk=str(1 + 3))
                self.assertEqual(code, 0, document)
                self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: (3 * MIB, 0)})
                self.assertEqual(self.records(site, "claims"), {})
                for digest in live:  # the other grant's live pin is whole
                    self.assertEqual(self.object_info(path, digest).st_nlink, 2)

    @contextlib.contextmanager
    def guard_ledger_clock(self, site):
        """Stop polling if a broken wait stalls the test clock or passes the client deadline."""
        elapsed = site.elapsed
        start = previous = elapsed()
        unchanged = 0

        def guarded():
            nonlocal previous, unchanged
            now = elapsed()
            # A normal poll advances the clock. Allow repeated reads during setup and a poll's deadline checks.
            unchanged = unchanged + 1 if now == previous else 0
            if unchanged > 20:
                self.fail("acquire kept polling the ledger without advancing the test clock")
            if now - start > 120:
                self.fail("acquire waited longer than the client's timeout")
            previous = now
            return now

        with mock.patch.object(site, "elapsed", guarded):
            yield

    def under_held_ledger_lock(self, site, call):
        """`call()` while another holds the ledger lock, let go at the first wait: (its result, the waits)."""
        from progon_server import imagestore
        holder = os.open(site.image_store / "ledger.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(holder, fcntl.LOCK_EX)
        released = []

        def release(now):
            if not released:
                released.append(now)
                os.close(holder)
        site.on_sleep = release
        try:
            with self.guard_ledger_clock(site):
                result = call()
        finally:
            if not released:
                os.close(holder)
            site.on_sleep = None
        return result, [seconds for seconds in site.sleeps if seconds == imagestore.WAIT_INTERVAL]

    def test_acquire_returns_retryable_capacity_while_eviction_holds_the_ledger(self):
        from progon_server import diskledger, imagestore
        for shared in (False, True):
            with self.subTest(shared=shared):
                site = self.make_site(6144)
                self.bind(site)
                start = site.clock()
                previous = start

                def prevent_an_unbounded_wait(now):
                    nonlocal previous
                    self.assertGreater(now, previous, "acquire stopped advancing time while waiting for the ledger")
                    previous = now

                site.on_sleep = prevent_an_unbounded_wait
                with self.guard_ledger_clock(site), imagestore.hold(site.image_store / "ledger.lock", shared=shared):
                    result = site.acquire(key="retry-ledger", disk="512")
                self.assertEqual(result[0], 10)
                self.refusal(result, [])
                self.assertIsInstance(result[1]["error"]["message"], str)
                self.assertTrue(result[1]["error"]["message"])
                self.assertEqual(result[1]["error"]["details"]["cause"], "disk_ledger_busy")
                self.assertAlmostEqual(site.clock() - start, 10)
                self.assertEqual(diskledger.reserves(site.image_store), [])

                code, grant = site.acquire(key="retry-ledger", disk="512")
                self.assertEqual(code, 0, grant)
                self.assertFalse(grant["replayed"])

    def test_acquire_recovers_when_an_eviction_outlasts_the_first_ledger_wait(self):
        from dataclasses import replace

        from progon_server import diskledger, imagestore

        for release_at, remeasure_at, longest_backoff in ((3, 0, True), (9.65, 7.5, True), (9.53, 7.5, False)):
            with self.subTest(release_at=release_at, longest_backoff=longest_backoff):
                site = self.make_site(6144)
                self.bind(site)
                start = site.clock()
                previous = start

                def sample(ctx, active):
                    # The next host sample can spend most of the time left for admission.
                    if start < site.clock() < start + remeasure_at:
                        site.clock.now = start + remeasure_at
                    return replace(ctx.capacity_sampler(ctx), own_usage={grant["grant_id"]: None for grant in active})

                with_sampler(site, sample)
                with self.guard_ledger_clock(site), contextlib.ExitStack() as held:
                    held.enter_context(imagestore.hold(site.image_store / "ledger.lock", shared=False))

                    def finish_eviction(now):
                        nonlocal previous
                        self.assertGreater(now, previous, "acquire stopped advancing time while waiting for the ledger")
                        previous = now
                        if now - start >= release_at:
                            held.close()

                    site.on_sleep = finish_eviction
                    with mock.patch.object(grants.random, "uniform",
                                           side_effect=lambda low, high: high if longest_backoff else low):
                        code, grant = site.acquire(key="retry-ledger", disk="512")
                self.assertEqual(code, 0, grant)
                self.assertFalse(grant["replayed"])
                self.assertEqual([record["grant_id"] for record in diskledger.reserves(site.image_store)],
                                 [grant["grant_id"]])
                self.assertEqual(refusal_lines(site.root), [])

    def test_waiting_for_the_root_lock_does_not_spend_the_first_ledger_wait(self):
        site = self.make_site(6144)
        self.bind(site)
        global_lock = store.global_lock

        @contextlib.contextmanager
        def queued_root_lock(root):
            with global_lock(root):
                site.clock.advance(15)
                yield

        with mock.patch.object(store, "global_lock", queued_root_lock):
            (code, document), waits = self.under_held_ledger_lock(
                site, lambda: site.acquire(key="root-then-ledger", disk="512"))

        self.assertEqual((code, waits), (0, [1.0]), document)
        self.assertEqual(site.stored(document)["state"], "offered")

    def test_acquire_does_not_sample_the_host_again_when_backoff_uses_the_remaining_time(self):
        from progon_server import imagestore

        site = self.make_site(6144)
        self.bind(site)
        start = site.clock()
        deadline = start + 10

        def sample(ctx, _active):
            now = site.clock()
            if now >= deadline:
                site.clock.advance(1)
            elif start < now < start + 7.875:
                site.clock.now = start + 7.875
            return ctx.capacity_sampler(ctx)

        with_sampler(site, sample)
        with self.guard_ledger_clock(site), imagestore.hold(site.image_store / "ledger.lock", shared=False), \
                mock.patch.object(grants.random, "uniform", return_value=0.125):
            result = site.acquire(key="busy-until-deadline", disk="512")

        self.refusal(result, [])
        self.assertEqual(result[1]["error"]["details"]["cause"], "disk_ledger_busy")
        self.assertEqual(site.clock(), deadline)

    def test_acquire_does_not_retry_when_the_host_sample_finishes_at_the_deadline(self):
        from progon_server import diskledger, imagestore

        site = self.make_site(6144)
        self.bind(site)
        start = site.clock()
        with self.guard_ledger_clock(site), contextlib.ExitStack() as held:
            held.enter_context(imagestore.hold(site.image_store / "ledger.lock", shared=False))

            def sample(ctx, _active):
                if site.clock() > start:
                    site.clock.now = start + 10
                    held.close()
                return ctx.capacity_sampler(ctx)

            with_sampler(site, sample)
            result = site.acquire(key="busy-until-deadline", disk="512")

        self.refusal(result, [])
        self.assertEqual(result[1]["error"]["details"]["cause"], "disk_ledger_busy")
        self.assertEqual(diskledger.reserves(site.image_store), [])

    def diverge(self, site, mib, inodes):
        """The measure under ledger.lock reads `mib` and `inodes` more (or less) than the host sample of admission."""
        base = site.sample

        def measure(path=None):
            free = int((base.disk_free_mib + mib) * MIB)
            return SimpleNamespace(f_bavail=free, f_bfree=free, f_frsize=1, f_bsize=1, f_blocks=free,
                                   f_favail=base.inodes_free + inodes, f_ffree=base.inodes_free + inodes,
                                   f_files=base.inodes_free + inodes)
        site.sampled_statvfs = measure

    def test_every_acquire_with_the_store_there_waits_for_the_ledger_lock_and_promises_what_it_needs(self):
        from progon_server import admission
        floor = admission.MIN_FREE_INODES
        cases = [
            # (label, free inodes, disk MiB, its promise in source-claims/)
            ("a byte shortage the store covers", floor + 100, 4, (3 * MIB, 0)),
            ("an inode shortage alone", floor - 2, 1, (0, 2)),
            ("one inode short", floor - 1, 1, (0, 1)),
            ("both", floor - 2, 4, (3 * MIB, 2)),
            ("no shortage", floor + 100, 1, None),
        ]
        for label, inodes, disk, promise in cases:
            with self.subTest(label):
                site = self.make_site(5120 + 1)  # 1 MiB beyond the reserve
                path = self.make_store(site)
                self.unpinned(site, 6)
                self.inodes(inodes, site)
                self.assertEqual(self.evictable_on_disk(path)[1], 6)
                (code, document), waits = self.under_held_ledger_lock(site, lambda: site.acquire(disk=str(disk)))
                self.assertEqual(code, 0, document)
                self.assertEqual(waits, [1.0])
                self.assertEqual(self.records(site, "source-claims"),
                                 {} if promise is None else {document["grant_id"]: promise})
                self.assertEqual(self.records(site, "claims"), {})

    def test_the_activation_of_a_grant_counts_from_its_answer_not_from_its_wait_for_the_ledger(self):
        site = self.make_site(5120 + 1)
        self.make_store(site)
        site.grant(key="first", disk="1")  # the ledger is there
        site.sample = host_sample(disk_free_mib=5120 + 64)
        begun = site.clock()
        (code, document), waits = self.under_held_ledger_lock(site, lambda: site.acquire(key="waits", disk="1"))
        self.assertEqual((code, waits), (0, [1.0]), document)
        self.assertGreater(site.clock(), begun)
        self.assertEqual(document["activation_deadline"], store.iso(site.clock() + 900))
        self.assertEqual(site.stored(document)["activation_deadline"], document["activation_deadline"])

    def unpinned(self, site, count):
        """`count` contents of 1 MiB no pin holds, received by an operation of a grant that then closed."""
        gid = site.grant(key="filler", disk="1")
        shas = self.contents(site, gid["grant_id"], "op1", count, kind="fill", pid=self.LIVE_PID, pin=False)
        site.ok(site.call("release", *site.cred(gid)))
        return shas

    def test_a_part_of_a_mib_free_is_not_claimed_from_the_store(self):
        site = self.make_site(5120 + 1.5)  # 1.5 MiB beyond the reserve
        self.make_store(site)
        filler = site.grant(key="filler", disk="1")
        self.contents(site, filler["grant_id"], "op1", 1, kind="fill", pid=self.LIVE_PID, pin=False, size=768 * 1024)
        site.ok(site.call("release", *site.cred(filler)))
        self.assertEqual(self.room(site), 2)  # 1.5 and 0.75 MiB
        code, document = site.acquire(disk="2")
        self.assertEqual(code, 0, document)
        self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: (MIB // 2, 0)})

    def test_acquire_claims_the_last_byte_from_the_source_store(self):
        site = self.make_site(5120 + 2)
        self.make_store(site)
        self.unpinned(site, 1)
        site.sample = host_sample(disk_free_mib=5120 + 1 - 1 / MIB)
        code, document = site.acquire(disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: (1, 0)})

    def test_acquire_uses_a_slow_recount_without_holding_admission_locks(self):
        from progon_server import imagestore, sourcestore
        for interrupted_write in (False, True):
            with self.subTest(interrupted_write=interrupted_write):
                site = self.make_site(5120 + 1)
                path = self.make_store(site)
                digest, = self.unpinned(site, 1)
                content = sourcestore.object_path(path, digest)
                if interrupted_write:
                    (path / "busy").touch()
                else:
                    (path / "evictable.json").unlink()
                lstat = os.lstat
                recounted = []

                def slow_lstat(name, *args, **kwargs):
                    if name == content:
                        with imagestore.attempt(site.image_store / "ledger.lock", shared=False) as ledger, \
                                imagestore.attempt(store.state_dir(site.root) / "lock", shared=False) as root:
                            recounted.append((ledger, root))
                        site.clock.advance(3)
                    return lstat(name, *args, **kwargs)

                with mock.patch("os.lstat", side_effect=slow_lstat):
                    code, document = site.acquire(key="after-recount", disk="2")
                self.assertEqual(code, 0, document)
                self.assertTrue(recounted)
                self.assertEqual(set(recounted), {(True, True)})
                self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: (MIB, 0)})

    def test_acquire_keeps_the_ledger_recheck_bounded_if_the_estimate_is_invalidated(self):
        from progon_server import imagestore, sourcestore
        site = self.make_site(5120 + 1)
        path = self.make_store(site)
        digest, = self.unpinned(site, 1)
        content = sourcestore.object_path(path, digest)
        estimate = path / "evictable.json"
        invalidated = False
        statvfs, lstat = site.sampled_statvfs, os.lstat

        def measure(room_path):
            nonlocal invalidated
            with imagestore.attempt(site.image_store / "ledger.lock", shared=False) as ledger:
                if not ledger and not invalidated:
                    estimate.unlink()
                    invalidated = True
            return statvfs(room_path)

        def slow_lstat(name, *args, **kwargs):
            if name == content:
                site.clock.advance(3)
            return lstat(name, *args, **kwargs)

        site.sampled_statvfs = measure
        with mock.patch("os.lstat", side_effect=slow_lstat):
            self.refusal(site.acquire(key="estimate-invalidated", disk="2"), ["disk_mib"])
        self.assertTrue(invalidated)
        self.assertEqual(self.records(site, "source-claims"), {})

    def test_acquire_reports_room_with_only_the_sources_it_can_use_on_its_filesystem(self):
        from progon_server import admission, diskledger

        cases = (
            ("verified", 2, ["cpu"], 5),
            ("verified, live write takes the remaining inodes", 4, ["cpu", "inodes"], 5),
            ("unreadable", 2, ["cpu", "disk_mib", "inodes"], -1),
            ("without a usable ledger", 2, ["cpu", "disk_mib", "inodes"], 1),
            ("separate source filesystem", 2, ["cpu", "disk_mib", "inodes"], 1),
        )
        listdir = os.listdir
        for label, write_inodes, resources, room in cases:
            with self.subTest(ledger=label):
                site = self.make_site(5120 + 2)
                self.make_store(site)
                self.unpinned(site, 6)
                writer = site.grant(key="writer", disk="1")
                self.bind(site)
                fs = os.stat(site.root).st_dev
                source_fs = fs + 1 if label == "separate source filesystem" else fs
                site.use_devices({site.root: fs, site.source_store: source_fs})
                diskledger.source_write_begin(site.image_store, site.root, writer["grant_id"], "live", source_fs,
                                              2 * MIB, write_inodes, self.LIVE_PID, self.LIVE_TICKS)
                diskledger.source_write_begin(site.image_store, site.root, writer["grant_id"], "exited", source_fs,
                                              50 * MIB, 50, self.LIVE_PID, "1")
                if label == "without a usable ledger":
                    (site.image_store / "format").write_text("999\n")
                site.sample = host_sample(cpu_busy=13, disk_free_mib=5120 + 2,
                                          inodes_free=admission.MIN_FREE_INODES - 3)

                def read_directory(path="."):
                    if not isinstance(path, int) and Path(path) == site.image_store / diskledger.CLAIMS:
                        raise PermissionError(errno.EACCES, "injected")
                    return listdir(path)

                ledger = mock.patch.object(os, "listdir", read_directory) if label == "unreadable" else \
                    contextlib.nullcontext()
                with ledger:
                    result = site.acquire(key="second", disk="4")
                self.refusal(result, resources)
                self.assertEqual(result[1]["error"]["details"]["room"]["disk_mib"], room)
                self.assertEqual(self.records(site, "source-claims"), {})

    def test_a_disk_shortfall_found_under_the_lock_reports_room_and_static_capacity(self):
        from tests.support import SERVER_TOML

        site = Site(self, toml="cpu_floor = 0.5\n" + SERVER_TOML)
        site.spawned = []
        existing = site.grant(key="running", cpu="4", disk="1")
        site.ok(site.start(existing))
        site.clock.advance(61)
        site.sample = host_sample(cpu_total=8, disk_total_mib=16384, disk_free_mib=5120 + 3)
        self.diverge(site, -1, 0)
        result = site.acquire(key="second", disk="2")
        self.refusal(result, ["disk_mib"])
        error = result[1]["error"]
        self.assertIsInstance(error["message"], str)
        self.assertTrue(error["message"])
        self.assertEqual(error["details"]["room"], {"cpu": 4.0, "memory_mib": 55904, "disk_mib": 1})
        self.assertEqual(error["details"]["capacity"], {"cpu": 6.0, "memory_mib": 61440, "disk_mib": 11264})

    def test_the_measure_under_the_lock_decides_the_code_the_resources_and_the_promise(self):
        from progon_server import admission
        floor = admission.MIN_FREE_INODES
        cases = [
            # (label, free inodes at admission, disk MiB, measured again (MiB, inodes), outcome)
            ("more bytes, too few inodes", floor + 100, 4, (3, -107), ["inodes"]),
            ("more bytes, fewer inodes the store covers", floor + 100, 4, (3, -104), (0, 4)),
            ("fewer bytes than the store covers, more inodes", floor - 3, 1, (-7, 3), ["disk_mib"]),
            ("fewer bytes the store covers, more inodes", floor - 3, 1, (-2, 3), (2 * MIB, 0)),  # room −1 MiB
            # admission refuses on its sample (10 MiB or 10 inodes short, the store holds 6); the measure under the
            # lock holds all but what the store covers: admitted only because it is measured again
            ("refused for bytes, the second measure holds them", floor + 100, 1 + 10, (9, 0), (MIB, 0)),
            ("refused for inodes, the second measure holds them", floor - 10, 1, (0, 8), (0, 2)),
            ("refused for both, the second measure holds them", floor - 10, 1 + 10, (9, 8), (MIB, 2)),
            ("both fewer than the store covers", floor + 100, 1, (-7, -107), ["disk_mib", "inodes"]),
        ]
        for label, inodes, disk, (mib, inodes_delta), outcome in cases:
            with self.subTest(label):
                site = self.make_site(5120 + 1)
                self.make_store(site)
                self.unpinned(site, 6)
                self.inodes(inodes, site)
                self.diverge(site, mib, inodes_delta)
                result = site.acquire(disk=str(disk))
                if isinstance(outcome, list):
                    self.refusal(result, outcome)
                    self.assertEqual([g["grant_id"] for g in store.list_grants(site.root)
                                      if g["state"] not in store.TERMINAL_STATES], [])
                    self.assertEqual(self.records(site, "source-claims"), {})
                    # its room is the one status shows of the host as measured under the lock
                    import dataclasses
                    site.sample = dataclasses.replace(site.sample, disk_free_mib=site.sample.disk_free_mib + mib,
                                                      inodes_free=site.sample.inodes_free + inodes_delta)
                    self.assertEqual(result[1]["error"]["details"]["room"],
                                     site.ok(site.call("status", "--owner", "alice"))["room"])
                    continue
                code, document = result
                self.assertEqual(code, 0, document)
                self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: outcome})

    def live_write(self, site, gid, size, inodes):
        """A write into the source store reserved for grant `gid` of `site`'s root by a writer that still runs, live
        until its record is ended: the record."""
        from progon_server import diskledger
        return diskledger.source_write_begin(Path(os.path.realpath(site.image_store)), site.root, gid, "op1",
                                             os.stat(site.root).st_dev, size, inodes, self.LIVE_PID, self.LIVE_TICKS)

    def test_a_live_write_counts_when_the_request_fits_the_free_space(self):
        from progon_server import diskledger
        site = self.make_site(5120 + 1 + 3)  # the writer's 1 MiB and 3 MiB beyond the reserve
        self.make_store(site)  # empty: nothing of the write is covered by the store's net
        writer = site.grant(key="writer", disk="1")
        record = self.live_write(site, writer["grant_id"], 2 * MIB, 0)
        dead = diskledger.source_write_begin(Path(os.path.realpath(site.image_store)), site.root, writer["grant_id"],
                                             "op2", os.stat(site.root).st_dev, 50 * MIB, 0, self.LIVE_PID, "1")
        self.assertEqual(self.room(site), 1)  # 3 MiB free less the live write's 2 MiB
        self.refusal(site.acquire(key="second", disk="2"), ["disk_mib"])  # 3 MiB free less the write's 2
        code, document = site.acquire(key="one", disk="1")  # the 1 MiB left; a write whose writer is gone holds none
        self.assertEqual(code, 0, document)
        self.assertTrue(dead.exists())
        diskledger.source_write_end(record)  # the write is made: its room is the disk's own again
        code, document = site.acquire(key="after", disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual(self.records(site, "source-claims"), {})

    def test_a_write_that_lands_between_the_two_measures_is_seen_by_one_of_them(self):
        from progon_server import diskledger, grants
        site = self.make_site(5120 + 1 + 3)  # the writer's 1 MiB and 3 MiB beyond the reserve
        self.make_store(site)
        writer = site.grant(key="writer", disk="1")
        record = self.live_write(site, writer["grant_id"], 2 * MIB, 0)
        landed, under = [], []

        def land():
            """After the first of the two measures under ledger.lock: the write is on the disk, its record gone."""
            if under and not landed:
                landed.append(True)
                diskledger.source_write_end(record)

        def measure(path=None):
            free = int(site.sample.disk_free_mib * MIB) - (2 * MIB if landed else 0)
            land()
            return SimpleNamespace(f_bavail=free, f_bfree=free, f_frsize=1, f_bsize=1, f_blocks=free,
                                   f_favail=1_000_000, f_ffree=1_000_000, f_files=1_000_000)
        real_pools, real_secure = diskledger.pools, grants._secure

        def pools(*arguments, **keywords):
            found = real_pools(*arguments, **keywords)
            land()
            return found

        def secure(*arguments):
            under.append(True)
            return real_secure(*arguments)
        site.sampled_statvfs = measure
        with mock.patch.object(diskledger, "pools", pools), mock.patch.object(grants, "_secure", secure):
            self.refusal(site.acquire(key="second", disk="2"), ["disk_mib"])  # 3 MiB less the write's 2
        self.assertEqual(landed, [True])

    def test_a_live_writes_inodes_are_not_counted_on_by_another_roots_admission(self):
        from progon_server import admission, diskledger
        first = self.make_site(5120 + 1 + 1)
        self.make_store(first)
        self.unpinned(first, 6)
        writer = first.grant(key="writer", disk="1")
        second = self.make_site(5120 + 1, other=first)
        self.inodes(admission.MIN_FREE_INODES - 3, first, second)  # 3 inodes short; the store holds 6
        record = self.live_write(first, writer["grant_id"], 4096, 5)
        self.refusal(second.acquire(key="second", disk="1"), ["inodes"])  # 6 less the write's 5: 1
        diskledger.source_write_end(record)
        code, document = second.acquire(key="after", disk="1")
        self.assertEqual(code, 0, document)
        # the ledger is the first site's image store, which both roots name
        self.assertEqual(self.records(first, "source-claims"), {document["grant_id"]: (0, 3)})

    def test_without_a_ledger_to_write_in_nothing_of_the_store_is_counted_on(self):
        from progon_server import admission, diskledger
        floor = admission.MIN_FREE_INODES
        for label, inodes, disk, resources in (("bytes", floor + 100, 4, ["disk_mib"]),
                                               ("inodes", floor - 2, 1, ["inodes"])):
            with self.subTest(label):
                site = self.make_site(5120 + 1)
                self.make_store(site)
                self.unpinned(site, 6)  # would cover 3 MiB or 2 inodes with a ledger
                self.inodes(inodes, site)
                (site.image_store / "format").write_text("999\n")  # a store of another format: no ledger
                self.assertIsNone(diskledger.store_path(self.ctx(site).config))
                self.refusal(site.acquire(disk=str(disk)), resources)

    def test_a_ledger_directory_that_cannot_be_read_leaves_the_free_space_alone_to_count_on(self):
        real = os.listdir

        def listdir(path="."):
            if not isinstance(path, int) and os.path.basename(os.fspath(path)) == "source-writes":
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real(path)
        for label, enabled in (("the source store on", True), ("the source store off", False)):
            with self.subTest(label):
                site = self.make_site(5120 + 3)
                self.make_store(site)
                self.unpinned(site, 6)
                if not enabled:
                    (site.root / "server.toml").write_text(site.toml)
                with mock.patch("os.listdir", listdir):
                    self.assertEqual(self.room(site), 3)  # nothing evictable is counted
                    self.refusal(site.acquire(key="more", disk="4"), ["disk_mib"])
                    code, document = site.acquire(key="fits", disk="3")
                self.assertEqual(code, 0, document)
                self.assertEqual(self.records(site, "source-claims"), {})

    def test_acquire_accounts_for_live_source_writes_when_the_image_claims_cannot_be_read(self):
        from progon_server import diskledger
        site = self.make_site(5120 + 4)
        self.make_store(site)
        self.unpinned(site, 3)
        writer = site.grant(key="writer", disk="1")["grant_id"]
        diskledger.source_write_begin(site.image_store, site.root, writer, "op1", os.stat(site.root).st_dev,
                                      2 * MIB, 1, self.LIVE_PID, self.LIVE_TICKS)
        real_listdir = os.listdir
        claims = site.image_store / diskledger.CLAIMS

        def listdir(path="."):
            if not isinstance(path, int) and Path(path) == claims:
                raise PermissionError(errno.EACCES, "injected")
            return real_listdir(path)

        with mock.patch("os.listdir", listdir):
            self.refusal(site.acquire(key="too-large", disk="2"), ["disk_mib"])
            self.assertEqual(self.room(site), 1)
            code, document = site.acquire(key="fits", disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual(self.records(site, diskledger.SOURCE_CLAIMS), {})

    def test_acquire_that_cannot_publish_its_reserve_removes_the_unpublished_grant(self):
        from progon_server import diskledger
        site = self.make_site(5120 + 4)
        diskledger.ensure_directories(site.image_store)
        reserves = site.image_store / diskledger.RESERVES
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if Path(path).parent == reserves:
                raise PermissionError(errno.EACCES, "injected")
            return real_unlink(path, *args, **kwargs)

        with failing_open(lambda path: Path(path).parent == reserves, errno.EACCES), mock.patch("os.unlink", unlink):
            code, document = site.acquire(key="cannot-publish", disk="1")
        self.assertEqual((code, document["error"]["code"]), (12, "internal_error"))
        self.assertEqual(list(store.grants_dir(site.root).iterdir()), [])
        self.assertEqual(list((site.root / "runs").iterdir()), [])

    def test_the_first_grant_makes_the_image_stores_directory_its_lock_is_in(self):
        from tests.support import SERVER_TOML, force_remove
        base = Path(tempfile.mkdtemp(prefix="progon-image-store-parent-")).resolve()
        self.addCleanup(force_remove, base)
        deep = base / "not" / "yet" / "store"
        site = Site(self, toml="image_store = %s\n%s" % (json.dumps(str(deep)), SERVER_TOML))
        site.enable_source_store()
        site.control_time()
        site.spawned = []
        site.sample = host_sample(disk_free_mib=5120 + 64)
        code, document = site.acquire(disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual(os.stat(deep).st_mode & 0o777, 0o700)
        self.assertTrue((deep / "ledger.lock").exists())

    def test_the_live_writes_the_store_does_not_cover_come_off_what_is_measured_under_the_lock(self):
        from progon_server import admission
        floor = admission.MIN_FREE_INODES
        for label, (size, count), inodes, (mib, inodes_delta), resources in (
                # the store holds 6 contents; the write of 8 leaves 2 uncovered, taken off the free space first
                ("bytes", (8 * MIB, 0), floor + 100, (-8, 0), ["disk_mib"]),
                ("inodes", (0, 8), floor + 10, (0, -9), ["inodes"])):
            with self.subTest(label):
                site = self.make_site(5120 + 1 + 10)  # the writer's 1 MiB and 10 MiB beyond the reserve
                self.make_store(site)
                self.unpinned(site, 6)
                writer = site.grant(key="writer", disk="1")
                self.inodes(inodes, site)
                self.live_write(site, writer["grant_id"], size, count)
                self.diverge(site, mib, inodes_delta)  # admitted on the sample, short on the measure
                self.refusal(site.acquire(key="second", disk="1"), resources)

    def test_two_roots_counting_on_the_same_contents_the_second_is_refused(self):
        from progon_server import admission
        floor = admission.MIN_FREE_INODES
        cases = [
            # (label, free inodes, first and second disk MiB, the first's promise, the second's refusal)
            ("bytes", floor + 100, 3, 5, (2 * MIB, 0), ["disk_mib"]),
            ("inodes", floor - 5, 1, 1, (0, 5), ["inodes"]),
        ]
        for label, inodes, first_disk, second_disk, promise, resources in cases:
            with self.subTest(label):
                first = self.make_site(5120 + 1)
                self.make_store(first)
                self.unpinned(first, 6)
                second = self.make_site(5120 + 1, other=first)
                self.inodes(inodes, first, second)
                code, document = first.acquire(key="first", disk=str(first_disk))
                self.assertEqual(code, 0, document)
                self.assertEqual(self.records(first, "source-claims"), {document["grant_id"]: promise})
                # In the bytes case 1 MiB free + 6 MiB evictable − 3 MiB committed leaves 4 MiB.
                self.refusal(second.acquire(key="second", disk=str(second_disk)), resources)
                self.assertEqual(self.records(first, "source-claims"), {document["grant_id"]: promise})

    def test_the_image_stores_records_stay_as_they_are_and_the_room_does_not_read_the_snapshot(self):
        from progon_server import diskledger, sourcestore
        site = self.make_site(5120 + 2048 + 1)  # the image store not bound: nothing but the test writes its snapshot
        held = site.grant(key="held", disk="2048")
        path = self.make_store(site)
        self.unpinned(site, 4)
        store.write_json(site.image_store / "inventory.json", {
            "measured_at": store.iso(site.clock()), "filesystems": [{"st_dev": os.stat(site.root).st_dev,
                                                                       "evictable_bytes": 0}]})
        diskledger.claim(site.image_store, site.root, held["grant_id"], os.stat(site.root).st_dev, 7 * MIB)
        site.ok(site.call("gc"))  # what a gc pass does without the store's operations

        def image_records():
            return {str(file.relative_to(site.image_store)): file.read_bytes()
                    for file in [site.image_store / "inventory.json",
                                 *sorted((site.image_store / "claims").glob("*.json")),
                                 *sorted((site.image_store / "reserves").glob("*.json"))]}
        before = image_records()
        reserve_keys = set(json.loads(diskledger.reserve_path(site.image_store, site.root,
                                                              held["grant_id"]).read_text()))
        ctx = self.ctx(site)
        fs = ctx.device(site.root)
        self.assertGreater(sourcestore.estimate(ctx, fs).bytes, 0)
        code, document = site.acquire(key="promised", disk=str(1 + 2))  # 1 MiB beyond the claims: 2 promised
        self.assertEqual(code, 0, document)
        write = diskledger.source_write_begin(site.image_store, site.root, document["grant_id"], "op1", fs, MIB, 1,
                                              None, None)
        diskledger.source_write_end(write)
        self.assertEqual(sourcestore.evict_lru(ctx, MIB, 0).files, 1)
        site.ok(site.call("gc"))
        after = image_records()
        reserve = diskledger.reserve_path(site.image_store, site.root, document["grant_id"])
        added = str(reserve.relative_to(site.image_store))
        self.assertEqual({name: data for name, data in after.items() if name != added}, before)
        self.assertEqual(set(json.loads(after[added])), reserve_keys)  # the new grant's reserve, as any other
        self.assertEqual(self.records(site, "source-claims"), {document["grant_id"]: (2 * MIB, 0)})
        # the snapshot rewritten or removed (a gc pass of a root of the previous version): the store still counts;
        # 1 MiB beyond the reserve less the two budgets, plus the store's contents less the promise
        evictable = self.evictable_on_disk(path)[0]
        expected = math.floor(1 - 3 + max(0, evictable - 2 * MIB) / MIB)
        store.write_json(site.image_store / "inventory.json", {"measured_at": store.iso(site.clock()),
                                                               "filesystems": []})
        self.assertEqual(self.room(site), expected)
        (site.image_store / "inventory.json").unlink()
        self.assertEqual(self.room(site), expected)

    def test_a_clean_install_leaves_the_ledger_complete_after_the_first_acquire_and_its_release(self):
        from progon_server import diskledger
        from tests.support import force_remove
        site = self.make_site(400000)
        force_remove(site.image_store)  # no ledger and no image store bound
        grant = site.grant()
        entries = diskledger.strict_entries(site.image_store, site.root)
        self.assertEqual([document["grant_id"] for document in entries.reserves], [grant["grant_id"]])
        for directory in diskledger.DIRECTORIES:
            self.assertTrue((site.image_store / directory).is_dir(), directory)
        site.ok(site.call("release", *site.cred(grant)))
        self.assertEqual(diskledger.strict_entries(site.image_store, site.root).reserves, [])

    def test_an_existing_bound_ledger_offers_the_source_store_only_to_its_daemon(self):
        for matches in (True, False):
            with self.subTest(matches=matches):
                site = self.make_site(6144)
                self.bind(site)
                if not matches:
                    site.docker.info["ID"] = "other-daemon"
                code, grant = site.acquire(disk="512")
                self.assertEqual(code, 0, grant)
                self.assertEqual("source_store" in grant["features"], matches)

    def test_a_store_binding_query_failure_refuses_admission_until_it_can_reserve(self):
        from progon_server import diskledger
        for operation in ("daemon_info", "inspect_volume"):
            with self.subTest(operation=operation):
                site = self.make_site(6656)
                self.bind(site)
                existing = site.grant(key="existing", disk="512")
                site.ok(site.start(existing))
                site.clock.advance(61)
                with mock.patch.object(site.docker, operation,
                                       side_effect=ProgonError("docker_unavailable", "daemon query failed")):
                    result = site.acquire(key="retry-binding", disk="512")
                self.assertEqual(result[0], 10)
                self.refusal(result, [])
                error = result[1]["error"]
                self.assertIsInstance(error["message"], str)
                self.assertTrue(error["message"])
                details = error["details"]
                self.assertEqual(details["cause"], "docker_unavailable")
                self.assertEqual(details["room"]["disk_mib"], 1024)
                self.assertEqual(details["room"]["cpu"], 13)
                self.assertEqual(details["capacity"]["disk_mib"], 494880)
                self.assertEqual([holder["grant_id"] for holder in details["holders"]], [existing["grant_id"]])
                [event] = refusal_lines(site.root)
                self.assertEqual((event["owner"], event["project"]), ("alice", "demo"))
                code, grant = site.acquire(key="retry-binding", disk="512")
                self.assertEqual(code, 0, grant)
                self.assertFalse(grant["replayed"])
                entries = diskledger.strict_entries(site.image_store, site.root)
                self.assertEqual({document["grant_id"] for document in entries.reserves},
                                 {existing["grant_id"], grant["grant_id"]})


class DeadlineTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_grant_expires_after_the_activation_window(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        code, document, _ = self.site.call("upload", *self.site.cred(grant), stdin=make_tar([]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_expired"))
        self.assertEqual(self.site.stored(grant)["state"], "expired")
        self.assertFalse((self.site.root / "runs" / grant["grant_id"]).exists())

    def test_credentialed_calls_before_start_refresh_the_activation_window(self):
        grant = self.site.grant()
        archive = make_tar([("a.txt", "file", b"a")])
        self.site.clock.advance(800)
        self.assertEqual(self.site.call("upload", *self.site.cred(grant), stdin=archive)[0], 0)
        self.site.clock.advance(800)
        self.assertEqual(self.site.call("upload", *self.site.cred(grant), stdin=archive)[0], 0)
        self.assertEqual(self.site.stored(grant)["activation_deadline"], store.iso(START + 1600 + 900))

    def test_image_preparation_refreshes_the_activation_window(self):
        grant = self.site.grant()
        self.site.clock.advance(850)
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "busybox:1.36")
        self.assertEqual(code, 0)
        self.assertTrue(document["pulled"])
        self.assertEqual(self.site.stored(grant)["activation_deadline"], store.iso(START + 850 + 900))

    def test_started_grant_expires_when_its_lease_passes(self):
        grant = self.site.grant()
        code, started, _ = self.site.start(grant, timeout_seconds=100)
        self.assertEqual(code, 0)
        self.assertEqual(started["lease_deadline"], store.iso(START + 100 + 600))
        self.site.clock.advance(701)
        code, document, _ = self.site.call("wait", *self.site.cred(grant), "--seconds", "0")
        self.assertEqual((code, document["error"]["code"]), (4, "grant_expired"))
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.stored(grant)["state"], "expired")
        self.assertIn(grant["grant_id"], self.site.broker.cleaned)

    def test_gc_expires_grants_without_a_client_call(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        code, document, _ = self.site.call("gc")
        self.assertEqual(code, 0)
        self.assertIn({"grant_id": grant["grant_id"], "action": "expired", "reason": "activation"},
                      document["removed"])

    def test_acquire_leaves_other_grants_cleanups_to_a_detached_gc_pass(self):
        expired = self.site.grant()
        self.site.clock.advance(901)
        self.site.spawned = []
        code, document = self.site.acquire(key="request-2")
        self.assertEqual(code, 0)
        self.assertEqual(self.site.spawned, [self.site.root])  # the pass is started, not waited for
        self.assertEqual(self.site.stored(expired)["state"], "offered")  # acquire itself cleaned nothing
        self.assertNotIn(expired["grant_id"], self.site.broker.cleaned)
        code, swept, _ = self.site.call("gc", "--detached")
        self.assertEqual(code, 0)
        self.assertIn({"grant_id": expired["grant_id"], "action": "expired", "reason": "activation"},
                      swept["removed"])
        self.assertEqual(self.site.stored(expired)["state"], "expired")

    def test_a_detached_gc_pass_is_skipped_while_another_one_runs(self):
        expired = self.site.grant()
        self.site.clock.advance(901)
        with store.gc_lock(self.site.root) as held:
            self.assertTrue(held)
            code, document, _ = self.site.call("gc", "--detached")
        self.assertEqual((code, document["skipped"], document["removed"]), (0, "gc_running", []))
        self.assertEqual(document["holder_root"], str(self.site.root))
        self.assertEqual(self.site.stored(expired)["state"], "offered")
        code, document, _ = self.site.call("gc")  # the operator's gc does not wait for it
        self.assertEqual(self.site.stored(expired)["state"], "expired")

    def test_scheduled_gc_runs_both_roots_when_one_roots_detached_pass_is_active(self):
        site = self.site
        peer = Site(self, toml=site.toml)
        peer.docker = site.docker
        expired = site.grant()
        site.clock.advance(901)
        site.control_time()
        release_at = site.clock.now + 60
        with contextlib.ExitStack() as holder:
            self.assertTrue(holder.enter_context(store.gc_lock(site.root)))
            peer_report = peer.ok(peer.call("gc", "--scheduled"))
            self.assertIn("owned_images", peer_report)
            self.assertIn("legacy_recovery", peer_report)

            def finish_detached(now):
                if now >= release_at:
                    holder.close()

            site.on_sleep = finish_detached
            report = site.ok(site.call("gc", "--scheduled"))
        self.assertEqual(site.stored(expired)["state"], "expired")
        self.assertIn("owned_images", report)
        self.assertIn("legacy_recovery", report)

    def test_scheduled_gc_reports_its_own_root_after_the_lock_wait_expires(self):
        site = self.site
        expired = site.grant()
        site.clock.advance(901)
        site.control_time()
        start = site.clock.now
        with store.gc_lock(site.root) as held:
            self.assertTrue(held)
            report = site.ok(site.call("gc", "--scheduled"))
        self.assertEqual((report["skipped"], report["holder_root"]), ("gc_running", str(site.root)))
        self.assertEqual(site.clock.now - start, 120)
        self.assertEqual(site.stored(expired)["state"], "offered")
        self.assertEqual(site.ok(site.call("gc", "--scheduled"))["removed"][0]["grant_id"], expired["grant_id"])

    def test_scheduled_gc_cannot_use_flags_of_other_gc_modes(self):
        for flags, field in ((("--detached",), None), (("--dry-run",), "dry_run"),
                             (("--lock-fd", "3"), "lock_fd")):
            with self.subTest(flags=flags):
                code, report, _ = self.site.call("gc", "--scheduled", *flags)
                self.assertEqual((code, report["error"]["code"]), (2, "invalid_arguments"))
                self.assertEqual(report["error"]["details"].get("field"), field)

    def test_spawn_gc_starts_the_server_detached_once_at_a_time(self):
        import os
        import sys
        from unittest import mock
        from progon_server import release
        from progon_server.context import Context
        ctx = Context(root=self.site.root, config=None)
        store.ensure_layout(self.site.root)
        with mock.patch.object(os, "posix_spawn", return_value=4242) as spawn:
            self.assertEqual(release.spawn_gc(ctx), 4242)
            with store.gc_lock(self.site.root):
                self.assertIsNone(release.spawn_gc(ctx))  # a detached pass runs: nothing more is started
        self.assertEqual(spawn.call_count, 1)
        command = spawn.call_args.args[1]
        self.assertEqual(command, [sys.executable, str(self.site.root / "bin" / "progon-server.pyz"), "gc",
                                   "--protocol", "1", "--root", str(self.site.root), "--detached", "--lock-fd", "3"])
        self.assertTrue(spawn.call_args.kwargs["setsid"])
        actions = spawn.call_args.kwargs["file_actions"]
        # stdin, stdout and stderr on /dev/null: the client reads acquire's answer to its end without waiting for gc
        self.assertEqual(actions[:3], [(os.POSIX_SPAWN_OPEN, n, os.devnull, os.O_RDWR, 0) for n in (0, 1, 2)])
        self.assertEqual((actions[3][0], actions[3][2]), (os.POSIX_SPAWN_DUP2, 3))  # the held lock, handed over
        with mock.patch.object(os, "posix_spawn", side_effect=OSError("no exec")):
            self.assertIsNone(release.spawn_gc(ctx))  # left to the next acquire or gc
        with store.gc_lock(self.site.root) as free:
            self.assertTrue(free)  # a failed start keeps no lock

    def test_two_acquires_at_once_start_one_pass(self):
        # the lock is taken before the start and handed to the pass: a second acquire meanwhile starts nothing
        import os
        import threading
        from unittest import mock
        from progon_server import release
        from progon_server.context import Context
        ctx = Context(root=self.site.root, config=None)
        store.ensure_layout(self.site.root)
        starting = threading.Event()
        go_on = threading.Event()

        def slow_spawn(*args, **kwargs):
            starting.set()
            go_on.wait(10)
            return 4242
        with mock.patch.object(os, "posix_spawn", side_effect=slow_spawn) as spawn:
            first = threading.Thread(target=release.spawn_gc, args=(ctx,))
            first.start()
            self.assertTrue(starting.wait(10))
            self.assertIsNone(release.spawn_gc(ctx))
            go_on.set()
            first.join(10)
        self.assertEqual(spawn.call_count, 1)

    def test_the_pass_runs_on_the_lock_it_was_handed(self):
        import os
        expired = self.site.grant()
        self.site.clock.advance(901)
        fd = store.open_gc_lock(self.site.root)
        self.assertTrue(store.try_flock(fd))  # held by the starting acquire's open file
        code, document, _ = self.site.call("gc", "--detached", "--lock-fd", str(fd))
        self.assertEqual(code, 0)
        self.assertNotIn("skipped", document)
        self.assertEqual(self.site.stored(expired)["state"], "expired")
        with self.assertRaises(OSError):
            os.fstat(fd)  # the pass closed it at its end
        with store.gc_lock(self.site.root) as free:
            self.assertTrue(free)

    def test_a_handed_lock_must_be_the_root_s(self):
        import os
        import tempfile
        with tempfile.TemporaryFile() as other:
            fd = os.dup(other.fileno())
            code, document, _ = self.site.call("gc", "--detached", "--lock-fd", str(fd))
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_a_lock_file_that_cannot_be_opened_skips_the_pass_and_admission_answers(self):
        import os
        from unittest import mock
        from progon_server import release
        store.ensure_layout(self.site.root)
        lock = store.state_dir(self.site.root) / "gc.lock"
        os.symlink(self.site.root / "elsewhere", lock)  # O_NOFOLLOW refuses it, as a full disk refuses a new file
        self.site.spawn_gc = release.spawn_gc
        with mock.patch.object(os, "posix_spawn") as spawn:
            code, document = self.site.acquire(cpu="999")
            self.assertEqual((code, document["error"]["code"]), (10, "insufficient_capacity"))
            code, document = self.site.acquire()
            self.assertEqual(code, 0)
        spawn.assert_not_called()

    def test_any_error_of_handing_the_lock_over_skips_the_pass_and_admission_answers(self):
        # EMFILE when the lock's descriptor is copied for the pass (taken when it is open on the fd it goes to), or
        # a flock the kernel refuses: no pass, the lock free again, acquire answered as usual
        import errno
        import os
        from unittest import mock
        from progon_server import release
        store.ensure_layout(self.site.root)
        self.site.spawn_gc = release.spawn_gc
        real_open = store.open_gc_lock

        def opened_on_the_handed_fd(root):
            fd = real_open(root)
            release.GC_LOCK_FD = fd  # the copy is made only when the lock is open on that very fd
            return fd
        emfile = OSError(errno.EMFILE, "Too many open files")
        cases = {"dup": (mock.patch.object(release, "GC_LOCK_FD", 3),
                         mock.patch.object(store, "open_gc_lock", side_effect=opened_on_the_handed_fd),
                         mock.patch.object(os, "dup", side_effect=emfile)),
                 "flock": (mock.patch.object(store, "try_flock", side_effect=OSError(errno.ENOLCK, "No locks")),)}
        for key, (name, patches) in enumerate(cases.items()):
            with self.subTest(failing=name):
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    spawn = stack.enter_context(mock.patch.object(os, "posix_spawn"))
                    code, document = self.site.acquire(key="request-emfile-%d" % key)
                self.assertEqual((code, document.get("error")), (0, None))
                spawn.assert_not_called()
                with store.gc_lock(self.site.root) as free:
                    self.assertTrue(free)

    def test_gc_deletes_grant_files_after_the_retention_period(self):
        grant = self.site.grant()
        self.assertEqual(self.site.call("release", *self.site.cred(grant))[0], 0)
        self.site.clock.advance(6 * 86400)
        self.site.call("gc")
        self.assertIsNotNone(self.site.stored(grant))
        self.site.clock.advance(2 * 86400)
        code, document, _ = self.site.call("gc")
        self.assertIn({"grant_id": grant["grant_id"], "action": "deleted"}, document["removed"])
        code, document, _ = self.site.call("diagnostics", *self.site.cred(grant))
        self.assertEqual((code, document["error"]["code"]), (3, "unknown_grant"))


class ReplayTest(unittest.TestCase):
    """A replay of acquire before the detached gc pass has handled the grant (protocol §3 `acquire`)."""

    def setUp(self):
        self.site = Site(self)
        self.site.spawned = []  # the gc pass only started, never run

    def replay(self):
        return self.site.acquire()

    def replay_refused(self, grant, code):
        before = self.site.stored(grant)["token_hash"]
        status, document = self.replay()
        self.assertEqual((status, document["error"]["code"]), (4, code))
        self.assertEqual(self.site.stored(grant)["token_hash"], before)  # the token was not rotated
        self.assertNotIn(grant["grant_id"], self.site.broker.cleaned)  # acquire cleaned nothing itself
        return document

    def test_past_its_activation_deadline(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        document = self.replay_refused(grant, "grant_expired")
        self.assertEqual(document["error"]["details"]["reason"], "activation")
        self.assertEqual(self.site.stored(grant)["state"], "offered")

    def test_past_its_lease_deadline(self):
        grant = self.site.grant()
        self.assertEqual(self.site.start(grant, timeout_seconds=100)[0], 0)
        self.site.clock.advance(701)
        document = self.replay_refused(grant, "grant_expired")
        self.assertEqual(document["error"]["details"]["reason"], "lease")

    def test_its_cleanup_has_begun(self):
        grant = self.site.grant()
        store.open_path(self.site.root, grant["grant_id"]).unlink()  # a cleanup's first step, not yet recorded
        status, document = self.replay()
        self.assertEqual((status, document["error"]["code"]), (10, "cleanup_pending"))
        recorded = self.site.stored(grant)
        recorded["closing"] = "released"
        store.write_grant(self.site.root, recorded)
        self.replay_refused(grant, "grant_released")

    def test_a_live_grant_still_gets_a_new_token(self):
        grant = self.site.grant()
        self.site.clock.advance(800)
        status, document = self.replay()
        self.assertEqual((status, document["grant_id"], document["replayed"]), (0, grant["grant_id"], True))
        self.assertNotEqual(document["token"], grant["token"])

    def test_acquire_replays_an_existing_grant_across_a_server_upgrade(self):
        grant = self.site.grant()
        record = self.site.stored(grant)
        # Server 0.22.3's persisted fingerprint for the default demo/unit request (2 CPU, 2048/1024 MiB).
        record["request_fingerprint"] = "8aa884feb3d6ae66c1eb00750a8f9da5d801bc4866a6ff3550c21b140706cd76"
        store.write_grant(self.site.root, record)

        code, replay = self.replay()
        self.assertEqual(code, 0, replay)
        self.assertEqual((replay["grant_id"], replay["replayed"]), (grant["grant_id"], True))

    def test_a_grant_created_during_capacity_sampling_is_replayed(self):
        granted = []
        normal_context = self.site.context

        def sample_host(_ctx, _grants):
            # Another call finishes the same request while the first call is sampling outside the root lock.
            with mock.patch.object(self.site, "context", normal_context):
                granted.append(self.site.grant())
            return self.site.sample

        with_sampler(self.site, sample_host)
        code, replay = self.replay()
        self.assertEqual(code, 0, replay)
        (original,) = granted
        self.assertEqual((replay["grant_id"], replay["replayed"]), (original["grant_id"], True))
        self.assertNotEqual(replay["token"], original["token"])
        old_code, old_answer, _ = self.site.call("diagnostics", *self.site.cred(original))
        self.assertEqual((old_code, old_answer["error"]["code"]), (3, "invalid_credential"))
        new_code, _, _ = self.site.call("diagnostics", *self.site.cred(replay))
        self.assertEqual(new_code, 0)

    def test_waiting_for_the_grant_lock_holds_no_other_acquire(self):
        grant = self.site.grant()
        common = ("--owner", "alice", "--project", "demo", "--task", "unit", "--disk-mib", "1024")
        with store.grant_lock(self.site.root, grant["grant_id"]):  # as a cleanup holds it through Docker calls
            replay = self.site.call_in_thread("acquire", *common, "--request-key", "request-1", "--cpu", "2",
                                              "--memory-mib", "2048")
            replay.join(0.5)
            self.assertTrue(replay.is_alive())  # the replay waits for the grant
            other = self.site.call_in_thread("acquire", *common, "--request-key", "request-2", "--cpu", "1",
                                              "--memory-mib", "512")
            self.site.ok(other.result(timeout=10))  # another request is not held behind the replay
        answer = self.site.ok(replay.result(timeout=10))
        self.assertEqual((answer["grant_id"], answer["replayed"]), (grant["grant_id"], True))


class StatusTest(unittest.TestCase):
    def test_status_shows_room_and_only_the_callers_grants(self):
        site = Site(self)
        site.sample = host_sample(cpu_total=16, cpu_busy=0)
        mine = site.grant(owner="alice", key="a", cpu="2")
        site.grant(owner="bob", key="b", cpu="3")
        code, document, _ = site.call("status", "--owner", "alice")
        self.assertEqual(code, 0)
        self.assertEqual(document["active_grants"], 2)
        self.assertEqual([g["grant_id"] for g in document["own"]], [mine["grant_id"]])
        self.assertEqual(document["room"]["cpu"], 9.0)
        self.assertEqual(document["capacity"], {"cpu": 14.0, "memory_mib": 61440, "disk_mib": 494880})
        self.assertNotIn("token_hash", document["own"][0])


class CpuFloorTest(unittest.TestCase):
    """`cpu_floor` of server.toml reaches the room of `status` and `acquire` (protocol §2, §4): 8 cores, 1 busy,
    reserve 2, a running 4-CPU grant measured at 0.5 core."""

    def site(self, floor):
        from tests.support import SERVER_TOML
        site = Site(self, toml=SERVER_TOML.replace("logs_max_bytes = 4096\n",
                                                  "logs_max_bytes = 4096\ncpu_floor = %s\n" % floor))
        site.sample = host_sample(cpu_total=8, cpu_busy=1)
        grant = site.grant(key="long", cpu="4")
        code, document, _ = site.start(grant)
        self.assertEqual(code, 0, document)
        site.sample.own_usage = {grant["grant_id"]: {"cpu": 0.5, "memory_mib": 100}}
        return site

    def room(self, site):
        return site.ok(site.call("status", "--owner", "alice"))["room"]["cpu"]

    def test_past_the_startup_window_a_running_grant_keeps_its_floor(self):
        site = self.site(0.75)
        site.clock.advance(59)
        self.assertEqual(self.room(site), 1.5)  # 4 - 0.5 owed in the window
        site.clock.advance(1)
        self.assertEqual(self.room(site), 2.5)  # 4 × 0.75 - 0.5 owed past it
        code, document = site.acquire(key="next", cpu="3")
        self.assertEqual(code, 10, document)
        error = document["error"]
        self.assertEqual((error["code"], error["details"]["kind"], error["details"]["room"]["cpu"]),
                         ("insufficient_capacity", "transient_shortage", 2.5))

    def test_a_floor_of_0_counts_only_the_measured_use(self):
        site = self.site(0)
        site.clock.advance(60)
        self.assertEqual(self.room(site), 5.0)
        code, document = site.acquire(key="next", cpu="3")
        self.assertEqual(code, 0, document)


class ReconcileTest(unittest.TestCase):
    def test_labelled_containers_count_against_the_grant_budget(self):
        site = Site(self)
        grant = site.grant(cpu="2")
        gid = grant["grant_id"]
        site.docker.add_container(store.name_prefix(gid) + "fixture",
                                  {"progon.grant": gid, "progon.owner": "alice"}, cpu=1.0)
        code, document, _ = site.start(grant, cpu=2)
        self.assertEqual((code, document["error"]["code"]), (10, "budget_exceeded"))
        code, _, _ = site.start(grant, cpu=1, memory_mib=1024)
        self.assertEqual(code, 0)

    def test_container_with_a_foreign_owner_label_is_not_adopted(self):
        site = Site(self)
        grant = site.grant(cpu="2")
        gid = grant["grant_id"]
        site.docker.add_container(store.name_prefix(gid) + "intruder",
                                  {"progon.grant": gid, "progon.owner": "mallory"}, cpu=2.0)
        code, _, _ = site.start(grant, cpu=2)
        self.assertEqual(code, 0)
        self.assertEqual(len(site.stored(grant)["containers"]), 1)


class RefusalLineTest(unittest.TestCase):
    """The `refusal` line of an acquire refused for a new grant (protocol §2, §3 `acquire`)."""

    def site(self):
        site = Site(self)
        site.spawned = []  # acquire's detached gc pass is recorded, not run: only acquire itself is looked at
        site.sample = host_sample(cpu_total=16)  # static capacity: 14 CPUs
        return site

    def refused(self, site, key="new", owner="alice", cpu="1", memory="512", disk="1024"):
        code, document = site.acquire(key=key, owner=owner, cpu=cpu, memory=memory, disk=disk)
        self.assertEqual(code, 10, document)
        return document["error"]

    def test_each_refused_call_for_a_new_grant_is_one_line_with_its_kind_and_resources(self):
        site = self.site()
        site.grant(key="holder", cpu="10")
        expected = []
        for _ in range(3):  # three identical calls, three lines
            error = self.refused(site, cpu="8")
            self.assertEqual((error["details"]["kind"], error["details"]["resources"]), ("transient_shortage", ["cpu"]))
            expected.append(("transient_shortage", ["cpu"], 8.0))
        self.assertEqual(self.refused(site, cpu="15")["details"]["kind"], "exceeds_static_cap")
        expected.append(("exceeds_static_cap", ["cpu"], 15.0))
        self.assertEqual(self.refused(site, cpu="14")["details"]["kind"], "measurement_boundary")
        expected.append(("measurement_boundary", ["cpu"], 14.0))
        site.sample = host_sample(cpu_total=16, inodes_free=10)
        self.assertEqual(self.refused(site)["details"]["resources"], ["inodes"])
        expected.append(("transient_shortage", ["inodes"], 1.0))
        site.sample = host_sample(cpu_total=16)
        site.ok(site.call("drain", "--reason", "kernel"))
        self.assertEqual(self.refused(site)["code"], "draining")  # the first look at the drain
        expected.append(("draining", [], 1.0))
        site.ok(site.call("undrain"))
        sample = site.sample

        def sampler(ctx, grants):  # between the two looks: the operator drains now
            site.ok(site.call("drain", "--reason", "kernel"))
            return sample

        with_sampler(site, sampler)
        self.assertEqual(self.refused(site)["code"], "draining")  # the second look
        expected.append(("draining", [], 1.0))
        lines = refusal_lines(site.root)
        self.assertEqual([(line["refusal"], line["resources"], line["cpu"]) for line in lines], expected)
        for line in lines:
            self.assertEqual(set(line), REFUSAL_KEYS)
            self.assertEqual((line["owner"], line["project"], line["memory_mib"], line["disk_mib"], line["at"]),
                             ("alice", "demo", 512, 1024, store.iso(site.clock())))

    def test_refusals_of_a_replay_of_the_arguments_and_status_write_no_line(self):
        site = self.site()
        late = site.grant(key="late")
        conflicting = site.grant(key="conflicting")
        closing = site.grant(key="closing")
        os.unlink(store.open_path(site.root, closing["grant_id"]))  # a cleanup began, its record could not say so
        self.assertEqual(site.acquire(key="conflicting", cpu="3")[1]["error"]["code"], "idempotency_conflict")
        self.assertEqual(site.acquire(key="closing")[1]["error"]["code"], "cleanup_pending")
        self.assertEqual(site.acquire(cpu="0")[1]["error"]["code"], "invalid_arguments")
        site.clock.advance(901)
        self.assertEqual(site.acquire(key="late")[1]["error"]["code"], "grant_expired")
        site.ok(site.call("status", "--owner", "alice"))
        self.assertEqual(refusal_lines(site.root), [])
        self.assertTrue(late and conflicting)

    def history_held(self, site):
        return held_history_lock(site.root)

    def history_full(self, site):
        return failing_open(lambda path: path.endswith(history.SUFFIX))

    def history_disabled(self, site):
        os.unlink(history.meta_path(site.root))
        return failing_open(lambda path: path.startswith(str(history.meta_path(site.root)) + ".tmp-"))

    def test_a_held_full_or_disabled_history_leaves_the_refusal_byte_for_byte_as_it_is(self):
        arguments = ("--owner", "alice", "--request-key", "new", "--project", "demo", "--task", "unit", "--cpu", "15",
                     "--memory-mib", "512", "--disk-mib", "1024")
        control = self.site()
        control.ok(control.call("status", "--owner", "alice"))
        code, _, raw = control.call("acquire", *arguments)
        expected = (code, raw)
        self.assertEqual(len(refusal_lines(control.root)), 1)
        for state in (self.history_held, self.history_full, self.history_disabled):
            with self.subTest(history=state.__name__):
                site = self.site()
                site.ok(site.call("status", "--owner", "alice"))
                guard = HistoryLockGuard(site.root)
                with state(site), guard.watching():
                    code, _, raw = site.call("acquire", *arguments)
                self.assertEqual(guard.violations, [])
                self.assertLessEqual(guard.attempts, 1)
                self.assertEqual((code, raw), expected)
                self.assertEqual(refusal_lines(site.root), [])

    def test_a_refusal_line_fits_2_kib_with_ascii_text_and_is_whole_with_wide_text_or_huge_numbers(self):
        site = self.site()
        doubled = '"\\' * 64  # 128 characters JSON writes as two each
        self.refused(site, owner=doubled, cpu="15")
        wide = "\U0001F600" * 128
        self.refused(site, owner=wide, cpu="15")
        huge = "9" * 2500
        error = self.refused(site, memory=huge)
        self.assertEqual((error["code"], error["details"]["kind"]), ("insufficient_capacity", "exceeds_static_cap"))
        raw = b"".join(path.read_bytes() for path in sorted(history.history_dir(site.root).glob("*.jsonl")))
        narrow_line, wide_line, huge_line = [line + b"\n" for line in raw.split(b"\n") if b'"refusal"' in line]
        self.assertLessEqual(len(narrow_line), 2048)
        self.assertIn(wide.encode("utf-8"), wide_line)
        self.assertIn(huge.encode(), huge_line)
        lines = refusal_lines(site.root)
        self.assertEqual([(line["owner"], line["memory_mib"]) for line in lines],
                         [(doubled, 512), (wide, 512), ("alice", int(huge))])

    def test_the_line_is_written_outside_the_global_lock(self):
        site = self.site()
        real_write = os.write
        paused, go = threading.Event(), threading.Event()

        def write(fd, data):
            if (fd_path(fd) or "").endswith(history.SUFFIX) and b'"refusal"' in bytes(data):
                paused.set()
                go.wait(60)
            return real_write(fd, data)

        results = {}
        with mock.patch("os.write", write):
            refused = threading.Thread(target=lambda: results.update(refused=site.acquire(key="big", cpu="15")),
                                       daemon=True)
            refused.start()
            self.assertTrue(paused.wait(30))  # the refused acquire is writing its line, held there
            fitting = threading.Thread(target=lambda: results.update(fitting=site.acquire(key="small")), daemon=True)
            fitting.start()
            fitting.join(20)
            self.assertFalse(fitting.is_alive(), "a refusal line was written under the global lock")
            go.set()
            refused.join(30)
        self.assertEqual(results["fitting"][0], 0)
        code, document = results["refused"]
        self.assertEqual((code, document["error"]["details"]["kind"]), (10, "exceeds_static_cap"))
        self.assertEqual([line["refusal"] for line in refusal_lines(site.root)], ["exceeds_static_cap"])


DAY = 86400
OUTCOME = ("--verdict", "GREEN", "--waited-seconds", "30", "--base", "alice")
OUTCOME_KEYS = {"v", "kind", "grant_id", "at", "oseq", "written_at", "verdict", "waited_seconds", "base", "base_cut",
                "passed", "failed", "skipped", "other"}


def lines_of(root, gid, kind=None):
    lines = []
    directory = history.history_dir(root)
    if directory.is_dir():
        for path in sorted(directory.glob("*" + history.SUFFIX)):
            lines.extend(line for line in history.read_file(path)[0]
                         if line.get("grant_id") == gid and (kind is None or line.get("kind") == kind))
    return lines


def normalized(value):
    """JSON text of `value` with every id (12 or more hex digits) as `H`: two sites have ids of their own."""
    return re.sub(r"[0-9a-f]{12,}", "H", json.dumps(value, sort_keys=True))


class ReportTest(unittest.TestCase):
    """`report`: the client's outcome of a grant (protocol §3), into its record and the run history (§2)."""

    def setUp(self):
        self.site = Site(self)
        self.site.spawned = []  # acquire's detached gc pass is recorded, not run

    def report(self, grant, *arguments, site=None):
        site = site or self.site
        return site.call("report", *site.cred(grant), *arguments)

    def record_bytes(self, grant):
        return store.grant_path(self.site.root, grant["grant_id"]).read_bytes()

    def keep(self, site, cid, times=None):
        """`docker rm` of `cid` does nothing (`times` times; None: until `released` is set)."""
        real = site.docker.remove_container
        state = {"left": times, "released": False}

        def remove(ref):
            if ref == cid and not state["released"] and (state["left"] is None or state["left"] > 0):
                if state["left"] is not None:
                    state["left"] -= 1
                return
            real(ref)

        site.docker.remove_container = remove
        return state

    def fixture(self, site, grant, **kwargs):
        gid = grant["grant_id"]
        return site.docker.add_container(store.name_prefix(gid) + "fixture",
                                         {"progon.grant": gid, "progon.owner": grant.get("owner", "alice")}, **kwargs)

    # ---- validation ------------------------------------------------------------

    def test_an_invalid_outcome_is_an_argument_error_that_changes_nothing(self):
        grant = self.site.grant()
        valid = {"verdict": "GREEN", "waited-seconds": "30", "base": "alice"}
        invalid = [("verdict", ""), ("verdict", "V" * 65), ("verdict", "a\x01b"),
                   ("waited-seconds", "-1"), ("waited-seconds", "2592001"), ("waited-seconds", "soon"),
                   ("base", ""), ("base", "b" * 129), ("base", "a\x01b"), ("base", "-alice")]
        invalid += [(counter, value) for counter in grants.COUNTERS
                    for value in ("-1", "1000000001", "1.5", "1e3", "abc")]
        before = self.record_bytes(grant)
        for name, value in invalid:
            with self.subTest(name=name, value=value):
                fields = dict(valid, **{name: value})
                arguments = ["--%s=%s" % item for item in fields.items()]
                code, document, _ = self.report(grant, *arguments)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))
                self.assertEqual(self.record_bytes(grant), before)
        self.assertNotIn("refused:report", [event["kind"] for event in self.site.stored(grant)["events"]])
        self.assertEqual(self.site.ok(self.site.call("release", *self.site.cred(grant)))["state"], "released")

    def test_the_bounds_are_taken_and_the_counters_are_optional(self):
        grant = self.site.grant()
        self.site.ok(self.report(grant, *OUTCOME))
        self.assertFalse(set(grants.COUNTERS) & set(self.site.stored(grant)["client_outcome"]))
        for waited, counter in (("0", "0"), ("2592000", "1000000000")):
            with self.subTest(waited=waited):
                arguments = ["--verdict", "V" * 64, "--waited-seconds", waited, "--base", "b" * 128]
                for name in grants.COUNTERS:
                    arguments += ["--" + name, counter]
                self.site.ok(self.report(grant, *arguments))
                recorded = self.site.stored(grant)["client_outcome"]
                self.assertEqual([recorded[name] for name in grants.COUNTERS], [int(counter)] * 4)
                self.assertEqual(recorded["waited_seconds"], int(waited))

    # ---- `ok` means the record holds it ----------------------------------------

    def test_ok_means_recorded_and_a_record_that_cannot_be_written_is_report_unrecorded(self):
        grant = self.site.grant()
        before = self.record_bytes(grant)
        with mock.patch.object(store, "write_grant", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            code, document, _ = self.report(grant, *OUTCOME)
        self.assertEqual((code, document["error"]["code"]), (12, "report_unrecorded"))
        self.assertEqual(self.record_bytes(grant), before)
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.site.ok(self.site.call("gc"))
        self.assertEqual(lines_of(self.site.root, grant["grant_id"], "outcome"), [])
        self.assertNotIn("outcome", lines_of(self.site.root, grant["grant_id"], "grant")[0])
        self.site.clock.advance(8 * DAY)  # past retention_days: the record goes
        self.site.ok(self.site.call("gc"))
        code, document, _ = self.report(grant, *OUTCOME)
        self.assertEqual((code, document["error"]["code"]), (3, "unknown_grant"))

    def test_report_takes_the_latest_token_and_changes_neither_state_deadline_nor_release(self):
        grant = self.site.grant()
        replay = self.site.grant()  # the same request again: a new token
        self.assertEqual(replay["grant_id"], grant["grant_id"])
        code, document, _ = self.report(grant, *OUTCOME)
        self.assertEqual((code, document["error"]["code"]), (3, "invalid_credential"))
        before = self.site.stored(replay)
        self.site.clock.advance(60)
        answer = self.site.ok(self.report(replay, *OUTCOME))
        self.assertEqual((answer["grant_id"], answer["oseq"], answer["changed"]), (grant["grant_id"], 1, True))
        after = self.site.stored(replay)
        self.assertEqual((after["state"], after["activation_deadline"], after["events"]),
                         (before["state"], before["activation_deadline"], before["events"]))
        self.assertEqual(self.site.ok(self.site.call("release", *self.site.cred(replay)))["state"], "released")

    # ---- the same outcome, another outcome ---------------------------------------

    def test_the_same_outcome_changes_nothing_and_another_in_the_same_second_takes_the_next_oseq(self):
        grant = self.site.grant()
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        first = self.site.ok(self.report(grant, *OUTCOME))
        self.assertEqual((first["oseq"], first["changed"]), (1, True))
        before, lines = self.record_bytes(grant), lines_of(self.site.root, grant["grant_id"])
        self.site.clock.advance(5)
        again = self.site.ok(self.report(grant, *OUTCOME))
        self.assertEqual((again["at"], again["oseq"], again["changed"]), (first["at"], 1, False))
        self.assertEqual(self.record_bytes(grant), before)
        self.assertEqual(lines_of(self.site.root, grant["grant_id"]), lines)
        other = self.site.ok(self.report(grant, "--verdict", "FAILED", "--waited-seconds", "30", "--base", "alice"))
        last = self.site.ok(self.report(grant, "--verdict", "TIMEOUT", "--waited-seconds", "30", "--base", "alice"))
        self.assertEqual((other["oseq"], last["oseq"], other["at"]), (2, 3, last["at"]))
        outcomes = lines_of(self.site.root, grant["grant_id"], "outcome")
        self.assertEqual([(line["oseq"], line["verdict"], line["at"]) for line in outcomes],
                         [(1, "GREEN", first["at"]), (2, "FAILED", other["at"]), (3, "TIMEOUT", last["at"])])

    # ---- a late OOM and an outcome in one sync -------------------------------------

    def ended_with_pending_cleanup(self, site):
        """A started grant expired with its cleanup left pending: one fixture container it could not remove,
        found OOM-killed by the next cleanup."""
        grant = site.grant()
        site.ok(site.start(grant))
        fixture = self.fixture(site, grant, status="exited")
        kept = self.keep(site, fixture, times=1)
        site.clock.advance(10_000)  # past the lease
        site.call("wait", *site.cred(grant), "--seconds", "0")
        site.docker.containers[fixture]["State"]["OOMKilled"] = True
        self.assertEqual([line["kind"] for line in lines_of(site.root, grant["grant_id"])], ["grant"])
        return grant, kept

    def test_a_late_oom_and_an_outcome_reach_the_history_in_one_sync(self):
        grant, _ = self.ended_with_pending_cleanup(self.site)
        with held_history_lock(self.site.root):
            self.site.ok(self.report(grant, *OUTCOME))
        self.site.ok(self.site.call("gc"))
        lines = lines_of(self.site.root, grant["grant_id"])
        self.assertEqual([line["kind"] for line in lines], ["grant", "update", "outcome"])
        self.assertEqual((lines[1]["oom"], lines[1]["cleanup_pending"]), (True, False))
        self.site.ok(self.site.call("gc"))
        self.assertEqual(len(lines_of(self.site.root, grant["grant_id"])), 3)

    def test_a_failed_outcome_line_after_a_written_update_moves_the_mark_by_the_update_only(self):
        grant, _ = self.ended_with_pending_cleanup(self.site)
        with held_history_lock(self.site.root):
            self.site.ok(self.report(grant, *OUTCOME))
        real_write = os.write

        def write(fd, data):
            if (fd_path(fd) or "").endswith(history.SUFFIX) and b'"kind":"outcome"' in bytes(data):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(fd, data)

        with mock.patch("os.write", write):
            self.site.ok(self.site.call("gc"))
        lines = lines_of(self.site.root, grant["grant_id"])
        self.assertEqual([line["kind"] for line in lines], ["grant", "update"])
        stored = self.site.stored(grant)
        mark, update = stored["history_mark"], lines[1]
        self.assertEqual(mark["fseq"], update["fseq"])
        self.assertEqual(mark["facts"], history.facts(self.site.root, stored))
        self.assertEqual({key: mark["facts"][key] for key in update if key in mark["facts"]},
                         {key: update[key] for key in update if key in mark["facts"]})
        self.assertIn(history.month_of(self.site.clock()), mark["files"])
        self.assertIsNone(mark["outcome_oseq"])
        self.site.ok(self.site.call("gc"))
        lines = lines_of(self.site.root, grant["grant_id"])
        self.assertEqual([line["kind"] for line in lines], ["grant", "update", "outcome"])
        self.assertEqual(self.site.stored(grant)["history_mark"]["fseq"], 2)

    # ---- an outcome before and after the end ------------------------------------

    def test_an_outcome_before_the_end_is_inside_the_grant_line_and_one_after_is_its_own_line(self):
        grant = self.site.grant()
        self.site.ok(self.site.start(grant))
        fixture = self.fixture(self.site, grant)
        kept = self.keep(self.site, fixture)
        early = self.site.ok(self.report(grant, *OUTCOME))
        self.assertEqual(self.site.call("release", *self.site.cred(grant))[1]["error"]["code"], "cleanup_pending")
        self.site.clock.advance(31 * DAY)
        kept["released"] = True
        self.site.ok(self.site.call("gc"))
        lines = lines_of(self.site.root, grant["grant_id"])
        self.assertEqual([line["kind"] for line in lines], ["grant"])
        inside = lines[0]["outcome"]
        self.assertEqual((inside["verdict"], inside["at"], inside["oseq"], inside["base_cut"]),
                         ("GREEN", early["at"], 1, 0))
        month = history.month_of(self.site.clock())
        self.assertEqual([line["grant_id"] for line in history.read_file(history.month_path(self.site.root,
                                                                                            month))[0]],
                         [grant["grant_id"]])
        self.site.clock.advance(5)
        late = self.site.ok(self.report(grant, "--verdict", "FAILED", "--waited-seconds", "30", "--base", "alice"))
        outcome = lines_of(self.site.root, grant["grant_id"], "outcome")
        self.assertEqual([(line["verdict"], line["at"], line["oseq"]) for line in outcome], [("FAILED", late["at"], 2)])
        self.assertGreaterEqual(store.epoch(late["at"]), store.epoch(lines[0]["ended_at"]))

    # ---- line sizes -------------------------------------------------------------

    def test_lines_with_an_outcome_fit_2_kib_at_every_ascii_limit_and_are_whole_with_wide_characters(self):
        def outcome(verdict, base):
            arguments = ["--verdict", verdict, "--waited-seconds", "2592000", "--base", base]
            for name in grants.COUNTERS:
                arguments += ["--" + name, "1000000000"]
            return arguments

        wide_verdict = "\U0001F602\U0001F603" * 32  # reversed it reads otherwise: the second report is another outcome
        for owner, base, verdict, limited in (('"\\' * 64, '\\"' * 64, '"\\' * 32, True),
                                              ("\U0001F600" * 128, "\U0001F601" * 128, wide_verdict, False)):
            with self.subTest(limited=limited):
                site = Site(self)
                site.spawned = []
                code, document, _ = site.call("acquire", "--owner", owner, "--request-key", "joint", "--project",
                                              owner, "--task", "progon unit run", "--cpu", "1", "--memory-mib",
                                              "512", "--disk-mib", "1024")
                self.assertEqual(code, 0, document)
                site.ok(self.report(document, *outcome(verdict, base), site=site))
                site.ok(site.call("release", *site.cred(document)))
                site.ok(self.report(document, *outcome(verdict[::-1], base), site=site))
                raw = b"".join(path.read_bytes() for path in sorted(history.history_dir(site.root).glob("*.jsonl")))
                found = [line + b"\n" for line in raw.split(b"\n") if document["grant_id"].encode() in line]
                self.assertEqual(len(found), 2)
                if limited:
                    for line in found:
                        self.assertLessEqual(len(line), 2048)
                else:
                    self.assertTrue(all(base.encode("utf-8") in line for line in found))
                grant_line, outcome_line = lines_of(site.root, document["grant_id"])
                self.assertEqual((grant_line["owner"], grant_line["project"]), (owner, owner))
                self.assertEqual((grant_line["outcome"]["base"], grant_line["outcome"]["verdict"]), (base, verdict))
                self.assertEqual((outcome_line["base"], outcome_line["verdict"]), (base, verdict[::-1]))
                self.assertTrue(set(outcome_line) <= OUTCOME_KEYS)
                self.assertEqual(set(grant_line["outcome"]) | {"v", "kind", "grant_id", "written_at"},
                                 set(outcome_line))

    # ---- the history never holds report up -----------------------------------

    def history_held(self, site):
        return held_history_lock(site.root)

    def history_full(self, site):
        return failing_open(lambda path: path.endswith(history.SUFFIX))

    def history_disabled(self, site):
        os.unlink(history.meta_path(site.root))
        return failing_open(lambda path: path.startswith(str(history.meta_path(site.root)) + ".tmp-"))

    def ended_with_full_events(self, site):
        grant = site.grant()
        site.ok(site.call("release", *site.cred(grant)))
        stored = site.stored(grant)
        stored["events"] = [store.make_event(site.clock(), "note", None, None, "filler %d" % index)
                            for index in range(store.MAX_EVENTS)]
        stored["events_dropped"] = True
        store.write_grant(site.root, stored)
        return grant

    def ended_with_room_for_events(self, site):
        grant = site.grant()
        site.ok(site.call("release", *site.cred(grant)))
        self.assertFalse(site.stored(grant)["events_dropped"])
        return grant

    def observed(self, site, grant, call):
        code, document, _ = call()
        stored = site.stored(grant)
        return (code, normalized(document)), normalized((stored["state"], stored["events"], stored["events_dropped"]))

    def test_report_on_an_ended_grant_never_waits_for_the_history_and_its_outcome_reaches_it_by_gc(self):
        calls = {"report": lambda site, grant: lambda: self.report(grant, *OUTCOME, site=site),
                 "release": lambda site, grant: lambda: site.call("release", *site.cred(grant))}
        for ended in (self.ended_with_full_events, self.ended_with_room_for_events):
            for name, call in calls.items():
                control = Site(self)
                control_grant = ended(control)
                expected = self.observed(control, control_grant, call(control, control_grant))
                for state in (self.history_held, self.history_full, self.history_disabled):
                    with self.subTest(events=ended.__name__, call=name, history=state.__name__):
                        site = Site(self)
                        grant = ended(site)
                        guard = HistoryLockGuard(site.root)
                        with state(site), guard.watching():
                            self.assertEqual(self.observed(site, grant, call(site, grant)), expected)
                        self.assertEqual(guard.violations, [])
                        self.assertLessEqual(guard.attempts, 1)
                        if name != "report":
                            continue
                        self.assertEqual(site.stored(grant)["client_outcome"]["verdict"], "GREEN")
                        self.assertEqual(lines_of(site.root, grant["grant_id"], "outcome"), [])
                        site.ok(site.call("gc"))
                        self.assertEqual([line["verdict"]
                                          for line in lines_of(site.root, grant["grant_id"], "outcome")], ["GREEN"])
                if name == "report":
                    self.assertEqual(len(lines_of(control.root, control_grant["grant_id"], "outcome")), 1)

    # ---- an outcome while gc moves the grant into the history --------------------

    def watch_deletion(self, site, gid):
        """Patch store.delete_grant to record, at the moment the record goes: whether the grant's lock is held (a
        take without waiting on a descriptor of its own fails) and the outcome lines the history holds then."""
        seen = []
        real_delete, real_flock = store.delete_grant, fcntl.flock
        lock_path = store.grants_dir(site.root) / (gid + ".lock")

        def delete_grant(root, name):
            if name == gid:
                fd = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC)
                try:
                    real_flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = False
                except BlockingIOError:
                    held = True
                finally:
                    os.close(fd)
                seen.append({"lock_held": held, "outcomes": [(line["verdict"], line["at"], line["oseq"])
                                                             for line in lines_of(root, gid, "outcome")]})
            return real_delete(root, name)

        return seen, mock.patch.object(store, "delete_grant", delete_grant)

    def test_an_outcome_taken_during_the_pass_is_in_the_history_before_the_record_goes(self):
        site = self.site
        grant = site.grant()
        gid = grant["grant_id"]
        site.ok(site.call("release", *site.cred(grant)))
        site.ok(self.report(grant, *OUTCOME))
        site.clock.advance(8 * DAY)
        real = site.docker.labelled_grants
        answers = []

        def labelled_grants(key):  # the inventory: after the pass's first sync, before its decision to delete
            with held_history_lock(site.root):
                worker = threading.Thread(target=lambda: answers.append(self.report(
                    grant, "--verdict", "FAILED", "--waited-seconds", "30", "--base", "alice")), daemon=True)
                worker.start()
                worker.join(30)
                self.assertEqual(len(lines_of(site.root, gid, "outcome")), 1)  # the new one is not written yet
            return real(key)

        site.docker.labelled_grants = labelled_grants
        seen, watching = self.watch_deletion(site, gid)
        with watching:
            swept = site.ok(site.call("gc"))
        answer = site.ok(answers[0])
        self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
        # at the moment the record goes, under its lock, the accepted outcome is already a line of the history
        [moment] = seen
        self.assertTrue(moment["lock_held"])
        self.assertEqual(moment["outcomes"][-1:], [("FAILED", answer["at"], answer["oseq"])])
        outcomes = lines_of(site.root, gid, "outcome")
        self.assertEqual([(line["verdict"], line["at"], line["oseq"]) for line in outcomes][-1:],
                         [("FAILED", answer["at"], answer["oseq"])])

    def test_a_report_waiting_for_the_grant_lock_of_the_deletion_finds_the_record_gone(self):
        site = self.site
        grant = site.grant()
        gid = grant["grant_id"]
        site.ok(site.call("release", *site.cred(grant)))
        accepted = site.ok(self.report(grant, *OUTCOME))  # the outcome accepted before the pass
        site.clock.advance(8 * DAY)
        in_fsync, let_go, entered = threading.Event(), threading.Event(), threading.Event()
        record_after = []
        real_fsync, real_flock = os.fsync, fcntl.flock
        lock_path = str(store.grants_dir(site.root) / (gid + ".lock"))
        gc_thread = []

        def fsync(fd):
            if (fd_path(fd) or "").endswith(history.SUFFIX) and threading.current_thread() in gc_thread:
                in_fsync.set()
                let_go.wait(30)
            return real_fsync(fd)

        def flock(fd, operation):
            waiting = (fd_path(fd) == lock_path and not operation & fcntl.LOCK_NB and not operation & fcntl.LOCK_UN
                       and threading.current_thread() not in gc_thread)
            if waiting:
                entered.set()
            result = real_flock(fd, operation)
            if waiting:
                record_after.append(store.grant_path(site.root, gid).exists())
            return result

        results = {}
        seen, watching = self.watch_deletion(site, gid)
        with watching, mock.patch("os.fsync", fsync), mock.patch("fcntl.flock", flock):
            sweeper = threading.Thread(target=lambda: results.update(gc=site.call("gc")), daemon=True)
            gc_thread.append(sweeper)
            sweeper.start()
            self.assertTrue(in_fsync.wait(30))  # gc holds the grant lock inside its decision to delete
            reporter = threading.Thread(target=lambda: results.update(report=self.report(grant, *OUTCOME)),
                                        daemon=True)
            reporter.start()
            self.assertTrue(entered.wait(30))
            let_go.set()
            sweeper.join(30)
            reporter.join(30)
        self.assertIn({"grant_id": gid, "action": "deleted"}, site.ok(results["gc"])["removed"])
        # the deletion itself: the grant lock still held (the report still waits) and the accepted outcome in the
        # history
        [moment] = seen
        self.assertTrue(moment["lock_held"])
        self.assertEqual(moment["outcomes"], [("GREEN", accepted["at"], accepted["oseq"])])
        code, document, _ = results["report"]
        self.assertEqual((code, document["error"]["code"]), (3, "unknown_grant"))
        self.assertEqual(record_after, [False])


if __name__ == "__main__":
    unittest.main()
