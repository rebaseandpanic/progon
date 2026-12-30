"""The image stage of a grant (protocol §3 `image-build`): the command, its session, the executor's order, logs,
limits and the record of a key's projects. Docker, the registry, the daemon's exports and the builder are doubles;
the executor runs in the test's process (`imagestage.execute`), its sleeps advance the clock."""

import base64
import collections
import contextlib
import fcntl
import sys
import gzip
import hashlib
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon_server import buildcache, buildkit, config, imagecontext, imagedisk, imageexternal, imageoci, imagestage
from progon_server import imagekey, imagestore, preparation, store
from progon_server.errors import ProgonError
from progon_server.imageresolve import FOUND, UNAVAILABLE, Answer
from tests.support import Site
from tests.test_buildkit import BUILDKIT_IMAGE, BUILDKIT_TOML
from tests.test_imageexternal import Archive, FakeDaemon

ALPINE = "docker.io/library/alpine:3.20"
DEBIAN = "docker.io/library/debian:12"
SYNTAX = "docker.io/docker/dockerfile:1"
class Room(collections.namedtuple("Room", "f_bavail f_frsize f_favail f_files")):
    @property
    def f_blocks(self):
        return self.f_bavail
INODES = 1 << 30  # far above any floor: the stage measures inodes too and none of these tests is short of them
PLENTY = Room(1 << 40, 4096, INODES, INODES)
NONE_LEFT = Room(0, 4096, INODES, INODES)
SUBIDS = "4321:300000:65536\n"


def folder_archive(dockerfile, extra=None):
    """(gzip tar of a folder holding `dockerfile` and the files of `extra`, its tree, its entries)."""
    files = dict({"Dockerfile": dockerfile.encode()}, **{name: data for name, data in (extra or {}).items()})
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o644
            tar.addfile(member, io.BytesIO(data))
    tree = imagecontext.tree_of({name: (0o644, hashlib.sha256(data).hexdigest()) for name, data in files.items()}, {})
    return gzip.compress(raw.getvalue(), mtime=0), tree, len(files)


class FakeRegistry:
    """Answers per normalized reference: FOUND with a digest, or UNAVAILABLE; `asked` in order."""

    def __init__(self):
        self.answers, self.asked, self.during = {}, [], None

    def inspect(self, reference, stop=imagestore.never):
        self.asked.append(reference)
        if self.during is not None:
            self.during(reference)
        return self.answers.get(reference) or Answer(UNAVAILABLE, message="no route to the registry")


class FakeBuilder:
    """Builds a folder's key as an image of the daemon, with its record and keymeta, unless `fail` names the folder;
    `during(job)` runs at its start, `steps` are reported in order."""

    def __init__(self, case):
        self.case, self.jobs, self.fail, self.during = case, [], {}, None
        self.steps = [(1, None), (2, 3), (3, 3)]
        self.onbuild = {}
        self.log_bytes = b""

    def build(self, ctx, job):
        job.before_build()
        self.jobs.append(job)
        job.log(b"#1 [internal] load build definition\n")
        if self.during is not None:
            self.during(job)
        for step, steps in self.steps:
            job.progress(step, steps)
            job.log(("#%d step %d\n" % (step + 1, step)).encode())
        if self.log_bytes:
            job.log(self.log_bytes)
        if job.folder in self.fail:
            raise ProgonError("image_build_failed", "a step failed", {"step": self.fail[job.folder]})
        reference = imagestore.image_reference(job.key)
        archive = Archive(reference, onbuild=self.onbuild.get(job.folder, ()), layer=job.key.encode())
        image_id = archive.digest
        ctx.docker.images[reference] = {"Id": image_id, "Config": {"Env": []}}
        self.case.daemon.archives[reference] = archive
        self.case.daemon.present.add(reference)
        job.store.write_keymeta(job.key, {"key": job.key, "config_digest": archive.config["digest"],
                                          "onbuild": list(self.onbuild.get(job.folder, ()))})
        job.store.write_record(job.key, {"key": job.key, "image_id": image_id,
                                         "projects": [[job.project, job.folder]]})
        return image_id


class Case(unittest.TestCase):
    toml = BUILDKIT_TOML

    def setUp(self):
        files = Path(tempfile.mkdtemp(prefix="progon-subid-"))
        self.addCleanup(shutil.rmtree, files)
        for name in ("subuid", "subgid"):
            (files / name).write_text(SUBIDS)
            patcher = mock.patch.object(buildkit, "SUB%s_FILE" % name[3:].upper(), str(files / name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.site = Site(self, toml=self.toml)
        self.site.docker.images[BUILDKIT_IMAGE] = {"Id": "sha256:" + "9" * 64, "Config": {"Env": []}}
        self.registry = FakeRegistry()
        self.daemon = FakeDaemon(str(self.site.image_store), {})
        self.builder = FakeBuilder(self)
        self.spawned, self.ticks = [], {}
        self.room = PLENTY
        self.on_sleep = None  # called with the seconds of each sleep, after the clock advanced
        built = self.site.context

        def context(root, site_config):
            ctx = built(root, site_config)
            ctx.registry, ctx.image_daemon, ctx.image_builder = self.registry, self.daemon, self.builder
            ctx.spawn_stage = self.spawn
            ctx.stage_ticks = self.ticks.get
            ctx.sleep = self.sleep
            ctx.statvfs = lambda _path: self.room
            return ctx
        self.site.context = context
        self.images = {}

    # doubles -----------------------------------------------------------------------------------------

    def spawn(self, _ctx, gid):
        pid = 40000 + len(self.spawned)
        self.spawned.append(gid)
        self.ticks[pid] = "ticks-%d" % pid
        return pid

    def sleep(self, seconds):
        self.site.clock.advance(seconds)
        if self.on_sleep is not None:
            self.on_sleep(seconds)

    def image(self, reference, onbuild=(), layer=b"layer"):
        """An external image the registry knows: its archive, answered by the registry and exported by the daemon."""
        archive = Archive(reference, onbuild=onbuild, layer=layer)
        name, _, _ = reference.rpartition(":")
        self.daemon.archives[name + "@" + archive.digest] = archive
        self.registry.answers[reference] = Answer(FOUND, archive.digest, archive.config["digest"])
        self.images[reference] = archive
        return archive

    # the grant and the stage -----------------------------------------------------------------------------------------

    def grant(self, project="demo", key=None):
        key = key or "request-%d" % len(self.spawned) + "-" + os.urandom(4).hex()
        code, document, _ = self.site.call("acquire", "--owner", "alice", "--request-key", key, "--project", project,
                                           "--task", "unit", "--cpu", "2", "--memory-mib", "2048", "--disk-mib",
                                           "1024", "--image-build")
        if code != 0:
            raise AssertionError("acquire failed: %s" % document)
        return document

    def command(self, grant, *arguments, stdin=b""):
        return self.site.call("image-build", *self.site.cred(grant), *arguments, stdin=stdin)

    def ok(self, grant, *arguments, stdin=b""):
        return self.site.ok(self.command(grant, *arguments, stdin=stdin))

    def begin(self, grant, folders, final, timeout=600, send=True, extras=None):
        """`--begin` of {name: Dockerfile text}, every folder then sent with `--context` unless `send` is false."""
        self.sent = {name: folder_archive(text, (extras or {}).get(name)) for name, text in folders.items()}
        request = {"final": final, "timeout_seconds": timeout,
                   "folders": [{"name": name, "tree": tree, "bytes": len(data), "entries": entries}
                               for name, (data, tree, entries) in self.sent.items()]}
        answer = self.ok(grant, "--begin", stdin=json.dumps(request).encode())
        if send:
            named = {tree: name for name, (_, tree, _) in self.sent.items()}  # `need` lists trees (protocol §3)
            for tree in answer["need"]:
                self.send(grant, named[tree])
        return answer

    def send(self, grant, name):
        data, tree, _ = self.sent[name]
        return self.ok(grant, "--context", "--tree", tree, stdin=data)

    def execute(self, grant):
        ctx = self.site.context(self.site.root, config.load(self.site.root))
        return imagestage.execute(ctx, grant["grant_id"])

    def poll(self, grant, *arguments):
        return self.ok(grant, "--poll", *arguments)

    def run_stage(self, grant, folders, final, **options):
        self.begin(grant, folders, final, **options)
        self.execute(grant)
        return self.poll(grant)

    def record(self, grant):
        return imagestage.read_record(self.site.root, grant["grant_id"])

    def store(self):
        return imagestore.Store(self.site.image_store, self.site.docker.info["ID"])


class RoomCacheTest(unittest.TestCase):
    """The build cache a step's room gives back: under the preparation flock its caller holds, else taking it."""

    def test_the_cache_is_reclaimed_under_the_flock_a_materialization_holds(self):
        from types import SimpleNamespace
        asked = []
        ctx = SimpleNamespace(root=Path("/nonexistent-root"), docker="docker", statvfs=lambda path: None,
                              device=lambda path: 7, sleep=lambda seconds: None, monotonic=lambda: 0.0,
                              now=lambda: 0.0,
                              config=SimpleNamespace(reserve=SimpleNamespace(disk_mib=0), docker_image_dir=None))
        with mock.patch("progon_server.sourceroom.free_for_image_step", lambda *args: None), \
                mock.patch("progon_server.sourceroom.lives", lambda ctx: None), \
                mock.patch("progon_server.sourceroom.promise_for_image_step", lambda *args: None), \
                mock.patch.object(preparation, "reclaim_build_cache",
                                  lambda *args, locked=False, **kwargs: asked.append(locked)):
            room = imagestage._room(ctx, None, "a" * 32, "demo", lambda: None)
            room.cache(7, "/x", 1, contextlib.nullcontext)
            with room.holding_preparation():
                room.cache(7, "/x", 1, contextlib.nullcontext)
            room.cache(7, "/x", 1, contextlib.nullcontext)
        self.assertEqual(asked, [False, True, False])


class RoomReclaimTest(Case):
    """A step's real room over a real ledger, short of disk while the root's build cache holds steps."""

    STEP = 1024 ** 2  # what each step of the cache frees

    def setUp(self):
        super().setUp()
        docker = self.site.docker
        docker.info["DockerRootDir"] = str(self.site.root)
        self.steps = ["sha256:" + char * 64 for char in "678"]
        for step in self.steps:
            docker.images[step] = {"Id": step, "Config": {}}
        buildcache.write(self.site.root, {step: {"parent": None, "created_at": 1.0, "used_at": float(n), "bytes": 1,
                                                 "fs": None} for n, step in enumerate(self.steps)})
        self.ctx = self.site.context(self.site.root, config.load(self.site.root))
        self.line = self.ctx.config.reserve.disk_mib * 1024 ** 2
        self.free = self.line - self.STEP - self.STEP // 2  # two steps bring it back
        self.ctx.statvfs = lambda path: SimpleNamespace(f_bavail=self.free, f_frsize=1, f_favail=10 ** 6)
        remove, self.on_remove = docker.remove_image, lambda: None

        def removing(image_id):
            self.on_remove()
            done = remove(image_id)
            self.free += self.STEP
            return done

        docker.remove_image = removing
        self.cancelled = None
        bound = imagestore.bind(self.ctx.config, docker)
        self.room = imagestage._room(self.ctx, bound, "a" * 32, "demo", lambda: None)
        self.watched = self.room.watch(lambda: self.cancelled, [("docker", self.site.root)])

    def left(self):
        return sorted(buildcache.read(self.site.root))

    def test_a_materialization_short_of_disk_goes_on_once_its_watch_gave_steps_back_under_its_flock(self):
        with preparation.preparation_lock(self.site.root, None, 0), self.room.holding_preparation():
            self.assertIsNone(self.watched())
        self.assertEqual(self.left(), self.steps[2:])

    def test_a_cancel_while_the_watch_gives_the_cache_back_ends_that_and_is_the_answer(self):
        self.on_remove = lambda: setattr(self, "cancelled", "cancelled")
        with preparation.preparation_lock(self.site.root, None, 0), self.room.holding_preparation():
            self.assertEqual(self.watched(), "cancelled")
        self.assertEqual(self.left(), self.steps[1:])

    def test_a_step_refused_while_another_preparation_holds_the_cache_says_so(self):
        with preparation.preparation_lock(self.site.root, None, 0), \
                mock.patch.object(preparation, "RECLAIM_WAIT_SECONDS", 0.1), \
                self.assertRaises(ProgonError) as caught:
            self.room.require("docker", self.site.root, 0)
        self.assertEqual(caught.exception.details["eviction_limit"], "busy")
        self.assertEqual(self.left(), self.steps)

    def test_a_cancel_ends_the_wait_for_the_flock(self):
        self.cancelled = None
        asked = []

        def stop():
            asked.append(1)
            return "cancelled" if len(asked) > 3 else None

        watched = self.room.watch(stop, [("docker", self.site.root)])
        with preparation.preparation_lock(self.site.root, None, 0), \
                mock.patch.object(preparation, "RECLAIM_WAIT_SECONDS", 30):
            began = time.monotonic()
            self.assertEqual(watched(), "cancelled")
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(self.left(), self.steps)


CHAIN = {"base": "FROM %s\nRUN true\n" % ALPINE, "app": "FROM progon.local/base\nRUN make\n"}


class CommandTest(Case):
    def test_image_commands_use_one_credential_refusal(self):
        grant = self.grant()
        data, tree, entries = folder_archive("FROM scratch\n")
        request = {"final": "app", "timeout_seconds": 600, "folders": [
            {"name": "app", "tree": tree, "bytes": len(data), "entries": entries}]}
        operations = ((["--begin"], json.dumps(request).encode()), (["--context", "--tree", tree], data),
                      (["--poll"], b""), (["--log", "--folder", "app", "--max-bytes", "1"], b""), (["--cancel"], b""))
        denied = []
        for gid in (grant["grant_id"], "0" * 32):
            for arguments, stdin in operations:
                code, answer, _ = self.command({"grant_id": gid, "token": "invalid"}, *arguments, stdin=stdin)
                self.assertEqual((code, answer.get("error", {}).get("code")), (3, "invalid_credential"), arguments)
                denied.append(answer["error"])
        self.assertTrue(all(error == denied[0] for error in denied))
        self.assertIsNone(self.record(grant))

    def test_start_requires_the_image_stage_to_finish(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        code, answer, _ = self.site.start(grant)
        self.assertEqual((code, answer.get("error", {}).get("code")), (10, "image_stage_running"))
        self.assertEqual(self.site.docker.created_through_api, [])
        self.execute(grant)
        image_id = self.poll(grant)["outcome"]["image_id"]
        self.site.ok(self.site.start(grant, image=image_id))

    def test_an_existing_start_request_prevents_beginning_an_image_stage(self):
        grant = self.grant()
        gid = grant["grant_id"]
        present = store.read_grant(self.site.root, gid)
        present["spec_fingerprint"] = "1" * 64
        store.write_grant(self.site.root, present)
        data, tree, entries = folder_archive("FROM scratch\n")
        request = {"final": "app", "timeout_seconds": 600, "folders": [
            {"name": "app", "tree": tree, "bytes": len(data), "entries": entries}]}
        code, answer, _ = self.command(grant, "--begin", stdin=json.dumps(request).encode())
        self.assertEqual((code, answer.get("error", {}).get("code")), (4, "grant_started"))
        self.assertIsNone(self.record(grant))

    def test_a_begin_that_loses_the_grant_to_cleanup_does_not_publish_a_stage(self):
        grant = self.grant()
        gid = grant["grant_id"]
        archive, tree, entries = folder_archive("FROM scratch\n")
        request = {"final": "app", "timeout_seconds": 60,
                   "folders": [{"name": "app", "tree": tree, "bytes": len(archive), "entries": entries}]}
        bind = imagestage._bind

        def closing(ctx):
            store.close_grant(ctx.root, gid)
            return bind(ctx)

        with mock.patch.object(imagestage, "_bind", closing):
            _, answer, _ = self.command(grant, "--begin", stdin=json.dumps(request).encode())
        self.assertEqual(answer["error"]["code"], "cleanup_pending")
        self.assertIsNone(self.record(grant))
        self.assertEqual(self.spawned, [])

    def test_an_executor_started_after_closure_does_not_protect_or_build_anything(self):
        grant = self.grant()
        gid = grant["grant_id"]
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        store.close_grant(self.site.root, gid)
        self.execute(grant)
        self.assertEqual(self.record(grant)["outcome"]["error"]["code"], "image_grant_closed")
        self.assertFalse(imagestage.uses_path(self.site.image_store, self.site.root, gid).exists())
        self.assertEqual(self.builder.jobs, [])

    def test_a_builder_pull_refused_for_disk_ends_the_stage_with_its_disk_measurement(self):
        grant = self.grant()
        self.site.docker.images.pop(BUILDKIT_IMAGE)
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        with mock.patch.object(self.site.preparation, "pull", side_effect=preparation.short_of_disk(64, 128, 16)):
            self.execute(grant)
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual(error["code"], "image_insufficient_disk")
        self.assertEqual(error["details"]["fs"], "root")
        self.assertEqual(error["details"]["available_bytes"], 64)
        self.assertEqual(error["details"]["required_bytes"], 128)
        self.assertEqual(error["details"]["evictable_bytes"], 16)

    def test_a_replayed_begin_joins_the_stage_and_starts_no_second_executor(self):
        self.image(ALPINE)
        grant = self.grant()
        first = self.begin(grant, CHAIN, "app")
        again = self.begin(grant, CHAIN, "app", send=False)
        self.assertEqual(again["stage_id"], first["stage_id"])
        self.assertTrue(again["replayed"])
        self.assertFalse(first["replayed"])
        self.assertEqual(len(self.spawned), 1)
        self.execute(grant)
        self.assertEqual(self.execute(grant), {"grant_id": grant["grant_id"], "skipped": "stage_ended"})
        self.assertEqual(len(self.builder.jobs), 2)

    def test_an_executor_can_read_the_stage_as_soon_as_it_is_spawned(self):
        grant = self.grant()
        early = []
        spawn = self.spawn

        def spawn_immediately(ctx, gid):
            early.append(imagestage.execute(ctx, gid))
            return spawn(ctx, gid)

        def observe_start(executor):
            return {"grant_id": executor.gid, "state": "running"}

        with mock.patch.object(self, "spawn", spawn_immediately), \
                mock.patch.object(imagestage._Executor, "run", observe_start):
            self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        self.assertEqual(early, [{"grant_id": grant["grant_id"], "state": "running"}])

    def test_another_request_of_the_grant_is_an_idempotency_conflict(self):
        grant = self.grant()
        self.begin(grant, CHAIN, "app", send=False)
        code, document, _ = self.command(grant, "--begin", stdin=json.dumps({
            "final": "base", "timeout_seconds": 600, "folders": [{"name": "base", "tree": self.sent["base"][1],
                                                                  "bytes": 1, "entries": 1}]}).encode())
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_need_names_the_folders_whose_graph_the_server_lacks(self):
        grant = self.grant()
        answer = self.begin(grant, CHAIN, "app", send=False)
        self.assertEqual(sorted(answer["need"]), sorted(tree for _, tree, _ in self.sent.values()))
        self.send(grant, "base")
        self.assertEqual(self.poll(grant)["need"], [self.sent["app"][1]])
        self.send(grant, "app")
        self.assertEqual(self.poll(grant)["need"], [])
        other = self.grant()
        self.assertEqual(self.begin(other, CHAIN, "app", send=False)["need"], [])

    def test_an_outcome_set_while_the_client_was_away_is_given_by_every_later_poll(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app")
        self.execute(grant)  # the answer of the poll that saw it end was lost: the outcome is on disk
        first, second = self.poll(grant), self.poll(grant)
        self.assertEqual(first["state"], "succeeded")
        self.assertEqual(first["outcome"], second["outcome"])
        self.assertEqual([item["result"] for item in first["outcome"]["images"]], ["built", "built"])
        self.assertEqual(self.begin(grant, CHAIN, "app", send=False)["state"], "succeeded")

    def test_a_dead_executor_is_started_again_by_the_next_call_and_a_live_one_is_not(self):
        grant = self.grant()
        self.begin(grant, CHAIN, "app", send=False)
        self.poll(grant)
        self.assertEqual(len(self.spawned), 1)
        pid = self.record(grant)["pid"]
        self.ticks[pid] = "another process"  # the pid was taken by another process
        self.poll(grant)
        self.assertEqual(len(self.spawned), 2)
        self.ticks.clear()
        self.poll(grant)
        self.ticks.clear()
        answer = self.poll(grant)
        self.assertEqual((answer["state"], answer["outcome"]["error"]["code"]), ("failed", "docker_error"))
        self.assertEqual(len(self.spawned), 3)

    def test_a_grant_acquired_without_image_build_is_refused(self):
        grant = self.site.grant()
        code, document, _ = self.command(grant, "--begin", stdin=b"{}")
        self.assertEqual(code, 2)
        code, document, _ = self.command(grant, "--begin", stdin=json.dumps({
            "final": "base", "timeout_seconds": 600, "folders": [{"name": "base", "tree": "sha256:" + "a" * 64,
                                                                  "bytes": 1, "entries": 1}]}).encode())
        self.assertEqual((code, document["error"]["details"]["field"]), (2, "image_build"))


class ReadyKeyTest(Case):
    def build_once(self):
        self.image(ALPINE)
        grant = self.grant()
        answer = self.run_stage(grant, CHAIN, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        return answer["outcome"]

    def test_a_ready_final_key_is_present_with_nothing_pulled_exported_built_or_sent(self):
        built = self.build_once()
        # the bases evicted from oci/ and the daemon, the registry down, its check stale, the disk below the floor,
        # the preparation flock held by another grant
        shutil.rmtree(self.site.image_store / "oci")
        self.daemon.present.clear()
        self.registry.answers.clear()
        self.site.clock.advance(self.site.context(self.site.root, config.load(self.site.root))
                                .config.image_check_seconds + 1)
        fd = os.open(preparation.lock_path(self.site.root), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.daemon.calls.clear()
        jobs = len(self.builder.jobs)
        grant = self.grant()  # acquire measures the free space again under the ledger lock: before the room goes
        self.room = NONE_LEFT
        begun = self.begin(grant, CHAIN, "app", send=False)
        self.assertEqual(begun["need"], [])
        self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual([(item["folder"], item["result"], item["image_id"]) for item in answer["outcome"]["images"]],
                         [(item["folder"], "present", item["image_id"]) for item in built["images"]])
        self.assertEqual(answer["outcome"]["image_id"], built["image_id"])
        self.assertEqual((self.daemon.calls, len(self.builder.jobs), answer["need"]), ([], jobs, []))

    def test_a_ready_intermediate_key_is_present_and_its_base_is_neither_pulled_nor_exported(self):
        built = self.build_once()
        self.daemon.calls.clear()
        grant = self.grant()
        answer = self.run_stage(grant, dict(CHAIN, app="FROM progon.local/base\nRUN make other\n"), "app")
        results = [(item["folder"], item["result"]) for item in answer["outcome"]["images"]]
        self.assertEqual(results, [("base", "present"), ("app", "built")])
        self.assertEqual(answer["outcome"]["images"][0]["image_id"], built["images"][0]["image_id"])
        self.assertNotIn("pull", [call[0] for call in self.daemon.calls])
        self.assertEqual([job.folder for job in self.builder.jobs], ["base", "app", "app"])

    def test_the_handed_out_image_is_protected_in_uses_until_release(self):
        self.image(ALPINE)
        grant = self.grant()
        answer = self.run_stage(grant, CHAIN, "app")
        path = imagestage.uses_path(self.site.image_store, self.site.root, grant["grant_id"])
        document = json.loads(path.read_text())
        self.assertEqual((document["images"], document["trees"]), ([answer["outcome"]["image_id"]], []))
        self.assertEqual(document["marker_path"], str(store.open_path(self.site.root, grant["grant_id"])))
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.assertFalse(path.exists())
        self.assertIsNone(self.record(grant))


class InputPinTest(Case):
    """What a running stage's builds read stays through an eviction run meanwhile by another root of the daemon on the
    image store they share (protocol §4 "Eviction"), and may go once the stage ended. Only the stage writes `uses/`."""

    def evict_elsewhere(self):
        """Another root's eviction that never gets the room it wants: it takes everything nothing protects."""
        return imagedisk.evict(self.store(), self.site.docker, lambda _path: 1, 1, lambda: 0, 1, "other")

    def roots(self):
        return set(imageoci.roots(self.store()))

    def keys_left(self):
        return sorted(tag.split(":", 1)[1] for tag in self.site.docker.images if tag.startswith("progon-image:"))

    def test_a_later_offline_base_stays_while_the_first_base_is_materialized(self):
        later_ref = "docker.io/library/busybox:1"
        earlier, later = self.image(ALPINE, layer=b"earlier base"), self.image(later_ref, layer=b"later base")
        for ref in (ALPINE, later_ref):
            grant = self.grant()
            answer = self.run_stage(grant, {"app": "FROM %s\nRUN warm\n" % ref}, "app")
            self.assertEqual(answer["state"], "succeeded")
            self.site.ok(self.site.call("release", *self.site.cred(grant)))
        imageoci.remove_roots(self.store(), ["ext:" + earlier.digest])
        self.registry.answers[later_ref] = Answer(UNAVAILABLE)
        self.site.clock.advance(config.load(self.site.root).image_check_seconds + 1)
        self.daemon.during_pull = self.evict_elsewhere
        folders = {"base": "FROM %s\nRUN cold\n" % ALPINE,
                   "app": "FROM progon.local/base\nCOPY --from=%s /etc/passwd /later\n" % later_ref}
        answer = self.run_stage(self.grant(), folders, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertIn("ext:" + later.digest, self.roots())
        self.assertFalse(answer["outcome"]["images"][-1]["registry_checked"])

    def test_a_pinned_index_child_is_protected_when_its_root_is_published(self):
        image = Archive("docker.io/library/debian", layer=b"debian", pinned_index=True)
        pinned = "docker.io/library/debian@" + image.pin
        self.daemon.archives[pinned] = image
        add = imageoci.add
        seen = []

        def evict_after_publication(*args, **kwargs):
            descriptor = add(*args, **kwargs)
            self.evict_elsewhere()
            seen.append("ext:" + image.digest in self.roots())
            return descriptor

        with mock.patch.object(imageoci, "add", evict_after_publication):
            answer = self.run_stage(self.grant(), {"app": "FROM %s\nRUN cold\n" % pinned}, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(seen, [True])

    def test_an_external_base_stays_while_a_build_reads_it_and_may_go_once_the_stage_ended(self):
        tagged = self.image(ALPINE)
        index = Archive("docker.io/library/debian", layer=b"debian", pinned_index=True)  # its root: its amd64 child
        pinned = "docker.io/library/debian@" + index.pin
        self.daemon.archives[pinned] = index
        for base, image in ((ALPINE, tagged), (pinned, index)):
            with self.subTest(base=base):
                root = "ext:" + image.digest
                seen = []
                self.builder.during = lambda job, root=root: seen.append((self.evict_elsewhere(), root in self.roots()))
                answer = self.run_stage(self.grant(), {"app": "FROM %s\nRUN true\n" % base}, "app")
                self.assertEqual(answer["state"], "succeeded")
                self.assertEqual([kept for _, kept in seen], [True])
                self.evict_elsewhere()
                self.assertNotIn(root, self.roots())

    def test_a_base_whose_triggers_are_learned_by_materializing_it_stays_from_its_publication_on(self):
        image = self.image(ALPINE, onbuild=["RUN echo"])  # the store is cold: its triggers are unknown until then
        root = "ext:" + image.digest
        add = imageoci.add
        seen = []

        def published(*args, **kwargs):  # the root just published, its manifest record not yet written
            descriptor = add(*args, **kwargs)
            self.evict_elsewhere()
            seen.append(imageoci.complete(self.store(), root))
            return descriptor
        with mock.patch.object(imageoci, "add", published):
            answer = self.run_stage(self.grant(), {"app": "FROM %s\nRUN true\n" % ALPINE}, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(seen, [True])
        self.evict_elsewhere()
        self.assertNotIn(root, self.roots())

    def test_a_neighbours_image_and_root_stay_while_the_folder_built_on_it_runs_and_may_go_once_the_stage_ended(self):
        self.image(ALPINE)
        seen = {}

        def during(job):
            if job.folder == "app":
                self.evict_elsewhere()
                seen.update(keys=self.keys_left(), guard=imagedisk.protected(self.store().path)[0])
        self.builder.during = during
        answer = self.run_stage(self.grant(), CHAIN, "app")
        self.assertEqual(answer["state"], "succeeded")
        keys = {entry["folder"]: entry["key"] for entry in answer["outcome"]["images"]}
        self.assertEqual(seen["keys"], [keys["base"]])  # the neighbour's image, which app is built on
        self.assertIn("key:" + keys["base"], seen["guard"])  # its root in oci/, which app's build reads
        self.assertNotIn("key:" + keys["base"], imagedisk.protected(self.store().path)[0])
        self.evict_elsewhere()
        self.assertEqual(self.keys_left(), [keys["app"]])  # the final image stays handed out; the neighbour went

    def test_cancellation_interrupts_the_first_neighbour_inspect_and_releases_the_eviction_lock(self):
        self.image(ALPINE)
        chain = dict(CHAIN, final="FROM progon.local/app\nRUN finish\n")
        warm = self.grant()
        answer = self.run_stage(warm, chain, "final")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.site.ok(self.site.call("release", *self.site.cred(warm)))
        neighbours = sorted(imagestore.image_reference(entry["key"]) for entry in answer["outcome"]["images"]
                            if entry["folder"] != "final")
        self.assertEqual(len(neighbours), 2)
        grant = self.grant()
        self.begin(grant, chain, "final")
        inspect = self.site.docker.image_inspect
        inspected, stopped = [], []

        def inspecting(reference, stop=None):
            if reference in neighbours:
                inspected.append(reference)
                if len(inspected) == 1:
                    self.ok(grant, "--cancel")
                reason = stop() if stop is not None else None
                if reason:
                    stopped.append(reason)
                    raise imagestore.Stopped(reason)
            return inspect(reference)

        with mock.patch.object(self.site.docker, "image_inspect", inspecting):
            self.execute(grant)
        self.assertEqual(inspected, neighbours[:1])
        self.assertEqual(stopped, ["cancelled"])
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["reason"]), ("image_grant_closed", "cancelled"))
        with imagestore.attempt(self.store().path / "evict.lock", shared=False) as acquired:
            self.assertTrue(acquired)

    def test_cancellation_interrupts_readiness_checks_during_pin_and_handoff(self):
        self.image(ALPINE)
        for case in ("present pin", "built pin", "before handoff", "after handoff"):
            with self.subTest(case=case):
                grant = self.grant()
                base = "FROM %s\nRUN echo %s\n" % (ALPINE, case)
                pin = case.endswith("pin")
                chain = {"base": base, "app": "FROM progon.local/base\nRUN finish\n"} if pin else {"app": base}
                if case != "built pin":
                    warm = self.grant()
                    warm_chain = {"base": base} if pin else chain
                    result = self.run_stage(warm, warm_chain, next(iter(warm_chain)))
                    self.assertEqual(result["state"], "succeeded", result)
                    key = result["outcome"]["images"][0]["key"]
                    reference = [imagestore.image_reference(key)]
                    self.site.ok(self.site.call("release", *self.site.cred(warm)))
                else:
                    reference = []
                    self.builder.during = lambda job: reference.append(imagestore.image_reference(job.key))

                self.begin(grant, chain, "app")
                inspect = self.site.docker.image_inspect
                lock = self.store().path / "evict.lock"
                stopped = []
                checks = []

                def inspecting(ref, stop=None):
                    if reference and ref == reference[0]:
                        with imagestore.attempt(lock, shared=False) as available:
                            locked = not available
                        mode = self.record(grant)["current"]["mode"]
                        if locked and mode != "resolving":
                            checks.append(ref)
                            target = 2 if case == "after handoff" else 1
                            if len(checks) == target:
                                self.ok(grant, "--cancel")
                                reason = stop() if stop is not None else None
                                if reason:
                                    stopped.append(reason)
                                    raise imagestore.Stopped(reason)
                    return inspect(ref)

                with mock.patch.object(self.site.docker, "image_inspect", inspecting):
                    self.execute(grant)
                self.builder.during = None
                self.assertEqual(stopped, ["cancelled"])
                error = self.poll(grant)["outcome"]["error"]
                self.assertEqual((error["code"], error["details"]["reason"]), ("image_grant_closed", "cancelled"))
                with imagestore.attempt(lock, shared=False) as acquired:
                    self.assertTrue(acquired)


class ExternalUseTest(Case):
    """A stored external base that a stage uses again, built on (a cold key) or only resolved (a ready key), counts as
    used for eviction's order (protocol §4 "Eviction": an external image by its manifest record), whether it is
    referenced by a tag or as a multi-platform index pinned by its digest."""

    def ext_roots(self):
        return {name for name in imageoci.roots(self.store()) if name.startswith("ext:")}

    def evict_one_external(self):
        """Another root's eviction on the image store's filesystem that needs one external image's room: the root it
        took."""
        before = self.ext_roots()
        imagedisk.evict(self.store(), self.site.docker, lambda _path: 1, 1,
                        lambda: 0 if self.ext_roots() == before else 1, 1, "other")
        return before - self.ext_roots()

    def stage(self, base, run):
        grant = self.grant()
        answer = self.run_stage(grant, {"app": "FROM %s\nRUN %s\n" % (base, run)}, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.site.clock.advance(100)
        return answer["outcome"]["images"][0]["result"]

    def test_a_reused_base_is_evicted_after_one_used_less_recently(self):
        alpine = self.image(ALPINE)
        index = Archive("docker.io/library/debian", layer=b"debian", pinned_index=True)  # its root: its amd64 child
        pinned = "docker.io/library/debian@" + index.pin
        self.daemon.archives[pinned] = index
        self.stage(pinned, "first")  # the index stored
        self.stage(ALPINE, "first")  # the tag stored after it
        self.assertEqual(self.stage(pinned, "second"), "built")  # the stored index reused by a cold key
        self.assertEqual(self.evict_one_external(), {"ext:" + alpine.digest})
        self.stage(ALPINE, "third")  # the tag stored again
        self.stage(pinned, "third")  # the index reused after it
        self.assertEqual(self.stage(ALPINE, "third"), "present")  # the stored tag reused by a ready key
        self.assertEqual(self.evict_one_external(), {"ext:" + index.digest})


class NeighbourRootTest(Case):
    """The roots `key:<key>` that exporting a neighbour adds to `oci/` go by eviction and by gc, with the blobs only
    they reached (protocol §4 "Eviction", "Lifecycle"), each parent of a chain changed again and again."""

    evict_elsewhere, roots, keys_left = InputPinTest.evict_elsewhere, InputPinTest.roots, InputPinTest.keys_left

    def neighbour_roots(self):
        return sorted(name for name in self.roots() if name.startswith("key:"))

    def blob_files(self):
        return set(os.listdir(imageoci.layout_path(self.store()) / "blobs" / "sha256"))

    def change_the_parent(self, n, release=True):
        """A stage of a new grant on the chain whose parent changed for the n-th time; its parent's key."""
        grant = self.grant()
        answer = self.run_stage(grant, dict(CHAIN, base="FROM %s\nRUN step %d\n" % (ALPINE, n)), "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        if release:
            self.site.ok(self.site.call("release", *self.site.cred(grant)))
        return {entry["folder"]: entry["key"] for entry in answer["outcome"]["images"]}["base"]

    def test_the_root_of_each_former_parent_goes_with_gc_once_its_key_image_was_evicted(self):
        alpine = self.image(ALPINE)
        parents = [self.change_the_parent(n) for n in range(3)]
        self.assertEqual(self.neighbour_roots(), sorted("key:" + key for key in parents))
        docker_root = self.site.docker.info["DockerRootDir"]
        report = imagedisk.evict(self.store(), self.site.docker, lambda path: 2 if str(path) == docker_root else 1, 2,
                                 lambda: 0, 1, "other")  # the daemon's filesystem short: every key image goes
        self.assertEqual((report["count"], self.keys_left()), (6, []))
        self.assertEqual(len(self.neighbour_roots()), 3)  # on the image store's filesystem: untouched by that
        code, document, _ = self.site.call("gc")
        self.assertEqual(code, 0, document)
        self.assertEqual(document["image_store"]["removed"]["roots"], 3)
        self.assertEqual(self.neighbour_roots(), [])
        self.assertEqual(self.blob_files(), {digest.split(":", 1)[1] for digest in alpine.blobs})  # the base's alone

    def test_former_parents_roots_are_evicted_while_the_one_a_running_build_reads_stays(self):
        self.image(ALPINE)
        former = [self.change_the_parent(n) for n in range(2)]
        seen = {}

        def during(job):
            if job.folder == "app":
                self.evict_elsewhere()
                seen.update(roots=self.neighbour_roots(), complete=[
                    name for name in self.neighbour_roots() if imageoci.complete(self.store(), name)])
        self.builder.during = during
        grant = self.grant()
        answer = self.run_stage(grant, dict(CHAIN, base="FROM %s\nRUN step 2\n" % ALPINE), "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        current = {entry["folder"]: entry["key"] for entry in answer["outcome"]["images"]}["base"]
        self.assertNotIn(current, former)
        self.assertEqual(seen, {"roots": ["key:" + current], "complete": ["key:" + current]})
        self.evict_elsewhere()  # the stage ended: its pin went with it
        self.assertEqual(self.neighbour_roots(), [])
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.evict_elsewhere()
        self.assertEqual((self.roots(), self.blob_files()), (set(), set()))


class ContextTest(Case):
    def outcome_evictions(self, failing):
        chain = {"base": "FROM scratch\nRUN first\n", "app": "FROM progon.local/base\nRUN second\n"}
        grant = self.grant()
        self.begin(grant, chain, "app", send=False)
        expected_keys = []
        bound = self.store()
        untag = self.site.docker.untag_image
        self.site.docker.info["DockerRootDir"] = str(self.site.root)

        def make_short(number, project):
            key = "%064x" % number
            ref, image_id = imagestore.image_reference(key), "sha256:" + key
            self.site.docker.images[ref] = {"Id": image_id, "Size": 128, "SharedSize": 0}
            bound.write_record(key, {"key": key, "image_id": image_id, "projects": [[project, "app"]]})
            if project == "demo":
                expected_keys.append(key)
            self.room = Room(0, 1, INODES, INODES)

        def release_space(tag, **_):
            removed = untag(tag)
            if removed:
                self.room = PLENTY
            return removed

        def during(job):
            make_short(3 if job.folder == "base" else 4, "demo")
            job.before_import()

        self.builder.during = during
        self.builder.fail = {"app": 2} if failing else {}
        with mock.patch.object(self.site.docker, "untag_image", side_effect=release_space):
            for number, name, project in [(1, "base", "demo"), (2, "app", "another")]:
                make_short(number, project)
                self.send(grant, name)
            self.execute(grant)
        stage = self.poll(grant)
        self.assertEqual(stage["state"], "failed" if failing else "succeeded")
        kind = "image_stage_" + stage["state"]
        events = store.read_grant(self.site.root, grant["grant_id"])["events"]
        [event] = [item for item in events if item["kind"] == kind]
        self.assertEqual(event["details"]["evicted"], 4)
        self.assertEqual(event["details"]["estimate_bytes"], 512)
        self.assertGreater(event["details"]["freed_bytes"], 0)
        self.assertEqual(event["details"]["keys"], expected_keys)
        return stage["outcome"]

    def test_a_successful_stage_counts_context_and_build_evictions_in_its_event(self):
        outcome = self.outcome_evictions(failing=False)
        self.assertEqual([entry["evicted"]["count"] for entry in outcome["images"]], [1, 1])

    def test_a_failed_stage_counts_context_and_unfinished_build_evictions_in_its_event(self):
        self.assertEqual(self.outcome_evictions(failing=True)["error"]["code"], "image_build_failed")

    def test_a_key_to_build_whose_folder_was_evicted_waits_for_it_in_need(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app")
        base_tree = self.sent["base"][1]
        shutil.rmtree(imagecontext.content_path(self.store(), base_tree))  # evicted, its meta kept
        seen = []

        def deliver(_seconds):
            if seen:
                return
            seen.append(self.poll(grant))
            self.send(grant, "base")
        self.on_sleep = deliver
        self.execute(grant)
        self.assertEqual(seen[0]["need"], [base_tree])
        self.assertEqual((seen[0]["current"]["mode"], seen[0]["current"]["folder"]), ("awaiting_context", "base"))
        self.assertEqual([job.folder for job in self.builder.jobs], ["base", "app"])
        answer = self.poll(grant)
        self.assertEqual((answer["state"], answer["need"]), ("succeeded", []))

    def test_no_folder_is_built_before_its_content_is_there(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app", timeout=60)
        shutil.rmtree(imagecontext.content_path(self.store(), self.sent["app"][1]))
        self.on_sleep = lambda _seconds: self.poll(grant)  # the session is kept; the folder never comes
        self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["outcome"]["error"]["code"], "image_build_timeout")
        self.assertEqual(answer["outcome"]["error"]["details"]["folder"], "app")
        self.assertEqual([job.folder for job in self.builder.jobs], ["base"])


class SessionTest(Case):
    def test_a_cancel_during_the_builder_pull_prevents_it_from_finishing(self):
        self.site.docker.images.pop(BUILDKIT_IMAGE)
        grant = self.grant()
        pull = self.site.preparation.pull

        def cancel_then_pull(*args, stop=imagestore.never, **kwargs):
            self.ok(grant, "--cancel")
            imagestore.check_stop(stop)
            return pull(*args, **kwargs)

        with mock.patch.object(self.site.preparation, "pull", cancel_then_pull):
            answer = self.run_stage(grant, {"app": "FROM scratch\n"}, "app")
        self.assertEqual(answer["outcome"]["error"]["details"]["reason"], "cancelled")
        self.assertNotIn(BUILDKIT_IMAGE, self.site.docker.images)

    def test_a_cancel_during_the_builder_derivation_prevents_it_from_finishing(self):
        grant = self.grant()
        build = self.site.docker.build_image

        def cancel_then_build(*args, stop=imagestore.never):
            self.ok(grant, "--cancel")
            imagestore.check_stop(stop)
            return build(*args)

        with mock.patch.object(self.site.docker, "build_image", cancel_then_build):
            answer = self.run_stage(grant, {"app": "FROM scratch\n"}, "app")
        self.assertEqual(answer["outcome"]["error"]["details"]["reason"], "cancelled")
        self.assertEqual(self.site.docker.builds, [])

    def test_cancellation_before_the_terminal_stage_write_wins(self):
        grant = self.grant()
        stage = imagestage._Executor.stage

        def cancel_after_build(executor):
            outcome = stage(executor)
            self.ok(grant, "--cancel")
            return outcome

        with mock.patch.object(imagestage._Executor, "stage", cancel_after_build):
            answer = self.run_stage(grant, {"app": "FROM scratch\n"}, "app")
        self.assertEqual(answer["state"], "failed")
        self.assertEqual(answer["outcome"]["error"]["details"]["reason"], "cancelled")

    toml = BUILDKIT_TOML.replace("activation_seconds = 900", "activation_seconds = 1")

    def test_a_poll_held_25_seconds_keeps_the_session_and_the_grant(self):
        grant = self.grant()
        self.begin(grant, CHAIN, "app", send=False)
        for _ in range(8):  # 200 s of polls of 25 s
            before = self.site.clock()
            answer = self.poll(grant, "--seconds", "25")
            now = self.site.clock()
            self.assertEqual(now - before, 25)
            self.assertEqual(answer["state"], "running")
            stored = self.site.stored(grant)
            self.assertEqual(store.epoch(stored["activation_deadline"]), int(now) + 65)
            self.assertEqual(self.record(grant)["heartbeat"], now)  # the answer is a heartbeat, not only the entry
        self.assertEqual(self.site.stored(grant)["state"], "offered")

    def test_a_poll_replies_while_docker_is_not_answering(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        _, tree, _ = self.sent["app"]

        def stalled(*_args, **_kwargs):
            self.site.clock.advance(30)
            raise ProgonError("docker_unavailable", "Docker did not answer")

        with mock.patch.multiple(self.site.docker, daemon_info=stalled, inspect_volume=stalled,
                                 list_containers=stalled, list_networks=stalled, list_volumes=stalled):
            before = self.site.clock()
            answer = self.poll(grant, "--seconds", "1")

        self.assertEqual(self.site.clock() - before, 1)
        self.assertEqual((answer["state"], answer["need"]), ("running", [tree]))
        self.send(grant, "app")
        self.execute(grant)
        self.assertEqual(self.poll(grant)["state"], "succeeded")

    def test_a_poll_replies_before_the_client_times_out_during_slow_fsync(self):
        grant = self.grant()
        stage = self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)

        def stalled(_fd):
            self.site.clock.advance(8)

        before = self.site.clock()
        with mock.patch.object(os, "fsync", stalled):
            answer = self.poll(grant, "--seconds", "25")

        self.assertEqual(self.site.clock() - before, 25)
        self.assertEqual((answer["stage_id"], answer["state"]), (stage["stage_id"], "running"))

    def test_a_lost_poll_heartbeat_cannot_extend_the_session_or_grant_after_a_crash(self):
        for damage in ("missing", "truncated", "invalid time"):
            with self.subTest(damage=damage):
                grant = self.grant()
                self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
                self.site.clock.advance(40)
                self.assertEqual(self.poll(grant)["state"], "running")
                latest = store.image_heartbeat_path(self.site.root, grant["grant_id"])
                if damage == "missing":
                    latest.rename(latest.with_suffix(".lost"))
                elif damage == "truncated":
                    latest.write_bytes(b"[")
                else:
                    future_deadline = store.iso(self.site.clock() + 65)
                    latest.write_text(json.dumps([float("nan"), future_deadline]))
                self.ticks.clear()
                spawned = len(self.spawned)
                self.site.clock.advance(21)

                late = self.poll(grant)
                self.assertEqual(late["state"], "failed")
                self.assertEqual(late["outcome"]["error"]["details"]["reason"], "session_lost")
                self.assertEqual(len(self.spawned), spawned)

                self.site.clock.advance(5)
                self.site.spawned = []
                code, reply, _ = self.command(grant, "--poll")
                self.assertEqual((code, reply["error"]["code"]), (4, "grant_expired"))
                self.assertEqual(reply["error"]["details"]["reason"], "activation")

    def test_a_poll_refuses_an_expired_grant_and_dispatches_cleanup(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        heartbeat = self.record(grant)["heartbeat"]
        self.site.clock.advance(66)
        self.site.spawned = []

        code, reply, _ = self.command(grant, "--poll")

        self.assertEqual((code, reply["error"]["code"]), (4, "grant_expired"))
        self.assertEqual(reply["error"]["details"]["reason"], "activation")
        self.assertEqual(self.record(grant)["heartbeat"], heartbeat)
        self.assertEqual(self.site.spawned, [self.site.root])

    def test_a_poll_answers_when_the_log_grows(self):
        grant = self.grant()
        self.begin(grant, CHAIN, "app", send=False)
        log = imagestage.Log(imagestage.logs_dir(self.site.root, grant["grant_id"]), None)
        self.on_sleep = lambda _seconds: log.write(b"base: resolving\n")
        before = self.site.clock()
        answer = self.poll(grant, "--seconds", "25")
        self.assertLess(self.site.clock() - before, 25)
        self.assertEqual(base64.b64decode(answer["log"]["data_b64"]), b"base: resolving\n")
        self.on_sleep = None
        again = self.poll(grant, "--log-offset", str(answer["log"]["offset"] + 16))
        self.assertEqual(again["log"]["data_b64"], "")

    def test_without_a_heartbeat_for_60_seconds_the_stage_stops(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app")
        self.builder.during = lambda job: self.site.clock.advance(61)
        self.execute(grant)
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["reason"]), ("image_grant_closed", "session_lost"))

    def test_a_late_poll_or_begin_replay_cannot_restart_a_dead_executor(self):
        folders = {"app": "FROM scratch\n"}
        for operation in ("poll", "begin replay"):
            with self.subTest(operation=operation):
                grant = self.grant()
                self.begin(grant, folders, "app", send=False)
                before = self.record(grant)["heartbeat"]
                started = len(self.spawned)
                self.ticks.clear()
                self.site.clock.advance(60)
                late = (self.poll(grant) if operation == "poll" else self.begin(grant, folders, "app", send=False))
                self.assertEqual((late["state"], len(self.spawned)), ("failed", started))
                first = self.poll(grant)["outcome"]
                self.assertEqual(first["error"]["details"]["reason"], "session_lost")
                self.assertEqual(self.poll(grant)["outcome"], first)
                self.assertEqual(self.record(grant)["heartbeat"], before)

    def test_a_late_poll_leaves_an_active_executor_to_finish_stopping(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        before = self.record(grant)["heartbeat"]
        self.site.clock.advance(60)
        self.assertEqual(self.poll(grant)["state"], "running")
        self.assertEqual(self.record(grant)["heartbeat"], before)
        self.execute(grant)
        self.assertEqual(self.poll(grant)["outcome"]["error"]["details"]["reason"], "session_lost")

    def test_a_late_context_upload_is_refused_without_renewing_the_session(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        data, tree, _ = self.sent["app"]
        before = self.record(grant)["heartbeat"]
        self.site.clock.advance(60)
        code, answer, _ = self.command(grant, "--context", "--tree", tree, stdin=data)
        self.assertEqual((code, answer.get("error", {}).get("details", {}).get("reason")), (4, "session_lost"))
        self.assertEqual(self.record(grant)["heartbeat"], before)
        self.assertIsNone(imagecontext.read_meta(self.store(), tree))

    def test_a_slow_inventory_refresh_does_not_expire_a_received_context(self):
        self.site.use_devices({self.site.docker.info["DockerRootDir"]: 2})
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        key, image_id = "1" * 64, "sha256:" + "2" * 64
        self.store().write_record(key, {"key": key, "image_id": image_id, "projects": []})
        self.site.docker.images[imagestore.image_reference(key)] = {"Id": image_id, "Size": 128}

        def slow_disk_usage(stop=imagestore.never):
            for _ in range(60):
                self.site.clock.advance(1)
                imagestore.check_stop(stop)
            return {}

        with mock.patch.object(self.site.docker, "image_disk_usage", slow_disk_usage):
            answer = self.send(grant, "app")
        self.assertEqual(answer["tree"], self.sent["app"][1])
        self.assertTrue(answer["stored"])
        self.assertEqual(self.poll(grant)["state"], "running")

    def test_a_context_interrupted_during_ingest_reports_the_stop_reason(self):
        for reason in ("session_lost", "cancelled", "grant_closed"):
            with self.subTest(reason=reason):
                grant = self.grant()
                self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
                data, tree, _ = self.sent["app"]
                before = self.record(grant)["heartbeat"]
                site = self.site
                cancel = lambda: self.ok(grant, "--cancel")

                class Reader(io.BytesIO):
                    def readinto(self, buffer):
                        if self.tell() == 0:
                            site.clock.advance(60 if reason == "session_lost" else 10)
                            if reason == "cancelled":
                                cancel()
                            elif reason == "grant_closed":
                                store.close_grant(site.root, grant["grant_id"])
                        return super().readinto(buffer)

                code, answer, _ = self.command(grant, "--context", "--tree", tree, stdin=Reader(data))
                error = answer["error"]
                self.assertEqual((code, error["code"], error.get("details", {}).get("reason")),
                                 (4, "image_grant_closed", reason))
                self.assertEqual(self.record(grant)["heartbeat"], before)
                self.assertIsNone(imagecontext.read_meta(self.store(), tree))

    def test_a_context_waiting_for_the_upload_lock_reports_session_expiry(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        data, tree, _ = self.sent["app"]
        before = self.record(grant)["heartbeat"]
        path = imagestage._context_lock_path(self.site.root, grant["grant_id"])

        def expire(_seconds):
            self.site.clock.advance(60)
            # Give an older implementation a terminal session record so its lock wait ends too.
            self.ticks.clear()
            self.poll(grant)

        self.on_sleep = expire
        with imagestore.hold(path, shared=False):
            code, answer, _ = self.command(grant, "--context", "--tree", tree, stdin=data)
        error = answer["error"]
        self.assertEqual((code, error["code"], error.get("details", {}).get("reason")),
                         (4, "image_grant_closed", "session_lost"))
        self.assertEqual(self.record(grant)["heartbeat"], before)
        self.assertIsNone(imagecontext.read_meta(self.store(), tree))

    def test_a_context_interrupted_by_completed_release_reports_grant_closure(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        data, tree, _ = self.sent["app"]
        site = self.site
        release = lambda: site.ok(site.call("release", *site.cred(grant)))

        class Reader(io.BytesIO):
            def readinto(self, buffer):
                if self.tell() == 0:
                    release()
                return super().readinto(buffer)

        code, answer, _ = self.command(grant, "--context", "--tree", tree, stdin=Reader(data))
        self.assertIsNone(self.record(grant))
        error = answer["error"]
        self.assertEqual((code, error["code"], error["details"]["reason"]),
                         (4, "image_grant_closed", "grant_closed"))
        self.assertIsNone(imagecontext.read_meta(self.store(), tree))

    def test_a_stop_after_the_final_receive_heartbeat_prevents_upload_success(self):
        receive = imagecontext.receive
        for reason in ("session_lost", "cancelled", "grant_closed"):
            with self.subTest(reason=reason):
                grant = self.grant()
                self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
                data, tree, _ = self.sent["app"]

                def stop_after_receive(*args, **kwargs):
                    result = receive(*args, **kwargs)
                    if reason == "session_lost":
                        self.site.clock.advance(60)
                    elif reason == "cancelled":
                        self.ok(grant, "--cancel")
                    else:
                        self.site.ok(self.site.call("release", *self.site.cred(grant)))
                    return result

                with mock.patch.object(imagecontext, "receive", side_effect=stop_after_receive):
                    code, answer, _ = self.command(grant, "--context", "--tree", tree, stdin=data)
                error = answer.get("error", {})
                self.assertEqual((code, error.get("code"), error.get("details", {}).get("reason")),
                                 (4, "image_grant_closed", reason))

    def test_a_successful_context_renews_the_session_when_the_transfer_is_accepted(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app", send=False)
        receive = imagecontext.receive

        def finish_after_heartbeat(*args, **kwargs):
            result = receive(*args, **kwargs)
            self.site.clock.advance(10)
            return result

        with mock.patch.object(imagecontext, "receive", side_effect=finish_after_heartbeat):
            self.send(grant, "app")
        self.site.clock.advance(55)
        self.ticks.clear()
        self.assertEqual(self.poll(grant)["state"], "running")


class ActivationTest(Case):
    def test_a_heartbeat_moves_the_activation_to_activation_seconds_when_that_is_later(self):
        grant = self.grant()
        self.begin(grant, CHAIN, "app", send=False)
        for _ in range(2):
            self.site.clock.advance(50)
            self.poll(grant)
        self.assertEqual(store.epoch(self.site.stored(grant)["activation_deadline"]), int(self.site.clock()) + 900)


class LimitTest(Case):
    def test_a_build_past_the_stage_limit_is_a_build_timeout_without_image_or_record(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app", timeout=60)

        def slow(job):
            self.site.clock.advance(61)
            reason = job.stop()
            raise imagestore.Stopped(reason)
        self.builder.during = slow
        self.execute(grant)
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["mode"], error["details"]["folder"]),
                         ("image_build_timeout", "build", "base"))
        self.assertTrue(error["details"]["started_steps"] is False)
        key = self.builder.jobs[0].key
        self.assertIsNone(self.store().read_record(key))
        self.assertNotIn(imagestore.image_reference(key), self.site.docker.images)

    def test_the_wait_for_another_stage_spends_the_stage_limit(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, {"base": CHAIN["base"]}, "base", timeout=60)
        self.on_sleep = lambda _seconds: self.poll(grant)  # the session is kept while it waits
        original = imagestage._Executor.settle

        def settle(executor, item, builder):
            # another stage builds the key: its lock held from another open file, never released
            path = executor.store._key_lock_path(item.key)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # as the store's own locks make it
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                return original(executor, item, builder)
            finally:
                os.close(fd)
        with mock.patch.object(imagestage._Executor, "settle", settle):
            self.execute(grant)
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["mode"]), ("image_build_timeout", "wait"))
        self.assertFalse(error["details"]["started_steps"])

    def test_waiter_timeout_uses_the_observed_attempts_recorded_steps(self):
        cases = (("banner", False, False, False), ("completed attempt", True, True, True),
                 ("dead attempt with no outcome", True, False, False))
        for index, (label, recorded, ended, started) in enumerate(cases):
            with self.subTest(label=label):
                grant = self.grant()
                self.begin(grant, {"app": "FROM scratch\n"}, "app", timeout=60)
                attempt = "%016x" % index
                original_settle = imagestage._Executor.settle

                def settle(executor, item, builder):
                    bound = executor.store
                    bound.write_attempt(item.key, attempt)
                    imagestage.attempt_log(bound, item.key, attempt).write(b"attempt banner\n")
                    if recorded:
                        store.write_json(bound.attempt_dir(item.key, attempt) / "steps.json",
                                         {"pid": os.getpid(), "pid_start_ticks": "0"})
                    return original_settle(executor, item, builder)

                def time_out(bound, key, stop, **_):
                    if ended:
                        bound.write_outcome(key, attempt, {"code": "image_build_failed", "message": "failed",
                                                          "details": {"step": 1}})
                    self.site.clock.advance(60)
                    raise imagestore.Stopped(stop())

                with mock.patch.object(imagestage._Executor, "settle", settle), \
                        mock.patch.object(imagestore.Store, "try_key_lock", lambda bound, key: _busy()), \
                        mock.patch.object(imagestore.Store, "key_lock", time_out):
                    self.execute(grant)
                error = self.poll(grant)["outcome"]["error"]
                self.assertEqual((error["code"], error["details"]["started_steps"]), ("image_build_timeout", started))


class LogTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        for name, value in (("LOG_LIMIT", 1000), ("LOG_HEAD", 500), ("LOG_SLACK", 100)):
            patcher = mock.patch.object(imagestage, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_past_the_limit_the_start_and_the_end_are_kept_with_a_mark(self):
        log = imagestage.Log(self.dir, "app")
        written = b"".join(b"line %04d\n" % number for number in range(400))
        for start in range(0, len(written), 37):
            log.write(written[start:start + 37])
        data, size = log.read_view(0, 10 ** 6)
        self.assertEqual(size, 1000)
        self.assertEqual(len(data), size)
        self.assertEqual(data[:500], written[:500])
        self.assertEqual(data[500:500 + len(imagestage.LOG_MARKER)], imagestage.LOG_MARKER)
        self.assertEqual(data[500 + len(imagestage.LOG_MARKER):], written[-(500 - len(imagestage.LOG_MARKER)):])

    def test_a_slice_is_exactly_the_bytes_asked_for(self):
        log = imagestage.Log(self.dir, "app")
        written = bytes(range(256)) * 12
        log.write(written)
        whole, size = log.read_view(0, 10 ** 6)
        for offset, length in ((0, 1), (499, 2), (500, 10), (510, 300), (990, 50), (1000, 5)):
            self.assertEqual(log.read_view(offset, length)[0], whole[offset:offset + length])
        self.assertEqual(log.size(), size)

    def test_a_short_log_is_kept_whole(self):
        log = imagestage.Log(self.dir, "app")
        log.write(b"a" * 700)
        self.assertEqual(log.read_view(0, 10 ** 6), (b"a" * 700, 700))

    def test_the_stream_skips_a_dropped_middle(self):
        log = imagestage.Log(self.dir, None)
        log.write(b"x" * 2000)
        offset, data = log.read_stream(600, 100)
        self.assertGreater(offset, 600)
        self.assertEqual(offset + log.read_stream(offset, 10 ** 6)[1].__len__(), log.written())
        self.assertEqual(log.read_stream(0, 10)[0], 0)

    def test_the_tail_is_twenty_lines_of_200_characters(self):
        log = imagestage.Log(self.dir, "app")
        log.write(b"".join(b"%d %s\n" % (number, b"y" * 300) for number in range(30)))
        tail = log.tail()
        self.assertLessEqual(len(tail), 20)
        self.assertTrue(all(len(line) <= 200 for line in tail))
        self.assertTrue(tail[-1].startswith("29 "))


class StageLogTest(Case):
    def test_outcome_logs_give_the_size_the_log_command_serves(self):
        self.image(ALPINE)
        self.builder.log_bytes = b"z" * 3000
        grant = self.grant()
        with mock.patch.object(imagestage, "LOG_LIMIT", 1000), mock.patch.object(imagestage, "LOG_HEAD", 500), \
                mock.patch.object(imagestage, "LOG_SLACK", 100):
            answer = self.run_stage(grant, CHAIN, "app")
            for entry in answer["outcome"]["logs"]:
                served = b""
                while len(served) < entry["size"]:
                    part = self.ok(grant, "--log", "--folder", entry["folder"], "--offset", str(len(served)),
                                   "--max-bytes", "300")
                    self.assertEqual(part["size"], entry["size"])
                    self.assertTrue(part["complete"])
                    served += base64.b64decode(part["data_b64"])
                self.assertEqual(len(served), entry["size"])
                self.assertLessEqual(entry["size"], 1000)
                self.assertTrue(entry["complete"])
        self.assertEqual(sorted(entry["folder"] for entry in answer["outcome"]["logs"]), ["app", "base"])


class ProgressTest(Case):
    def test_materialization_keeps_reporting_while_waiting_for_preparation(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, {"app": "FROM alpine:3.20\n"}, "app")
        started = self.site.clock()
        offset, updates = 0, []

        with contextlib.ExitStack() as holder:
            holder.enter_context(imagestore.hold(preparation.lock_path(self.site.root), shared=False))

            def follow(_seconds):
                nonlocal offset
                elapsed = self.site.clock() - started
                reply = self.poll(grant, "--seconds", "0", "--log-offset", str(offset))
                chunk = base64.b64decode(reply["log"]["data_b64"])
                if chunk:
                    offset = reply["log"]["offset"] + len(chunk)
                    updates.append(elapsed)
                if elapsed >= 65:
                    holder.close()

            self.on_sleep = follow
            self.execute(grant)

        self.assertEqual(self.poll(grant)["state"], "succeeded")
        self.assertGreaterEqual(self.site.clock() - started, 65)
        samples = [0, *updates, 65]
        for before, after in zip(samples, samples[1:]):
            self.assertLessEqual(after - before, 10)

    def test_a_waiter_reads_the_outcome_of_the_attempt_it_observed(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        original_settle = imagestage._Executor.settle
        first, later = "a" * 16, "b" * 16

        def settle(executor, item, builder):
            executor.store.write_attempt(item.key, first)
            return original_settle(executor, item, builder)

        def lock_after_both_attempts_end(bound, key, **_):
            bound.write_outcome(key, first, {"code": "image_build_failed", "message": "first build failed",
                                             "details": {"step": 2}})
            bound.write_attempt(key, later)
            bound.write_outcome(key, later, {"code": "docker_error", "message": "later build failed", "details": {}})
            return contextlib.nullcontext()

        with mock.patch.object(imagestage._Executor, "settle", settle), \
                mock.patch.object(imagestore.Store, "try_key_lock", lambda bound, key: _busy()), \
                mock.patch.object(imagestore.Store, "key_lock", lock_after_both_attempts_end):
            self.execute(grant)
        error = self.poll(grant)["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["step"]), ("image_build_failed", 2))

    def test_poll_names_the_mode_and_the_folder_of_the_chain_where_the_stage_is(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app")
        seen = []

        def look(*_args):
            current = self.poll(grant)["current"]
            seen.append((current["mode"], current["folder"], current["step"], current["steps"]))
        self.registry.during = look
        self.daemon.during_pull = look
        original = self.builder.build

        def build(ctx, job):
            look()
            progress = job.progress

            def report(step, steps):
                progress(step, steps)
                look()
            job.progress = report
            return original(ctx, job)
        self.builder.build = build
        self.execute(grant)
        self.assertIn(("resolving", "app", None, None), seen)
        self.assertIn(("materializing", "base", None, None), seen)
        self.assertIn(("building", "base", None, None), seen)
        self.assertIn(("building", "base", 1, None), seen)
        self.assertIn(("building", "base", 2, 3), seen)
        self.assertIn(("building", "app", 3, 3), seen)
        current = self.poll(grant)["current"]
        self.assertEqual((current["mode"], current["folder"]), ("present", "app"))

    def test_while_the_builds_room_evicts_the_mode_is_evicting_and_then_building_again(self):
        self.site.docker.info["DockerRootDir"] = str(self.site.root)
        self.image(ALPINE)
        first = self.grant()
        self.assertEqual(self.run_stage(first, {"app": "FROM %s\nRUN first\n" % ALPINE}, "app")["state"], "succeeded")
        self.site.ok(self.site.call("release", *self.site.cred(first)))
        unused = imagecontext.content_path(self.store(), self.sent["app"][1])  # an unused folder: evicted for room
        grant = self.grant()
        self.begin(grant, {"app": "FROM %s\nRUN second\n" % ALPINE}, "app")
        seen = []
        case = self

        class Filesystem:
            """No room while the unused folder is there; each measure meanwhile polls the stage."""
            f_frsize = 4096
            f_favail = f_files = INODES

            @property
            def f_bavail(self):
                if not unused.is_dir():
                    return PLENTY.f_bavail
                current = case.poll(grant)["current"]
                seen.append((current["mode"], current["folder"]))
                return 0
        self.room = Filesystem()
        self.builder.during = lambda job: seen.append(tuple(self.poll(grant)["current"][name]
                                                            for name in ("mode", "folder")))
        self.execute(grant)
        self.assertEqual(self.poll(grant)["state"], "succeeded")
        self.assertFalse(unused.exists())
        self.assertEqual(list(dict.fromkeys(seen)), [("building", "app"), ("evicting", "app")])
        self.assertEqual(seen[-1], ("building", "app"))  # the build, after the eviction

    def test_a_wait_for_the_key_is_mode_waiting_on_that_folder(self):
        self.image(ALPINE)
        grant = self.grant()
        self.begin(grant, CHAIN, "app")
        seen = []
        original = imagestore.Store.key_lock

        def key_lock(store_, key, stop=imagestore.never, sleep=None):
            seen.append(self.poll(grant)["current"])
            return original(store_, key, stop=stop, sleep=sleep)
        with mock.patch.object(imagestore.Store, "try_key_lock", lambda store_, key: _busy()), \
                mock.patch.object(imagestore.Store, "key_lock", key_lock):
            self.execute(grant)
        self.assertEqual((seen[0]["mode"], seen[0]["folder"]), ("waiting", "base"))


class FailedParentTest(Case):
    def test_a_failed_parent_ends_the_stage_and_the_child_is_not_built(self):
        self.image(ALPINE)
        self.builder.fail = {"base": 3}
        grant = self.grant()
        answer = self.run_stage(grant, CHAIN, "app")
        error = answer["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["folder"], error["details"]["step"]),
                         ("image_build_failed", "base", 3))
        self.assertEqual([job.folder for job in self.builder.jobs], ["base"])
        self.assertIn("base", [entry["folder"] for entry in answer["outcome"]["logs"]])
        self.assertTrue(error["details"]["tail"])

    def test_a_child_failure_keeps_the_finished_parent_and_stage_duration(self):
        self.image(ALPINE)
        self.builder.fail = {"app": 2}
        self.builder.during = lambda job: self.site.clock.advance({"base": 2, "app": 5}[job.folder])
        answer = self.run_stage(self.grant(), CHAIN, "app")
        self.assertEqual(answer["state"], "failed")
        outcome = answer["outcome"]
        self.assertEqual(outcome["error"]["code"], "image_build_failed")
        self.assertEqual(outcome["seconds"], 7)
        self.assertEqual([(item["folder"], item["result"], item["seconds"]) for item in outcome["images"]],
                         [("base", "built", 2)])
        self.assertNotIn("image_id", outcome)


class KeyTest(Case):
    def test_only_a_folder_with_a_dockerfile_ignore_uses_format_two(self):
        chain = {"base": "FROM scratch\nRUN first\n", "app": "FROM progon.local/base\nRUN second\n"}
        for extra, version in (({".dockerignore": b"root\n", "sub/Dockerfile.dockerignore": b"nested\n"}, 1),
                               ({"Dockerfile.dockerignore": b"excluded\n"}, 2)):
            with self.subTest(version=version):
                answer = self.run_stage(self.grant(), chain, "app", extras={"base": extra})
                self.assertEqual(answer["state"], "succeeded", answer)
                base, app = self.builder.jobs[-2:]
                legacy = imagekey.key_of(base.tree, base.builder, {}, {}, format=1)
                expected_base = imagekey.key_of(base.tree, base.builder, {}, {}, format=version)
                self.assertEqual(base.key, expected_base)
                self.assertEqual(base.key == legacy, version == 1)
                self.assertEqual(app.key, imagekey.key_of(app.tree, app.builder, {}, {"base": expected_base},
                                                         format=1))
                self.assertEqual(app.key == imagekey.key_of(app.tree, app.builder, {}, {"base": legacy}, format=1),
                                 version == 1)

    """The key of the final folder over two stages: equal when nothing it reaches moved, else different."""

    def test_a_key_published_before_an_immediate_lock_is_reused(self):
        grant = self.grant()
        self.begin(grant, {"app": "FROM scratch\n"}, "app")
        published = "sha256:" + "a" * 64
        lock = imagestore.Store.try_key_lock

        @contextlib.contextmanager
        def lock_after_publication(bound, key):
            self.site.docker.images[imagestore.image_reference(key)] = {"Id": published, "Config": {"Env": []}}
            bound.write_record(key, {"key": key, "image_id": published, "projects": [["other", "app"]],
                                     "built_at": store.iso(self.site.clock()), "used_at": store.iso(self.site.clock())})
            with lock(bound, key) as held:
                yield held

        with mock.patch.object(imagestore.Store, "try_key_lock", lock_after_publication):
            self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(answer["outcome"]["image_id"], published)
        self.assertEqual(answer["outcome"]["images"][0]["result"], "present")
        self.assertEqual(self.builder.jobs, [])

    def key_of(self, folders, final="app"):
        grant = self.grant()
        answer = self.run_stage(grant, folders, final)
        self.assertEqual(answer["state"], "succeeded", answer)
        return {item["folder"]: item["key"] for item in answer["outcome"]["images"]}[final]

    def moved(self, reference):
        """The tag moved in its registry, and the last check of it older than image_check_seconds."""
        self.image(reference, layer=os.urandom(8))
        self.site.clock.advance(3601)

    def assert_moves(self, dockerfile, reference, others=()):
        for name in (reference,) + tuple(others):
            self.image(name)
        before = self.key_of({"app": dockerfile})
        self.assertEqual(self.key_of({"app": dockerfile}), before)
        self.moved(reference)
        self.assertNotEqual(self.key_of({"app": dockerfile}), before)

    def test_a_moved_from_moves_the_key(self):
        self.assert_moves("FROM %s\nRUN true\n" % ALPINE, ALPINE)

    def test_a_moved_copy_from_moves_the_key(self):
        self.assert_moves("FROM %s\nCOPY --from=%s /etc/os-release /x\n" % (ALPINE, DEBIAN), DEBIAN, (ALPINE,))

    def test_a_moved_mount_from_moves_the_key(self):
        self.assert_moves("FROM %s\nRUN --mount=type=bind,from=%s,target=/d true\n" % (ALPINE, DEBIAN), DEBIAN,
                          (ALPINE,))

    def test_a_moved_syntax_moves_the_key(self):
        self.assert_moves("# syntax=%s\nFROM %s\nRUN true\n" % (SYNTAX, ALPINE), SYNTAX, (ALPINE,))

    def test_a_reference_only_in_a_bases_trigger_moves_the_key(self):
        self.image(ALPINE, onbuild=["COPY --from=%s /etc/os-release /x" % DEBIAN])
        self.image(DEBIAN)
        dockerfile = "FROM %s\nRUN true\n" % ALPINE
        before = self.key_of({"app": dockerfile})
        self.moved(DEBIAN)
        self.assertNotEqual(self.key_of({"app": dockerfile}), before)

    def test_an_unreachable_stage_moves_nothing_and_its_registry_is_not_asked(self):
        self.image(ALPINE)
        self.image(DEBIAN)
        dockerfile = "FROM %s AS unused\nRUN true\nFROM %s\nRUN true\n" % (DEBIAN, ALPINE)
        before = self.key_of({"app": dockerfile})
        self.moved(DEBIAN)
        self.assertEqual(self.key_of({"app": dockerfile}), before)
        self.assertNotIn(DEBIAN, self.registry.asked)

    def test_unknown_triggers_of_a_base_are_materialized_before_the_key_of_its_dependant(self):
        self.image(ALPINE, onbuild=["RUN echo"])
        order = []
        self.daemon.during_pull = lambda: order.append("pull")
        original = imagestage._Executor.keys

        def keys(executor, graphs, builder, dockerfile_ignores):
            keyed = original(executor, graphs, builder, dockerfile_ignores)
            order.append("key")
            return keyed
        with mock.patch.object(imagestage._Executor, "keys", keys):
            self.key_of({"app": "FROM %s\nRUN true\n" % ALPINE})
        self.assertEqual(order, ["pull", "key"])

    def test_a_trigger_that_opens_a_second_base_counts_that_base(self):
        # stage b is reached only through the trigger of the final stage's base
        self.image(ALPINE, onbuild=["COPY --from=b /x /x"])
        self.image(DEBIAN, onbuild=["RUN echo"])
        dockerfile = "FROM %s AS b\nRUN true\nFROM %s\nRUN true\n" % (DEBIAN, ALPINE)
        before = self.key_of({"app": dockerfile})
        self.moved(DEBIAN)
        self.assertNotEqual(self.key_of({"app": dockerfile}), before)

    def test_an_unparseable_trigger_of_a_real_base_is_invalid_with_base_trigger_and_folder(self):
        self.image(ALPINE, onbuild=["COPY --from=$X /x /x"])
        grant = self.grant()
        answer = self.run_stage(grant, {"app": "FROM %s\nRUN true\n" % ALPINE}, "app")
        error = answer["outcome"]["error"]
        self.assertEqual(error["code"], "image_build_invalid")
        self.assertEqual((error["details"]["base"], error["details"]["folder"]), (ALPINE, "app"))
        self.assertIn("COPY --from=$X", error["details"]["trigger"])


class ColdKeyTest(Case):
    def stage_with_registry_down(self, dockerfile):
        self.registry.answers.clear()
        self.site.clock.advance(3601)  # past the tag checks; the grant comes after, within its activation
        grant = self.grant()
        self.daemon.calls.clear()
        self.registry.asked.clear()
        return self.run_stage(grant, {"app": dockerfile}, "app")

    def test_a_stale_tag_whose_image_is_stored_whole_is_built_without_a_pull(self):
        self.image(ALPINE)
        dockerfile = "FROM %s\nRUN true\n" % ALPINE
        self.run_stage(self.grant(), {"app": "FROM %s\nRUN first\n" % ALPINE}, "app")
        answer = self.stage_with_registry_down(dockerfile)
        item = answer["outcome"]["images"][0]
        self.assertEqual((item["result"], item["registry_checked"]), ("built", False))
        self.assertEqual(self.daemon.calls, [])

    def test_a_stored_image_missing_blobs_is_registry_unavailable_and_nothing_is_built(self):
        self.image(ALPINE)
        self.run_stage(self.grant(), {"app": "FROM %s\nRUN first\n" % ALPINE}, "app")
        layer = self.images[ALPINE]
        blob = self.site.image_store / "oci" / "blobs" / "sha256" / layer.config["digest"].split(":")[1]
        blob.unlink()
        jobs = len(self.builder.jobs)
        answer = self.stage_with_registry_down("FROM %s\nRUN true\n" % ALPINE)
        self.assertEqual(answer["outcome"]["error"]["code"], "image_registry_unavailable")
        self.assertEqual(len(self.builder.jobs), jobs)
        self.assertNotIn("pull", [call[0] for call in self.daemon.calls])

    def test_a_pinned_reference_without_bytes_is_registry_unavailable(self):
        archive = self.image(ALPINE)
        pinned = "docker.io/library/alpine@" + archive.digest

        def unreachable(reference, stop=imagestore.never):
            raise ProgonError("image_registry_unavailable", "the image %s cannot be pulled" % reference,
                              {"ref": reference})
        self.daemon.pull = unreachable
        answer = self.stage_with_registry_down("FROM %s\nRUN true\n" % pinned)
        self.assertEqual(answer["outcome"]["error"]["code"], "image_registry_unavailable")
        self.assertEqual(self.builder.jobs, [])


class SumLimitTest(Case):
    def request(self, folders):
        return json.dumps({"final": folders[-1]["name"], "timeout_seconds": 600, "folders": folders}).encode()

    def folders(self, sizes, field):
        return [{"name": "f%d" % index, "tree": "sha256:%064x" % (index + 1), "bytes": 1, "entries": 1,
                 field: size} for index, size in enumerate(sizes)]

    def _count_cached_tree(self, legacy):
        first = self.grant()
        self.begin(first, {"one": "FROM scratch\n"}, "one")
        _, tree, _ = self.sent["one"]
        if legacy:
            path = imagecontext.meta_path(self.store(), tree)
            graph = imagecontext.read_meta(self.store(), tree)
            store.write_json(path, {"tree": tree, "graph": graph.document()})
            shutil.rmtree(imagecontext.content_path(self.store(), tree))
            self.send(first, "one")

        second = self.grant()
        self.begin(second, {"one": "FROM scratch\n", "two": "FROM progon.local/one\n"}, "two", send=False)
        data, other_tree, _ = self.sent["two"]
        unpacked = len("FROM scratch\nFROM progon.local/one\n")
        with mock.patch.object(imagecontext, "LIMITS", (10 ** 6, unpacked - 1, 100)):
            code, answer, _ = self.command(second, "--context", "--tree", other_tree, stdin=data)
        self.assertEqual((code, answer.get("error", {}).get("details", {}).get("rule")), (2, "unpacked_limit"))

    def test_another_grants_cached_tree_counts_toward_the_context_limit(self):
        self._count_cached_tree(legacy=False)

    def test_reupload_after_eviction_adds_counts_to_a_legacy_graph(self):
        self._count_cached_tree(legacy=True)

    def test_a_ready_key_without_recorded_counts_does_not_need_an_upload(self):
        folders = {"app": "FROM scratch\n"}
        first = self.run_stage(self.grant(), folders, "app")
        self.assertEqual(first["state"], "succeeded")
        _, tree, _ = self.sent["app"]
        graph = imagecontext.read_meta(self.store(), tree)
        store.write_json(imagecontext.meta_path(self.store(), tree),
                         {"tree": tree, "graph": graph.document(), "dockerfile_ignore": False})
        shutil.rmtree(imagecontext.content_path(self.store(), tree))

        second = self.grant()
        with mock.patch.object(imagecontext, "LIMITS", (10 ** 6, 1, 100)):
            self.assertEqual(self.begin(second, folders, "app", send=False)["need"], [])
            self.execute(second)
        self.assertEqual(self.poll(second)["outcome"]["images"][0]["result"], "present")

    def test_a_legacy_graph_can_determine_the_key_from_its_cached_context(self):
        folders = {"app": "FROM scratch\n"}
        extras = {"app": {"Dockerfile.dockerignore": b"excluded\n"}}
        first = self.run_stage(self.grant(), folders, "app", extras=extras)
        _, tree, _ = self.sent["app"]
        graph = imagecontext.read_meta(self.store(), tree)
        path = imagecontext.meta_path(self.store(), tree)
        store.write_json(path, {"tree": tree, "graph": graph.document()})
        imagedisk.touch(path, self.site.clock())

        second = self.grant()
        self.assertEqual(self.begin(second, folders, "app", send=False, extras=extras)["need"], [])
        self.execute(second)
        self.assertEqual(self.poll(second)["outcome"]["image_id"], first["outcome"]["image_id"])

    def test_a_legacy_graph_without_its_context_requests_one_upload_to_find_the_key_format(self):
        folders = {"app": "FROM scratch\n"}
        extras = {"app": {"Dockerfile.dockerignore": b"excluded\n"}}
        first = self.run_stage(self.grant(), folders, "app", extras=extras)
        _, tree, _ = self.sent["app"]
        graph = imagecontext.read_meta(self.store(), tree)
        store.write_json(imagecontext.meta_path(self.store(), tree), {"tree": tree, "graph": graph.document()})
        shutil.rmtree(imagecontext.content_path(self.store(), tree))

        second = self.grant()
        self.assertEqual(self.begin(second, folders, "app", send=False, extras=extras)["need"], [tree])
        self.send(second, "app")
        self.execute(second)
        self.assertEqual(self.poll(second)["outcome"]["image_id"], first["outcome"]["image_id"])

        shutil.rmtree(imagecontext.content_path(self.store(), tree))
        third = self.grant()
        self.assertEqual(self.begin(third, folders, "app", send=False, extras=extras)["need"], [])

    def test_poll_requests_legacy_context_evicted_between_begin_and_execution(self):
        folders = {"app": "FROM scratch\n"}
        extras = {"app": {"Dockerfile.dockerignore": b"excluded\n"}}
        first = self.run_stage(self.grant(), folders, "app", extras=extras)
        _, tree, _ = self.sent["app"]
        bound = self.store()
        graph = imagecontext.read_meta(bound, tree)
        path = imagecontext.meta_path(bound, tree)
        store.write_json(path, {"tree": tree, "graph": graph.document()})
        imagedisk.touch(path, self.site.clock())

        grant = self.grant()
        self.assertEqual(self.begin(grant, folders, "app", send=False, extras=extras)["need"], [])
        shutil.rmtree(imagecontext.content_path(bound, tree))

        def upload(_seconds):
            self.on_sleep = None
            reply = self.poll(grant)
            self.assertEqual(reply["current"]["mode"], "awaiting_context")
            self.assertEqual(reply["need"], [tree])
            self.send(grant, "app")
            self.assertEqual(self.poll(grant)["need"], [])

        self.on_sleep = upload
        self.execute(grant)
        result = self.poll(grant)
        self.assertEqual((result["need"], result["state"]), ([], "succeeded"))
        self.assertEqual(result["outcome"]["image_id"], first["outcome"]["image_id"])

    def test_two_folder_names_with_one_tree_offer_one_upload_at_the_limit(self):
        data, tree, entries = folder_archive("FROM scratch\n", {})
        folders = [{"name": name, "tree": tree, "bytes": len(data), "entries": entries} for name in ("a", "b")]
        grant = self.grant()
        with mock.patch.object(imagecontext, "TRANSFER_LIMIT", len(data)), \
                mock.patch.object(imagecontext, "ENTRY_LIMIT", entries):
            begun = self.ok(grant, "--begin", stdin=self.request(folders))
        self.assertEqual(begun["need"], [tree])
        self.ok(grant, "--context", "--tree", tree, stdin=data)
        self.assertEqual(self.poll(grant)["need"], [])

    def test_the_declared_sum_of_the_chain_is_limited_and_nothing_is_received(self):
        for field, limit, rule in (("bytes", imagecontext.TRANSFER_LIMIT, "transfer_limit"),
                                   ("entries", imagecontext.ENTRY_LIMIT, "member_count_limit")):
            with self.subTest(field=field):
                grant = self.grant()
                half = limit // 2
                code, document, _ = self.command(grant, "--begin",
                                                 stdin=self.request(self.folders([half, limit - half + 1], field)))
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]["rule"]),
                                 (2, "image_build_invalid", rule))
                self.assertFalse((self.site.image_store / "contexts").exists()
                                 and any(path.name != "meta" for path in (self.site.image_store / "contexts")
                                         .iterdir()))
                self.assertIsNone(self.record(grant))
                accepted = self.command(grant, "--begin", stdin=self.request(self.folders([half, limit - half],
                                                                                           field)))
                self.assertEqual(accepted[0], 0, accepted[1])

    def test_the_received_sum_counts_a_folder_once_and_refuses_what_passes_it(self):
        one = folder_archive("FROM %s\n" % ALPINE, {"a": b"a" * 60})
        two = folder_archive("FROM %s\n" % DEBIAN, {"b": b"b" * 60})
        grant = self.grant()
        request = {"final": "two", "timeout_seconds": 600, "folders": [
            {"name": "one", "tree": one[1], "bytes": len(one[0]), "entries": one[2]},
            {"name": "two", "tree": two[1], "bytes": len(two[0]), "entries": two[2]}]}
        self.ok(grant, "--begin", stdin=json.dumps(request).encode())
        unpacked = len("FROM %s\n" % ALPINE) + 60, len("FROM %s\n" % DEBIAN) + 60
        with mock.patch.object(imagecontext, "LIMITS", (10 ** 6, sum(unpacked) - 1, 100)):
            self.ok(grant, "--context", "--tree", one[1], stdin=one[0])
            self.ok(grant, "--context", "--tree", one[1], stdin=one[0])  # sent again: counted once
            code, document, _ = self.command(grant, "--context", "--tree", two[1], stdin=two[0])
            self.assertEqual((code, document["error"]["details"]["rule"]), (2, "unpacked_limit"))
        self.assertFalse(imagecontext.content_path(self.store(), two[1]).exists())
        self.assertIsNone(imagecontext.read_meta(self.store(), two[1]))
        with mock.patch.object(imagecontext, "LIMITS", (10 ** 6, sum(unpacked), 100)):
            self.ok(grant, "--context", "--tree", two[1], stdin=two[0])


class ProjectsTest(Case):
    def test_a_present_key_of_another_project_gets_its_pair_and_keeps_the_first(self):
        self.image(ALPINE)
        dockerfile = "FROM %s\nRUN true\n" % ALPINE
        first = self.run_stage(self.grant(project="p1"), {"x1": dockerfile}, "x1")
        key = first["outcome"]["images"][0]["key"]
        second = self.run_stage(self.grant(project="p2"), {"x2": dockerfile}, "x2")
        self.assertEqual(second["outcome"]["images"][0]["key"], key)
        self.assertEqual(second["outcome"]["images"][0]["result"], "present")
        self.assertEqual(self.store().read_record(key)["projects"], [["p1", "x1"], ["p2", "x2"]])

    def test_two_stages_at_once_both_add_their_pair(self):
        self.image(ALPINE)
        dockerfile = "FROM %s\nRUN true\n" % ALPINE
        first = self.run_stage(self.grant(project="p1"), {"x1": dockerfile}, "x1")
        key = first["outcome"]["images"][0]["key"]
        grants_ = [self.grant(project="p2"), self.grant(project="p3")]
        for grant, name in zip(grants_, ("x2", "x3")):
            self.begin(grant, {name: dockerfile}, name)
        barrier = threading.Barrier(2)
        original = imagestore.Store.read_record

        def read_record(store_, key_):
            found = original(store_, key_)
            if sys._getframe(1).f_code.co_name == "present":
                try:  # both read the record before either writes it, unless the key lock orders them
                    barrier.wait(timeout=2)
                except threading.BrokenBarrierError:
                    pass
            return found
        # the stage waiting for the key lock waits in real time, without moving the clock: the other one stands at
        # the barrier for real seconds, which must not spend the waiting stage's limit
        self.sleep = lambda _seconds: time.sleep(0.01)
        with mock.patch.object(imagestore.Store, "read_record", read_record):
            threads = [threading.Thread(target=self.execute, args=(grant,)) for grant in grants_]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        self.assertEqual(self.store().read_record(key)["projects"], [["p1", "x1"], ["p2", "x2"], ["p3", "x3"]])


class PrivateStoreTest(Case):
    """The image store is made by whatever writes in it first, with the directories above it that are missing. On a
    host whose umask is 0002 none of them may be left writable by the group: the store refuses such a directory for
    good (image_store_unusable), and only the operator could put it right."""

    def setUp(self):
        from tests.support import force_remove
        base = Path(tempfile.mkdtemp(prefix="progon-image-store-parent-")).resolve()
        self.addCleanup(force_remove, base)
        self.base = base
        self.deep = base / "home" / "state" / "progon-image-store"
        self.toml = "image_store = %s\n%s" % (json.dumps(str(self.deep)), BUILDKIT_TOML)
        super().setUp()
        self.site.image_store = self.deep
        self.addCleanup(os.umask, os.umask(0o002))

    def modes(self):
        return {str(path.relative_to(self.base)): stat.S_IMODE(os.stat(path).st_mode)
                for path in (self.deep.parent.parent, self.deep.parent, self.deep)}

    def test_a_first_acquire_makes_the_store_and_the_directories_above_it_private_and_the_build_succeeds(self):
        self.image(ALPINE)
        answer = self.run_stage(self.grant(), CHAIN, "app")  # the acquire's reserve is the store's first writer
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(self.modes(), {"home": 0o700, "home/state": 0o700, "home/state/progon-image-store": 0o700})

    def test_a_reserve_written_before_the_first_image_build_leaves_the_store_private_and_the_build_succeeds(self):
        from progon_server import diskledger
        from tests.broker_fakes import GID, MIB
        site_config = config.load(self.site.root)
        diskledger.publish(Path(site_config.image_store), self.site.root, GID, MIB)  # the store does not exist yet: the reserve makes it
        self.image(ALPINE)
        answer = self.run_stage(self.grant(), CHAIN, "app")
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual([item["result"] for item in answer["outcome"]["images"]], ["built", "built"])
        self.assertEqual({str(path.relative_to(self.base)): stat.S_IMODE(os.stat(path).st_mode)
                          for path in (self.deep.parent.parent, self.deep.parent, self.deep, self.deep / "reserves")},
                         {"home": 0o700, "home/state": 0o700, "home/state/progon-image-store": 0o700,
                          "home/state/progon-image-store/reserves": 0o700})


@contextlib.contextmanager
def _busy():
    """try_key_lock of a key another stage holds."""
    yield False


if __name__ == "__main__":
    unittest.main()
