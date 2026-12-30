"""Release (protocol §3): broker cleanup, Docker objects by label, workdir removal, idempotency, diagnostics."""

import contextlib
import errno
import fcntl
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from progon_server import (admission, buildcache, config, diskledger, grants, history, imagebuilder, imagedisk,
                           imagestage, imagestore,
                           preparation, release, store)
from progon_server.broker.context import process_start_ticks
from progon_server.errors import ProgonError
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import FakeDocker as FakeDaemon
from tests.broker_fakes import FakeNative, make_root, write_grant
from tests.support import (START, HistoryLockGuard, Site, failing_open, fd_path, force_remove, foreign_directory,
                           held_history_lock, make_tar)
from tests.test_imagestage import ALPINE, CHAIN, Case

O_DIR = os.O_RDONLY | os.O_DIRECTORY
# Deeper than Python's recursion limit, and its path longer than PATH_MAX.
DEEP = 1500


def make_deep_tree(base, depth=DEEP, payload=b""):
    """A chain of `depth` directories `dd/dd/...` below `base` with a file `leaf` (holding `payload`) at the bottom,
    made through directory descriptors (the path is too long for path-based calls)."""
    fd = os.open(base, O_DIR)
    try:
        for _ in range(depth):
            os.mkdir("dd", dir_fd=fd)
            child = os.open("dd", O_DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open("leaf", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=fd)
        os.write(leaf, payload)
        os.close(leaf)
    finally:
        os.close(fd)


def remove_deep_tree(base):
    """Undo `make_deep_tree`, whatever part of it is left."""
    fd = os.open(base, O_DIR)
    depth = 0
    try:
        while "dd" in os.listdir(fd):
            child = os.open("dd", O_DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            depth += 1
        for name in os.listdir(fd):
            os.unlink(name, dir_fd=fd)
        for _ in range(depth):
            parent = os.open("..", O_DIR, dir_fd=fd)
            os.close(fd)
            fd = parent
            os.rmdir("dd", dir_fd=fd)
    finally:
        os.close(fd)


def full_disk():
    """Every grant record write fails as on a full disk."""
    return mock.patch.object(store, "write_json", side_effect=OSError(errno.ENOSPC, "No space left on device"))


def write_job(root, job_id, gid, *, state, kind="pull", **fields):
    """A preparation job record as the preparation component stores it (protocol §5)."""
    directory = Path(root) / "state" / "preparations"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"job_id": job_id, "grant_id": gid, "owner": "alice", "kind": kind, "state": state,
              "started_at": "2026-11-16T08:57:57+00:00", "finished_at": None, "pid": None,
              "pid_start_ticks": None, "error_code": None, "image_id": None, **fields}
    (directory / f"{job_id}.json").write_text(json.dumps(record))


def job(root, job_id):
    return json.loads((Path(root) / "state" / "preparations" / f"{job_id}.json").read_text())


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.gid = self.grant["grant_id"]
        self.cred = self.site.cred(self.grant)
        self.labels = {"progon.grant": self.gid, "progon.owner": "alice"}

    def reserves(self):
        """The names of `reserves/` in the daemon's ledger."""
        directory = Path(self.site.image_store) / diskledger.RESERVES
        return sorted(os.listdir(directory)) if directory.is_dir() else []

    def reserve(self):
        return diskledger.reserve_path(self.site.image_store, self.site.root, self.gid)

    def test_release_removes_everything_the_grant_holds(self):
        self.site.ok(self.site.start(self.grant, network="grant", broker=True))
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        self.site.docker.add_volume(prefix + "data", self.labels)
        leftover = store.uploads_dir(self.site.root, self.gid) / ".upload-0123456789ab"  # an interrupted upload
        leftover.mkdir(parents=True)
        (leftover / "half.txt").write_bytes(b"half")
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(store.uploads_dir(self.site.root, self.gid).exists())
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.docker.networks, {})
        self.assertEqual(self.site.docker.volumes, {})
        self.assertFalse((self.site.root / "runs" / self.gid).exists())
        self.assertEqual(self.site.broker.cleaned, [self.gid])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def built(self, job_id, *steps, seq=1):
        """A succeeded build of the grant whose walk met `steps` (ids with the grant's label, from the top down)."""
        write_job(self.site.root, job_id, self.gid, state="succeeded", kind="build", seq=seq,
                  image_id=steps[0] if steps else None, grant_steps=list(steps))

    def foreign_images(self, count):
        """`count` untagged images that are not the grant's: steps of other builds, other grants' label steps."""
        for index in range(count):
            image_id = "sha256:%064x" % (index + 1)
            labels = {"progon.grant": "%032x" % index} if index % 2 else {"team": "x"}
            self.site.docker.images[image_id] = {"Id": image_id, "Config": {"Env": [], "Labels": labels}}

    def test_release_removes_images_built_by_the_grant_and_keeps_shared_ones(self):
        built = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        self.site.docker.images[built] = {"Id": "sha256:" + "d" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        step = "sha256:" + "9" * 64  # an untagged step of the grant's build
        self.site.docker.images[step] = {"Id": step, "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.built("a" * 24, "sha256:" + "d" * 64, step)
        self.site.docker.images["foreign:1"] = {"Id": "sha256:" + "e" * 64,
                                                "Config": {"Env": [], "Labels": {"progon.grant": "f" * 32,
                                                                                 "progon.owner": "bob"}}}
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertNotIn(built, self.site.docker.images)
        self.assertNotIn(step, self.site.docker.images)
        self.assertIn("foreign:1", self.site.docker.images)
        self.assertIn("python:3.12.16-bookworm", self.site.docker.images)

    def stacked_builds(self):
        """A build of the grant FROM its earlier one, whose tag sorts first: parent ← step ← child."""
        parent, step, child = ("sha256:" + char * 64 for char in "123")
        tags = ["pg-%s/build:%s" % (self.gid[:12], char * 24) for char in "ab"]
        for key, image_id, below in ((tags[0], parent, None), (step, step, parent), (tags[1], child, step)):
            self.site.docker.images[key] = {"Id": image_id, "Parent": below,
                                            "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.built("a" * 24, parent, seq=1)
        self.built("b" * 24, child, step, seq=2)
        self.site.docker.parent_with_child_refused = False  # the containerd image store
        untag, self.untagged = self.site.docker.untag_image, []
        self.site.docker.untag_image = lambda tag: self.untagged.append(tag) or untag(tag)
        return tags, step

    def test_a_tagged_build_goes_before_the_tagged_build_it_was_made_from(self):
        tags, _ = self.stacked_builds()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(self.untagged, [tags[1], tags[0]])

    def test_a_tagged_build_stays_with_the_one_made_from_it_that_someone_named(self):
        tags, step = self.stacked_builds()
        self.site.docker.images["team/app:1"] = self.site.docker.images[tags[1]]
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(self.untagged, [tags[1]])
        self.assertEqual({tags[0], step, "team/app:1"} - set(self.site.docker.images), set())

    def test_a_loaded_base_is_untagged_after_its_build_and_stays_with_a_named_build(self):
        for named_build in (False, True):
            with self.subTest(named_build=named_build):
                sid = Site(self)
                grant = sid.grant()
                gid = grant["grant_id"]
                parent, step, child = ("sha256:" + digit * 64 for digit in "123")
                base_tag = "pg-%s/base:1" % gid[:12]
                build_tag = "pg-%s/build:1" % gid[:12]
                sid.docker.images[base_tag] = {"Id": parent, "Config": {}}
                sid.docker.images[step] = {"Id": step, "Parent": parent, "Config": {}}
                sid.docker.images[build_tag] = {"Id": child, "Parent": step,
                                                "Config": {"Labels": {"progon.grant": gid}}}
                if named_build:
                    sid.docker.images["team/app:1"] = sid.docker.images[build_tag]
                write_job(sid.root, "a" * 24, gid, state="succeeded", kind="load", images=[{"id": parent}])
                write_job(sid.root, "b" * 24, gid, state="succeeded", kind="build", image_id=child, grant_steps=[])
                untagged = []
                untag = sid.docker.untag_image
                sid.docker.untag_image = lambda tag: untagged.append(tag) or untag(tag)
                self.assertEqual(sid.call("release", *sid.cred(grant))[0], 0)
                self.assertEqual(untagged, [build_tag] if named_build else [build_tag, base_tag])
                self.assertEqual(base_tag in sid.docker.images, named_build)

    def test_a_tagged_build_waits_with_the_refused_one_made_from_it_until_gc_takes_both(self):
        tags, _ = self.stacked_builds()
        accepting, refused = self.site.docker.untag_image, [tags[1]]
        self.site.docker.untag_image = lambda tag: tag not in refused and accepting(tag)
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.site.call("gc")
        self.assertEqual(self.untagged, [])
        refused.clear()
        self.site.call("gc")
        self.assertEqual(self.untagged, [tags[1], tags[0]])

    def test_an_image_of_the_grant_keeps_a_tag_someone_else_gave_it(self):
        # `docker image rm --force <id>` would take every tag of the image, also one that is not the grant's.
        built = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        image = {"Id": "sha256:" + "d" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[built] = image
        self.site.docker.images["team/app:1"] = image
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertNotIn(built, self.site.docker.images)
        self.assertEqual(self.site.docker.image_inspect("team/app:1")["RepoTags"], ["team/app:1"])
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertNotIn("image_remove_failed", events)

    def test_only_references_of_the_grant_are_removed_and_only_untagged_images_by_id(self):
        # Unforced, `docker image rm <id>` still takes a single reference along: only the grant's tags go, and by id
        # only an image that an inspect right before shows unnamed (a digest reference or a late tag keeps it).
        own = "pg-%s/build:" % self.gid[:12]
        image = {"Id": "sha256:" + "d" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[own + "a" * 24] = image
        digest = "team/app@sha256:" + "5" * 64  # someone else's digest reference to the same image
        self.site.docker.images[digest] = image
        late_image = {"Id": "sha256:" + "6" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[own + "b" * 24] = late_image
        step = "sha256:" + "9" * 64
        self.site.docker.images[step] = {"Id": step, "Config": {"Env": [], "Labels": dict(self.labels)}}
        def tag_late():  # tagged after the listing found it dangling, before any removal
            self.site.docker.images["team/late:1"] = late_image

        self.site.docker.after_dangling_list = tag_late
        # a build an earlier server recorded, without the ids of its steps: the grant's untagged images are listed
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=image["Id"])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(sorted(tag for tag in self.site.docker.images if not tag.startswith("sha256:") and
                                self.site.docker.images[tag]["Id"] in (image["Id"], late_image["Id"])),
                         sorted([digest, "team/late:1"]))
        self.assertNotIn(step, self.site.docker.images)
        self.assertEqual(self.site.docker.removed_by_id, [step])

    def test_release_removes_the_label_steps_of_the_grants_build_and_keeps_the_steps_under_them(self):
        # The classic builder gives each build label a step: `LABEL progon.grant` (no owner label yet), then `LABEL
        # progon.owner` under the tag. Both are the grant's; the RUN step under them is the daemon's layer cache.
        def image(char, labels, parent):
            return {"Id": "sha256:" + char * 64, "Parent": parent, "Config": {"Env": [], "Labels": labels}}

        run_step = image("1", {"team": "x"}, "sha256:" + "a" * 64)
        grant_step = image("2", {"team": "x", "progon.grant": self.gid}, run_step["Id"])
        final = image("3", dict(self.labels, team="x"), grant_step["Id"])
        other = image("4", {"progon.grant": "f" * 32}, run_step["Id"])  # another grant's step on the same cache
        for found in (run_step, grant_step, other):
            self.site.docker.images[found["Id"]] = found
        self.site.docker.images["pg-%s/build:%s" % (self.gid[:12], "a" * 24)] = final
        self.built("a" * 24, final["Id"], grant_step["Id"])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {found["Id"] for found in self.site.docker.images.values()}
        self.assertNotIn(final["Id"], ids)
        self.assertNotIn(grant_step["Id"], ids)
        self.assertIn(run_step["Id"], ids)
        self.assertIn(other["Id"], ids)
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertNotIn("image_remove_failed", events)

    def test_a_label_step_a_container_uses_stays_and_is_reported_once(self):
        step = {"Id": "sha256:" + "2" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        self.site.docker.images[step["Id"]] = step
        self.site.docker.images_in_use.add(step["Id"])
        self.built("a" * 24, step["Id"])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertIn(step["Id"], self.site.docker.images)
        diagnostics = self.site.ok(self.site.call("diagnostics", *self.cred))
        refused = [event for event in diagnostics["events"] if event["kind"] == "image_remove_failed"]
        self.assertEqual([event["code"] for event in refused], ["image_remove_failed"])

    def test_release_keeps_the_ancestors_of_a_step_named_after_the_initial_inspection(self):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        base, child = (docker.images.pop(tag) for tag in tags)
        independent = "sha256:" + "4" * 64
        docker.images[base["Id"]] = base
        docker.images[child["Id"]] = child
        docker.images[independent] = {"Id": independent, "Config": {"Labels": dict(self.labels)}}
        self.built("c" * 24, independent)
        retained = "team/retained:1"
        inspect = docker.image_inspect

        def name_during_scan(ref, stop=None):
            if ref == step:
                docker.images[retained] = child
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=name_during_scan):
            site.ok(site.call("release", *self.cred))

        self.assertIsNone(inspect(independent))
        for ref in (retained, step, base["Id"]):
            self.assertIsNotNone(inspect(ref), ref)

    def test_gc_removes_what_the_release_could_not_once_nothing_uses_it(self):
        final, grant_step, run_step = self.grant_build()
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        self.built("a" * 24, final, grant_step)
        untag = self.site.docker.untag_image
        self.site.docker.untag_image = lambda reference: False  # another's container uses the tagged result
        self.site.docker.images_in_use.add(final)
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        diagnostics = self.site.ok(self.site.call("diagnostics", *self.cred))
        refused = [event for event in diagnostics["events"] if event["kind"] == "image_remove_failed"]
        self.assertEqual([(event["code"], event["message"]) for event in refused], [("image_remove_failed", tag)])
        self.assertEqual(self.site.call("gc")[1]["build_cache"], {"removed": 0, "kept": 0})
        self.assertIn(tag, self.site.docker.images)
        self.site.docker.untag_image = untag  # the container is gone
        self.site.docker.images_in_use.clear()
        self.assertEqual(self.site.call("gc")[1]["build_cache"], {"removed": 1, "kept": 0})
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertEqual(ids & {final, grant_step, run_step}, {run_step})
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_release_leaves_build_images_for_gc_while_another_root_builds(self):
        final, grant_step, run_step = self.grant_build()
        self.built("a" * 24, final, grant_step)
        starting_images = {image["Id"] for image in self.site.docker.images.values()}
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            code, document, _ = self.site.call("release", *self.cred)
            self.assertEqual((code, document["state"]), (0, "released"))
            self.site.call("gc")
            self.assertEqual({image["Id"] for image in self.site.docker.images.values()},
                             starting_images)
        self.site.call("gc")
        self.assertEqual({image["Id"] for image in self.site.docker.images.values()},
                         starting_images - {final, grant_step})
        self.assertIn(run_step, self.site.docker.images)
        self.assertEqual(self.site.call("gc")[1]["build_cache"], {"removed": 0, "kept": 0})

    def test_release_defers_owned_images_without_waiting_for_the_preparation_lock(self):
        final, step, base = self.grant_build()
        self.built("a" * 24, final, step)
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        clock = self.site.clock
        preparation_time = mock.Mock(wraps=time, monotonic=clock, sleep=clock.advance)
        started = clock.now

        with (imagestore.hold(preparation.lock_path(self.site.root), shared=False),
              mock.patch.object(preparation, "time", preparation_time)):
            code, document, _ = self.site.call("release", *self.cred)
            self.assertEqual((code, document["state"]), (0, "released"))
            self.assertEqual(clock.now, started)
            self.assertIn(tag, self.site.docker.images)
            self.assertIn(step, self.site.docker.images)

        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertNotIn(tag, self.site.docker.images)
        self.assertNotIn(step, self.site.docker.images)
        self.assertIn(base, self.site.docker.images)
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_release_leaves_the_remaining_images_to_gc_after_a_slow_docker_call(self):
        tags, step = self.stacked_builds()
        untag = self.site.docker.untag_image

        def slow_untag(tag):
            self.site.clock.advance(buildcache.GC_SECONDS + 1)
            return untag(tag)

        with mock.patch.object(self.site.docker, "untag_image", side_effect=slow_untag):
            code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertNotIn(tags[1], self.site.docker.images)
        self.assertIn(tags[0], self.site.docker.images)
        self.assertIn(step, self.site.docker.images)

        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertEqual(self.untagged, [tags[1], tags[0]])
        self.assertNotIn(step, self.site.docker.images)
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_interrupted_untag_keeps_ancestors_of_a_descendant_named_between_passes(self):
        tags, step = self.stacked_builds()
        docker = self.site.docker
        child = docker.images[tags[1]]
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.site.ok(self.site.call("release", *self.cred))

        untag = docker.untag_image

        def untag_then_yield(tag):
            result = untag(tag)
            if tag == tags[1]:
                docker.images[child["Id"]] = child
                self.site.clock.advance(buildcache.GC_SECONDS)
            return result

        with mock.patch.object(docker, "untag_image", side_effect=untag_then_yield):
            self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(tags[1]))
        self.assertIsNotNone(docker.image_inspect(tags[0]))
        digest = "team/retained@sha256:" + "8" * 64
        docker.images[digest] = child

        for _ in range(2):
            self.site.ok(self.site.call("gc"))
        for ref in (digest, tags[0], step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

    def test_gc_resumes_with_the_next_sibling_and_rechecks_the_shared_descendant(self):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        child = docker.images[tags[1]]
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_tag = "pg-%s/load:1" % offer["grant_id"][:12]
        docker.images[peer_tag] = child
        write_job(peer.root, "a" * 24, offer["grant_id"], state="succeeded", kind="load",
                  images=[{"id": child["Id"]}])
        write_job(site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                  image_id=child["Id"], grant_steps=[step], grant_steps_complete=False)
        siblings = ["pg-%s/extra:%s" % (self.gid[:12], digit) for digit in "45"]
        for tag, digit in zip(siblings, "45"):
            docker.images[tag] = {"Id": "sha256:" + digit * 64, "Config": {}}
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))

        digest = "team/retained@sha256:" + "8" * 64
        untag = docker.untag_image

        def yield_after_untag(tag):
            removed = untag(tag)
            if tag == tags[1]:
                docker.images[digest] = child
            site.clock.advance(buildcache.GC_SECONDS)
            return removed

        with mock.patch.object(docker, "untag_image", side_effect=yield_after_untag):
            site.ok(site.call("gc"))
            self.assertIsNone(docker.image_inspect(tags[1]))
            for ref in (tags[0], step, peer_tag, *siblings):
                self.assertIsNotNone(docker.image_inspect(ref), ref)

            site.ok(site.call("gc"))
            self.assertIsNone(docker.image_inspect(siblings[0]))
            self.assertIsNotNone(docker.image_inspect(siblings[1]))

        peer.ok(peer.call("release", *peer.cred(offer)))
        self.assertIsNone(docker.image_inspect(peer_tag))
        site.ok(site.call("gc"))
        self.assertIsNone(docker.image_inspect(siblings[1]))
        for ref in (tags[0], step, digest):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

    def test_deferred_tag_plan_alone_protects_the_ancestor_of_a_named_image(self):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        base, child = (docker.images[tag]["Id"] for tag in tags)
        independent = "pg-%s/load:1" % self.gid[:12]
        docker.images[independent] = {"Id": "sha256:" + "4" * 64, "Config": {}}
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))
        external = "team/retained:1"
        docker.images[external] = docker.images.pop(tags[1])
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": [tags[0], independent],
            "images": {step: base},
            "tag_plan": [[tags[1], child, [base, step]]],
        }
        store.write_grant(site.root, record)

        site.ok(site.call("gc"))

        self.assertIsNone(docker.image_inspect(independent))
        for ref, image_id in ((tags[0], base), (step, step), (external, child)):
            self.assertEqual(docker.image_inspect(ref)["Id"], image_id)

    def test_interrupted_adoption_rechecks_a_digest_that_disappeared_between_passes(self):
        tags, step = self.stacked_builds()
        docker = self.site.docker
        child = docker.images[tags[1]]
        base = docker.images[tags[0]]
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.site.ok(self.site.call("release", *self.cred))
        for tag, image in zip(tags, (base, child), strict=True):
            docker.images[image["Id"]] = docker.images.pop(tag)
        digest = "team/temporary@sha256:" + "8" * 64
        docker.images[digest] = child
        record = self.site.stored(self.grant)
        record["images_left"] = {"tags": [], "images": {child["Id"]: step, step: base["Id"], base["Id"]: None}}
        store.write_grant(self.site.root, record)
        inspect = docker.image_inspect

        def slow_descendant(ref, stop=None):
            info = inspect(ref, stop=stop)
            if ref == child["Id"]:
                self.site.clock.advance(buildcache.GC_SECONDS)
            return info

        with mock.patch.object(docker, "image_inspect", side_effect=slow_descendant):
            self.site.ok(self.site.call("gc"))
        self.assertIsNotNone(docker.image_inspect(child["Id"]))
        docker.images.pop(digest)
        for _ in range(2):
            self.site.ok(self.site.call("gc"))
        for ref in (child["Id"], step, base["Id"]):
            self.assertIsNone(docker.image_inspect(ref), ref)

    def test_adoption_resumes_with_an_independent_family_while_a_peer_hold_stays(self):
        site = self.site
        site.ok(site.call("release", *self.cred))
        docker = site.docker
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        slow, slow_parent, shared, shared_parent, independent = ("sha256:" + digit * 64 for digit in "12349")
        images = {slow: slow_parent, slow_parent: None, shared_parent: None, independent: None}
        for image_id, parent in {**images, shared: shared_parent}.items():
            docker.images[image_id] = {"Id": image_id, "Parent": parent, "Config": {"Labels": dict(self.labels)}}
        peer_tag = "pg-%s/load:1" % offer["grant_id"][:12]
        docker.images[peer_tag] = docker.images[shared]
        write_job(peer.root, "a" * 24, offer["grant_id"], state="succeeded", kind="load", images=[{"id": shared}])
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": [], "images": images,
            "parents": {**images, shared: shared_parent},
            "peer_wait": {shared: shared_parent},
            "discovery": {"candidates": list(images), "listed": False, "retry_at": site.clock.now + 300},
        }
        store.write_grant(site.root, record)

        inspect = docker.image_inspect

        def partial_turn():
            slow_calls = 0

            def slow_adoption(ref, stop=None):
                nonlocal slow_calls
                if ref == slow:
                    slow_calls += 1
                    if slow_calls == 2:
                        site.clock.advance(buildcache.GC_SECONDS)
                return inspect(ref, stop=stop)

            with mock.patch.object(docker, "image_inspect", side_effect=slow_adoption):
                return site.ok(site.call("gc"))["build_cache"]

        self.assertEqual(partial_turn()["inspect_budget_deferred"], 1)
        self.assertIsNotNone(inspect(independent))
        self.assertEqual(partial_turn()["inspect_budget_deferred"], 1)
        self.assertIn(independent, buildcache.read(site.root))
        for image_id in (slow, slow_parent, shared, shared_parent):
            self.assertIsNotNone(inspect(image_id), image_id)

        peer.ok(peer.call("release", *peer.cred(offer)))
        for _ in range(2):
            site.ok(site.call("gc"))
        for ref in (slow, slow_parent, shared, shared_parent, independent, peer_tag):
            self.assertIsNone(inspect(ref), ref)

    def refused_tags(self):
        """The stacked builds, released while Docker refuses to untag either; gives their tags and the way back."""
        tags, step = self.stacked_builds()
        accepting = self.site.docker.untag_image
        self.site.docker.untag_image = lambda tag: False
        return tags, step, lambda: setattr(self.site.docker, "untag_image", accepting)

    def test_what_a_release_left_outlives_a_record_write_that_failed(self):
        tags, _, accept = self.refused_tags()
        write, failed = store.write_grant, []

        def full_once(root, grant):
            if grant.get("images_left") and not failed:
                failed.append(True)
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(root, grant)

        with mock.patch.object(store, "write_grant", full_once):
            self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual((failed, self.site.stored(self.grant)["images_left"]["tags"]), ([True], [tags[1], tags[0]]))

    def test_a_cleanup_retry_that_fails_keeps_what_the_last_one_left(self):
        tags, _, _ = self.refused_tags()
        with mock.patch.object(release, "_remove_files", side_effect=OSError(errno.EBUSY, "busy")):
            self.assertNotEqual(self.site.call("release", *self.cred)[0], 0)
        with mock.patch.object(self.site.docker, "list_image_tags",
                               side_effect=ProgonError("docker_timeout", "docker did not answer")):
            self.site.call("gc")
        self.assertTrue(self.site.stored(self.grant)["cleanup_pending"])
        self.assertEqual(self.site.stored(self.grant)["images_left"]["tags"], [tags[1], tags[0]])

    def test_a_grant_whose_images_left_fail_does_not_stop_the_pass_over_the_cache(self):
        self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        old = "sha256:" + "7" * 64
        self.site.docker.images[old] = {"Id": old, "Config": {}}
        buildcache.write(self.site.root, {old: {"parent": None, "created_at": 1.0, "used_at": 1.0}})
        with mock.patch.object(self.site.docker, "untag_image",
                               side_effect=ProgonError("docker_timeout", "docker did not answer")):
            self.assertEqual(self.site.call("gc")[1]["build_cache"], {"removed": 1, "kept": 0})

    def test_configured_image_gc_preview_leaves_old_classic_build_cache_intact(self):
        configuration = self.site.root / "server.toml"
        original = 'build_cache_keep_seconds = 60\n' + configuration.read_text()
        configuration.write_text('image_gc_mode = "dry-run"\n' + original)
        self.site.ok(self.site.call("release", *self.cred))
        old = "sha256:" + "7" * 64
        self.site.docker.images[old] = {"Id": old, "Config": {}}
        now = self.site.clock.now
        buildcache.write(self.site.root, {old: {"parent": None, "created_at": now, "used_at": now}})
        self.site.clock.advance(61)

        preview = self.site.ok(self.site.call("gc"))
        self.assertEqual(preview["build_cache"], {"skipped": "dry_run", "kept": 1})
        self.assertIn(old, buildcache.read(self.site.root))
        self.assertIsNotNone(self.site.docker.image_inspect(old))

        configuration.write_text(original)
        enforced = self.site.ok(self.site.call("gc"))
        self.assertEqual(enforced["build_cache"]["removed"], 1)
        self.assertIsNone(self.site.docker.image_inspect(old))

    def test_a_slow_refused_untag_leaves_later_passes_for_another_grant_and_the_cache(self):
        grants = sorted((self.grant, self.site.grant(key="other")), key=lambda grant: grant["grant_id"])
        tags = []
        with mock.patch.object(self.site.docker, "untag_image", return_value=False):
            for number, grant in enumerate(grants, 4):
                gid = grant["grant_id"]
                tag = "pg-%s/build:%s" % (gid[:12], str(number) * 24)
                self.site.docker.images[tag] = {"Id": "sha256:" + str(number) * 64, "Config": {}}
                self.assertEqual(self.site.call("release", *self.site.cred(grant))[0], 0)
                tags.append(tag)
        busy, available = tags
        cached = "sha256:" + "7" * 64
        self.site.docker.images[cached] = {"Id": cached, "Config": {}}
        buildcache.write(self.site.root, {cached: {"parent": None, "created_at": 1.0, "used_at": 1.0}})
        untag = self.site.docker.untag_image

        def sometimes_slow(tag):
            if tag == busy:
                self.site.clock.advance(3)
                return False
            return untag(tag)

        with mock.patch.object(self.site.docker, "untag_image", side_effect=sometimes_slow):
            for _ in range(3):
                self.assertEqual(self.site.call("gc")[0], 0)
        self.assertIn(busy, self.site.docker.images)
        self.assertNotIn(available, self.site.docker.images)
        self.assertNotIn(cached, self.site.docker.images)

    def test_a_grants_record_outlives_its_retention_while_it_names_images_left(self):
        tags, _, accept = self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.site.clock.advance(8 * 86400)  # past retention_days = 7
        self.site.call("gc")
        self.assertIsNotNone(self.site.stored(self.grant))
        accept()
        self.site.call("gc")
        self.assertEqual(self.untagged, [tags[1], tags[0]])
        self.site.call("gc")
        self.assertIsNone(store.read_grant(self.site.root, self.gid))

    def test_gc_untags_nothing_past_its_time(self):
        tags, _, accept = self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        accept()
        untag = self.site.docker.untag_image
        self.site.docker.untag_image = lambda tag: self.site.clock.advance(3) or untag(tag)
        self.site.call("gc")
        self.assertEqual(self.untagged, [tags[1]])
        self.site.call("gc")
        self.assertEqual(self.untagged, [tags[1], tags[0]])

    def test_gc_untags_nothing_while_a_build_of_another_root_runs(self):
        tags, _, accept = self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        accept()
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.site.call("gc")
        self.assertEqual(self.untagged, [])

    def test_gc_keeps_what_an_image_named_since_the_release_was_built_on(self):
        tags, step, accept = self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        accept()
        self.site.docker.images["team/app:1"] = self.site.docker.images[tags[1]]
        self.site.call("gc")
        self.site.call("gc")
        self.assertEqual(self.untagged, [tags[1]])
        self.assertEqual({tags[0], step, "team/app:1"} - set(self.site.docker.images), set())

    def test_slow_gc_retries_make_progress_and_keep_a_late_named_images_parent(self):
        tags, step, accept = self.refused_tags()
        independent = []
        for number in range(4, 10):
            image = "sha256:" + "%064x" % number
            tag = "pg-%s/extra:%s" % (self.gid[:12], number)
            self.site.docker.images[tag] = {"Id": image, "Config": {"Labels": dict(self.labels)}}
            self.built("%024x" % number, image)
            independent.append(tag)
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        accept()
        self.site.docker.images["team/app:1"] = self.site.docker.images[tags[1]]
        inspect, untag = self.site.docker.image_inspect, self.site.docker.untag_image
        self.site.docker.image_inspect = lambda ref, stop=None: self.site.clock.advance(0.5) or inspect(ref, stop=stop)
        self.site.docker.untag_image = lambda tag: self.site.clock.advance(1.5) or untag(tag)

        for _ in range(3 * (len(tags) + len(independent))):
            started = self.site.clock.now
            self.assertEqual(self.site.call("gc")[0], 0)
            self.assertLessEqual(self.site.clock.now - started, 3)  # one slow Docker call can run over
            if not self.site.stored(self.grant).get("images_left"):
                break
        self.assertEqual(set(self.untagged), {tags[1], *independent})
        self.assertIn(tags[0], self.site.docker.images)
        self.assertIn("team/app:1", self.site.docker.images)
        self.assertIn(step, self.site.docker.images)
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_gc_reports_a_fresh_inspect_that_spent_the_retry_budget(self):
        tags, step, accept = self.refused_tags()
        self.site.ok(self.site.call("release", *self.cred))
        accept()
        docker = self.site.docker
        inspect = docker.image_inspect

        for cooperative in (False, True):
            def too_slow(ref, stop=None):
                if cooperative and stop is not None:
                    imagestore.check_stop(stop)
                self.site.clock.advance(3)
                if cooperative:
                    if stop is not None:
                        imagestore.check_stop(stop)
                    self.site.clock.advance(3)
                return inspect(ref, stop=stop)

            with self.subTest(cooperative=cooperative), mock.patch.object(docker, "image_inspect", side_effect=too_slow):
                for _ in range(5):
                    started = self.site.clock.now
                    report = self.site.ok(self.site.call("gc"))
                    self.assertEqual(self.site.clock.now - started, 3)
                    self.assertEqual(report["build_cache"], {"removed": 0, "kept": 0, "inspect_budget_deferred": 1})
        for ref in (*tags, step):
            self.assertIsNotNone(docker.image_inspect(ref))
        self.assertEqual(self.untagged, [])

    def test_gc_reports_a_deep_family_without_using_old_absence_to_remove_its_base(self):
        site = self.site
        docker = site.docker
        site.ok(site.call("release", *self.cred))
        base, independent = ("sha256:" + digit * 64 for digit in "12")
        for image_id in (base, independent):
            docker.images[image_id] = {"Id": image_id, "Config": {"Labels": dict(self.labels)}}

        children = ["sha256:" + digit * 64 for digit in "345678"]
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": [], "images": {base: None, independent: None}, "incomplete": False,
            "parents": {base: None, independent: None, **dict(zip(children, [base, *children]))},
        }
        store.write_grant(site.root, record)
        inspect = docker.image_inspect

        def slow_descendant(ref, stop=None):
            if ref in children:
                site.clock.advance(0.5)
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=slow_descendant):
            for _ in range(3):
                started = site.clock.now
                report = site.ok(site.call("gc"))["build_cache"]
                self.assertEqual(report["ancestry_budget_deferred"], [{"grant_id": self.gid, "image_id": base}])
                self.assertLessEqual(site.clock.now - started, buildcache.GC_SECONDS)
            self.assertIsNone(inspect(independent))

            # A previously absent descendant can come back with the same ID under a new name.
            external = "team/reintroduced:1"
            docker.images[external] = {"Id": children[-1], "Parent": children[-2], "Config": {}}
            site.ok(site.call("gc"))
            self.assertIsNotNone(inspect(base))

        site.ok(site.call("gc"))
        site.ok(site.call("gc"))
        self.assertIsNotNone(inspect(external))
        self.assertIsNotNone(inspect(base))
        self.assertNotIn("images_left", site.stored(self.grant))

    def test_gc_reports_the_tagged_ancestor_when_a_descendant_check_uses_its_budget(self):
        site = self.site
        docker = site.docker
        tags, step, accept = self.refused_tags()
        base_id = docker.images[tags[0]]["Id"]
        child = docker.images[tags[1]]
        child_id = child["Id"]
        site.ok(site.call("release", *self.cred))
        accept()
        docker.images.pop(tags[1])

        record = site.stored(self.grant)
        left = record["images_left"]
        left["tags"] = [tags[0]]
        left["retry"] = {"order": [plan for plan in left["tag_plan"] if plan[0] == tags[0]]}
        store.write_grant(site.root, record)
        inspect = docker.image_inspect

        def slow_descendant(ref, stop=None):
            if ref == child_id:
                site.clock.advance(buildcache.GC_SECONDS)
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=slow_descendant):
            report = site.ok(site.call("gc"))["build_cache"]
        self.assertEqual(report["ancestry_budget_deferred"], [{"grant_id": self.gid, "image_id": base_id}])
        self.assertIsNotNone(inspect(tags[0]))

        docker.images["team/reintroduced:1"] = child
        site.ok(site.call("gc"))
        for ref in (tags[0], step, "team/reintroduced:1"):
            self.assertIsNotNone(inspect(ref), ref)

    def test_a_slow_image_family_does_not_block_independent_tags_on_later_turns(self):
        tags, step, accept = self.refused_tags()
        independent = "pg-%s/extra:1" % self.gid[:12]
        other = "sha256:" + "4" * 64
        docker = self.site.docker
        docker.images[independent] = {"Id": other, "Config": {"Labels": dict(self.labels)}}
        self.built("e" * 24, other, seq=3)
        self.site.ok(self.site.call("release", *self.cred))
        accept()
        inspect = docker.image_inspect

        def sometimes_slow(ref, stop=None):
            if ref == tags[1]:
                self.site.clock.advance(3)
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=sometimes_slow):
            for _ in range(5):
                self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(independent))
        for ref in (*tags, step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

    def test_interrupted_retry_keeps_a_refused_childs_ancestors_while_other_tags_progress(self):
        tags, step, accept = self.refused_tags()
        docker = self.site.docker
        independent = "pg-%s/extra:1" % self.gid[:12]
        other = "sha256:" + "4" * 64
        parent = "sha256:" + "a" * 64
        docker.images[independent] = {"Id": other, "Parent": parent, "Config": {"Labels": dict(self.labels)}}
        self.built("e" * 24, other, seq=3)
        self.site.ok(self.site.call("release", *self.cred))
        accept()
        untag = docker.untag_image

        def sometimes_refused(tag):
            if tag == tags[1]:
                self.site.clock.advance(buildcache.GC_SECONDS)
                return False
            return untag(tag)

        with mock.patch.object(docker, "untag_image", side_effect=sometimes_refused):
            self.site.ok(self.site.call("gc"))
            self.assertIsNotNone(docker.image_inspect(independent))
            self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(independent))
        for ref in (*tags, step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

        for _ in range(2):  # the build cache can run before the grant hands off its steps
            self.site.ok(self.site.call("gc"))
        for ref in (*tags, step):
            self.assertIsNone(docker.image_inspect(ref), ref)

    def test_gc_accepts_an_images_left_record_without_a_saved_tag_plan(self):
        tags, _, accept = self.refused_tags()
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        grant = self.site.stored(self.grant)
        grant["images_left"].pop("tag_plan", None)
        store.write_grant(self.site.root, grant)
        accept()
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertEqual(self.untagged, [tags[1], tags[0]])

    def test_gc_removes_the_steps_a_release_left_children_first_after_the_grants_record_is_gone(self):
        self.site.docker.parent_with_child_refused = False
        steps = [{"Id": "sha256:" + char * 64, "Parent": parent and "sha256:" + parent * 64,
                  "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}} for char, parent in (("4", None), ("5", "4"))]
        for step in steps:
            self.site.docker.images[step["Id"]] = step
            self.site.docker.images_in_use.add(step["Id"])
        self.built("a" * 24, steps[1]["Id"], steps[0]["Id"])
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.site.call("gc")
        store.delete_grant(self.site.root, self.gid)
        self.site.docker.images_in_use.clear()
        self.site.docker.removed_by_id.clear()
        self.assertEqual(self.site.call("gc")[1]["build_cache"], {"removed": 2, "kept": 0})
        self.assertEqual(self.site.docker.removed_by_id, [steps[1]["Id"], steps[0]["Id"]])

    def grant_build(self):
        """The grant's build on the layer cache: its result (tagged) on its `LABEL progon.grant` step on a RUN step
        without a label of progon. Returns (result id, label step id, RUN step id)."""
        run_step = {"Id": "sha256:" + "1" * 64, "Config": {"Env": [], "Labels": {"team": "x"}}}
        grant_step = {"Id": "sha256:" + "2" * 64, "Parent": run_step["Id"],
                      "Config": {"Env": [], "Labels": {"team": "x", "progon.grant": self.gid}}}
        final = {"Id": "sha256:" + "3" * 64, "Parent": grant_step["Id"],
                 "Config": {"Env": [], "Labels": dict(self.labels, team="x")}}
        self.site.docker.images[run_step["Id"]] = run_step
        self.site.docker.images[grant_step["Id"]] = grant_step
        self.site.docker.images["pg-%s/build:%s" % (self.gid[:12], "a" * 24)] = final
        return final["Id"], grant_step["Id"], run_step["Id"]

    def test_a_daemon_with_thousands_of_images_releases_the_grants_own_by_their_ids(self):
        # A daemon that reads every image to filter a listing answers past its 30 s bound when it holds thousands; the
        # release asks for the grant's images alone, by the ids its build recorded, and inspects no other image.
        final, grant_step, run_step = self.grant_build()
        self.built("a" * 24, final, grant_step)
        self.foreign_images(5000)
        foreign = {info["Id"] for info in self.site.docker.images.values()} - {final, grant_step, run_step}
        self.site.docker.listing_limit = 1000
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertEqual(ids, foreign | {run_step})
        self.assertEqual([ref for ref in self.site.docker.inspected if ref in foreign], [])
        self.assertEqual(self.site.docker.removed_by_id, [grant_step])

    def test_gc_finishes_a_pending_cleanup_on_a_daemon_with_thousands_of_images(self):
        # a build of the grant still running holds the release off; gc's retry removes the grant's images by id
        own = os.getpid()
        final, grant_step, run_step = self.grant_build()
        write_job(self.site.root, "a" * 24, self.gid, state="running", kind="build", pid=own,
                  pid_start_ticks=process_start_ticks(own))
        self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "preparation_pending")
        self.built("a" * 24, final, grant_step)
        self.foreign_images(5000)
        self.site.docker.listing_limit = 1000
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertNotIn(grant_step, ids)
        self.assertIn(run_step, ids)
        self.assertEqual(len(ids), 5000 + 3)  # the foreign images, the RUN step, the run's and the reclaim image

    def test_a_step_recorded_under_its_child_is_removed_once_the_child_is_gone(self):
        # Two starts of a multi-stage walk can record a step before a step above it: the daemon refuses a parent while
        # its child is there, so the pass that removed the child is followed by one that removes the parent.
        parent = {"Id": "sha256:" + "4" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        child = {"Id": "sha256:" + "5" * 64, "Parent": parent["Id"], "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[parent["Id"]] = parent
        self.site.docker.images[child["Id"]] = child
        self.built("a" * 24, parent["Id"], child["Id"])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertNotIn(parent["Id"], self.site.docker.images)
        self.assertNotIn(child["Id"], self.site.docker.images)
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertNotIn("image_remove_failed", events)

    def test_images_of_the_grants_commits_and_loads_go_only_with_its_label(self):
        # A committed image carries its container's labels, the grant's; an image of a loaded archive carries none of
        # progon's. Untagged (an image built on them kept them), only the grant's goes.
        committed = {"Id": "sha256:" + "6" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        loaded = {"Id": "sha256:" + "7" * 64, "Config": {"Env": [], "Labels": {"team": "x"}}}
        self.site.docker.images[committed["Id"]] = committed
        self.site.docker.images[loaded["Id"]] = loaded
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="commit", seq=1,
                  image_id=committed["Id"])
        write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="load", seq=2, image_id=loaded["Id"],
                  images=[{"tag": "pg-%s/load:%s-0" % (self.gid[:12], "b" * 24), "id": loaded["Id"],
                           "requested": []}])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertNotIn(committed["Id"], self.site.docker.images)
        self.assertIn(loaded["Id"], self.site.docker.images)
        self.assertEqual(self.site.docker.removed_by_id, [committed["Id"]])

    def test_a_build_without_a_record_of_its_steps_is_walked_down_from_its_result_when_the_listing_times_out(self):
        # A build an earlier server recorded names its result only: the release walks the grant's steps down from it
        # before the untag takes it; the listing of the grant's untagged images that follows times out on a daemon
        # with thousands of images, and is recorded instead of leaving the grant pending.
        final, grant_step, run_step = self.grant_build()
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        self.foreign_images(5000)
        self.site.docker.listing_limit = 1000
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertNotIn(final, ids)
        self.assertNotIn(grant_step, ids)
        self.assertIn(run_step, ids)
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertEqual(events.count("image_list_failed"), 1)
        self.assertFalse(self.site.stored(self.grant).get("cleanup_pending"))

    def test_a_build_without_a_record_of_its_steps_has_them_listed_on_a_daemon_that_answers(self):
        # a stage beside the result, which no walk down from it meets, is found by the listing
        final, grant_step, run_step = self.grant_build()
        side = {"Id": "sha256:" + "8" * 64, "Parent": run_step,
                "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        self.site.docker.images[side["Id"]] = side
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertEqual(ids & {final, grant_step, side["Id"]}, set())
        self.assertIn(run_step, ids)
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertNotIn("image_list_failed", events)

    def test_gc_retries_failed_legacy_image_discovery(self):
        final, grant_step, _ = self.grant_build()
        side = "sha256:" + "8" * 64
        self.site.docker.images[side] = {"Id": side, "Config": {"Labels": {"progon.grant": self.gid}}}
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        with mock.patch.object(self.site.docker, "list_dangling_images",
                               side_effect=ProgonError("docker_unavailable", "inventory timed out")) as inventory:
            self.site.ok(self.site.call("release", *self.cred))
            self.assertNotIn(grant_step, self.site.docker.images)
            discovery_fence = self.site.root / "state" / "grant-image-recovery.lock"
            with failing_open(lambda path: path == str(discovery_fence), error=errno.EIO):
                self.site.ok(self.site.call("gc"))
            self.site.ok(self.site.call("gc"))
            self.site.ok(self.site.call("gc"))
            self.assertEqual(inventory.call_count, 2)
        events = [event for event in self.site.stored(self.grant)["events"] if event["kind"] == "image_list_failed"]
        self.assertEqual([(event["code"], event["message"]) for event in events],
                         [("image_list_failed", "inventory timed out")] * 2)
        self.assertIn(side, self.site.docker.images)
        self.site.clock.advance(300)
        self.site.ok(self.site.call("gc"))
        self.assertNotIn(side, self.site.docker.images)
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_a_failed_discovery_update_does_not_hold_up_the_next_grant(self):
        site = self.site
        other = site.grant(key="other")
        first, second = sorted((self.grant, other), key=lambda grant: grant["grant_id"])
        images = ["sha256:" + digit * 64 for digit in "89"]
        with mock.patch.object(site.docker, "list_dangling_images",
                               side_effect=ProgonError("docker_unavailable", "inventory timed out")):
            for grant, image in zip((first, second), images):
                gid = grant["grant_id"]
                site.docker.images[image] = {"Id": image, "Config": {"Labels": {"progon.grant": gid}}}
                write_job(site.root, image[-24:], gid, state="succeeded", kind="build")
                site.ok(site.call("release", *site.cred(grant)))
                self.assertFalse(site.stored(grant)["images_left"]["discovery"]["listed"])

        write = store.write_grant

        def fail_first_update(root, grant):
            discovery = (grant.get("images_left") or {}).get("discovery") or {}
            if grant["grant_id"] == first["grant_id"] and discovery.get("listed"):
                raise OSError(errno.ENOSPC, "cannot write the discovered candidates")
            return write(root, grant)

        site.clock.advance(300)
        with mock.patch.object(store, "write_grant", side_effect=fail_first_update):
            site.ok(site.call("gc"))
        self.assertIn(images[0], site.docker.images)
        self.assertFalse(site.stored(first)["images_left"]["discovery"]["listed"])
        self.assertNotIn(images[1], site.docker.images)
        self.assertNotIn("images_left", site.stored(second))

        site.ok(site.call("gc"))
        self.assertNotIn(images[0], site.docker.images)
        self.assertNotIn("images_left", site.stored(first))

    def test_gc_processes_known_images_while_legacy_discovery_is_unavailable(self):
        imagestore.bind(config.load(self.site.root), self.site.docker)
        final, grant_step, _ = self.grant_build()
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        fence = self.site.image_store / "builds.lock"
        with imagestore.hold(fence, shared=True):
            self.site.ok(self.site.call("release", *self.cred))
        self.assertIn(grant_step, self.site.docker.images)

        def unavailable(_):
            with imagestore.attempt(fence, shared=False) as free:
                self.assertTrue(free)
            raise ProgonError("docker_unavailable", "inventory timed out")

        with mock.patch.object(self.site.docker, "dangling_image_summaries", side_effect=unavailable):
            self.site.ok(self.site.call("gc"))
        self.assertNotIn(grant_step, self.site.docker.images)
        self.assertFalse(self.site.stored(self.grant)["images_left"]["discovery"]["listed"])

    def test_failed_image_listing_preserves_ancestors_of_peer_images_across_gc_passes(self):
        for defer_release in (False, True):
            with self.subTest(defer_release=defer_release):
                site = Site(self)
                grant = site.grant()
                gid = grant["grant_id"]
                imagestore.bind(config.load(site.root), site.docker)
                peer = Site(self, toml=site.toml)
                peer.docker = site.docker
                peer.ok(peer.call("gc"))
                site.docker.parent_with_child_refused = False
                base, child = ("sha256:" + digit * 64 for digit in "67")
                labels = {"progon.grant": gid}
                site.docker.images[base] = {"Id": base, "Config": {"Labels": labels}}
                site.docker.images[child] = {"Id": child, "Parent": base, "Config": {"Labels": labels}}
                write_job(site.root, "a" * 24, gid, state="succeeded", kind="build", image_id=child)
                buildcache.write(peer.root, {child: {"parent": base, "used_at": peer.clock.now}})

                fence = (imagestore.hold(site.image_store / "builds.lock", shared=True)
                         if defer_release else contextlib.nullcontext())
                with mock.patch.object(site.docker, "list_dangling_images",
                                       side_effect=ProgonError("docker_unavailable", "inventory timed out")):
                    with fence:
                        site.ok(site.call("release", *site.cred(grant)))
                    for _ in range(2):
                        site.ok(site.call("gc"))
                self.assertIn(base, site.docker.images)
                self.assertNotIn(base, buildcache.read(site.root))
                self.assertEqual(site.docker.removed_by_id, [])

    def leave_recoverable_build_history(self):
        start = self.site.clock.now
        self.site.clock.advance(4)
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", grant_steps=[],
                  started_at=store.iso(start), finished_at=store.iso(start + 3))
        self.site.ok(self.site.call("release", *self.cred))
        store.delete_grant(self.site.root, self.gid)
        return start

    def add_orphaned_classic_step(self, image_id, created):
        self.site.docker.images[image_id] = {"Id": image_id,
                                           "Config": {"Labels": {"progon.grant": self.gid}},
                                           "CreatedEpoch": int(created),
                                           "CreatedBy": f"/bin/sh -c #(nop)  LABEL progon.grant={self.gid}"}

    def test_scheduled_legacy_recovery_makes_progress_between_preparation_and_peer_builds(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        image_id = "sha256:" + "3" * 64
        self.add_orphaned_classic_step(image_id, start + 1)
        site.control_time()
        started = site.clock.now
        with contextlib.ExitStack() as preparing, contextlib.ExitStack() as building:
            preparing.enter_context(preparation.preparation_lock(site.root, None, 0))
            building.enter_context(imagestore.hold(site.image_store / "builds.lock", shared=True))
            background = site.ok(site.call("gc", "--detached"))["legacy_recovery"]
            self.assertEqual(background["skipped"], "preparation_busy")

            def finish_work(now):
                self.assertIn(image_id, site.docker.images)
                if now >= started + 5:
                    preparing.close()
                if now >= started + 15:
                    building.close()

            site.on_sleep = finish_work
            recovered = site.ok(site.call("gc", "--scheduled"))["legacy_recovery"]
        self.assertEqual((recovered["eligible"], recovered["removed"]), (1, 1))
        self.assertNotIn(image_id, site.docker.images)

    def test_scheduled_recovery_finishes_before_a_new_classic_build_enters_the_shared_fence(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        image_id = "sha256:" + "3" * 64
        self.add_orphaned_classic_step(image_id, start + 1)
        site.control_time()

        builder_root = make_root()
        self.addCleanup(force_remove, builder_root)
        (builder_root / "server.toml").write_text(site.toml)
        grant = write_grant(builder_root)
        native = FakeNative()
        native.eviction_docker = site.docker
        native.during_native = lambda: self.assertNotIn(image_id, site.docker.images)
        waiting = threading.Event()

        def watch_output(chunk):
            if json.loads(chunk).get("status"):
                waiting.set()

        with ThreadPoolExecutor(max_workers=1) as pool, contextlib.ExitStack() as active_build:
            active_build.enter_context(imagestore.hold(site.image_store / "builds.lock", shared=True))
            new_build = None

            def finish_active_build(_):
                nonlocal new_build
                if new_build is None:
                    new_build = pool.submit(preparation.build, builder_root, grant,
                                            make_tar([("Dockerfile", "file", b"FROM scratch\n")]),
                                            preparation.parse_build_query({}), native=native,
                                            caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net",
                                            on_output=watch_output, wait_seconds=15)
                    self.assertTrue(waiting.wait(5))
                    self.assertIn(image_id, site.docker.images)
                    self.assertFalse(native.builds)
                    active_build.close()

            site.on_sleep = finish_active_build
            gc = site.ok(site.call("gc", "--scheduled"))
            self.assertEqual(gc["legacy_recovery"]["removed"], 1)
            self.assertIsNotNone(new_build)
            self.assertIn("image_id", new_build.result(timeout=15))

    def test_scheduled_recovery_leaves_an_image_when_the_two_fences_use_the_wait_budget(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        image_id = "sha256:" + "3" * 64
        self.add_orphaned_classic_step(image_id, start + 1)
        site.control_time()
        started = site.clock.now
        with imagestore.hold(site.image_store / "builds.lock", shared=True), contextlib.ExitStack() as preparing:
            preparing.enter_context(preparation.preparation_lock(site.root, None, 0))

            def finish_preparing(now):
                if now >= started + 30:
                    preparing.close()

            site.on_sleep = finish_preparing
            report = site.ok(site.call("gc", "--scheduled"))["legacy_recovery"]
            self.assertEqual((report["skipped"], report["removed"]), ("builds_busy", 0))
            self.assertEqual(site.clock.now - started, 120)
            self.assertIn(image_id, site.docker.images)
        self.assertEqual(site.ok(site.call("gc", "--scheduled"))["legacy_recovery"]["removed"], 1)

    def test_gc_recovers_an_orphaned_classic_label_step_from_retained_history(self):
        imagestore.bind(config.load(self.site.root), self.site.docker)
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        peer.ok(peer.call("gc"))
        start = self.leave_recoverable_build_history()
        broken, recovered, spoofed, other, too_late, shared, named, wrong_owner, at_end, update_only, wrong_root = (
            "sha256:" + digit * 64 for digit in "3456789cdef")
        for image_id in (broken, recovered, spoofed, other, too_late, shared, named, wrong_owner, at_end, update_only,
                         wrong_root):
            gid = {other: "f" * 32, update_only: "e" * 32}.get(image_id, self.gid)
            command = (f"/bin/sh -c #(nop)  LABEL progon.grant={gid}"
                       if image_id != spoofed else "/bin/sh -c echo unrelated")
            labels = {"progon.grant": gid}
            if image_id == wrong_owner:
                labels["progon.owner"] = "bob"
            if image_id in (recovered, wrong_root):
                root_hash = imagestage.root_hash(self.site.root if image_id == recovered else peer.root)
                labels["progon.image.root"] = root_hash
                command = f"/bin/sh -c #(nop)  LABEL progon.image.root={root_hash}"
            offset = {recovered: 0, at_end: 4, too_late: 5}.get(image_id, 3)
            self.site.docker.images[image_id] = {"Id": image_id, "Config": {"Labels": labels},
                                               "CreatedEpoch": int(start + offset),
                                               "CreatedBy": command}
        self.site.docker.images["external:test"] = self.site.docker.images[named]
        buildcache.write(peer.root, {shared: {"parent": None, "used_at": peer.clock.now}})

        [record] = history_lines(self.site.root, self.gid, "grant")
        self.assertEqual(record["preparation_seconds"], {"build": 3})
        with history.writer(self.site.root, wait=True) as writer:
            writer.append(dict(record, grant_id="e" * 32, kind="update", fseq=2), self.site.clock.now)
        self.site.clock.advance(3600)
        inspect_command = self.site.docker.image_creation_command
        find_protected = release._peer_images
        remove_image = self.site.docker.remove_image

        def image_command(image_id):
            if image_id == broken:
                raise ProgonError("docker_error", "image history unavailable")
            return inspect_command(image_id)

        def peer_images(*args, **kwargs):
            self.site.clock.advance(3)
            return find_protected(*args, **kwargs)

        def slow_removal(image_id):
            removed = remove_image(image_id)
            self.site.clock.advance(3)
            return removed

        with mock.patch.object(self.site.docker, "image_creation_command", side_effect=image_command) as commands:
            fence = self.site.image_store / "builds.lock"
            with imagestore.hold(fence, shared=True):
                self.site.ok(self.site.call("gc"))
                with failing_open(lambda path: path == str(fence), error=errno.EIO):
                    self.site.ok(self.site.call("gc"))
            self.assertIn(recovered, self.site.docker.images)
            recovery_lock = self.site.root / "state" / "grant-image-recovery.lock"
            with imagestore.hold(recovery_lock, shared=True):
                blocked = self.site.ok(self.site.call("gc"))["legacy_recovery"]
            self.assertEqual(blocked, {"eligible": 0, "removed": 0, "skipped": "recovery_busy"})
            self.assertIn(recovered, self.site.docker.images)
            with preparation.preparation_lock(self.site.root, None, 0):
                self.site.ok(self.site.call("gc"))
            self.assertIn(recovered, self.site.docker.images)
            with mock.patch.object(release, "_peer_images",
                                   side_effect=ProgonError("docker_unavailable", "image ownership unavailable")):
                unavailable = self.site.ok(self.site.call("gc"))["legacy_recovery"]
            self.assertEqual(unavailable, {"eligible": 0, "removed": 0, "error": "docker_unavailable"})
            self.assertIn(recovered, self.site.docker.images)
            with mock.patch.object(release, "_peer_images", side_effect=peer_images), \
                    mock.patch.object(self.site.docker, "remove_image", side_effect=slow_removal):
                self.site.ok(self.site.call("gc"))
            self.assertEqual(self.site.docker.removed_by_id, [recovered])
            self.assertIn(at_end, self.site.docker.images)
            self.site.ok(self.site.call("gc"))
        self.assertEqual(self.site.docker.removed_by_id, [recovered, at_end])
        self.assertNotIn(recovered, self.site.docker.images)
        self.assertNotIn(at_end, self.site.docker.images)
        self.assertTrue({broken, spoofed, other, too_late, shared, named, wrong_owner, update_only, wrong_root}
                        <= self.site.docker.images.keys())
        self.assertFalse({wrong_owner, update_only, wrong_root} & {call.args[0] for call in commands.call_args_list})

    def test_gc_recovers_a_queue_larger_than_one_turn_over_multiple_passes(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        images = {"sha256:%064x" % number for number in range(1, 66)}
        for image in images:
            self.add_orphaned_classic_step(image, start)

        first = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(first, {"eligible": 64, "removed": 64})
        self.assertEqual(len(site.docker.removed_by_id), 64)
        self.assertEqual(len(images & site.docker.images.keys()), 1)

        # A later inventory outage must not delay the work already queued for this daemon.
        with mock.patch.object(site.docker, "dangling_image_summaries",
                               side_effect=ProgonError("docker_unavailable", "inventory timed out")):
            site.ok(site.call("gc"))
        self.assertEqual(len(site.docker.removed_by_id), 65)
        self.assertEqual(set(site.docker.removed_by_id), images)
        self.assertTrue(images.isdisjoint(site.docker.images))

    def test_gc_recovers_finished_grant_images_while_an_unrelated_grant_is_live(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        site.spawned = []
        active = site.grant(key="active")
        start = self.leave_recoverable_build_history()
        recovered, shared = ("sha256:" + digit * 64 for digit in "78")
        for image_id in (recovered, shared):
            self.add_orphaned_classic_step(image_id, start)
        write_job(site.root, "f" * 24, active["grant_id"], state="succeeded", kind="load", images=[{"id": shared}])
        site.clock.advance(600)

        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            blocked = site.ok(site.call("gc"))
        self.assertIsNotNone(site.docker.image_inspect(recovered))

        with mock.patch.object(imagedisk, "gc", side_effect=ProgonError("image_store_unavailable", "unavailable")):
            recovered_pass = site.ok(site.call("gc"))
        self.assertIsNone(site.docker.image_inspect(recovered))
        self.assertIsNotNone(site.docker.image_inspect(shared))
        self.assertEqual(blocked["legacy_recovery"]["skipped"], "builds_busy")
        self.assertEqual(recovered_pass["owned_images"]["skipped"], "live_grants")
        self.assertEqual(recovered_pass["legacy_recovery"], {"eligible": 1, "removed": 1, "protected": 1})

        recent = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(recent["skipped"], "recent")
        persisted = site.root / "state" / "grant-image-recovery-report.json"
        self.assertEqual(json.loads(persisted.read_text()), recent)
        preview = site.ok(site.call("gc", "--dry-run"))
        self.assertEqual(preview["legacy_recovery"]["skipped"], "recent")

    def test_first_gc_preview_has_an_inventory_without_a_recovery_report(self):
        site = Site(self)
        imagestore.bind(config.load(site.root), site.docker)
        report_path = site.root / "state" / "grant-image-recovery-report.json"

        preview = site.ok(site.call("gc", "--dry-run"))
        self.assertEqual(preview["legacy_inventory_candidates"], 0)
        self.assertNotIn("legacy_recovery", preview)
        self.assertFalse(report_path.exists())

        expected = {"eligible": 0, "removed": 0, "skipped": "no_candidates"}
        self.assertEqual(site.ok(site.call("gc"))["legacy_recovery"], expected)
        self.assertEqual(site.ok(site.call("gc", "--dry-run"))["legacy_recovery"], expected)

    def test_gc_distinguishes_an_unavailable_recovery_store_from_an_exhausted_budget(self):
        site = self.site
        docker = site.docker
        imagestore.bind(config.load(site.root), docker)
        start = self.leave_recoverable_build_history()
        first, next_image = ("sha256:" + digit * 64 for digit in "78")
        for image_id in (first, next_image):
            self.add_orphaned_classic_step(image_id, start)
        recovery_lock = site.root / "state" / "grant-image-recovery.lock"

        with failing_open(lambda path: path == str(recovery_lock), error=errno.EIO):
            unavailable = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(unavailable, {"eligible": 0, "removed": 0, "error": "image_recovery_unavailable"})
        self.assertEqual(docker.removed_by_id, [])

        remove = docker.remove_image

        def remove_then_yield(image_id):
            removed = remove(image_id)
            site.clock.advance(buildcache.GC_SECONDS)
            return removed

        with mock.patch.object(docker, "remove_image", side_effect=remove_then_yield):
            partial = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(partial, {"eligible": 1, "removed": 1, "skipped": "budget"})
        self.assertIsNone(docker.image_inspect(first))
        self.assertIsNotNone(docker.image_inspect(next_image))

        resumed = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(resumed, {"eligible": 1, "removed": 1})
        self.assertIsNone(docker.image_inspect(next_image))

    def test_legacy_recovery_waits_for_a_bounded_terminal_peer_tag_lookup(self):
        site = self.site
        docker = site.docker
        imagestore.bind(config.load(site.root), docker)
        start = self.leave_recoverable_build_history()
        image_id = "sha256:" + "8" * 64
        self.add_orphaned_classic_step(image_id, start)
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        terminal = peer.grant()
        peer_id = terminal["grant_id"]
        peer_tag = "pg-%s/load:1" % peer_id[:12]
        write_job(peer.root, "a" * 24, peer_id, state="succeeded", kind="load", images=[{"id": image_id}])
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            peer.ok(peer.call("release", *peer.cred(terminal)))
            queued = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(queued["skipped"], "builds_busy")
        record = peer.stored(terminal)
        record["images_left"] = {"tags": [peer_tag], "images": {}}
        store.write_grant(peer.root, record)
        docker.images[peer_tag] = docker.images[image_id]
        inspect = docker.image_inspect

        def delayed_tag(ref, stop=None):
            if ref == peer_tag:
                site.clock.advance(buildcache.GC_SECONDS)
                if stop is not None:
                    imagestore.check_stop(stop)
                site.clock.advance(1)
            return inspect(ref, stop=stop)

        started = site.clock.now
        with mock.patch.object(docker, "image_inspect", side_effect=delayed_tag):
            bounded = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(site.clock.now - started, buildcache.GC_SECONDS)
        self.assertEqual(bounded, {"eligible": 0, "removed": 0, "skipped": "budget"})
        self.assertIsNotNone(inspect(image_id))

        def completed_tag(ref, stop=None):
            info = inspect(ref, stop=stop)
            if ref == peer_tag:
                docker.images.pop(peer_tag)
            return info

        with mock.patch.object(docker, "image_inspect", side_effect=completed_tag):
            protected = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(protected, {"eligible": 0, "removed": 0, "protected": 1, "skipped": "protected"})
        self.assertIsNone(inspect(peer_tag))
        self.assertIsNotNone(inspect(image_id))

        site.clock.advance(3600)
        self.assertEqual(site.ok(site.call("gc"))["legacy_recovery"], {"eligible": 1, "removed": 1})
        self.assertIsNone(inspect(image_id))

    def test_gc_reports_unavailable_image_history_and_retains_the_candidate_for_retry(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        recovered = "sha256:" + "8" * 64
        self.add_orphaned_classic_step(recovered, start)

        with mock.patch.object(site.docker, "image_creation_command",
                               side_effect=ProgonError("docker_unavailable", "image history unavailable")):
            unavailable = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(unavailable["error"], "docker_unavailable")
        self.assertEqual(unavailable["removed"], 0)
        self.assertIsNotNone(site.docker.image_inspect(recovered))

        retry = site.ok(site.call("gc"))["legacy_recovery"]
        self.assertEqual(retry["removed"], 1)
        self.assertIsNone(site.docker.image_inspect(recovered))

    def test_gc_discovers_new_orphans_while_an_unreadable_candidate_stays_queued(self):
        site = self.site
        docker = site.docker
        imagestore.bind(config.load(site.root), docker)
        start = self.leave_recoverable_build_history()
        unreadable, orphan = ("sha256:" + digit * 64 for digit in "89")
        self.add_orphaned_classic_step(unreadable, start)
        command = docker.image_creation_command
        failures = []

        def image_history(image_id):
            if image_id == unreadable:
                failures.append(image_id)
                raise ProgonError("docker_unavailable", "image history unavailable")
            return command(image_id)

        with mock.patch.object(docker, "image_creation_command", side_effect=image_history):
            first = site.ok(site.call("gc"))["legacy_recovery"]
            self.assertEqual(first["error"], "docker_unavailable")
            self.assertEqual(first["removed"], 0)
            self.add_orphaned_classic_step(orphan, start)

            site.clock.advance(3599)
            before_refresh = site.ok(site.call("gc"))["legacy_recovery"]
            self.assertEqual(before_refresh["error"], "docker_unavailable")
            self.assertIsNotNone(docker.image_inspect(orphan))

            site.clock.advance(1)
            after_refresh = site.ok(site.call("gc"))["legacy_recovery"]
            self.assertEqual(after_refresh["error"], "docker_unavailable")
            self.assertEqual(after_refresh["removed"], 1)
            self.assertIsNone(docker.image_inspect(orphan))
            self.assertIsNotNone(docker.image_inspect(unreadable))
            self.assertEqual(failures, [unreadable] * 3)

            site.clock.advance(3600)
            with mock.patch.object(docker, "dangling_image_summaries",
                                   side_effect=ProgonError("docker_error", "image inventory unavailable")):
                self.assertEqual(site.ok(site.call("gc"))["legacy_recovery"]["error"], "docker_error")
                self.assertEqual(site.ok(site.call("gc"))["legacy_recovery"]["error"], "docker_unavailable")
            self.assertEqual(failures, [unreadable] * 4)
            self.assertIsNotNone(docker.image_inspect(unreadable))

    def test_gc_waits_an_hour_before_scanning_again_after_an_empty_or_finished_recovery(self):
        site = self.site
        imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        recovered = "sha256:" + "8" * 64

        with mock.patch.object(site.docker, "dangling_image_summaries",
                               wraps=site.docker.dangling_image_summaries) as inventory:
            site.ok(site.call("gc"))
            self.assertEqual(inventory.call_count, 1)
            self.add_orphaned_classic_step(recovered, start)
            site.ok(site.call("gc"))
            site.clock.advance(3599)
            site.ok(site.call("gc"))
            self.assertEqual(inventory.call_count, 1)
            self.assertIn(recovered, site.docker.images)

            site.clock.advance(1)
            site.ok(site.call("gc"))
            self.assertEqual(inventory.call_count, 2)
            self.assertNotIn(recovered, site.docker.images)
            site.ok(site.call("gc"))
            site.clock.advance(3599)
            site.ok(site.call("gc"))
            self.assertEqual(inventory.call_count, 2)

            site.clock.advance(1)
            site.ok(site.call("gc"))
            self.assertEqual(inventory.call_count, 3)

    def test_gc_rebuilds_invalid_recovery_queues_from_docker_and_retained_history(self):
        site = self.site
        bound = imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        cursor = store.state_dir(site.root) / "grant-image-recovery.json"
        after_build = "sha256:" + "7" * 64
        self.add_orphaned_classic_step(after_build, start + 5)
        invalid_queue = {"daemon": bound.daemon_id, "images": [
            [after_build, self.gid, "alice"], ["malformed", self.gid, "alice"],
        ]}

        for data, digit in (("{", "8"), (json.dumps(invalid_queue), "9")):
            with self.subTest(digit=digit):
                image_id = "sha256:" + digit * 64
                self.add_orphaned_classic_step(image_id, start)
                cursor.write_text(data)
                site.ok(site.call("gc"))
                self.assertNotIn(image_id, site.docker.images)
                self.assertIn(after_build, site.docker.images)

    def test_gc_rescans_when_a_pending_recovery_belongs_to_the_old_daemon(self):
        site = self.site
        old = imagestore.bind(config.load(site.root), site.docker)
        start = self.leave_recoverable_build_history()
        formerly_listed, newly_listed = ("sha256:" + digit * 64 for digit in "89")
        self.add_orphaned_classic_step(formerly_listed, start)
        with imagestore.hold(old.path / "builds.lock", shared=True):
            site.ok(site.call("gc"))
        self.assertIn(formerly_listed, site.docker.images)
        original_daemon = site.docker

        replacement = Site(self)
        site.docker = replacement.docker
        site.docker.info["ID"] = "daemon-" + "a" * 12
        (site.root / "server.toml").write_text(replacement.toml)
        imagestore.bind(config.load(site.root), site.docker)
        self.add_orphaned_classic_step(newly_listed, start)

        site.ok(site.call("gc"))
        self.assertEqual(site.docker.removed_by_id, [newly_listed])
        self.assertNotIn(newly_listed, site.docker.images)
        self.assertIn(formerly_listed, original_daemon.images)

    def test_gc_rechecks_grant_state_before_removing_a_queued_recovery_image(self):
        site = self.site
        bound = imagestore.bind(config.load(site.root), site.docker)
        live = site.stored(self.grant)
        start = self.leave_recoverable_build_history()
        image_id = "sha256:" + "8" * 64
        self.add_orphaned_classic_step(image_id, start)

        with imagestore.hold(bound.path / "builds.lock", shared=True):
            site.ok(site.call("gc"))
        self.assertIn(image_id, site.docker.images)

        store.write_grant(site.root, live)
        store.open_path(site.root, self.gid).touch()
        with mock.patch.object(site.docker, "dangling_image_summaries",
                               wraps=site.docker.dangling_image_summaries) as inventory:
            site.ok(site.call("gc"))
            inventory.assert_not_called()
        self.assertIn(image_id, site.docker.images)
        self.assertEqual(site.docker.removed_by_id, [])

        store.delete_grant(site.root, self.gid)
        site.clock.advance(3600)
        site.ok(site.call("gc"))
        self.assertNotIn(image_id, site.docker.images)

    def test_a_step_of_another_grants_build_that_names_this_grant_stays_the_roots_cache(self):
        # its Dockerfile labelled it through a variable; the listing by label names it with the grant's own
        final, grant_step, _ = self.grant_build()
        forged = {"Id": "sha256:" + "8" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        self.site.docker.images[forged["Id"]] = forged
        now = self.site.clock.now
        buildcache.write(self.site.root, {forged["Id"]: {"parent": None, "created_at": now, "used_at": now}})
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertIn(forged["Id"], self.site.docker.images)
        self.assertEqual(self.site.docker.removed_by_id, [grant_step])

    def test_a_cached_step_under_an_untagged_image_the_listing_names_stays(self):
        cached, head = "sha256:" + "8" * 64, "sha256:" + "9" * 64
        for image_id, parent in ((cached, None), (head, cached)):
            self.site.docker.images[image_id] = {"Id": image_id, "Parent": parent,
                                                 "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        now = self.site.clock.now
        buildcache.write(self.site.root, {cached: {"parent": None, "created_at": now, "used_at": now}})
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=None)
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(self.site.docker.removed_by_id, [head])

    def test_a_step_of_another_build_that_names_this_grant_stays_also_when_the_grants_build_reused_it(self):
        final, grant_step, _ = self.grant_build()
        forged = "sha256:" + "8" * 64
        self.site.docker.images[forged] = {"Id": forged, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        now = self.site.clock.now
        buildcache.write(self.site.root, {forged: {"parent": None, "created_at": now, "used_at": now}})
        self.built("a" * 24, final, grant_step, forged)
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertIn(forged, self.site.docker.images)
        self.assertEqual(self.site.docker.removed_by_id, [grant_step])

    def test_deferred_discovery_keeps_parents_of_images_that_stay(self):
        for hold in ("unlabelled", "other_owner", "cache"):
            with self.subTest(hold=hold):
                self.setUp()
                site = self.site
                parent, child = ("sha256:" + digit * 64 for digit in "89")
                child_labels = {"unlabelled": {}, "other_owner": {**self.labels, "progon.owner": "bob"},
                                "cache": self.labels}[hold]
                site.docker.images[parent] = {"Id": parent, "Config": {"Labels": dict(self.labels)}}
                site.docker.images[child] = {"Id": child, "Parent": parent,
                                             "Config": {"Labels": child_labels}}
                site.docker.parent_with_child_refused = False
                entries = {}
                if hold == "cache":
                    now = site.clock.now
                    entries[child] = {"parent": parent, "created_at": now, "used_at": now}
                    buildcache.write(site.root, entries)
                write_job(site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=child,
                          grant_steps=[child, parent], grant_steps_complete=False)
                with imagestore.hold(site.image_store / "builds.lock", shared=True):
                    site.ok(site.call("release", *self.cred))

                site.ok(site.call("gc"))

                self.assertIn(parent, site.docker.images)
                self.assertIn(child, site.docker.images)
                self.assertEqual(buildcache.read(site.root), entries)

    def test_only_the_head_of_an_unrecorded_chain_is_removed(self):
        # A step with children needs independent evidence of ownership.
        final, grant_step, run_step = self.grant_build()
        side_step = {"Id": "sha256:" + "8" * 64, "Parent": run_step,
                     "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        side_head = {"Id": "sha256:" + "9" * 64, "Parent": side_step["Id"],
                     "Config": {"Env": [], "Labels": dict(self.labels)}}
        for found in (side_step, side_head):
            self.site.docker.images[found["Id"]] = found
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertEqual(ids & {final, grant_step, side_step["Id"], side_head["Id"]}, {side_step["Id"]})
        self.assertIn(run_step, ids)

    def test_gc_follows_newly_dangling_legacy_heads_without_reclaiming_shared_parents(self):
        for hold in (None, "other-child", "peer", "deferred", "other-pending"):
            with self.subTest(hold=hold):
                self.setUp()
                docker = self.site.docker
                docker.parent_with_child_refused = False
                base, middle, head = ("sha256:" + digit * 64 for digit in "678")
                for image_id, parent in ((base, None), (middle, base), (head, middle)):
                    docker.images[image_id] = {"Id": image_id, "Parent": parent,
                                               "Config": {"Labels": dict(self.labels)}}
                if hold == "other-child":
                    docker.images["team/retained:1"] = {"Id": "sha256:" + "9" * 64, "Parent": base, "Config": {}}
                if hold == "peer":
                    peer = Site(self, toml=self.site.toml)
                    peer.docker = docker
                    peer.ok(peer.call("gc"))
                    buildcache.write(peer.root, {base: {"parent": None, "used_at": peer.clock.now}})
                pending = "sha256:" + "4" * 64
                if hold == "other-pending":
                    docker.images[pending] = {"Id": pending, "Config": {"Labels": dict(self.labels)}}
                    docker.images_in_use.add(pending)
                    self.built("b" * 24, pending)
                write_job(self.site.root, "a" * 24, self.gid, state="failed", kind="build")
                fence = (imagestore.hold(self.site.image_store / "builds.lock", shared=True)
                         if hold == "deferred" else contextlib.nullcontext())
                with fence:
                    self.site.ok(self.site.call("release", *self.cred))

                if hold == "other-pending":
                    self.site.ok(self.site.call("gc"))
                    self.assertIsNotNone(docker.image_inspect(pending))
                    docker.images_in_use.discard(pending)
                for _ in range(7):
                    self.site.ok(self.site.call("gc"))
                self.assertIsNone(docker.image_inspect(head))
                self.assertIsNone(docker.image_inspect(middle))
                self.assertEqual(docker.image_inspect(base) is not None, hold in ("other-child", "peer"))
                self.assertIsNone(docker.image_inspect(pending))
                self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_legacy_followup_retries_at_the_boundary_and_only_adds_eligible_parents(self):
        site = self.site
        docker = site.docker
        head, parent, pending, held, cached = ("sha256:" + digit * 64 for digit in "12345")
        pending_parent, held_parent, cached_parent, unrelated = ("sha256:" + digit * 64 for digit in "6789")
        site.ok(site.call("release", *self.cred))
        for image_id in (parent, pending_parent, held_parent, cached_parent, unrelated):
            docker.images[image_id] = {"Id": image_id, "Config": {"Labels": dict(self.labels)}}
        buildcache.write(site.root, {cached: {"parent": None, "used_at": site.clock.now}})
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": [], "images": {pending: None}, "peer_wait": {held: None},
            "legacy_heads": {head: parent, pending: pending_parent, held: held_parent, cached: cached_parent},
            "retry": {"adopt_after": held},
        }
        store.write_grant(site.root, record)

        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            with mock.patch.object(docker, "dangling_image_summaries",
                                   side_effect=ProgonError("docker_unavailable", "inventory unavailable")):
                site.ok(site.call("gc"))
            after_failure = site.stored(self.grant)["images_left"]
            self.assertEqual(after_failure["legacy_retry_at"], site.clock.now + 300)
            self.assertNotIn("discovery", after_failure)

            site.clock.advance(299)
            site.ok(site.call("gc"))
            early = site.stored(self.grant)["images_left"]
            self.assertNotIn("discovery", early)
            self.assertIn("retry", early)

            site.clock.advance(1)
            site.ok(site.call("gc"))
            refreshed = site.stored(self.grant)["images_left"]
            self.assertEqual(set(refreshed["discovery"]["candidates"]), {pending, parent})
            self.assertEqual(refreshed["discovery"]["legacy"], [parent])
            self.assertNotIn("retry", refreshed)
            self.assertNotIn("legacy_retry_at", refreshed)
            remaining = {pending: pending_parent, held: held_parent, cached: cached_parent}
            self.assertEqual(refreshed["legacy_heads"], remaining)

            site.clock.advance(1)
            site.ok(site.call("gc"))
            self.assertEqual(site.stored(self.grant)["images_left"]["legacy_heads"], remaining)

        site.ok(site.call("gc"))
        self.assertIsNone(docker.image_inspect(parent))
        self.assertIsNotNone(docker.image_inspect(unrelated))

    def test_legacy_cleanup_leaves_images_recorded_by_another_root(self):
        imagestore.bind(config.load(self.site.root), self.site.docker)
        final, grant_step, _ = self.grant_build()
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        with imagestore.hold(self.site.image_store / "ledger.lock", shared=False):
            imagestore.register_root(self.site.image_store, peer.root)
            self.assertNotIn(peer.root, imagestore.registered_roots(self.site.image_store))
        self.assertEqual(peer.call("gc")[0], 0)
        with tempfile.TemporaryDirectory() as removed:
            (Path(removed) / "server.toml").write_text(self.site.toml)
            self.assertEqual(peer.call("gc", "--root", removed)[0], 0)
        cached, recorded, head = ("sha256:" + digit * 64 for digit in "456")
        for image in (cached, recorded, head):
            self.site.docker.images[image] = {"Id": image, "Config": {"Labels": dict(self.labels)}}
        buildcache.write(peer.root, {cached: {"parent": None, "used_at": peer.clock.now}})
        write_job(peer.root, "b" * 24, "f" * 32, state="succeeded", kind="build", grant_steps=[recorded])
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(set(self.site.docker.removed_by_id), {grant_step, head})
        self.assertIn(cached, self.site.docker.images)
        self.assertIn(recorded, self.site.docker.images)

    def test_legacy_cleanup_leaves_label_only_images_when_peer_ownership_is_unreadable(self):
        for name in ("build-cache.json", "preparations/" + "b" * 24 + ".json"):
            with self.subTest(record=name):
                site = Site(self)
                grant = site.grant()
                gid = grant["grant_id"]
                peer = Site(self, toml=site.toml)
                peer.docker = site.docker
                self.assertEqual(peer.call("gc")[0], 0)
                record = peer.root / "state" / name
                record.parent.mkdir(exist_ok=True)
                record.write_text("[]")
                image_id = "sha256:" + "6" * 64
                site.docker.images[image_id] = {"Id": image_id, "Config": {"Labels": {"progon.grant": gid}}}
                write_job(site.root, "a" * 24, gid, state="succeeded", kind="build", image_id=None)
                code, document, _ = site.call("release", *site.cred(grant))
                self.assertEqual((code, document["state"]), (0, "released"))
                self.assertIn(image_id, site.docker.images)

    def test_gc_resumes_legacy_cleanup_when_peer_ownership_becomes_readable(self):
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        self.assertEqual(peer.call("gc")[0], 0)
        record = peer.root / "state" / "build-cache.json"
        record.write_text("[]")
        unclaimed, shared = ("sha256:" + digit * 64 for digit in "67")
        for image_id in (unclaimed, shared):
            self.site.docker.images[image_id] = {"Id": image_id, "Config": {"Labels": dict(self.labels)}}
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=None)

        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertIn(unclaimed, self.site.docker.images)
        self.assertIn(shared, self.site.docker.images)

        buildcache.write(peer.root, {shared: {"parent": None, "used_at": peer.clock.now}})
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertNotIn(unclaimed, self.site.docker.images)
        self.assertIn(shared, self.site.docker.images)
        self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_release_defers_label_only_cleanup_when_binding_cannot_be_checked(self):
        for failure in ("daemon", "filesystem"):
            with self.subTest(failure=failure):
                site = Site(self)
                grant = site.grant()
                gid = grant["grant_id"]
                imagestore.bind(config.load(site.root), site.docker)
                peer = Site(self, toml=site.toml)
                peer.docker = site.docker
                peer.ok(peer.call("gc"))
                unclaimed, shared = ("sha256:" + digit * 64 for digit in "67")
                for image_id in (unclaimed, shared):
                    site.docker.images[image_id] = {"Id": image_id, "Config": {"Labels": {"progon.grant": gid}}}
                write_job(site.root, "a" * 24, gid, state="succeeded", kind="build", image_id=None)
                buildcache.write(peer.root, {shared: {"parent": None, "used_at": peer.clock.now}})

                if failure == "daemon":
                    offline = mock.patch.object(site.docker, "inspect_volume",
                                                side_effect=ProgonError("docker_unavailable", "daemon query failed"))
                else:
                    anchor = str(site.image_store / "anchor.json")
                    offline = failing_open(lambda path: path == anchor, error=errno.EIO)
                with offline:
                    site.ok(site.call("release", *site.cred(grant)))
                self.assertIn(unclaimed, site.docker.images)
                self.assertIn(shared, site.docker.images)
                site.ok(site.call("gc"))
                self.assertNotIn(unclaimed, site.docker.images)
                self.assertIn(shared, site.docker.images)

    def test_incomplete_ownership_leaves_a_peer_image_even_when_there_are_no_dangling_heads(self):
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        self.assertEqual(peer.call("gc")[0], 0)
        base, child = ("sha256:" + digit * 64 for digit in "67")
        self.site.docker.images[base] = {"Id": base, "Config": {"Labels": dict(self.labels)}}
        self.site.docker.images[child] = {"Id": child, "Parent": base, "Config": {}}
        self.site.docker.parent_with_child_refused = False
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=base,
                  grant_steps=[base], grant_steps_complete=False)
        write_job(peer.root, "b" * 24, "f" * 32, state="succeeded", kind="build", grant_steps=[base])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertIn(base, self.site.docker.images)

    def test_gc_respects_peer_ownership_published_after_an_incomplete_release(self):
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        self.assertEqual(peer.call("gc")[0], 0)
        final, step, _ = self.grant_build()
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        dangling = "sha256:" + "8" * 64
        unclaimed = "sha256:" + "9" * 64
        for image_id in (dangling, unclaimed):
            self.site.docker.images[image_id] = {"Id": image_id, "Config": {"Labels": dict(self.labels)}}
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)

        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.assertEqual(self.site.call("release", *self.cred)[0], 0)
            buildcache.write(peer.root, {dangling: {"parent": None, "used_at": peer.clock.now}})
            write_job(peer.root, "b" * 24, "f" * 32, state="succeeded", kind="build", grant_steps=[final])

        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertIn(tag, self.site.docker.images)
        self.assertIn(step, self.site.docker.images)
        self.assertIn(dangling, self.site.docker.images)
        # When the peer no longer owns the tagged result, the grant can finish its cleanup. The
        # separately recorded dangling step remains in the peer's cache alone.
        write_job(peer.root, "b" * 24, "f" * 32, state="succeeded", kind="build", grant_steps=[])
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertNotIn(tag, self.site.docker.images)
        self.assertNotIn(unclaimed, self.site.docker.images)
        self.assertIn(dangling, self.site.docker.images)
        self.assertNotIn(dangling, buildcache.read(self.site.root))

    def test_a_later_active_peer_job_protects_its_image_after_irrelevant_and_historical_jobs(self):
        final, step, _ = self.grant_build()
        docker = self.site.docker
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        peer = Site(self, toml=self.site.toml)
        peer.docker = docker
        historical, active = peer.grant(key="history"), peer.grant(key="active")
        peer.ok(peer.call("release", *peer.cred(historical)))
        cached_id, historical_id = ("sha256:" + digit * 64 for digit in "67")
        docker.images[historical_id] = {"Id": historical_id, "Config": {"Labels": dict(self.labels)}}
        buildcache.write(peer.root, {cached_id: {"parent": None, "used_at": peer.clock.now}})
        active_id = active["grant_id"]
        write_job(peer.root, "a" * 24, active_id, state="failed", kind="build")
        write_job(peer.root, "b" * 24, active_id, state="succeeded", kind="load", images=[{"id": cached_id}])
        write_job(peer.root, "c" * 24, historical["grant_id"], state="succeeded", kind="load",
                  images=[{"id": historical_id}])
        write_job(peer.root, "d" * 24, active_id, state="succeeded", kind="load", images=[{"id": final}])

        self.site.ok(self.site.call("release", *self.cred))
        self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(historical_id))
        self.assertIsNotNone(docker.image_inspect(tag))
        self.assertIsNotNone(docker.image_inspect(step))

        peer.ok(peer.call("release", *peer.cred(active)))
        for _ in range(2):
            self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(tag))
        self.assertIsNone(docker.image_inspect(step))

    def test_gc_rechecks_peer_ownership_for_a_deferred_record_from_before_the_incomplete_marker(self):
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        peer.ok(peer.call("gc"))
        peer_grant = peer.grant()
        final, step, base = self.grant_build()
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        self.built("a" * 24, final, step)
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.site.ok(self.site.call("release", *self.cred))
        record = self.site.stored(self.grant)
        record["images_left"] = {"tags": [tag], "images": {step: base}}
        store.write_grant(self.site.root, record)
        write_job(peer.root, "b" * 24, peer_grant["grant_id"], state="succeeded", kind="build", grant_steps=[final])

        self.site.ok(self.site.call("gc"))

        self.assertIn(tag, self.site.docker.images)
        self.assertIn(step, self.site.docker.images)

    def test_gc_distinguishes_terminal_peer_work_from_passive_or_malformed_state(self):
        for source in ("discovery", "image", "tag", "passive", "bad_candidates",
                       "bad_images", "bad_wait", "bad_tag", "bad_id"):
            with self.subTest(source=source):
                self.setUp()
                site = self.site
                docker = site.docker
                independent_grant = site.grant(key="independent")
                independent_id = independent_grant["grant_id"]
                peer = Site(self, toml=site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                image_id = "sha256:" + "1" * 64
                local_tag = "pg-%s/load:1" % self.gid[:12]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                independent = "pg-%s/load:1" % independent_id[:12]
                docker.images[local_tag] = {"Id": image_id, "Config": {}}
                docker.images[independent] = {"Id": "sha256:" + "2" * 64, "Config": {}}
                if source == "tag":
                    docker.images[peer_tag] = docker.images[local_tag]
                write_job(peer.root, "a" * 24, peer_id, state="succeeded", kind="load", images=[{"id": image_id}])
                with imagestore.hold(site.image_store / "builds.lock", shared=True):
                    site.ok(site.call("release", *self.cred))
                    site.ok(site.call("release", *site.cred(independent_grant)))
                    peer.ok(peer.call("release", *peer.cred(offer)))
                record = site.stored(self.grant)
                record["images_left"] = {"tags": [local_tag], "images": {}}
                store.write_grant(site.root, record)
                terminal = peer.stored(offer)
                terminal["images_left"] = {
                    "discovery": {"discovery": {"candidates": [image_id]}},
                    "image": {"images": {image_id: None}},
                    "tag": {"tags": [peer_tag]},
                    "passive": {"peer_wait": {image_id: None}},
                    "bad_candidates": {"discovery": {"candidates": None}},
                    "bad_images": {"images": []},
                    "bad_wait": {"peer_wait": [image_id]},
                    "bad_tag": {"tags": [None]},
                    "bad_id": {"tags": [peer_tag]},
                }[source]
                store.write_grant(peer.root, terminal)
                inspect = docker.image_inspect

                def peer_tag_disappears(ref, stop=None):
                    if ref == peer_tag and source == "bad_id":
                        return {"Id": "not-an-image-id"}
                    info = inspect(ref, stop=stop)
                    if ref == peer_tag:
                        docker.images.pop(peer_tag, None)
                    return info

                with mock.patch.object(docker, "image_inspect", side_effect=peer_tag_disappears):
                    site.ok(site.call("gc"))

                self.assertIsNone(inspect(independent))
                self.assertEqual(inspect(local_tag) is not None, source != "passive")
                terminal.pop("images_left")
                store.write_grant(peer.root, terminal)
                site.ok(site.call("gc"))
                self.assertIsNone(inspect(local_tag))

    def test_slow_terminal_peer_tag_inspect_defers_before_inspecting_another_tag(self):
        for deferred, malformed in ((False, False), (True, False), (True, True)):
            with self.subTest(deferred=deferred, malformed=malformed):
                self.setUp()
                final, step, _ = self.grant_build()
                docker = self.site.docker
                local_tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
                write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                first, second = ("pg-%s/load:%s" % (peer_id[:12], n) for n in (1, 2))
                docker.images[first] = docker.images[local_tag]
                other = "sha256:" + "8" * 64
                docker.images[second] = {"Id": other, "Config": {}}
                write_job(peer.root, "a" * 24, peer_id, state="succeeded", kind="load",
                          images=[{"id": final}, {"id": other}])
                with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
                    if deferred:
                        self.site.ok(self.site.call("release", *self.cred))
                    peer.ok(peer.call("release", *peer.cred(offer)))

                inspect, inspected = docker.image_inspect, []

                def sometimes_slow(ref, stop=None):
                    if ref in (first, second):
                        inspected.append(ref)
                    if ref == first:
                        if malformed:
                            return {"Id": None}
                        self.site.clock.advance(buildcache.GC_SECONDS)
                        if stop is not None:
                            imagestore.check_stop(stop)
                        self.site.clock.advance(1)
                    return inspect(ref, stop=stop)

                started = self.site.clock.now
                with mock.patch.object(docker, "image_inspect", side_effect=sometimes_slow):
                    if deferred:
                        report = self.site.ok(self.site.call("gc"))
                        self.assertEqual(report["build_cache"].get("inspect_budget_deferred", 0), int(not malformed))
                    else:
                        self.site.ok(self.site.call("release", *self.cred))
                self.assertEqual(self.site.clock.now - started, 0 if malformed else buildcache.GC_SECONDS)
                self.assertEqual(inspected, [first])
                self.assertIsNotNone(docker.image_inspect(local_tag))
                self.assertIsNotNone(docker.image_inspect(step))

    def test_sparse_legacy_retry_remembers_ancestors_after_untagging_a_peer_image(self):
        tags, step = self.stacked_builds()
        docker = self.site.docker
        base = docker.images[tags[0]]["Id"]
        child = docker.images[tags[1]]
        peer = Site(self, toml=self.site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_id = offer["grant_id"]
        peer_tag = "pg-%s/load:1" % peer_id[:12]
        docker.images[peer_tag] = child
        write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=[{"id": child["Id"]}])
        with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
            self.site.ok(self.site.call("release", *self.cred))
        record = self.site.stored(self.grant)
        record["images_left"] = {"tags": tags, "images": {step: base}}
        store.write_grant(self.site.root, record)

        untag = docker.untag_image

        def slow_untag(tag):
            result = untag(tag)
            self.site.clock.advance(buildcache.GC_SECONDS)
            return result

        with mock.patch.object(docker, "untag_image", side_effect=slow_untag):
            self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(tags[1]))
        for _ in range(2):
            self.site.ok(self.site.call("gc"))
            for ref in (peer_tag, tags[0], step):
                self.assertIsNotNone(docker.image_inspect(ref), ref)

        peer.ok(peer.call("release", *peer.cred(offer)))
        for _ in range(2):
            self.site.ok(self.site.call("gc"))
        for ref in (peer_tag, tags[0], step):
            self.assertIsNone(docker.image_inspect(ref), ref)

    def test_release_removes_only_its_tag_when_a_peer_reference_keeps_the_image(self):
        for peer_first, hold in ((False, None), (True, None), (True, "cleanup"), (True, "images"), (True, "cache")):
            with self.subTest(peer_first=peer_first, hold=hold):
                self.setUp()
                peer = Site(self, toml=self.site.toml)
                peer.docker = self.site.docker
                peer.ok(peer.call("gc"))
                peer_grant = peer.grant()
                peer_id = peer_grant["grant_id"]
                local_tag = "pg-%s/load:%s-1" % (self.gid[:12], "a" * 24)
                peer_tag = "pg-%s/load:%s-1" % (peer_id[:12], "b" * 24)
                image_id = "sha256:" + "6" * 64
                image = {"Id": image_id, "Config": {}}
                self.site.docker.images[local_tag] = self.site.docker.images[peer_tag] = image
                write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=None)
                write_job(peer.root, "b" * 24, peer_id, state="succeeded", kind="load", images=[{"id": image_id}])

                if peer_first:
                    peer.ok(peer.call("release", *peer.cred(peer_grant)))
                    self.assertNotIn(peer_tag, self.site.docker.images)
                    self.assertIn(local_tag, self.site.docker.images)
                    if hold == "cache":
                        buildcache.write(peer.root, {image_id: {"parent": None, "used_at": peer.clock.now}})
                    elif hold:
                        peer_record = peer.stored(peer_grant)
                        if hold == "cleanup":
                            peer_record["cleanup_pending"] = True
                        else:
                            peer_record["images_left"] = {"tags": [], "images": {image_id: None}}
                        store.write_grant(peer.root, peer_record)

                self.site.ok(self.site.call("release", *self.cred))
                if not peer_first:
                    self.assertNotIn(local_tag, self.site.docker.images)
                    self.assertIn(peer_tag, self.site.docker.images)
                    peer.ok(peer.call("release", *peer.cred(peer_grant)))

                self.site.ok(self.site.call("gc"))
                self.assertEqual(local_tag in self.site.docker.images, hold is not None)
                self.assertEqual(self.site.docker.image_inspect(image_id) is not None, hold is not None)

    def test_gc_retries_the_last_tag_of_a_peer_image_until_another_reference_appears(self):
        peer = Site(self, toml=self.site.toml)
        peer.docker = self.site.docker
        self.assertEqual(peer.call("gc")[0], 0)
        final, step, _ = self.grant_build()
        tag = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        write_job(self.site.root, "a" * 24, self.gid, state="succeeded", kind="build", image_id=final)
        write_job(peer.root, "b" * 24, "f" * 32, state="succeeded", kind="build", grant_steps=[final])

        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertIn(tag, self.site.docker.images)

        self.site.docker.images["team/retained:1"] = self.site.docker.images[tag]
        self.assertEqual(self.site.call("gc")[0], 0)
        self.assertNotIn(tag, self.site.docker.images)
        self.assertIn("team/retained:1", self.site.docker.images)
        self.assertIn(step, self.site.docker.images)

    def test_release_removes_an_independent_tag_while_a_peer_needs_the_only_tag_of_its_image(self):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        child_id = docker.images[tags[1]]["Id"]
        write_job(site.root, "b" * 24, self.gid, state="succeeded", kind="build", image_id=child_id, seq=2)
        independent_tag = "pg-%s/load:1" % self.gid[:12]
        docker.images[independent_tag] = {"Id": "sha256:" + "4" * 64, "Config": {}}
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        write_job(peer.root, "a" * 24, offer["grant_id"], state="succeeded", kind="load", images=[{"id": child_id}])

        site.ok(site.call("release", *self.cred))

        self.assertIsNone(docker.image_inspect(independent_tag))
        for ref in (*tags, step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

    def test_gc_recovers_ancestors_after_a_peer_stops_holding_a_stacked_image(self):
        for defer_release, external_name, tagged_ancestor in (
                (False, False, True), (True, False, True), (True, True, True), (True, False, False)):
            with self.subTest(defer_release=defer_release, external_name=external_name,
                              tagged_ancestor=tagged_ancestor):
                self.setUp()
                tags, step = self.stacked_builds()
                lower = tags[0]
                if not tagged_ancestor:
                    parent = self.site.docker.images.pop(lower)
                    lower = parent["Id"]
                    self.site.docker.images[lower] = parent
                child = self.site.docker.images[tags[1]]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build",
                          image_id=child["Id"], grant_steps=[step], grant_steps_complete=False)
                peer = Site(self, toml=self.site.toml)
                peer.docker = self.site.docker
                peer_grant = peer.grant()
                peer_id = peer_grant["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                peer.docker.images[peer_tag] = child
                if external_name:
                    peer.docker.images["team/retained:1"] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load",
                          images=[{"id": child["Id"]}])

                fence = (imagestore.hold(self.site.image_store / "builds.lock", shared=True)
                         if defer_release else contextlib.nullcontext())
                with fence:
                    self.site.ok(self.site.call("release", *self.cred))
                self.site.ok(self.site.call("gc"))
                self.assertNotIn(tags[1], self.site.docker.images)
                self.assertIn(lower, self.site.docker.images)
                self.assertIn(step, self.site.docker.images)

                peer.ok(peer.call("release", *peer.cred(peer_grant)))
                for _ in range(2):  # the cache can come before the grant's adoption turn
                    self.site.ok(self.site.call("gc"))
                self.assertEqual(lower in self.site.docker.images, external_name)
                self.assertEqual(step in self.site.docker.images, external_name)
                self.assertEqual("team/retained:1" in self.site.docker.images, external_name)
                self.assertNotIn("images_left", self.site.stored(self.grant))

    def test_terminal_peer_grants_finish_stacked_cleanup_with_unrelated_work_pending(self):
        for peer_first in (False, True):
            with self.subTest(peer_first=peer_first):
                self.setUp()
                tags, step = self.stacked_builds()
                docker = self.site.docker
                child = docker.images[tags[1]]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build",
                          image_id=child["Id"], grant_steps=[step], grant_steps_complete=False)
                unrelated = "sha256:" + "4" * 64
                docker.images[unrelated] = {"Id": unrelated, "Config": {"Labels": dict(self.labels)}}
                docker.images_in_use.add(unrelated)
                self.built("d" * 24, unrelated, seq=3)

                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load",
                          images=[{"id": child["Id"]}])
                write_job(peer.root, "a" * 24, peer_id, state="failed", kind="build")

                sites = [(self.site, self.cred), (peer, peer.cred(offer))]
                if peer_first:
                    sites.reverse()
                for site, credentials in sites:
                    site.ok(site.call("release", *credentials))
                for _ in range(3):
                    for site, _ in sites:
                        site.ok(site.call("gc"))

                for ref in (*tags, peer_tag, step, child["Id"]):
                    self.assertIsNone(docker.image_inspect(ref), ref)
                self.assertIsNotNone(docker.image_inspect(unrelated))

    def test_terminal_peers_resume_tag_checks_and_reclaim_unrelated_images(self):
        site = self.site
        docker = site.docker
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        other = peer.grant()
        active = peer.grant(key="active")
        roots = ((site, self.grant), (peer, other))
        tags = {}
        for index, (root, offer) in enumerate(roots):
            gid = offer["grant_id"]
            tags[root] = []
            loaded = []
            for number in range(5):
                tag = "pg-%s/load:%s" % (gid[:12], number)
                image_id = "sha256:%064x" % (index * 10 + number + 1)
                docker.images[tag] = {"Id": image_id, "Config": {}}
                tags[root].append(tag)
                loaded.append({"id": image_id})
            write_job(root.root, "a" * 24, gid, state="succeeded", kind="load", images=loaded)
            write_job(root.root, "b" * 24, gid, state="failed", kind="build")
        live_tag, cache_tag = tags[site][-2:]
        live, cached = (docker.images[tag]["Id"] for tag in (live_tag, cache_tag))
        write_job(peer.root, "c" * 24, active["grant_id"], state="succeeded", kind="load", images=[{"id": live}])
        buildcache.write(peer.root, {cached: {"parent": None, "used_at": peer.clock.now}})

        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            for root, offer in roots:
                root.ok(root.call("release", *root.cred(offer)))

        inspect = docker.image_inspect

        def turn(root, peer_tags):
            def slow_peer_tag(ref, stop=None):
                info = inspect(ref, stop=stop)
                if ref in peer_tags:
                    root.clock.advance(0.75)
                return info

            def bounded_untag(tag):
                self.assertLess(root.clock.now - started, buildcache.GC_SECONDS)
                return untag(tag)

            started = root.clock.now
            with mock.patch.object(docker, "image_inspect", side_effect=slow_peer_tag), \
                    mock.patch.object(docker, "untag_image", side_effect=bounded_untag):
                return root.ok(root.call("gc"))

        untag = docker.untag_image
        docker.images.pop(tags[peer][2])
        self.assertEqual(turn(site, tags[peer])["build_cache"]["inspect_budget_deferred"], 1)
        self.assertEqual(turn(peer, tags[site])["build_cache"]["inspect_budget_deferred"], 1)
        missing, moved = tags[peer][:2]
        docker.images.pop(missing)
        docker.images[moved] = docker.images[live_tag]

        turn(site, tags[peer])
        self.assertIsNone(inspect(tags[site][0]))
        for _ in range(7):
            turn(site, tags[peer])
            turn(peer, tags[site])
        for tag in (*tags[site][:-2], *tags[peer]):
            self.assertIsNone(inspect(tag), tag)
        for tag, image_id in ((live_tag, live), (cache_tag, cached)):
            self.assertEqual(inspect(tag)["Id"], image_id)

    def test_gc_resumes_cleanup_when_the_peer_scan_leaves_too_little_time(self):
        for change in (None, "moved", "gone"):
            with self.subTest(change=change):
                self.setUp()
                site = self.site
                docker = site.docker
                peer = Site(self, toml=site.toml)
                peer.docker = docker
                terminal = peer.grant()
                active = peer.grant(key="active")
                local, held = ("pg-%s/load:%s" % (self.gid[:12], n) for n in (1, 2))
                peer_tag = "pg-%s/load:1" % terminal["grant_id"][:12]
                for tag, digit in zip((local, held, peer_tag), "123"):
                    docker.images[tag] = {"Id": "sha256:" + digit * 64, "Config": {}}
                if change == "gone":
                    docker.images[peer_tag] = docker.images[local]
                write_job(peer.root, "a" * 24, terminal["grant_id"], state="succeeded", kind="load",
                          images=[{"id": docker.images[tag]["Id"]} for tag in (peer_tag, local)])
                write_job(peer.root, "b" * 24, active["grant_id"], state="succeeded", kind="load",
                          images=[{"id": docker.images[held]["Id"]}])
                with imagestore.hold(site.image_store / "builds.lock", shared=True):
                    site.ok(site.call("release", *self.cred))
                    peer.ok(peer.call("release", *peer.cred(terminal)))
                peer_record = peer.stored(terminal)
                peer_record["images_left"] = {"tags": [peer_tag], "images": {}}
                store.write_grant(peer.root, peer_record)
                record = site.stored(self.grant)
                record["images_left"] = {"tags": [local, held], "images": {}}
                store.write_grant(site.root, record)

                inspect = docker.image_inspect

                def slow_inspect(ref, stop=None):
                    if ref == peer_tag:
                        site.clock.advance(buildcache.GC_SECONDS - 0.25)
                    elif ref == local:
                        site.clock.advance(0.5)
                    return inspect(ref, stop=stop)

                with mock.patch.object(docker, "image_inspect", side_effect=slow_inspect):
                    first = site.ok(site.call("gc"))
                    self.assertEqual(first["build_cache"]["inspect_budget_deferred"], 1)
                    local_image = inspect(local)
                    self.assertIsNotNone(local_image)
                    if change == "moved":
                        docker.images[peer_tag] = docker.images[local]
                    elif change == "gone":
                        docker.images.pop(peer_tag)
                    site.ok(site.call("gc"))
                    self.assertEqual(inspect(local) is not None, change is not None)

                if change is not None:
                    site.ok(site.call("gc"))
                self.assertIsNone(inspect(local))
                self.assertIsNotNone(inspect(held))
                if change == "moved":
                    self.assertEqual(inspect(peer_tag)["Id"], local_image["Id"])
                else:
                    self.assertEqual(inspect(peer_tag) is not None, change is None)

    def test_gc_resumes_peer_tag_checks_after_a_later_lookup_fails(self):
        site = self.site
        docker = site.docker
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_id = offer["grant_id"]
        local, independent = ("pg-%s/load:%s" % (self.gid[:12], n) for n in (1, 2))
        peer_tags = ["pg-%s/load:%s" % (peer_id[:12], n) for n in (1, 2)]
        for tag, digit in zip((local, independent, peer_tags[1]), "123"):
            docker.images[tag] = {"Id": "sha256:" + digit * 64, "Config": {}}
        docker.images[peer_tags[0]] = docker.images[local]
        write_job(site.root, "b" * 24, self.gid, state="failed", kind="build")
        write_job(peer.root, "a" * 24, peer_id, state="succeeded", kind="load",
                  images=[{"id": docker.images[tag]["Id"]} for tag in peer_tags])
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))
            peer.ok(peer.call("release", *peer.cred(offer)))

        inspect = docker.image_inspect
        readable = False

        def partial_peer_inspection(ref, stop=None):
            if ref == peer_tags[1] and not readable:
                raise ProgonError("docker_unavailable", "cannot inspect a pending peer tag")
            if ref in peer_tags:
                site.clock.advance(1.25)
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=partial_peer_inspection):
            site.ok(site.call("gc"))
            self.assertIsNotNone(inspect(independent))
            readable = True
            site.ok(site.call("gc"))

        self.assertIsNone(inspect(independent))
        self.assertIsNotNone(inspect(peer_tags[0]))
        self.assertIsNotNone(inspect(peer_tags[1]))

    def test_interrupted_discovery_rechecks_a_descendant_when_its_peer_hold_ends(self):
        for external_name in (False, True):
            with self.subTest(external_name=external_name):
                self.setUp()
                tags, step = self.stacked_builds()
                docker = self.site.docker
                child = docker.images[tags[1]]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build",
                          image_id=child["Id"], grant_steps=[step], grant_steps_complete=False, seq=2)
                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = child
                if external_name:
                    docker.images["team/retained:1"] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load",
                          images=[{"id": child["Id"]}])
                with imagestore.hold(self.site.image_store / "builds.lock", shared=True):
                    self.site.ok(self.site.call("release", *self.cred))

                inspect = docker.image_inspect

                def slow_descendant(ref, stop=None):
                    result = inspect(ref, stop=stop)
                    if ref == child["Id"]:
                        self.site.clock.advance(buildcache.GC_SECONDS)
                    return result

                with mock.patch.object(docker, "image_inspect", side_effect=slow_descendant):
                    self.site.ok(self.site.call("gc"))
                self.assertIsNotNone(docker.image_inspect(tags[1]))
                self.assertIsNotNone(docker.image_inspect(step))

                peer.ok(peer.call("release", *peer.cred(offer)))
                for _ in range(2):
                    self.site.ok(self.site.call("gc"))
                self.assertIsNone(docker.image_inspect(tags[1]))
                self.assertEqual(docker.image_inspect(tags[0]) is not None, external_name)
                self.assertEqual(docker.image_inspect(step) is not None, external_name)
                self.assertEqual(docker.image_inspect("team/retained:1") is not None, external_name)

    def test_gc_reuses_unaffected_discovery_and_rechecks_legacy_entries(self):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        child = docker.images[tags[1]]["Id"]
        warm, legacy = ("sha256:" + digit * 64 for digit in "45")
        for image_id in (warm, legacy):
            docker.images[image_id] = {"Id": image_id, "Config": {"Labels": dict(self.labels)}}
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_tag = "pg-%s/load:1" % offer["grant_id"][:12]
        docker.images[peer_tag] = docker.images[tags[1]]
        digest = "team/retained@sha256:" + "8" * 64
        docker.images[digest] = docker.images[tags[1]]
        write_job(peer.root, "a" * 24, offer["grant_id"], state="succeeded", kind="load", images=[{"id": child}])
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": tags, "images": {},
            "discovery": {"candidates": [warm, child, legacy], "listed": True,
                          "checked": {legacy: [None, False]}, "peer_holds": []},
        }
        store.write_grant(site.root, record)

        inspect = docker.image_inspect
        inspected = []

        def slow_candidates(ref, stop=None):
            if ref in (warm, child, legacy):
                inspected.append(ref)
                site.clock.advance(buildcache.GC_SECONDS / 2)
                if ref == legacy:
                    if stop is not None:
                        imagestore.check_stop(stop)
                    site.clock.advance(1)
            return inspect(ref, stop=stop)

        with mock.patch.object(docker, "image_inspect", side_effect=slow_candidates):
            self.assertEqual(site.ok(site.call("gc"))["build_cache"]["inspect_budget_deferred"], 1)
        self.assertEqual(inspected, [warm, child])

        peer.ok(peer.call("release", *peer.cred(offer)))
        self.assertIsNone(inspect(peer_tag))
        inspected.clear()
        started = site.clock.now
        with mock.patch.object(docker, "image_inspect", side_effect=slow_candidates):
            self.assertEqual(site.ok(site.call("gc"))["build_cache"]["inspect_budget_deferred"], 1)
        self.assertEqual(site.clock.now - started, buildcache.GC_SECONDS)
        self.assertEqual(inspected, [child, legacy])

        for _ in range(2):
            site.ok(site.call("gc"))
        for candidate in (warm, legacy):
            self.assertIsNone(inspect(candidate), candidate)
        for ref in (digest, tags[0], step):
            self.assertIsNotNone(inspect(ref), ref)

    def test_gc_keeps_an_earlier_passive_hold_when_discovery_finds_another(self):
        site = self.site
        docker = site.docker
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        first, first_parent, second, second_parent = ("sha256:" + digit * 64 for digit in "1234")
        for image_id, parent in ((first, first_parent), (first_parent, None),
                                 (second, second_parent), (second_parent, None)):
            docker.images[image_id] = {"Id": image_id, "Parent": parent, "Config": {"Labels": dict(self.labels)}}
        peer_tags = ["pg-%s/load:%s" % (offer["grant_id"][:12], n) for n in (1, 2)]
        for tag, image_id in zip(peer_tags, (first, second)):
            docker.images[tag] = docker.images[image_id]
        local_digest = "pg-%s/build@sha256:%s" % (self.gid[:12], "8" * 64)
        docker.images[local_digest] = docker.images[second]
        independent_tag = "pg-%s/load:1" % self.gid[:12]
        docker.images[independent_tag] = {"Id": "sha256:" + "5" * 64, "Config": {}}
        write_job(peer.root, "a" * 24, offer["grant_id"], state="succeeded", kind="load",
                  images=[{"id": first}, {"id": second}])
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))
        record = site.stored(self.grant)
        record["images_left"] = {
            "tags": [independent_tag], "images": {first_parent: None},
            "peer_wait": {first: first_parent}, "parents": {first: first_parent, first_parent: None},
            "discovery": {"candidates": [first_parent, second, second_parent], "listed": True},
        }
        store.write_grant(site.root, record)

        site.ok(site.call("gc"))

        self.assertIsNone(docker.image_inspect(independent_tag))
        for ref in (*peer_tags, local_digest, first_parent, second_parent):
            self.assertIsNotNone(docker.image_inspect(ref), ref)
        docker.images.pop(local_digest)
        peer.ok(peer.call("release", *peer.cred(offer)))
        site.ok(site.call("gc"))
        for ref in (*peer_tags, first, first_parent, second, second_parent):
            self.assertIsNone(docker.image_inspect(ref), ref)

    def test_original_grant_reclaims_peer_descendant_that_survives_its_last_tag(self):
        for deferred, external, repeat in (
                (False, False, None), (True, False, None), (True, True, None),
                (False, False, "current"), (False, True, "old")):
            with self.subTest(deferred=deferred, external=external, repeat=repeat):
                self.setUp()
                tags, step = self.stacked_builds()
                docker = self.site.docker
                child = docker.images[tags[1]]
                child_id = child["Id"]
                added = "pg-%s/extra:1" % self.gid[:12]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                          image_id=child_id, grant_steps=[step], grant_steps_complete=False)
                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = child
                if external:
                    docker.images["team/retained:1"] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=[{"id": child_id}])
                fence = (imagestore.hold(self.site.image_store / "builds.lock", shared=True)
                         if deferred else contextlib.nullcontext())
                with fence:
                    if repeat:
                        with mock.patch.object(release, "_remove_files", side_effect=OSError(errno.EBUSY, "busy")):
                            _, response, _ = self.site.call("release", *self.cred)
                            self.assertEqual(response["error"]["code"], "cleanup_pending")
                        self.assertIsNone(docker.image_inspect(tags[1]))
                        record = self.site.stored(self.grant)
                        if repeat == "old":
                            del record["images_left"]["incomplete"]
                        else:
                            record["images_left"]["retry"] = {"order": [], "peer_holds": [child_id]}
                        store.write_grant(self.site.root, record)
                        docker.images[added] = {"Id": "sha256:" + "4" * 64, "Config": {}}
                    self.site.ok(self.site.call("release", *self.cred))
                if repeat:
                    pending = self.site.stored(self.grant)["images_left"]
                    self.assertIn(added, pending["tags"])
                    self.assertNotIn("retry", pending)
                self.site.ok(self.site.call("gc"))
                self.assertIsNone(docker.image_inspect(tags[1]))
                self.assertIsNotNone(docker.image_inspect(tags[0]))
                self.assertIsNone(docker.image_inspect(added))

                untag = docker.untag_image

                def untag_with_conflict(tag):
                    if tag == peer_tag and not external:
                        docker.images[child_id] = child
                        docker.images_in_use.add(child_id)
                    return untag(tag)

                with mock.patch.object(docker, "untag_image", side_effect=untag_with_conflict):
                    peer.ok(peer.call("release", *peer.cred(offer)))
                self.assertIsNone(docker.image_inspect(peer_tag))
                self.assertIsNotNone(docker.image_inspect(child_id))
                self.site.ok(self.site.call("gc"))
                self.assertIsNotNone(docker.image_inspect(child_id))
                docker.images_in_use.discard(child_id)

                for _ in range(2):
                    peer.ok(peer.call("gc"))
                    self.site.ok(self.site.call("gc"))
                for ref in (child_id, tags[0], step):
                    self.assertEqual(docker.image_inspect(ref) is not None, external, ref)

    def test_original_grant_reclaims_an_untagged_step_directly_held_by_a_peer(self):
        for deferred in (False, True):
            with self.subTest(deferred=deferred):
                self.setUp()
                tags, step = self.stacked_builds()
                docker = self.site.docker
                base = docker.images.pop(tags[0])
                docker.images[base["Id"]] = base
                child = docker.images[tags[1]]
                child_id = child["Id"]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                          image_id=child_id, grant_steps=[step], grant_steps_complete=False)
                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = docker.images[child_id] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load",
                          images=[{"id": child_id}, {"id": step}])

                fence = (imagestore.hold(self.site.image_store / "builds.lock", shared=True)
                         if deferred else contextlib.nullcontext())
                with fence:
                    self.site.ok(self.site.call("release", *self.cred))
                self.site.ok(self.site.call("gc"))
                self.assertIsNone(docker.image_inspect(tags[1]))
                for ref in (peer_tag, step, base["Id"]):
                    self.assertIsNotNone(docker.image_inspect(ref), ref)

                peer.ok(peer.call("release", *peer.cred(offer)))
                for _ in range(3):
                    self.site.ok(self.site.call("gc"))
                    peer.ok(peer.call("gc"))
                for ref in (peer_tag, child_id, step, base["Id"]):
                    self.assertIsNone(docker.image_inspect(ref), ref)

    def deferred_shared_stack(self, *, independent=False, another_shared=False):
        tags, step = self.stacked_builds()
        site = self.site
        docker = site.docker
        child = docker.images[tags[1]]
        child_id = child["Id"]
        write_job(site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                  image_id=child_id, grant_steps=[step], grant_steps_complete=False)
        if independent:
            tags.append("pg-%s/load:1" % self.gid[:12])
            docker.images[tags[-1]] = {"Id": "sha256:" + "4" * 64, "Config": {}}
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_id = offer["grant_id"]
        docker.images["pg-%s/load:1" % peer_id[:12]] = child
        peer_images = [{"id": child_id}]
        if another_shared:
            tags.append("pg-%s/load:2" % self.gid[:12])
            another = {"Id": "sha256:" + "5" * 64, "Config": {"Labels": dict(self.labels)}}
            docker.images[tags[-1]] = docker.images["pg-%s/load:2" % peer_id[:12]] = another
            peer_images.append({"id": another["Id"]})
        write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=peer_images)
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))
        return tags, step, child_id

    def test_deferred_gc_reclaims_an_independent_tag_when_saving_shared_ancestry_fails(self):
        tags, step, child_id = self.deferred_shared_stack(independent=True)
        docker = self.site.docker
        write_grant = store.write_grant
        refused = []

        def refuse_shared_write(root, grant):
            if grant["grant_id"] == self.gid and child_id in (grant.get("images_left") or {}).get("peer_wait", {}):
                refused.append(True)
                raise OSError(errno.ENOSPC, "cannot save shared ancestry")
            return write_grant(root, grant)

        with mock.patch.object(store, "write_grant", side_effect=refuse_shared_write):
            self.site.ok(self.site.call("gc"))
        self.assertTrue(refused)
        self.assertIsNone(docker.image_inspect(tags[-1]))
        for ref in (*tags[:2], step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

        self.site.ok(self.site.call("gc"))
        self.assertIsNone(docker.image_inspect(tags[1]))
        self.assertIsNotNone(docker.image_inspect(step))

    def test_deferred_gc_can_finish_with_ancestry_saved_in_a_previous_turn(self):
        tags, step, child_id = self.deferred_shared_stack()
        site = self.site
        docker = site.docker
        write_grant, inspect = store.write_grant, docker.image_inspect
        saved = False

        def finish_write(root, grant):
            nonlocal saved
            write_grant(root, grant)
            if not saved and grant["grant_id"] == self.gid \
                    and child_id in (grant.get("images_left") or {}).get("peer_wait", {}):
                saved = True
                site.clock.advance(buildcache.GC_SECONDS * 0.6)

        def slow_shared_tag(ref, stop=None):
            if saved and ref == tags[1]:
                site.clock.advance(buildcache.GC_SECONDS * 0.6)
            return inspect(ref, stop=stop)

        with mock.patch.object(store, "write_grant", side_effect=finish_write), \
                mock.patch.object(docker, "image_inspect", side_effect=slow_shared_tag):
            site.ok(site.call("gc"))
            self.assertTrue(saved)
            self.assertIn(tags[1], docker.images)
            self.assertEqual(site.stored(self.grant)["images_left"]["peer_wait"][child_id], step)
            site.ok(site.call("gc"))

        self.assertIsNone(docker.image_inspect(tags[1]))
        for ref in (child_id, tags[0], step):
            self.assertIsNotNone(docker.image_inspect(ref), ref)

    def test_deferred_gc_saves_each_shared_family_before_removing_its_tag(self):
        tags, step, child_id = self.deferred_shared_stack(another_shared=True)
        docker = self.site.docker
        other_id = docker.images[tags[-1]]["Id"]
        report = self.site.ok(self.site.call("gc"))
        self.assertNotIn("error", report["build_cache"])
        self.assertIsNone(docker.image_inspect(tags[1]))
        self.assertIsNone(docker.image_inspect(tags[-1]))
        pending = self.site.stored(self.grant)["images_left"]
        self.assertEqual(pending["peer_wait"], {child_id: step, other_id: None})
        self.assertIsNotNone(docker.image_inspect(step))

    def test_deferred_gc_preserves_shared_ancestry_across_an_interrupted_untag(self):
        for interruption, external in (("after_untag", False), ("after_untag", True), ("legacy_after_untag", False),
                                       ("write", False), ("write_once", False), ("peer_tag_lost", False),
                                       ("budget", False)):
            with self.subTest(interruption=interruption, external=external):
                self.setUp()
                site = self.site
                tags, step = self.stacked_builds()
                docker = site.docker
                child = docker.images[tags[1]]
                child_id = child["Id"]
                docker.images[child_id] = child  # the image can survive the last untag
                write_job(site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                          image_id=child_id, grant_steps=[step], grant_steps_complete=False)
                peer = Site(self, toml=site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = child
                if external:
                    docker.images["team/retained:1"] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=[{"id": child_id}])
                with imagestore.hold(site.image_store / "builds.lock", shared=True):
                    site.ok(site.call("release", *self.cred))
                    site.ok(site.call("gc"))
                self.assertIsNotNone(docker.image_inspect(tags[1]))
                if interruption == "legacy_after_untag":
                    base_id = docker.images[tags[0]]["Id"]
                    record = site.stored(self.grant)
                    record["images_left"] = {"tags": tags, "images": {child_id: step, step: base_id, base_id: None}}
                    store.write_grant(site.root, record)

                write_grant = store.write_grant
                saved = False
                refused = False

                def interrupt_grant_write(root, grant):
                    nonlocal saved, refused
                    if root != site.root or grant["grant_id"] != self.gid:
                        return write_grant(root, grant)
                    if interruption in ("after_untag", "legacy_after_untag") and tags[1] not in docker.images:
                        raise OSError(errno.ENOSPC, "cannot save progress after untag")
                    if interruption == "write" or (interruption == "write_once" and not refused):
                        refused = True
                        raise OSError(errno.ENOSPC, "cannot save shared descendant")
                    write_grant(root, grant)
                    if not saved and child_id in (grant.get("images_left") or {}).get("peer_wait", {}):
                        saved = True
                        if interruption == "peer_tag_lost":
                            docker.images.pop(peer_tag)
                        elif interruption == "budget":
                            site.clock.advance(buildcache.GC_SECONDS)

                with mock.patch.object(store, "write_grant", side_effect=interrupt_grant_write):
                    site.ok(site.call("gc"))
                if interruption in ("after_untag", "legacy_after_untag"):
                    self.assertIsNone(docker.image_inspect(tags[1]))
                    left = site.stored(self.grant)["images_left"]
                    self.assertEqual(left["peer_wait"][child_id], step)
                    self.assertEqual(left["parents"][child_id], step)
                    self.assertNotIn(child_id, left["images"])
                else:
                    self.assertIsNotNone(docker.image_inspect(tags[1]))
                    if interruption == "peer_tag_lost":
                        self.assertIsNone(docker.image_inspect(peer_tag))
                        docker.images[peer_tag] = child

                site.ok(site.call("gc"))
                self.assertIsNone(docker.image_inspect(tags[1]))
                self.assertIsNotNone(docker.image_inspect(step))
                peer.ok(peer.call("release", *peer.cred(offer)))
                self.assertIsNone(docker.image_inspect(peer_tag))
                self.assertIsNotNone(docker.image_inspect(child_id))
                for _ in range(3):
                    site.ok(site.call("gc"))
                for ref in (child_id, tags[0], step, "team/retained:1"):
                    self.assertEqual(docker.image_inspect(ref) is not None, external, ref)

    def test_deferred_gc_keeps_a_shared_tag_when_a_descendant_is_named_during_the_save(self):
        for slow in (False, True):
            with self.subTest(slow=slow):
                self.setUp()
                self.check_descendant_named_during_deferred_save(slow)

    def check_descendant_named_during_deferred_save(self, slow):
        site = self.site
        tags, step = self.stacked_builds()
        docker = site.docker
        base = docker.images[tags[0]]
        child = docker.images.pop(tags[1])
        docker.images[child["Id"]] = child
        write_job(site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                  image_id=child["Id"], grant_steps=[step], grant_steps_complete=False)
        peer = Site(self, toml=site.toml)
        peer.docker = docker
        offer = peer.grant()
        peer_id = offer["grant_id"]
        peer_tag = "pg-%s/load:1" % peer_id[:12]
        docker.images[peer_tag] = base
        write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=[{"id": base["Id"]}])
        with imagestore.hold(site.image_store / "builds.lock", shared=True):
            site.ok(site.call("release", *self.cred))

        retained = "team/retained:1"
        write_grant = store.write_grant
        inspect = docker.image_inspect

        def name_descendant_on_save(root, grant):
            write_grant(root, grant)
            if grant["grant_id"] == self.gid and base["Id"] in (grant.get("images_left") or {}).get("peer_wait", {}):
                docker.images[retained] = child

        def inspect_after_save(ref, stop=None):
            if slow and ref == child["Id"] and retained in docker.images:
                site.clock.advance(buildcache.GC_SECONDS)
            return inspect(ref, stop=stop)

        with mock.patch.object(store, "write_grant", side_effect=name_descendant_on_save), \
                mock.patch.object(docker, "image_inspect", side_effect=inspect_after_save):
            report = site.ok(site.call("gc"))
            if slow:
                self.assertEqual(report["build_cache"]["ancestry_budget_deferred"],
                                 [{"grant_id": self.gid, "image_id": base["Id"]}])

        peer.ok(peer.call("release", *peer.cred(offer)))
        site.ok(site.call("gc"))
        for ref, image_id in ((retained, child["Id"]), (step, step), (tags[0], base["Id"])):
            self.assertEqual(docker.image_inspect(ref)["Id"], image_id)

    def test_interrupted_release_remembers_a_descendant_after_untagging_it(self):
        for external, gc_before_peer, removed_with_tag, interruption in (
                (False, False, False, "budget"), (True, False, False, "budget"), (False, True, False, "budget"),
                (True, True, False, "budget"), (False, False, True, "budget"), (False, False, False, "docker"),
                (False, False, False, "exit"), (True, False, False, "exit"), (False, False, False, "write"),
                (False, False, False, "write_once"), (False, False, False, "peer_tag_lost")):
            with self.subTest(external=external, gc_before_peer=gc_before_peer, removed_with_tag=removed_with_tag,
                              interruption=interruption):
                self.setUp()
                tags, step = self.stacked_builds()
                docker = self.site.docker
                lower = tags[0]
                if gc_before_peer:
                    base = docker.images.pop(lower)
                    lower = base["Id"]
                    docker.images[lower] = base
                child = docker.images[tags[1]]
                child_id = child["Id"]
                write_job(self.site.root, "b" * 24, self.gid, state="succeeded", kind="build", seq=2,
                          image_id=child_id, grant_steps=[step], grant_steps_complete=False)
                peer = Site(self, toml=self.site.toml)
                peer.docker = docker
                offer = peer.grant()
                peer_id = offer["grant_id"]
                peer_tag = "pg-%s/load:1" % peer_id[:12]
                docker.images[peer_tag] = docker.images[child_id] = child
                if external:
                    docker.images["team/retained:1"] = child
                write_job(peer.root, "c" * 24, peer_id, state="succeeded", kind="load", images=[{"id": child_id}])
                write_job(peer.root, "a" * 24, peer_id, state="failed", kind="build")
                untag = docker.untag_image

                def stop_after_untag(tag):
                    removed = untag(tag)
                    if tag == tags[1]:
                        if interruption == "docker":
                            raise ProgonError("docker_unavailable", "daemon stopped answering after untag")
                        if interruption == "exit":
                            raise SystemExit(1)
                        self.site.clock.advance(buildcache.GC_SECONDS)
                    return removed

                if interruption == "exit":
                    with mock.patch.object(docker, "untag_image", side_effect=stop_after_untag), \
                            self.assertRaises(SystemExit):
                        self.site.call("release", *self.cred)
                    pending = self.site.stored(self.grant)["images_left"]
                    self.assertEqual(pending["peer_wait"], {child_id: step})
                    base_id = docker.image_inspect(lower)["Id"]
                    self.assertIn([tags[1], child_id, sorted([step, base_id])], pending["tag_plan"])
                    self.site.ok(self.site.call("release", *self.cred))
                elif interruption in ("write", "write_once", "peer_tag_lost"):
                    write_grant = store.write_grant
                    failures = []

                    def interrupt_provenance_write(root, grant):
                        saving_child = child_id in (grant.get("images_left") or {}).get("peer_wait", {})
                        if saving_child and (interruption == "write" or (interruption == "write_once" and not failures)):
                            failures.append(True)
                            raise OSError(errno.ENOSPC, "cannot save shared descendant")
                        write_grant(root, grant)
                        if saving_child and interruption == "peer_tag_lost":
                            docker.images.pop(peer_tag, None)

                    with mock.patch.object(store, "write_grant", side_effect=interrupt_provenance_write):
                        result = self.site.call("release", *self.cred)
                    self.assertIsNotNone(docker.image_inspect(tags[1]))
                    if interruption == "write":
                        self.assertEqual(result[1]["error"]["code"], "cleanup_pending")
                        self.site.ok(self.site.call("release", *self.cred))
                    else:
                        self.site.ok(result)
                        if interruption == "peer_tag_lost":
                            self.assertIsNone(docker.image_inspect(peer_tag))
                            docker.images[peer_tag] = child
                        else:
                            self.assertEqual(len(failures), 1)
                        self.site.ok(self.site.call("gc"))
                else:
                    with mock.patch.object(docker, "untag_image", side_effect=stop_after_untag):
                        result = self.site.call("release", *self.cred)
                    if interruption == "docker":
                        self.assertEqual(result[1]["error"]["code"], "cleanup_pending")
                        self.site.ok(self.site.call("release", *self.cred))
                    else:
                        self.site.ok(result)
                self.assertIsNone(docker.image_inspect(tags[1]))
                self.assertIsNotNone(docker.image_inspect(lower))
                if gc_before_peer:
                    self.site.ok(self.site.call("gc"))
                    self.assertIsNotNone(docker.image_inspect(peer_tag))
                    self.assertIsNotNone(docker.image_inspect(step))

                peer.ok(peer.call("release", *peer.cred(offer)))
                self.assertIsNone(docker.image_inspect(peer_tag))
                if removed_with_tag:
                    # The last untag can also remove the image before discovery examines it again.
                    docker.images.pop(child_id)
                self.assertEqual(docker.image_inspect(child_id) is not None, not removed_with_tag)
                for _ in range(3):
                    self.site.ok(self.site.call("gc"))
                for ref in (child_id, lower, step, "team/retained:1"):
                    self.assertEqual(docker.image_inspect(ref) is not None, external, ref)

    def test_a_build_whose_record_lost_its_result_is_walked_down_from_its_tag(self):
        # its process ended after the daemon tagged the result and before the record named it
        final, grant_step, run_step = self.grant_build()
        write_job(self.site.root, "a" * 24, self.gid, state="failed", kind="build",
                  image_tag="pg-%s/build:%s" % (self.gid[:12], "a" * 24))
        self.foreign_images(5000)
        self.site.docker.listing_limit = 1000
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        ids = {info["Id"] for info in self.site.docker.images.values()}
        self.assertEqual(ids & {final, grant_step}, set())
        self.assertIn(run_step, ids)

    def test_a_build_cut_short_has_the_steps_it_recorded_removed_when_the_listing_times_out(self):
        side = {"Id": "sha256:" + "8" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        self.site.docker.images[side["Id"]] = side
        write_job(self.site.root, "a" * 24, self.gid, state="failed", kind="build", grant_steps=[side["Id"]],
                  grant_steps_complete=False)
        self.foreign_images(5000)
        self.site.docker.listing_limit = 1000
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertNotIn(side["Id"], self.site.docker.images)
        events = [event["code"] for event in self.site.stored(self.grant)["events"]]
        self.assertEqual(events.count("image_list_failed"), 1)

    def test_a_child_gone_meanwhile_frees_its_parent_in_the_same_pass(self):
        self.site.docker.parent_with_child_refused = False
        parent = {"Id": "sha256:" + "4" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        child = {"Id": "sha256:" + "5" * 64, "Parent": parent["Id"], "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[parent["Id"]] = parent
        self.site.docker.images[child["Id"]] = child
        self.built("a" * 24, child["Id"], parent["Id"])
        inspect = self.site.docker.image_inspect

        def removed_by_another(ref):
            # another user of the daemon removes the child between the pass's inspect and the one before removal
            if ref == child["Id"] and self.site.docker.inspected.count(child["Id"]) == 1:
                self.site.docker.images.pop(child["Id"], None)
            return inspect(ref)

        self.site.docker.image_inspect = removed_by_another
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.docker.removed_by_id, [parent["Id"]])

    def test_children_go_before_their_parents_on_a_daemon_that_would_take_a_parent_first(self):
        # the containerd image store removes an untagged parent while its child is there: the order is the release's
        self.site.docker.parent_with_child_refused = False
        parent = {"Id": "sha256:" + "4" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        child = {"Id": "sha256:" + "5" * 64, "Parent": parent["Id"], "Config": {"Env": [], "Labels": dict(self.labels)}}
        top = {"Id": "sha256:" + "6" * 64, "Parent": child["Id"], "Config": {"Env": [], "Labels": dict(self.labels)}}
        for found in (parent, child, top):
            self.site.docker.images[found["Id"]] = found
        self.built("a" * 24, parent["Id"], child["Id"], top["Id"])  # recorded parents first: two walks met them so
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.docker.removed_by_id, [top["Id"], child["Id"], parent["Id"]])

    def test_the_steps_under_an_image_of_the_grant_someone_named_stay_with_it(self):
        self.site.docker.parent_with_child_refused = False
        parent = {"Id": "sha256:" + "4" * 64, "Config": {"Env": [], "Labels": {"progon.grant": self.gid}}}
        child = {"Id": "sha256:" + "5" * 64, "Parent": parent["Id"], "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images[parent["Id"]] = parent
        self.site.docker.images["team/kept:1"] = child  # named by someone: neither it nor what it was built on goes
        self.built("a" * 24, child["Id"], parent["Id"])
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertIn(parent["Id"], self.site.docker.images)
        self.assertEqual(self.site.docker.removed_by_id, [])

    def test_a_grant_has_its_cleanup_lock_file_before_any_cleanup(self):
        # Made with the grant: a full disk later cannot keep its first cleanup from taking the lock.
        self.assertTrue((store.grants_dir(self.site.root) / (self.gid + ".cleanup")).is_file())

    def test_a_grant_without_a_cleanup_lock_file_waits_for_room_on_a_full_disk(self):
        # A grant of an older server has no .cleanup file, and a full disk refuses to make one: nothing a run can
        # reach stands in for it (the accepted case of protocol §3 gc); the cleanup is refused and runs once a file
        # can be made.
        (store.grants_dir(self.site.root) / (self.gid + ".cleanup")).unlink()
        real_open = os.open

        def refusing(path, flags, *args, **kwargs):
            if str(path).endswith(".cleanup") and flags & os.O_CREAT:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("os.open", refusing):
            code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["cause"]),
                         (10, "cleanup_pending", "cleanup_lock_unavailable"))
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"), document)
        self.assertFalse((self.site.root / "runs" / self.gid).exists())

    def test_a_lock_the_run_holds_on_its_workdir_does_not_hold_the_release_off(self):
        # A runner with the server's uid sees the workdir as /work and may flock it.
        workdir = self.site.root / "runs" / self.gid
        fd = os.open(workdir, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"), document)
        self.assertFalse(workdir.exists())

    def within(self, seconds, call):
        """`call()` on a thread: its result, or a failure when it has not returned in `seconds`."""
        results = []
        worker = threading.Thread(target=lambda: results.append(call()), daemon=True)
        worker.start()
        worker.join(seconds)
        self.assertFalse(worker.is_alive(), "did not return in %d s" % seconds)
        return results[0]

    def test_a_fifo_for_a_marker_neither_hangs_the_release_nor_gc(self):
        # A runner with the server's uid can replace /work/.owner by a FIFO nobody writes to.
        marker = self.site.root / "runs" / self.gid / ".owner"
        marker.unlink()
        os.mkfifo(marker)
        code, document, _ = self.within(20, lambda: self.site.call("release", *self.cred))
        self.assertEqual((code, document["error"]["details"]["cause"]), (10, "ownership_mismatch"))
        code, document = self.within(20, lambda: self.site.acquire(key="request-2"))  # its gc retries the cleanup
        self.assertEqual(code, 0, document)

    def test_a_finished_grant_whose_docker_objects_remain_is_cleaned_by_gc(self):
        # A start that raced its release (BuildKit makes a volume late) left an object labelled for the grant.
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.site.docker.add_volume(store.name_prefix(self.gid) + "buildkit", self.labels)
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.docker.volumes, {})
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [])

    def test_an_inventory_docker_does_not_answer_is_not_an_empty_host(self):
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.site.docker.add_volume(store.name_prefix(self.gid) + "late", self.labels)  # left by a raced start
        self.site.clock.advance(8 * 86400)  # past retention_days = 7
        real = self.site.docker.labelled_grants

        def unavailable(key):
            raise ProgonError("docker_unavailable", "docker cannot be executed", {"command": "ps"})

        self.site.docker.labelled_grants = unavailable
        _, document, _ = self.site.call("gc")
        self.assertEqual((document["removed"], document["pending"]),
                         ([], [{"grant_id": self.gid, "code": "docker_unavailable"}]))
        self.assertIsNotNone(self.site.stored(self.grant))  # kept: the record is how the next pass finds the volume
        _, status, _ = self.site.call("drain", "--status")
        self.assertFalse(status["empty"])
        self.site.docker.labelled_grants = real
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.docker.volumes, {})

    def test_a_live_tree_of_any_depth_is_measured_and_its_results_exported(self):
        self.site.ok(self.site.start(self.grant))
        results = self.site.root / "runs" / self.gid / "results"
        make_deep_tree(results, payload=b"x" * 8192)
        self.addCleanup(lambda: results.exists() and remove_deep_tree(results))
        self.assertGreaterEqual(admission.directory_bytes(results), 8192)  # the leaf at the bottom is counted
        code, _, raw = self.site.call("results", *self.cred)
        self.assertEqual(code, 0)
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            leaves = [name for name in archive.getnames() if name.endswith("/leaf")]
        self.assertEqual(len(leaves), 1)
        self.assertEqual(leaves[0].count("dd/"), DEEP)

    def test_a_full_disk_still_closes_the_grant_to_image_preparation(self):
        refusals = []

        def broker_cleanup(root, grant):  # during the cleanup, after the fence
            native = FakeNative(FakeDaemon())
            try:
                preparation.pull(root, store.read_grant(root, self.gid), "team/app:1", native=native)
            except preparation.PreparationError as error:
                refusals.append(error.code)

        self.site.broker.cleanup = broker_cleanup
        with full_disk():
            self.site.call("release", *self.cred)
        self.assertEqual(refusals, ["grant_closed"])

    def test_a_release_begun_on_a_full_disk_is_finished_by_gc_before_the_deadline(self):
        self.site.ok(self.site.start(self.grant))
        prefix = store.name_prefix(self.gid)
        with full_disk():
            self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "cleanup_pending")
        self.assertEqual(self.site.stored(self.grant)["state"], "running")  # nothing of it was recorded
        self.site.docker.add_container(prefix + "late", self.labels)  # still something to remove
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("released", False))
        self.assertEqual(self.site.docker.containers, {})
        self.assertFalse(self.reserve().exists())  # the finished cleanup withdrew the grant's reserve

    def test_a_grant_of_an_older_server_gets_its_open_marker_and_a_full_disk_release_of_it_is_finished(self):
        # Recorded before the open marker existed: no `open_file`, no `.open`.
        self.site.ok(self.site.start(self.grant))
        record = self.site.stored(self.grant)
        del record["open_file"]
        store.write_grant(self.site.root, record)
        store.open_path(self.site.root, self.gid).unlink()
        self.site.call("gc")  # the first pass of the new server, the disk still has room
        self.assertTrue(self.site.stored(self.grant)["open_file"])
        self.assertTrue(store.open_path(self.site.root, self.gid).exists())
        with full_disk():
            self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "cleanup_pending")
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_gc_skips_locked_legacy_adoption_and_can_adopt_with_a_shared_cleanup_holder(self):
        root = self.site.root
        grant = self.site.stored(self.grant)
        del grant["open_file"]
        store.write_grant(root, grant)
        marker = store.open_path(root, self.gid)
        marker.unlink()

        history_started = threading.Event()
        sync_history = history.sync

        def signal_history(*args, **kwargs):
            history_started.set()
            return sync_history(*args, **kwargs)

        with store.cleanup_lock(root, self.gid, shared=True):
            with mock.patch.object(history, "sync", side_effect=signal_history):
                with store.grant_lock(root, self.gid):
                    collecting = self.site.call_in_thread("gc")
                    self.addCleanup(collecting.join, 5)
                    self.assertTrue(history_started.wait(5))
                    self.assertFalse(marker.exists())
                self.site.ok(collecting.result(5))
            self.site.ok(self.site.call("gc"))

        self.assertTrue(marker.exists())
        self.assertTrue(self.site.stored(self.grant)["open_file"])

    def no_new_state_files(self):
        """A full disk that refuses every new file under state/ (inodes exhausted), the grant's own included."""
        real_open = os.open
        state = str(self.site.root / "state")

        def refusing(path, flags, *args, **kwargs):
            target = os.fspath(path)
            if (flags & os.O_CREAT and "dir_fd" not in kwargs and target.startswith(state)
                    and not os.path.lexists(target)):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_open(path, flags, *args, **kwargs)

        return mock.patch("os.open", refusing)

    def test_a_grant_never_used_is_cleaned_when_no_new_file_can_be_made(self):
        workdir = self.site.root / "runs" / self.gid
        with self.no_new_state_files():
            code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["cause"]),
                         (10, "cleanup_pending", "state_write_failed"))
        self.assertFalse(workdir.exists())
        other = self.site.grant(key="request-2")
        self.site.clock.advance(1000)  # past its activation deadline
        with self.no_new_state_files():
            _, document, _ = self.site.call("gc")
        self.assertIn({"grant_id": other["grant_id"], "code": "cleanup_pending"}, document["pending"])
        self.assertFalse((self.site.root / "runs" / other["grant_id"]).exists())

    def test_a_workdir_the_run_made_unreadable_is_cleaned(self):
        # A runner with the server's uid owns /work and may take the read bit away from it.
        self.site.ok(self.site.start(self.grant))
        workdir = self.site.root / "runs" / self.gid
        os.chmod(workdir, 0o300)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"), document)
        self.assertFalse(workdir.exists())

    def test_a_start_during_a_release_makes_no_container(self):
        # The start comes in while the release is past its Docker cleanup (the last Docker call there lists the
        # grant's image tags) and before the workdir goes: nothing it made would be removed any more.
        real_tags = self.site.docker.list_image_tags
        answers = []

        def list_image_tags(reference):
            if not answers:
                answers.append(self.site.start(self.grant))
            return real_tags(reference)

        self.site.docker.list_image_tags = list_image_tags
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        started_code, started, _ = answers[0]
        self.assertEqual((started_code, started["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual((self.site.docker.created, self.site.docker.containers), ([], {}))
        _, status, _ = self.site.call("drain", "--status")
        self.assertEqual((status["live_grants"], status["empty"]), (0, True))

    def test_a_record_of_the_wrong_shape_is_unreadable_too(self):
        valid = self.site.stored(self.grant)
        broken = {"cpu as text": dict(valid, cpu="2"), "no workdir": {k: v for k, v in valid.items() if k != "workdir"},
                  "an unknown state": dict(valid, state="flying"), "no cpu left": dict(valid, cpu=0),
                  "created_at not a time": dict(valid, created_at="yesterday"),
                  "created_at empty": dict(valid, created_at=""),
                  "no project": {k: v for k, v in valid.items() if k != "project"},
                  "no request_fingerprint": {k: v for k, v in valid.items() if k != "request_fingerprint"},
                  "no activation_deadline": {k: v for k, v in valid.items() if k != "activation_deadline"}}
        for case, text in [("an empty object", "{}"), ("a list", "[]")] + [(k, json.dumps(v)) for k, v in broken.items()]:
            with self.subTest(case):
                store.grant_path(self.site.root, self.gid).write_text(text)
                for command in (lambda: self.site.acquire(key="request-2")[:2],
                                lambda: self.site.call("status", "--owner", "alice")[:2]):
                    code, document = command()
                    self.assertEqual((code, document["error"]["code"]), (12, "state_corrupt"))
                _, document, _ = self.site.call("gc")
                self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "state_corrupt"}])

    def test_an_acquire_that_fails_before_its_record_leaves_nothing_and_can_be_repeated(self):
        before = (sorted(os.listdir(self.site.root / "runs")), sorted(os.listdir(store.grants_dir(self.site.root))),
                  self.reserves())
        self.assertEqual(before[2], [self.reserve().name])  # the first grant's reserve, published by its acquire
        with full_disk():
            code, document = self.site.acquire(key="request-2")
        self.assertNotEqual(code, 0, document)
        after = (sorted(os.listdir(self.site.root / "runs")), sorted(os.listdir(store.grants_dir(self.site.root))),
                 self.reserves())
        self.assertEqual(after, before)  # no second reserve either
        code, document = self.site.acquire(key="request-2")
        self.assertEqual((code, document["replayed"]), (0, False))
        self.assertEqual(len(self.reserves()), 2)

    def test_an_unreadable_grant_record_refuses_admission_and_names_the_file(self):
        store.grant_path(self.site.root, self.gid).write_text("{not json")
        code, document = self.site.acquire(key="request-2")
        self.assertEqual((code, document["error"]["code"]), (12, "state_corrupt"))
        self.assertEqual(document["error"]["details"]["path"], str(store.grant_path(self.site.root, self.gid)))
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "state_corrupt"}])

    def test_a_workdir_emptied_by_a_cleanup_that_stopped_before_its_rmdir_is_removed(self):
        # The marker went last, then the cleanup stopped (its process killed) before the rmdir; nothing was recorded.
        workdir = self.site.root / "runs" / self.gid
        for name in os.listdir(workdir):
            path = workdir / name
            os.rmdir(path) if path.is_dir() and not path.is_symlink() else path.unlink()
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"), document)
        self.assertFalse(workdir.exists())

    def test_a_tree_deeper_than_the_recursion_limit_is_removed(self):
        self.site.ok(self.site.start(self.grant))
        workdir = self.site.root / "runs" / self.gid
        make_deep_tree(workdir / "repo")
        self.addCleanup(lambda: workdir.exists() and remove_deep_tree(workdir / "repo"))
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(workdir.exists())

    def test_a_failure_of_one_grant_stops_neither_gc_nor_acquire(self):
        self.site.ok(self.site.start(self.grant))
        self.site.clock.advance(10_000)  # past the lease deadline
        failing = "progon.grant=" + self.gid
        real = self.site.docker.list_volumes

        def list_volumes(label):
            if label == failing:
                raise ValueError("unexpected answer of docker volume ls")
            return real(label)

        self.site.docker.list_volumes = list_volumes
        code, document = self.site.acquire(key="request-2")
        self.assertEqual(code, 0, document)
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("expired", True))
        self.assertEqual(stored["events"][-1]["code"], "internal_error")
        self.site.docker.list_volumes = real
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertFalse(self.site.stored(self.grant)["cleanup_pending"])

    def test_a_full_disk_neither_stops_the_cleanup_nor_loses_it(self):
        self.site.ok(self.site.start(self.grant))
        workdir = self.site.root / "runs" / self.gid
        (workdir / "repo" / "big.bin").write_bytes(b"x" * 1024)
        built = "pg-%s/build:%s" % (self.gid[:12], "a" * 24)
        self.site.docker.images[built] = {"Id": "sha256:" + "d" * 64, "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.clock.advance(10_000)  # past the lease deadline
        with full_disk():
            code, document, _ = self.site.call("gc")
        self.assertEqual(code, 0, document)
        self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        # The grant's objects are gone although nothing of it could be recorded.
        self.assertEqual(self.site.docker.containers, {})
        self.assertNotIn(built, self.site.docker.images)
        self.assertFalse(workdir.exists())
        self.assertEqual(self.site.stored(self.grant)["state"], "running")
        # Once the disk has room, the next pass finds nothing to remove and records the end.
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "expired", "reason": "lease"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("expired", False))
        self.assertEqual(self.reserves(), [])  # withdrawn, not lost: no reserve outlives the finished cleanup

    def test_a_release_on_a_full_disk_removes_and_answers_cleanup_pending(self):
        self.site.ok(self.site.start(self.grant))
        self.assertTrue(self.reserve().exists())
        with full_disk():
            code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual(document["error"]["details"]["cause"], "state_write_failed")
        self.assertFalse((self.site.root / "runs" / self.gid).exists())
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(self.reserve().exists())

    def test_release_removes_the_tags_of_the_grants_namespace_and_no_other(self):
        # A loaded image carries the labels its archive gave it: it is found by the grant's tags, removed by tag.
        own = "pg-" + self.gid[:12]
        self.site.docker.images[own + "/load:%s-0" % ("a" * 24)] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.site.docker.images["pg-ffffffffffff/load:%s-0" % ("b" * 24)] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.site.docker.images["own:1"] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(sorted(tag for tag in self.site.docker.images if "d" * 64 in self.site.docker.images[tag]["Id"]),
                         ["own:1", "pg-ffffffffffff/load:%s-0" % ("b" * 24)])

    def test_release_is_idempotent(self):
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))

    def test_commands_after_release_are_refused(self):
        self.site.call("release", *self.cred)
        code, document, _ = self.site.start(self.grant)
        self.assertEqual((code, document["error"]["code"]), (4, "grant_released"))

    def test_read_only_directories_left_by_the_run_are_removed(self):
        self.site.ok(self.site.call("upload", *self.cred, stdin=make_tar([("pkg/file.txt", "file", b"x")])))
        package = self.site.root / "runs" / self.gid / "repo" / "pkg"
        os.chmod(package, 0o500)
        code, _, _ = self.site.call("release", *self.cred)
        self.assertEqual(code, 0)
        self.assertFalse((self.site.root / "runs" / self.gid).exists())

    def test_pending_image_preparation_of_the_grant_blocks_release(self):
        own = os.getpid()
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        write_job(self.site.root, "a" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own),
                  reference="alpine:3.20")
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "preparation_pending"))
        self.assertEqual({key: document["error"]["details"][key] for key in ("job_id", "kind", "image", "grant_id", "state")},
                         {"job_id": "a" * 24, "kind": "pull", "image": "alpine:3.20", "grant_id": self.gid,
                          "state": "running"})
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertEqual(self.site.broker.cleaned, [])
        self.assertEqual(self.site.stored(self.grant)["state"], "offered")
        write_job(self.site.root, "a" * 24, "f" * 32, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)

    def test_unknown_preparation_of_the_grant_blocks_release(self):
        write_job(self.site.root, "b" * 24, self.gid, state="unknown", pid=None)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "preparation_pending"))
        self.assertEqual(job(self.site.root, "b" * 24)["state"], "unknown")

    def test_release_recovers_an_abandoned_preparation_of_the_grant(self):
        write_job(self.site.root, "c" * 24, self.gid, state="running", pid=None)
        write_job(self.site.root, "d" * 24, self.gid, state="running", kind="build", holder="inprocess",
                  request_token="0" * 16, pid=None)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual((job(self.site.root, "c" * 24)["state"], job(self.site.root, "d" * 24)["state"]),
                         ("failed", "failed"))

    def test_an_abandoned_preparation_of_the_grant_does_not_hold_a_full_disk_release_off(self):
        # Its process is gone, but its `failed` record cannot be written: it is over all the same.
        preparation.lock_path(self.site.root).touch()  # a preparation ran on this VM before
        write_job(self.site.root, "c" * 24, self.gid, state="running", pid=None)
        with self.no_new_state_files():
            code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["details"]["cause"]), (10, "state_write_failed"))
        self.assertFalse((self.site.root / "runs" / self.gid).exists())
        self.assertEqual(job(self.site.root, "c" * 24)["state"], "running")  # recorded by the next recovery
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(job(self.site.root, "c" * 24)["state"], "failed")

    def test_release_is_not_held_up_by_an_image_preparation_of_another_grant(self):
        # The VM-wide preparation flock is held for a whole pull or build of another grant (up to 15 min).
        (self.site.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.site.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document.get("state")), (0, "released"))
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_the_grant_is_closed_to_image_preparation_before_the_broker_cleanup(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        refused = []
        broker_cleanup = self.site.broker.cleanup

        def cleanup_broker(root, grant):
            with self.assertRaises(BrokerError) as caught:
                preparation.pull(root, store.read_grant(root, self.gid), "alpine:3.20", native=FakeNative(),
                                 wait_seconds=0.3)
            refused.append(caught.exception.code)
            broker_cleanup(root, grant)

        self.site.broker.cleanup = cleanup_broker
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(refused, ["grant_closed"])
        self.assertEqual(preparation.pending(self.site.root), [])

    def test_a_second_cleanup_of_the_grant_is_refused_while_the_first_runs(self):
        self.site.ok(self.site.start(self.grant))
        seen = []
        broker_cleanup = self.site.broker.cleanup

        def cleanup_broker(root, grant):
            seen.append(self.site.call("release", *self.cred)[1]["error"])
            seen.append(self.site.call("gc")[1]["pending"])
            broker_cleanup(root, grant)

        self.site.broker.cleanup = cleanup_broker
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual((seen[0]["code"], seen[0]["details"]["cause"]), ("cleanup_pending", "cleanup_running"))
        self.assertEqual(seen[1], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        self.assertEqual(self.site.broker.cleaned, [self.gid])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_release_owns_cleanup_when_gc_observes_its_closed_marker(self):
        closed = store.close_grant
        observed = []
        probed = False

        def closed_then_gc(root, gid):
            nonlocal probed
            closed(root, gid)
            if not probed:
                probed = True
                observed.append(self.site.ok(self.site.call("gc")))

        with mock.patch.object(store, "close_grant", side_effect=closed_then_gc):
            answer = self.site.ok(self.site.call("release", *self.cred))
        [gc] = observed
        self.assertEqual(gc["pending"], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        self.assertEqual(gc["removed"], [])
        self.assertEqual(answer["state"], "released")
        self.assertEqual(self.site.broker.cleaned, [self.gid])

    def test_forced_release_reports_an_unknown_grant_if_its_record_is_absent_or_disappears(self):
        unknown = "f" * 32
        args = ("--force", "--reason", "operator request")
        for gid, disappears in ((unknown, False), (self.gid, True)):
            with self.subTest(disappears=disappears):
                record = store.grant_path(self.site.root, gid)
                grant_lock = store.grant_lock

                def vanish_before_lock(root, target):
                    if record.exists():
                        record.rename(record.with_suffix(".gone"))
                    return grant_lock(root, target)

                interleaving = mock.patch.object(store, "grant_lock", side_effect=vanish_before_lock) \
                    if disappears else contextlib.nullcontext()
                with interleaving:
                    _, response, _ = self.site.call("release", "--grant", gid, *args)
                self.assertEqual(response["error"]["code"], "unknown_grant")
                self.assertEqual(response["error"]["details"]["grant_id"], gid)

    def test_forced_release_preserves_the_cleanup_refusal_and_its_audit(self):
        with store.cleanup_lock(self.site.root, self.gid):
            _, response, _ = self.site.call("release", "--grant", self.gid, "--force", "--reason", "operator request")
        self.assertEqual(response["error"]["code"], "cleanup_pending")
        details = response["error"]["details"]
        self.assertEqual((details["grant_id"], details["cause"], details["audit"]),
                         (self.gid, "cleanup_running", "recorded"))
        self.assertIn("operator_release", [event["kind"] for event in self.site.stored(self.grant)["events"]])
        self.assertEqual(self.site.broker.cleaned, [])

    def test_gc_finishes_a_release_refused_by_a_pending_preparation_of_the_grant(self):
        own = os.getpid()
        write_job(self.site.root, "f" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "preparation_pending")
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("offered", True))
        write_job(self.site.root, "f" * 24, self.gid, state="succeeded", pid=own, pid_start_ticks=process_start_ticks(own))
        _, document, _ = self.site.call("gc")  # the deadline is far away: the release is finished, not expired
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_expiry_waits_for_a_pending_preparation_of_the_grant(self):
        own = os.getpid()
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        write_job(self.site.root, "e" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.site.clock.advance(901)
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("expired", True))
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertEqual(self.site.broker.cleaned, [])
        write_job(self.site.root, "e" * 24, self.gid, state="succeeded", pid=own, pid_start_ticks=process_start_ticks(own))
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.docker.containers, {})

    def test_object_with_a_foreign_owner_keeps_the_cleanup_pending(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "intruder", {"progon.grant": self.gid, "progon.owner": "mallory"})
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertTrue(self.site.stored(self.grant)["cleanup_pending"])
        self.site.docker.containers.clear()
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))

    def test_gc_finishes_a_release_that_could_not_finish_without_waiting_for_the_deadline(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "intruder", {"progon.grant": self.gid, "progon.owner": "mallory"})
        self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "cleanup_pending")
        self.assertEqual(self.site.stored(self.grant)["state"], "offered")  # not terminal, the deadline is far away
        self.site.docker.containers.clear()
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("released", False))

    def test_workdir_with_a_foreign_marker_is_not_removed(self):
        marker = self.site.root / "runs" / self.gid / ".owner"
        marker.write_text('{"grant_id": "%s", "owner": "mallory"}' % self.gid)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual(document["error"]["details"]["cause"], "ownership_mismatch")
        self.assertTrue(marker.exists())


class ReclaimImageTest(unittest.TestCase):
    """A directory of another uid is given back by the reclaim helper; its image may have been removed (protocol §3)."""

    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.cred = self.site.cred(self.grant)
        self.workdir = self.site.root / "runs" / self.grant["grant_id"]
        self.site.ok(self.site.call("upload", *self.cred, stdin=make_tar([("cache/file.txt", "file", b"x")])))
        self.reclaim = self.site.docker.images.pop("reclaim:1")  # removed from the host by someone else

    def release(self):
        with foreign_directory(self.site.docker, self.workdir / "repo" / "cache"):
            return self.site.call("release", *self.cred)

    def test_a_missing_reclaim_image_is_pulled_and_the_release_finishes(self):
        self.site.docker.registry["reclaim:1"] = self.reclaim
        code, document, _ = self.release()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.docker.pulls, [("reclaim:1", "linux/amd64")])
        self.assertEqual(len(self.site.docker.reclaims), 1)
        self.assertIn(self.reclaim["Id"], self.site.docker.created[-1])
        self.assertFalse(self.workdir.exists())
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("released", False))

    def test_a_failed_pull_keeps_the_cleanup_pending_with_the_reason(self):
        self.site.docker.pull_stderr = "Error response from daemon: pull access denied for reclaim"
        code, document, _ = self.release()
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        details = document["error"]["details"]
        self.assertEqual((details["cause"], details["image"], details["reason"]),
                         ("reclaim_failed", "reclaim:1", "registry_auth_denied"))
        self.assertEqual(self.site.docker.reclaims, [])
        self.assertTrue(self.workdir.exists())
        self.assertTrue(self.site.stored(self.grant)["cleanup_pending"])
        # The next release pulls again once the registry answers.
        self.site.docker.pull_stderr = None
        self.site.docker.registry["reclaim:1"] = self.reclaim
        code, document, _ = self.release()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(self.workdir.exists())

    def test_a_removal_stopped_half_way_without_a_record_goes_on_at_the_next_release(self):
        # The first release removes what the server may and stops at the directory of another uid; on a full disk
        # it cannot record that the removal started. The marker stays until the end, so the next release resumes.
        (self.workdir / "repo" / "kept.txt").write_bytes(b"k")
        self.site.docker.pull_stderr = "Error response from daemon: pull access denied for reclaim"
        with full_disk():
            code, document, _ = self.release()
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertFalse((self.workdir / "repo" / "kept.txt").exists())
        self.assertFalse(self.site.stored(self.grant).get("removal_started"))
        self.site.docker.pull_stderr = None
        self.site.docker.registry["reclaim:1"] = self.reclaim
        code, document, _ = self.release()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(self.workdir.exists())


class ReclaimScriptTest(unittest.TestCase):
    """The reclaim helper's script, run as the test user (a chown to one's own uid changes nothing)."""

    def test_the_script_walks_a_tree_deeper_than_the_recursion_limit(self):
        base = Path(tempfile.mkdtemp(prefix="progon-reclaim-test-"))
        self.addCleanup(force_remove, base)
        make_deep_tree(base)
        self.addCleanup(remove_deep_tree, base)
        completed = subprocess.run([sys.executable, "-I", "-B", "-c", release.RECLAIM_SCRIPT, str(base),
                                    str(os.getuid()), str(os.getgid())], capture_output=True, timeout=120)
        self.assertEqual((completed.returncode, completed.stdout), (0, b"ok"), completed.stderr[-400:])


class DiagnosticsTest(unittest.TestCase):
    def test_refusals_are_grouped_and_visible_after_release(self):
        site = Site(self)
        grant = site.grant()
        cred = site.cred(grant)
        site.start(grant, unknown=1)
        site.start(grant, unknown=2)
        site.call("release", *cred)
        code, document, _ = site.call("diagnostics", *cred)
        self.assertEqual(code, 0)
        self.assertEqual(document["state"], "released")
        groups = {g["error_code"]: g for g in document["refusal_digest"]["groups"]}
        self.assertEqual(groups["invalid_spec"]["count"], 2)
        self.assertFalse(document["refusal_digest"]["dropped"])
        self.assertLessEqual(len(document["events"]), 128)
        kinds = [event["kind"] for event in document["events"]]
        self.assertIn("released", kinds)

    def test_events_appended_by_another_component_appear(self):
        site = Site(self)
        grant = site.grant()
        store.append_event(site.root, grant["grant_id"], {"at": store.iso(site.clock()), "kind": "broker_refusal",
                                                          "code": "create_denied", "http_status": 403,
                                                          "message": "privileged"})
        _, document, _ = site.call("diagnostics", *site.cred(grant))
        groups = document["refusal_digest"]["groups"]
        self.assertIn({"error_code": "create_denied", "http_status": 403, "count": 1,
                       "last_event_time": store.iso(site.clock())}, groups)

    def test_diagnostics_answers_a_refusals_details(self):
        site = Site(self)
        grant = site.grant()
        numbers = {"used_cpu": 1.5, "used_memory_bytes": 1879048192, "requested_cpu": 1.0,
                   "requested_memory_bytes": 536870912, "limit_cpu": 2.0, "limit_memory_bytes": 2147483648}
        store.append_event(site.root, grant["grant_id"], {
            "at": store.iso(site.clock()), "kind": "broker_refusal", "code": "budget_exceeded", "http_status": 403,
            "message": "POST /containers/create: The grant's containers would exceed its CPU or memory",
            "details": numbers})
        _, document, _ = site.call("diagnostics", *site.cred(grant))
        refusals = [e for e in document["events"] if e["kind"] == "broker_refusal"]
        self.assertEqual([(e["code"], e["details"]) for e in refusals], [("budget_exceeded", numbers)])


    def test_diagnostics_is_read_only_secret_free_and_groups_only_refusals(self):
        # The view matches the export, writes nothing and holds no secrets.
        site = Site(self)
        grant = site.grant()
        gid = grant["grant_id"]
        site.start(grant, unknown=1)
        store.append_event(site.root, gid, {"at": store.iso(site.clock()), "kind": "broker_refusal",
                                            "code": "docker_api_error", "http_status": 409, "message": "conflict"})
        # an HTTP/2 connection the broker answered: kept in `events`, no refusal of the digest
        store.append_event(site.root, gid, {"at": store.iso(site.clock()), "kind": "broker_http2",
                                            "code": "grpc_unimplemented", "http_status": None, "message": "h2c"})
        store.append_event(site.root, gid, {"at": store.iso(site.clock()), "kind": "broker_client_gone",
                                            "code": "client_disconnected", "http_status": None, "message": "gone"})
        path = store.grant_path(site.root, gid)
        before = path.read_bytes()
        code, document, raw = site.call("diagnostics", *site.cred(grant))
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), before)
        for secret in (grant["token"], json.loads(before)["token_hash"]):
            self.assertNotIn(secret.encode(), raw)
        groups = {(g["error_code"], g["http_status"]): g["count"] for g in document["refusal_digest"]["groups"]}
        self.assertEqual(groups, {("invalid_spec", None): 1, ("docker_api_error", 409): 1})
        self.assertIn("broker_http2", [event["kind"] for event in document["events"]])
        self.assertIn("broker_client_gone", [event["kind"] for event in document["events"]])
        self.assertEqual((document["oom_killed_total"], document["last_oom_container"]), (0, None))

    def test_container_states_are_live_during_the_run_and_recorded_after_release(self):
        site = Site(self)
        grant = site.grant(cpu="4", memory="4096")
        gid = grant["grant_id"]
        cred = site.cred(grant)
        runner = site.ok(site.start(grant, cpu=1, memory_mib=1024))["container_id"]
        fixture = site.docker.add_container(store.name_prefix(gid) + "pg", {"progon.grant": gid,
                                                                            "progon.owner": "alice"})
        site.docker.containers[fixture]["Config"]["Image"] = "postgres:17"
        site.docker.finish(fixture, 137, oom_killed=True)
        _, document, _ = site.call("diagnostics", *cred)
        states = {c["name"]: c for c in document["containers"]}
        self.assertEqual(states["pg"], {"container_id": fixture[:12], "name": "pg", "image": "postgres:17",
                                        "state": "exited", "exit_code": 137, "oom_killed": True,
                                        "recorded_at": store.iso(site.clock()), "removed": False})
        runner_name = next(name for name, c in states.items() if c["container_id"] == runner[:12])
        self.assertEqual((states[runner_name]["state"], states[runner_name]["exit_code"]), ("running", None))
        site.docker.finish(runner, 3)
        site.ok(site.call("release", *cred))
        self.assertEqual(site.docker.list_containers("progon.grant=" + gid), [])
        _, document, _ = site.call("diagnostics", *cred)
        states = {c["name"]: c for c in document["containers"]}
        self.assertEqual({name: (c["state"], c["exit_code"], c["oom_killed"], c["removed"]) for name, c in states.items()},
                         {"pg": ("exited", 137, True, True), runner_name: ("exited", 3, False, True)})
        self.assertFalse(document["containers_dropped"])

    def test_oom_counters_count_each_oom_killed_container_once_and_never_go_down(self):
        site = Site(self)
        grant = site.grant(cpu="4", memory="4096")
        gid = grant["grant_id"]
        cred = site.cred(grant)
        site.ok(site.start(grant, cpu=1, memory_mib=1024))
        labels = {"progon.grant": gid, "progon.owner": "alice"}

        def counters():
            _, document, _ = site.call("diagnostics", *cred)
            return document["oom_killed_total"], document["last_oom_container"]

        self.assertEqual(counters(), (0, None))
        pg = site.docker.add_container(store.name_prefix(gid) + "pg", labels)
        site.docker.finish(pg, 137, oom_killed=True)
        self.assertEqual(counters(), (1, "pg"))
        self.assertEqual(counters(), (1, "pg"))  # seen again: the same container
        site.docker.containers.pop(pg)  # removed by the daemon (`--rm`) without any record of the server
        self.assertEqual(counters(), (1, "pg"))
        redis = site.docker.add_container(store.name_prefix(gid) + "redis", labels)
        site.docker.finish(redis, 137, oom_killed=True)
        site.ok(site.call("wait", *cred, "--seconds", "0"))  # a command that reconciles records it
        self.assertEqual(counters(), (2, "redis"))
        for number in range(store.MAX_CONTAINER_STATES + 2):  # the records of both are dropped
            store.append_container_state(site.root, gid, {"Id": "%012x" % (number + 1) + "0" * 52, "Name": "/other-%d" % number,
                                                          "State": {"Status": "exited", "ExitCode": 0}})
        _, document, _ = site.call("diagnostics", *cred)
        self.assertTrue(document["containers_dropped"])
        self.assertEqual((document["oom_killed_total"], document["last_oom_container"]), (2, "redis"))
        site.ok(site.call("release", *cred))
        self.assertEqual(counters(), (2, "redis"))

    def test_event_log_keeps_the_newest_128_and_reports_the_loss(self):
        site = Site(self)
        grant = site.grant()
        for number in range(130):
            store.append_event(site.root, grant["grant_id"], {"at": store.iso(site.clock()), "kind": "probe-%d" % number})
        _, document, _ = site.call("diagnostics", *site.cred(grant))
        self.assertEqual(len(document["events"]), 128)
        self.assertEqual(document["events"][-1]["kind"], "probe-129")
        self.assertTrue(document["refusal_digest"]["dropped"])


UNIT_TASK = "progon unit demo-unit-1"
LINE_KEYS = {"v", "kind", "grant_id", "at", "fseq"}


def history_lines(root, gid=None, kind=None):
    """Every line the history holds (of grant `gid`, of `kind`), in month and file order."""
    lines = []
    directory = history.history_dir(root)
    if directory.is_dir():
        for path in sorted(directory.glob("*" + history.SUFFIX)):
            lines.extend(history.read_file(path)[0])
    return [line for line in lines
            if (gid is None or line.get("grant_id") == gid) and (kind is None or line.get("kind") == kind)]


def normalized(value):
    """`value` as JSON text with every id (a run of 12 or more hex digits) as `H`: two sites give their grants and
    containers ids of their own."""
    return re.sub(r"[0-9a-f]{12,}", "H", json.dumps(value, sort_keys=True))


class HistoryLinesTest(unittest.TestCase):
    """The lines of a grant at its end (protocol §2, "Run history")."""

    def unit_grant(self, site, key="request-1"):
        return site.grant(key=key, task=UNIT_TASK)

    def run_container(self, site, grant):
        return site.stored(grant)["run_container"]

    def test_reporting_a_cleaned_grant_reuses_its_preparation_totals(self):
        site = Site(self)
        grant = self.unit_grant(site)
        site.ok(site.call("release", *site.cred(grant)))
        with mock.patch("progon_server.preparation.grant_jobs", side_effect=AssertionError("rescanned jobs")):
            site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                              "--base", "alice"))
        self.assertEqual(len(history_lines(site.root, grant["grant_id"], "outcome")), 1)

    def test_a_deferred_grant_line_keeps_its_terminal_month_and_post_end_outcome_stays_separate(self):
        for reported_after_release, legacy in ((False, False), (True, False), (False, True)):
            with self.subTest(reported_after_release=reported_after_release, legacy=legacy):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:50Z")
                grant = self.unit_grant(site)
                gid = grant["grant_id"]
                report = ["report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "3", "--base", "alice"]
                site.clock.advance(5)
                with held_history_lock(site.root):
                    if not reported_after_release:
                        site.ok(site.call(*report))
                    site.ok(site.call("release", *site.cred(grant)))
                    if reported_after_release:
                        site.ok(site.call(*report))
                if legacy:
                    old_record = site.stored(grant)
                    del old_record["client_outcome"]["after_end"]
                    store.write_grant(site.root, old_record)
                site.clock.advance(10)
                site.ok(site.call("gc"))
                rows, _ = history.read_file(history.month_path(site.root, "2026-11"))
                [line] = [row for row in rows if row.get("grant_id") == gid]
                self.assertEqual((line["kind"], line["at"]), ("grant", "2026-11-30T23:59:55Z"))
                self.assertEqual("outcome" in line, not reported_after_release)
                separate = history_lines(site.root, gid, "outcome")
                self.assertEqual(len(separate), int(reported_after_release))
                outcome = separate[0] if reported_after_release else line["outcome"]
                self.assertEqual(outcome["oseq"], 1)
                self.assertIn("base_cut", outcome)
                self.assertNotIn("base", outcome)
                self.assertNotIn("after_end", outcome)

    def test_a_legacy_terminal_record_uses_its_finish_time_then_its_creation_time(self):
        created = "2026-10-31T23:59:55Z"
        finished = "2026-11-01T00:00:05Z"
        for recorded_finish in (None, finished):
            with self.subTest(finished_at=recorded_finish):
                site = Site(self)
                site.clock.now = store.epoch(created)
                grant = self.unit_grant(site)
                site.clock.advance(20)
                with held_history_lock(site.root):
                    site.ok(site.call("release", *site.cred(grant)))
                record = site.stored(grant)
                record.pop("released_at")
                record["finished_at"] = recorded_finish
                store.write_grant(site.root, record)

                site.ok(site.call("gc"))

                expected_time = recorded_finish or created
                gid = grant["grant_id"]
                rows, _ = history.read_file(history.month_path(site.root, expected_time[:7]))
                [line] = [row for row in rows if row["grant_id"] == gid]
                self.assertEqual((line["kind"], line["at"]), ("grant", expected_time))

    def keep_once(self, site, cid, times=1):
        """`docker rm` of `cid` does nothing `times` times (None: always): its cleanup cannot finish."""
        real = site.docker.remove_container
        left = [times]

        def remove(ref):
            if ref == cid and (left[0] is None or left[0] > 0):
                if left[0] is not None:
                    left[0] -= 1
                return
            real(ref)

        site.docker.remove_container = remove

    # ---- one `grant` line per terminal transition ----------------------------

    def path_release(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        site.docker.finish(self.run_container(site, grant), 3)
        site.ok(site.call("release", *site.cred(grant)))
        return grant, "released", True, 3

    def path_operator_release(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        site.ok(site.call("release", "--grant", grant["grant_id"], "--force", "--reason", "lost its token"))
        return grant, "released", True, None

    def path_upload_late(self, site):
        grant = self.unit_grant(site)
        site.clock.advance(901)  # past activation_seconds = 900
        code, _, _ = site.call("upload", *site.cred(grant), stdin=make_tar([("a.txt", "file", b"a")]))
        self.assertNotEqual(code, 0)
        return grant, "expired:activation", False, None

    def path_wait_late(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        site.clock.advance(10_000)  # past the lease deadline
        code, document, _ = site.call("wait", *site.cred(grant), "--seconds", "0")
        self.assertEqual(document["error"]["code"], "grant_expired")
        return grant, "expired:lease", True, None

    def path_gc_detached(self, site):
        grant = self.unit_grant(site)
        site.clock.advance(901)
        self.unit_grant(site, key="request-2")  # its acquire starts the detached gc pass (in place here)
        return grant, "expired:activation", False, None

    def path_drain_status(self, site):
        grant = self.unit_grant(site)
        site.clock.advance(901)
        site.ok(site.call("drain", "--status"))
        return grant, "expired:activation", False, None

    def test_each_terminal_transition_writes_one_grant_line_with_the_facts_and_its_end(self):
        paths = (self.path_release, self.path_operator_release, self.path_upload_late, self.path_wait_late,
                 self.path_gc_detached, self.path_drain_status)
        for path in paths:
            with self.subTest(path=path.__name__):
                site = Site(self)
                grant, end, started, exit_code = path(site)
                lines = history_lines(site.root, grant["grant_id"])
                self.assertEqual([line["kind"] for line in lines], ["grant"])
                line = lines[0]
                # a grant acquired without --repository has no `repository` fact
                self.assertEqual(set(line), set(history.FACT_KEYS) - {"repository"} | LINE_KEYS)
                stored = site.stored(grant)
                self.assertEqual((line["end"], line["started"], line["exit_code"], line["fseq"]),
                                 (end, started, exit_code, 1))
                self.assertEqual((line["owner"], line["project"], line["run_kind"], line["cpu"], line["memory_mib"],
                                  line["disk_mib"]), ("alice", "demo", "unit", 2.0, 2048, 1024))
                self.assertEqual((line["acquired_at"], line["ended_at"], line["started_at"], line["finished_at"]),
                                 (store.iso(START), stored["released_at"], stored["started_at"],
                                  stored["finished_at"]))
                self.assertIsNotNone(line["ended_at"])
                self.assertEqual(started, line["started_at"] is not None)

    def test_no_line_is_written_before_the_terminal_state_is_on_record(self):
        site = Site(self)
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        with mock.patch.object(store, "write_grant", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            code, document, _ = site.call("release", *site.cred(grant))
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertFalse(grants.is_terminal(site.stored(grant)))
        self.assertEqual(history_lines(site.root, grant["grant_id"]), [])
        site.ok(site.call("gc"))
        lines = history_lines(site.root, grant["grant_id"])
        self.assertEqual([(line["kind"], line["end"]) for line in lines], [("grant", "released")])

    # ---- the start is what the server saw ------------------------------------

    def test_a_start_is_a_recorded_start_or_a_recorded_state_of_a_run_that_ran(self):
        cid = "c" * 64
        base = {"state": "released", "started_at": None, "run_container": None, "container_states": {}}
        cases = {
            "an image preparation failed, nothing started": (dict(base), False),
            "a container made, never started": (dict(base, run_container=cid,
                                                     container_states={cid[:12]: {"state": "created"}}), False),
            "a container in a state Docker did not tell": (dict(base, run_container=cid,
                                                               container_states={cid[:12]: {"state": "unknown"}}),
                                                          False),
            "a container id alone": (dict(base, run_container=cid), False),
            "running, its start not recorded": (dict(base, run_container=cid,
                                                     container_states={cid[:12]: {"state": "running"}}), True),
            "exited, its start not recorded": (dict(base, run_container=cid,
                                                    container_states={cid[:12]: {"state": "exited"}}), True),
            "the start recorded, no state kept": (dict(base, run_container=cid, started_at=store.iso(START)), True),
        }
        for name, (grant, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(history.started(grant), expected)

    def test_a_refused_docker_start_leaves_a_grant_that_never_started(self):
        site = Site(self)
        grant = self.unit_grant(site)

        def refuse(cid):
            raise ProgonError("docker_error", "docker start failed", {"command": "start"})

        site.docker.start = refuse
        self.assertNotEqual(site.start(grant)[0], 0)
        self.assertIsNotNone(self.run_container(site, grant))
        site.ok(site.call("release", *site.cred(grant)))
        line = history_lines(site.root, grant["grant_id"], "grant")[0]
        self.assertEqual((line["started"], line["started_at"]), (False, None))

    def test_a_run_whose_start_was_not_recorded_started_with_no_known_duration(self):
        site = Site(self)
        grant = self.unit_grant(site)
        real_start, real_write = site.docker.start, store.write_grant
        started = []

        def start(cid):
            real_start(cid)
            started.append(cid)

        def write_grant(root, record):
            if started:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(root, record)

        site.docker.start = start
        with mock.patch.object(store, "write_grant", write_grant):
            self.assertNotEqual(site.start(grant)[0], 0)
        self.assertIsNone(site.stored(grant)["started_at"])
        site.ok(site.call("release", *site.cred(grant)))
        line = history_lines(site.root, grant["grant_id"], "grant")[0]
        self.assertEqual((line["started"], line["started_at"]), (True, None))

    def test_a_mark_that_could_not_be_stored_is_continued_from_the_lines_already_written(self):
        site = Site(self)
        grant = self.unit_grant(site)
        gid = grant["grant_id"]
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                            {"progon.grant": gid, "progon.owner": "alice"}, status="exited")
        self.keep_once(site, fixture)
        real_write, failed = store.write_grant, []

        def write_grant(root, record):  # the record with the first mark cannot be stored (a full disk)
            if record.get("history_mark") and not failed:
                failed.append(record["history_mark"]["fseq"])
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(root, record)

        site.clock.advance(10_000)  # past the lease deadline: the cleanup stays pending
        with mock.patch.object(store, "write_grant", write_grant):
            site.call("wait", *site.cred(grant), "--seconds", "0")
        self.assertEqual(failed, [1])  # the grant line of fseq 1 is written, the record does not say so
        site.docker.containers[fixture]["State"]["OOMKilled"] = True
        site.ok(site.call("gc"))  # the cleanup ends, an OOM is learnt: the facts changed
        lines = history_lines(site.root, gid)
        fseqs = [line["fseq"] for line in lines]
        self.assertEqual([line["kind"] for line in lines], ["grant"] + ["update"] * (len(lines) - 1))
        self.assertEqual(fseqs, list(range(1, len(lines) + 1)))  # never a second line of one fseq
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual((lines[-1]["cleanup_pending"], lines[-1]["oom"]), (False, True))
        self.assertEqual(site.stored(grant)["history_mark"]["fseq"], fseqs[-1])
        from progon_server import stats
        [merged] = stats.merge(site.root, [], lines)  # asked once the record is gone
        self.assertEqual((merged["cleanup_pending"], merged["oom"]), (False, True))

    # ---- later facts: one `update` -------------------------------------------

    def test_facts_found_in_later_cleanup_make_one_update_line(self):
        site = Site(self)
        grant = self.unit_grant(site)
        gid = grant["grant_id"]
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                            {"progon.grant": gid, "progon.owner": "alice"}, status="exited")
        self.keep_once(site, fixture)
        site.clock.advance(10_000)  # past the lease deadline
        site.call("wait", *site.cred(grant), "--seconds", "0")
        first = history_lines(site.root, gid)
        self.assertEqual([(line["kind"], line["cleanup_pending"], line["oom"]) for line in first],
                         [("grant", True, False)])
        self.assertEqual(first[0]["preparation_seconds"], {})
        site.docker.containers[fixture]["State"]["OOMKilled"] = True
        write_job(site.root, "a" * 24, gid, state="succeeded", kind="pull",
                  started_at=store.iso(site.clock() - 3), finished_at=store.iso(site.clock()))
        site.ok(site.call("gc"))
        lines = history_lines(site.root, gid)
        self.assertEqual(len(lines), 2)
        update = lines[1]
        self.assertEqual(update["kind"], "update")
        self.assertEqual({key: update[key] for key in set(update) - LINE_KEYS},
                         {"cleanup_pending": False, "oom": True, "oom_total": 1, "preparation_seconds": {"pull": 3}})
        self.assertEqual(update["fseq"], 2)
        stored = site.stored(grant)
        self.assertEqual(stored["history_mark"],
                         {"fseq": 2, "facts": history.facts(site.root, stored), "outcome_oseq": None,
                          "files": [history.month_of(site.clock())]})
        site.ok(site.call("gc"))
        self.assertEqual(len(history_lines(site.root, gid)), 2)

    # ---- the critical paths never wait for the history ------------------------

    def fill_events(self, site, grant):
        """The grant's event window full (older events dropped)."""
        stored = site.stored(grant)
        stored["events"] = [store.make_event(site.clock(), "note", None, None, "filler %d" % index)
                            for index in range(store.MAX_EVENTS)]
        stored["events_dropped"] = True
        store.write_grant(site.root, stored)

    def critical_release(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        self.fill_events(site, grant)
        return grant, lambda: site.call("release", *site.cred(grant))

    def critical_retry(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(grant["grant_id"]) + "fixture",
                                            {"progon.grant": grant["grant_id"], "progon.owner": "alice"})
        self.keep_once(site, fixture)
        self.assertEqual(site.call("release", *site.cred(grant))[1]["error"]["code"], "cleanup_pending")
        self.fill_events(site, grant)
        return grant, lambda: site.call("release", *site.cred(grant))

    def critical_cleanup_failed(self, site):
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(grant["grant_id"]) + "fixture",
                                            {"progon.grant": grant["grant_id"], "progon.owner": "alice"})
        self.keep_once(site, fixture, times=None)
        self.fill_events(site, grant)
        site.clock.advance(10_000)  # past the lease deadline: the expiry's cleanup fails and ends the grant
        return grant, lambda: site.call("wait", *site.cred(grant), "--seconds", "0")

    def critical_diagnostics(self, site):
        grant = self.unit_grant(site)
        gid = grant["grant_id"]
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                            {"progon.grant": gid, "progon.owner": "alice"}, status="exited")
        site.docker.containers[fixture]["State"]["OOMKilled"] = True
        self.fill_events(site, grant)
        real_inspect = site.docker.inspect_container
        armed = [True]

        def inspect(ref, timeout=None):
            if armed and ref == fixture:
                armed.clear()  # another process ends the grant while diagnostics looks
                record = store.read_grant(site.root, gid)
                record.update(state="released", released_at=store.iso(site.clock()))
                store.write_grant(site.root, record)
            return real_inspect(ref, timeout)

        site.docker.inspect_container = inspect
        return grant, lambda: site.call("diagnostics", *site.cred(grant))

    def history_held(self, site):
        return held_history_lock(site.root)

    def history_full(self, site):
        return failing_open(lambda path: path.endswith(history.SUFFIX))

    def history_disabled(self, site):
        os.unlink(history.meta_path(site.root))
        return failing_open(lambda path: path.startswith(str(history.meta_path(site.root)) + ".tmp-"))

    def test_a_held_full_or_disabled_history_neither_delays_nor_changes_a_critical_path(self):
        paths = (self.critical_release, self.critical_retry, self.critical_cleanup_failed, self.critical_diagnostics)
        states = (self.history_held, self.history_full, self.history_disabled)
        for path in paths:
            control = Site(self)
            grant, call = path(control)
            code, document, _ = call()
            expected = (code, normalized(document))
            expected_events = normalized((control.stored(grant)["events"], control.stored(grant)["events_dropped"]))
            self.assertEqual([line["kind"] for line in history_lines(control.root, grant["grant_id"])], ["grant"],
                             path.__name__)
            for state in states:
                with self.subTest(path=path.__name__, history=state.__name__):
                    site = Site(self)
                    grant, call = path(site)
                    guard = HistoryLockGuard(site.root)
                    with state(site), guard.watching():
                        code, document, _ = call()
                    self.assertEqual(guard.violations, [])
                    self.assertLessEqual(guard.attempts, 1)
                    self.assertEqual((code, normalized(document)), expected)
                    stored = site.stored(grant)
                    self.assertEqual(normalized((stored["events"], stored["events_dropped"])), expected_events)
                    self.assertNotIn("history_mark", stored)
                    self.assertTrue(grants.is_terminal(stored))
                    self.assertEqual(history_lines(site.root, grant["grant_id"]), [])
                    site.ok(site.call("gc"))
                    self.assertEqual([line["kind"] for line in history_lines(site.root, grant["grant_id"])][:1],
                                     ["grant"])

    def test_a_line_is_written_while_the_global_and_the_preparation_locks_are_held(self):
        site = Site(self)
        grant = self.unit_grant(site)
        site.ok(site.start(grant))
        held = []
        for path in (store.state_dir(site.root) / "lock", preparation.lock_path(site.root)):
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.append(fd)
        results = []
        worker = threading.Thread(target=lambda: results.append(site.call("release", *site.cred(grant))),
                                  daemon=True)
        worker.start()
        worker.join(20)
        self.assertFalse(worker.is_alive(), "the release waited for a lock it must not take")
        self.assertEqual(results[0][0], 0, results[0][1])
        self.assertEqual([line["kind"] for line in history_lines(site.root, grant["grant_id"])], ["grant"])

    # ---- broker refusals and image preparation --------------------------------

    def test_broker_refusals_are_those_a_client_counts_and_incomplete_when_events_were_dropped(self):
        site = Site(self)
        grant = self.unit_grant(site)
        stored = site.stored(grant)
        refusal = {"at": store.iso(site.clock()), "kind": store.REFUSAL_KIND, "http_status": 403}
        stored["events"] += [dict(refusal, code="policy_denied", message="POST /containers/create: denied"),
                             dict(refusal, code="policy_denied", message="POST /networks/create: denied"),
                             dict(refusal, code="not_found", message="GET /containers/x/json: no such container"),
                             dict(refusal, code="policy_denied", message="GET /_ping: denied")]
        stored["events_dropped"] = True
        store.write_grant(site.root, stored)
        self.assertEqual(sum(1 for event in stored["events"] if store.counted_refusal(event)), 2)
        site.ok(site.call("release", *site.cred(grant)))
        line = history_lines(site.root, grant["grant_id"], "grant")[0]
        self.assertEqual((line["broker_refusals"], line["broker_refusals_incomplete"]), (2, True))
        other = self.unit_grant(site, key="request-2")
        site.ok(site.call("release", *site.cred(other)))
        line = history_lines(site.root, other["grant_id"], "grant")[0]
        self.assertEqual((line["broker_refusals"], line["broker_refusals_incomplete"]), (0, False))

    def test_image_preparation_seconds_are_the_grants_own_by_kind(self):
        site = Site(self)
        grant = self.unit_grant(site)
        gid = grant["grant_id"]
        begun = "2026-11-16T08:57:57+00:00"
        write_job(site.root, "a" * 24, gid, state="succeeded", kind="pull", started_at=begun,
                  finished_at="2026-11-16T08:58:27+00:00")
        write_job(site.root, "b" * 24, gid, state="failed", kind="build", started_at=begun,
                  finished_at="2026-11-16T08:59:27+00:00")
        write_job(site.root, "c" * 24, gid, state="succeeded", kind="build", started_at=begun,
                  finished_at="2026-11-16T08:57:59+00:00")
        write_job(site.root, "d" * 24, "f" * 32, state="succeeded", kind="pull", started_at=begun,
                  finished_at="2026-11-16T09:57:57+00:00")  # another grant's
        site.ok(site.call("release", *site.cred(grant)))
        line = history_lines(site.root, gid, "grant")[0]
        self.assertEqual(line["preparation_seconds"], {"pull": 30, "build": 92})



DAY = 86400


@contextlib.contextmanager
def fsync_failing(*paths):
    """`os.fsync` fails (EIO) on the descriptors of `paths` and works on every other."""
    real = os.fsync
    targets = {str(path) for path in paths}

    def fsync(fd):
        if fd_path(fd) in targets:
            raise OSError(errno.EIO, "Input/output error")
        return real(fd)

    with mock.patch("os.fsync", fsync):
        yield


class GcHistoryTest(unittest.TestCase):
    """gc and the run history (protocol §2, §3 `gc`): missing lines, deletion after a durability point, months."""

    def unit_grant(self, site, key):
        return site.grant(key=key, task=UNIT_TASK)

    def keep_always(self, site, cid):
        real = site.docker.remove_container
        site.docker.remove_container = lambda ref: None if ref == cid else real(ref)

    def gc(self, site):
        return site.ok(site.call("gc"))

    def test_gc_reads_preparation_jobs_once_for_multiple_missing_history_lines(self):
        site = Site(self)
        first = self.unit_grant(site, "request-1")
        second = self.unit_grant(site, "request-2")
        begun = "2026-11-16T08:57:57+00:00"
        write_job(site.root, "a" * 24, first["grant_id"], state="succeeded", kind="pull", started_at=begun,
                  finished_at="2026-11-16T08:58:00+00:00")
        write_job(site.root, "b" * 24, second["grant_id"], state="succeeded", kind="pull", started_at=begun,
                  finished_at="2026-11-16T08:58:08+00:00")
        with held_history_lock(site.root):
            for grant in (first, second):
                site.ok(site.call("release", *site.cred(grant)))

        with mock.patch.object(preparation, "list_jobs", wraps=preparation.list_jobs) as list_jobs:
            result = self.gc(site)

        list_jobs.assert_called_once_with(site.root)
        self.assertEqual(result["history"]["errors"], [])
        for grant, seconds in ((first, 3), (second, 11)):
            [line] = history_lines(site.root, grant["grant_id"], "grant")
            self.assertEqual(line["preparation_seconds"], {"pull": seconds})

    def test_gc_first_publishes_all_preparations_of_a_grant_cleaned_during_the_pass(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                site = Site(self)
                first, later = sorted((self.unit_grant(site, "request-1"), self.unit_grant(site, "request-2")),
                                      key=lambda grant: grant["grant_id"])
                later_id = later["grant_id"]
                started = "2027-01-15T08:00:00+00:00"
                write_job(site.root, "a" * 24, later_id, state="running", kind="pull", started_at=started)
                with held_history_lock(site.root):
                    site.ok(site.call("release", *site.cred(first)))
                    if expired:
                        site.clock.advance(901)
                        with mock.patch.object(site.broker, "cleanup",
                                               side_effect=ProgonError("docker_unavailable", "cleanup failed")):
                            self.gc(site)
                        record = site.stored(later)
                        self.assertEqual((record["state"], record["cleanup_pending"]), ("expired", True))
                inventory = site.docker.labelled_grants

                def finish_preparation_and_release(*args):
                    write_job(site.root, "a" * 24, later_id, state="succeeded", kind="pull", started_at=started,
                              finished_at="2027-01-15T08:00:13+00:00")
                    with held_history_lock(site.root):
                        site.ok(site.call("release", *site.cred(later)))
                    self.assertEqual(history_lines(site.root, later_id), [])
                    return inventory(*args)

                with mock.patch.object(site.docker, "labelled_grants", side_effect=finish_preparation_and_release):
                    self.gc(site)
                [line] = history_lines(site.root, later_id, "grant")
                self.assertFalse(line["cleanup_pending"])
                self.assertEqual(line["preparation_seconds"], {"pull": 13})

    # ---- a record stays while its facts are not in the history for good --------

    def retention_scenario(self, site, history_held_at_release):
        """An old released grant past retention_days, one that expires in the pass and one whose cleanup stays
        pending; returns the old one."""
        site.spawned = []  # acquire's detached passes are recorded, not run: the test's pass is the only one
        old = self.unit_grant(site, "request-1")
        if history_held_at_release:
            with held_history_lock(site.root):
                site.ok(site.call("release", *site.cred(old)))
        else:
            site.ok(site.call("release", *site.cred(old)))
        site.clock.advance(8 * DAY)  # past retention_days = 7
        self.unit_grant(site, "request-2")
        stuck = self.unit_grant(site, "request-3")
        site.ok(site.start(stuck))
        fixture = site.docker.add_container(store.name_prefix(stuck["grant_id"]) + "fixture",
                                            {"progon.grant": stuck["grant_id"], "progon.owner": "alice"})
        self.keep_always(site, fixture)
        self.assertEqual(site.call("release", *site.cred(stuck))[1]["error"]["code"], "cleanup_pending")
        site.clock.advance(901)  # request-2 past its activation window
        return old

    def state_unwritable(self, site):
        return failing_open(lambda path: path.endswith(history.SUFFIX))

    def state_fsync_failing(self, site):
        return fsync_failing(history.history_dir(site.root), history.month_path(site.root, history.month_of(START)),
                             history.month_path(site.root, history.month_of(site.clock())))

    def state_disabled(self, site):
        os.unlink(history.meta_path(site.root))
        return failing_open(lambda path: path.startswith(str(history.meta_path(site.root)) + ".tmp-"))

    def test_a_record_whose_facts_are_not_durable_in_the_history_stays_and_the_rest_of_the_pass_is_unchanged(self):
        states = ((self.state_unwritable, True, "history_write_failed"),
                  (self.state_fsync_failing, False, "history_fsync_failed"),
                  (self.state_disabled, False, "history_disabled"))
        for state, held, code in states:
            with self.subTest(history=state.__name__):
                control = Site(self)
                old = self.retention_scenario(control, held)
                swept = self.gc(control)
                self.assertIn({"grant_id": old["grant_id"], "action": "deleted"}, swept["removed"])
                drained = control.ok(control.call("drain", "--status"))
                expected = (normalized([entry for entry in swept["removed"] if entry["action"] != "deleted"]),
                            normalized(swept["pending"]),
                            normalized((drained["empty"], drained["gc_pending"], drained["live_grants"])))

                site = Site(self)
                old = self.retention_scenario(site, held)
                with state(site):
                    swept = self.gc(site)
                    drained = site.ok(site.call("drain", "--status"))
                self.assertNotIn("deleted", [entry["action"] for entry in swept["removed"]])
                self.assertEqual((normalized([entry for entry in swept["removed"] if entry["action"] != "deleted"]),
                                  normalized(swept["pending"]),
                                  normalized((drained["empty"], drained["gc_pending"], drained["live_grants"]))),
                                 expected)
                self.assertIn({"grant_id": old["grant_id"], "code": code}, swept["history"]["errors"])
                self.assertNotIn(old["grant_id"], [entry["grant_id"] for entry in swept["pending"]])
                self.assertIsNotNone(site.stored(old))
                swept = self.gc(site)
                self.assertIn({"grant_id": old["grant_id"], "action": "deleted"}, swept["removed"])
                self.assertEqual([line["kind"] for line in history_lines(site.root, old["grant_id"])], ["grant"])

    def test_a_held_history_lock_holds_up_no_pass_and_leaves_the_record_to_the_next_one(self):
        site = Site(self)
        old = self.retention_scenario(site, True)  # its release wrote no line: the line is gc's to write
        results = []
        with held_history_lock(site.root):  # another writer holds the history all along
            worker = threading.Thread(target=lambda: results.append(
                (site.call("gc"), site.call("drain", "--status"))), daemon=True)
            worker.start()
            worker.join(30)
            self.assertFalse(worker.is_alive(), "gc waited for the history lock")
        (code, swept, _), (status_code, _, _) = results[0]
        self.assertEqual((code, status_code), (0, 0))
        self.assertNotIn({"grant_id": old["grant_id"], "action": "deleted"}, swept["removed"])
        self.assertIn("expired", [entry["action"] for entry in swept["removed"]])  # the others' work is done
        self.assertEqual(swept["history"]["errors"], [])  # a busy history is no error: it is the next pass's
        self.assertIsNotNone(site.stored(old))
        swept = self.gc(site)
        self.assertIn({"grant_id": old["grant_id"], "action": "deleted"}, swept["removed"])
        self.assertEqual([line["kind"] for line in history_lines(site.root, old["grant_id"])], ["grant"])

    # ---- one `grant` line, whatever the passes ---------------------------------

    def test_passes_one_after_another_or_at_once_write_a_grants_line_once(self):
        site = Site(self)
        site.spawned = []
        grant = self.unit_grant(site, "request-1")
        with held_history_lock(site.root):
            site.ok(site.call("release", *site.cred(grant)))
        self.assertEqual(history_lines(site.root, grant["grant_id"]), [])
        results = []
        workers = [threading.Thread(target=lambda: results.append(site.call("gc")), daemon=True) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(60)
        self.assertEqual([result[0] for result in results], [0, 0])
        self.gc(site)
        self.gc(site)
        lines = history_lines(site.root, grant["grant_id"])
        self.assertEqual([(line["kind"], line["fseq"]) for line in lines], [("grant", 1)])
        self.assertEqual(site.stored(grant)["history_mark"]["fseq"], 1)

    # ---- records of an older server ------------------------------------------

    def test_a_terminal_record_of_an_older_server_gets_a_line_whose_end_is_unknown(self):
        site = Site(self)
        site.spawned = []
        grant = self.unit_grant(site, "request-1")
        os.unlink(history.meta_path(site.root))
        meta_tmp = str(history.meta_path(site.root)) + ".tmp-"
        with failing_open(lambda path: path.startswith(meta_tmp)):
            site.ok(site.call("release", *site.cred(grant)))
        record = site.stored(grant)
        record["state"] = "expired"
        for key in ("expired_reason", "history_mark"):
            record.pop(key, None)
        store.write_grant(site.root, record)
        self.gc(site)
        lines = history_lines(site.root, grant["grant_id"])
        self.assertEqual([(line["kind"], line["end"]) for line in lines], [("grant", "unknown")])
        self.assertEqual(history_lines(site.root, grant["grant_id"], "outcome"), [])

    # ---- months past history_months -------------------------------------------

    def months_site(self, moment):
        site = Site(self)
        site.spawned = []  # acquire's detached passes are recorded, not run
        site.clock.now = store.epoch(moment)
        site.ok(site.call("status", "--owner", "alice"))  # enables the history
        meta = json.loads(history.meta_path(site.root).read_bytes())
        meta["months"] = sorted(meta["months"] + ["2026-05", "2026-06", "2026-08"])
        store.write_json(history.meta_path(site.root), meta)
        for month in ("2026-06", "2026-07", "2026-08"):
            history.month_path(site.root, month).write_bytes(history.encode({"v": 1, "kind": "grant",
                                                                             "grant_id": month}))
        return site

    def test_a_month_goes_from_meta_first_then_its_file_once_its_last_moment_is_past_retention(self):
        site = self.months_site("2026-12-31T23:59:59Z")
        swept = self.gc(site)
        self.assertEqual(swept["history"], {"errors": [], "removed_months": ["2026-05"]})  # listed, no file
        self.assertTrue(history.month_path(site.root, "2026-06").exists())

        site.clock.now = store.epoch("2027-01-01T00:00:00Z")
        meta = history.meta_path(site.root)
        at_unlink = []
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if os.fspath(path).endswith(history.SUFFIX):
                at_unlink.append(json.loads(meta.read_bytes())["months"])
            return real_unlink(path, *args, **kwargs)

        with mock.patch("os.unlink", unlink):
            swept = self.gc(site)
        self.assertEqual(swept["history"], {"errors": [], "removed_months": ["2026-06"]})
        self.assertTrue(at_unlink and all("2026-06" not in months for months in at_unlink))
        self.assertFalse(history.month_path(site.root, "2026-06").exists())

        site.clock.now = store.epoch("2027-02-01T00:00:00Z")  # 2026-07: a file no entry names
        swept = self.gc(site)
        self.assertEqual(swept["history"]["removed_months"], ["2026-07"])
        months = json.loads(meta.read_bytes())["months"]
        self.assertEqual([month for month in months if month < "2026-09"], ["2026-08"])
        self.assertTrue(history.month_path(site.root, "2026-08").exists())
        self.assertEqual(self.gc(site)["history"], {"errors": [], "removed_months": []})

    def test_parallel_passes_remove_a_month_without_errors(self):
        site = self.months_site("2027-01-01T00:00:00Z")
        results = []
        workers = [threading.Thread(target=lambda: results.append(site.call("gc")), daemon=True) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(60)
        self.assertEqual([result[0] for result in results], [0, 0])
        self.assertEqual([result[1]["history"]["errors"] for result in results], [[], []])
        self.assertEqual(sorted(month for result in results for month in result[1]["history"]["removed_months"]),
                         ["2026-05", "2026-06"])
        self.assertFalse(history.month_path(site.root, "2026-06").exists())

    def test_a_failed_removal_of_months_changes_neither_removed_nor_pending(self):
        control = self.months_site("2027-01-01T00:00:00Z")
        grant = self.unit_grant(control, "request-1")
        control.clock.advance(901)
        expected = self.gc(control)
        site = self.months_site("2027-01-01T00:00:00Z")
        grant = self.unit_grant(site, "request-1")
        site.clock.advance(901)
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if os.fspath(path).endswith(history.SUFFIX):
                raise OSError(errno.EACCES, "Permission denied", os.fspath(path))
            return real_unlink(path, *args, **kwargs)

        with mock.patch("os.unlink", unlink):
            swept = self.gc(site)
        self.assertEqual((normalized(swept["removed"]), normalized(swept["pending"])),
                         (normalized(expected["removed"]), normalized(expected["pending"])))
        self.assertEqual(swept["history"]["errors"], [{"grant_id": None, "code": "history_write_failed"}])
        self.assertTrue(history.month_path(site.root, "2026-06").exists())
        self.assertEqual(self.gc(site)["history"]["removed_months"], ["2026-06"])  # a file no entry names

    # ---- the deletion reads the record again -----------------------------------

    def test_a_fact_that_changed_after_the_first_sync_is_in_the_history_before_the_record_goes(self):
        site = Site(self)
        site.spawned = []
        grant = self.unit_grant(site, "request-1")
        gid = grant["grant_id"]
        site.ok(site.call("release", *site.cred(grant)))
        site.clock.advance(8 * DAY)
        real = site.docker.labelled_grants
        armed = [True]

        def labelled_grants(key):
            if armed:
                armed.clear()  # a broker records an OOM-killed container of the grant meanwhile
                store.append_container_state(site.root, gid, {
                    "Id": "e" * 64, "Name": "/" + store.name_prefix(gid) + "sidecar",
                    "Config": {"Image": "x", "Labels": {}},
                    "State": {"Status": "exited", "ExitCode": 137, "OOMKilled": True}})
            return real(key)

        site.docker.labelled_grants = labelled_grants
        swept = self.gc(site)
        self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
        self.assertIsNone(store.read_grant(site.root, gid))
        lines = history_lines(site.root, gid)
        self.assertEqual([line["kind"] for line in lines], ["grant", "update"])
        self.assertEqual((lines[1]["oom"], lines[1]["oom_total"]), (True, 1))

    # ---- the durability point spans every month of the grant's lines -------------

    def test_gc_keeps_a_grant_when_its_marked_history_row_is_missing(self):
        for missing_month in (True, False):
            with self.subTest(missing_month=missing_month):
                site = Site(self)
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("release", *site.cred(grant)))
                month = history.month_path(site.root, history.month_of(site.clock()))
                saved = month.read_bytes()
                if missing_month:
                    month.unlink()
                else:
                    month.write_bytes(b"")
                site.clock.advance(8 * DAY)
                result = self.gc(site)
                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                self.assertIsNotNone(store.read_grant(site.root, gid))
                month.write_bytes(saved)
                result = self.gc(site)
                self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])

    def test_gc_keeps_a_grant_if_its_latest_marked_outcome_is_missing(self):
        for after_end in (False, True):
            with self.subTest(after_end=after_end):
                site = Site(self)
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                                  "--base", "alice"))
                site.ok(site.call("release", *site.cred(grant)))
                if after_end:
                    site.ok(site.call("report", *site.cred(grant), "--verdict", "FAILED", "--waited-seconds", "1",
                                      "--base", "alice"))
                month = history.month_path(site.root, history.month_of(site.clock()))
                saved = month.read_bytes()
                [grant_line] = history_lines(site.root, gid, "grant")
                if not after_end:
                    del grant_line["outcome"]
                month.write_bytes(history.encode(grant_line))
                site.clock.advance(8 * DAY)

                result = self.gc(site)
                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                self.assertIsNotNone(store.read_grant(site.root, gid))

                month.write_bytes(saved)
                result = self.gc(site)
                self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])
                self.assertIsNone(store.read_grant(site.root, gid))

    def test_gc_recovers_an_unlisted_month_from_a_settled_legacy_mark(self):
        cases = (
            ("2026-12-09T00:00:00Z", [("grant", None), ("outcome", 1)]),
            ("2027-06-01T00:00:00Z", [("outcome", 1)]),
        )
        for collected_at, retained in cases:
            with self.subTest(collected_at=collected_at):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:55Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("release", *site.cred(grant)))
                site.clock.advance(10)
                site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                                  "--base", "alice"))
                record = site.stored(grant)
                # An older writer could persist the recovered outcome sequence without its month.
                record["history_mark"]["files"] = ["2026-11"]
                store.write_grant(site.root, record)
                site.clock.now = store.epoch(collected_at)

                with fsync_failing(history.month_path(site.root, "2026-12")):
                    result = self.gc(site)
                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                self.assertIsNotNone(site.stored(grant))

                result = self.gc(site)
                self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])
                self.assertEqual([(line["kind"], line.get("oseq")) for line in history_lines(site.root, gid)], retained)

    def test_gc_does_not_count_a_non_integer_history_sequence_as_a_marked_row(self):
        for invalid_sequence in (1, 2):
            with self.subTest(invalid_sequence=invalid_sequence):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:55Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("release", *site.cred(grant)))
                if invalid_sequence == 1:
                    [initial] = history_lines(site.root, gid, "grant")
                    history.month_path(site.root, "2026-11").write_bytes(history.encode(dict(initial, fseq=1.0)))
                else:
                    site.clock.advance(10)
                    record = site.stored(grant)
                    record["history_mark"]["fseq"] = 2
                    store.write_grant(site.root, record)
                    invalid = {"v": 1, "kind": "update", "grant_id": gid, "at": store.iso(site.clock()), "fseq": 2.0}
                    history.month_path(site.root, "2026-12").write_bytes(history.encode(invalid))
                site.clock.advance(8 * DAY)

                result = self.gc(site)

                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                self.assertIsNotNone(site.stored(grant))

    def test_gc_accepts_a_pruned_unmarked_base_month_only_with_the_retained_marked_history(self):
        for retained_state in ("complete", "missing file", "missing outcome sequence", "missing unexpired base"):
            with self.subTest(retained_state=retained_state):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:55Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("release", *site.cred(grant)))
                site.clock.advance(10)
                site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                                  "--base", "alice"))
                record = site.stored(grant)
                record["history_mark"]["files"] = ["2026-12"]  # a legacy sync recovered the initial sequence only
                store.write_grant(site.root, record)
                if retained_state == "missing unexpired base":
                    site.clock.advance(8 * DAY)
                    base = history.month_path(site.root, "2026-11")
                    base.rename(base.with_suffix(".missing"))
                else:
                    site.clock.now = store.epoch("2027-06-01T00:00:00Z")
                    self.assertEqual(history.prune(site.root, site.clock(), 6), ["2026-11"])
                retained = history.month_path(site.root, "2026-12")
                if retained_state == "missing file":
                    retained.rename(retained.with_suffix(".missing"))
                elif retained_state == "missing outcome sequence":
                    [outcome] = history_lines(site.root, gid)
                    retained.write_bytes(history.encode(dict(outcome, oseq=2)))
                elif retained_state == "complete":
                    with fsync_failing(retained):
                        failed = self.gc(site)
                    self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, failed["history"]["errors"])
                    self.assertIsNotNone(site.stored(grant))

                result = self.gc(site)

                if retained_state == "complete":
                    self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])
                    self.assertIsNone(site.stored(grant))
                    [outcome] = history_lines(site.root, gid)
                    self.assertEqual((outcome["kind"], outcome["oseq"]), ("outcome", 1))
                else:
                    self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                    self.assertIsNotNone(site.stored(grant))

    def test_gc_keeps_a_legacy_grant_if_a_possible_base_month_is_retained_and_missing(self):
        for marked_expired in (False, True):
            with self.subTest(marked_expired=marked_expired):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:55Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.call("release", *site.cred(grant)))
                [initial] = history_lines(site.root, gid, "grant")
                # A legacy sync after midnight wrote the initial row in December.
                site.clock.advance(10)
                with history.writer(site.root, wait=True) as writer:
                    writer.append(dict(initial, at=store.iso(site.clock())), site.clock())
                site.clock.now = store.epoch("2027-01-01T00:00:00Z")
                site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                                  "--base", "alice"))
                record = site.stored(grant)
                record["history_mark"]["files"] = ["2026-11", "2027-01"] if marked_expired else ["2027-01"]
                store.write_grant(site.root, record)

                site.clock.now = store.epoch("2027-06-01T00:00:00Z")
                self.assertEqual(history.prune(site.root, site.clock(), 6), ["2026-11"])
                base = history.month_path(site.root, "2026-12")
                base.rename(base.with_suffix(".missing"))
                with mock.patch.object(history, "read_meta", return_value=None):
                    with self.assertRaises(history.HistoryUnavailable) as caught:
                        history.DurabilityCheck(site.root, site.clock(), 6).verify(record)
                self.assertEqual(caught.exception.code, "history_fsync_failed")

                result = self.gc(site)

                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                self.assertIsNotNone(site.stored(grant))
                site.clock.now = store.epoch("2027-07-01T00:00:00Z")
                result = self.gc(site)
                self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])
                self.assertIsNone(site.stored(grant))

    def test_gc_accepts_an_embedded_outcome_pruned_with_its_unmarked_base_row(self):
        cases = (("current outcome", 0, True), ("legacy outcome", 1, True), ("legacy outcome", 0, False),
                 ("no outcome", 0, True), ("missing marked outcome", 0, False))
        for outcome_state, seconds_before_end, deleted in cases:
            with self.subTest(outcome_state=outcome_state, seconds_before_end=seconds_before_end):
                site = Site(self)
                site.clock.now = store.epoch("2026-11-30T23:59:55Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                if outcome_state != "no outcome":
                    site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                                      "--base", "alice"))
                site.clock.advance(seconds_before_end)
                site.ok(site.call("release", *site.cred(grant)))
                site.clock.advance(10)
                store.write_grant(site.root, dict(site.stored(grant), oom_killed=True))
                self.gc(site)  # record the changed fact in December before reproducing the legacy mark
                record = site.stored(grant)
                record["history_mark"]["files"] = ["2026-12"]
                if outcome_state == "legacy outcome":
                    del record["client_outcome"]["after_end"]
                elif outcome_state == "missing marked outcome":
                    del record["client_outcome"]
                store.write_grant(site.root, record)
                site.clock.now = store.epoch("2027-06-01T00:00:00Z")
                self.assertEqual(history.prune(site.root, site.clock(), 6), ["2026-11"])

                result = self.gc(site)

                if deleted:
                    self.assertIn({"grant_id": gid, "action": "deleted"}, result["removed"])
                    self.assertIsNone(site.stored(grant))
                else:
                    self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, result["history"]["errors"])
                    self.assertIsNotNone(site.stored(grant))
                [update] = history_lines(site.root, gid)
                self.assertEqual((update["kind"], update["fseq"], update["oom"]), ("update", 2, True))

    def test_gc_recovers_an_outcome_month_after_its_history_mark_write_failed(self):
        site = Site(self)
        site.clock.now = store.epoch("2026-11-30T23:59:55Z")
        grant = self.unit_grant(site, "request-1")
        gid = grant["grant_id"]
        site.ok(site.call("release", *site.cred(grant)))
        site.clock.advance(10)
        real_write = store.write_grant

        def write_grant(root, record):
            if (record.get("history_mark") or {}).get("outcome_oseq") == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(root, record)

        with mock.patch.object(store, "write_grant", write_grant):
            site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "1",
                              "--base", "alice"))
        self.assertEqual(site.stored(grant)["history_mark"]["files"], ["2026-11"])
        site.clock.advance(8 * DAY)

        with fsync_failing(history.month_path(site.root, "2026-12")):
            result = self.gc(site)

        self.assertEqual(result["history"]["errors"], [{"grant_id": gid, "code": "history_fsync_failed"}])
        self.assertEqual(site.stored(grant)["history_mark"]["files"], ["2026-11", "2026-12"])
        lines = history_lines(site.root, gid)
        self.assertEqual([line["kind"] for line in lines], ["grant", "outcome"])
        self.assertIn({"grant_id": gid, "action": "deleted"}, self.gc(site)["removed"])

    def test_the_durability_point_covers_each_month_file_of_the_lines_and_the_directory(self):
        november, december = "2026-11", "2026-12"
        for failing in ("november", "directory", "december"):
            with self.subTest(failing=failing):
                site = Site(self)
                site.spawned = []
                site.clock.now = store.epoch("2026-11-30T20:00:00Z")
                grant = self.unit_grant(site, "request-1")
                gid = grant["grant_id"]
                site.ok(site.start(grant))
                fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                                    {"progon.grant": gid, "progon.owner": "alice"})
                real_remove = site.docker.remove_container
                kept = [True]
                site.docker.remove_container = lambda ref: None if ref == fixture and kept else real_remove(ref)
                site.clock.advance(10_000)  # past the lease, still in November
                site.call("wait", *site.cred(grant), "--seconds", "0")
                kept.clear()
                site.clock.now = store.epoch("2026-12-01T01:00:00Z")
                self.gc(site)  # the cleanup finishes in December: an `update` line there
                lines = history_lines(site.root, gid)
                self.assertEqual([line["kind"] for line in lines], ["grant", "update"])
                self.assertEqual(site.stored(grant)["history_mark"]["files"], [november, december])
                site.clock.advance(8 * DAY)
                target = {"november": history.month_path(site.root, november),
                          "directory": history.history_dir(site.root),
                          "december": history.month_path(site.root, december)}[failing]
                with fsync_failing(target):
                    swept = self.gc(site)
                self.assertNotIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
                self.assertIn({"grant_id": gid, "code": "history_fsync_failed"}, swept["history"]["errors"])
                self.assertIsNotNone(store.read_grant(site.root, gid))
                swept = self.gc(site)
                self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
                self.assertEqual([line["kind"] for line in history_lines(site.root, gid)], ["grant", "update"])


class ImageStageCleanupTest(Case):
    """Release and expiry of a grant whose image stage builds (protocol §3 `release`, `gc`): no work of the grant is
    left on the VM, the key images outlive it. The executor runs in the test's thread (`imagestage.execute`), the
    release or the gc pass in a thread of its own."""

    def setUp(self):
        super().setUp()
        self.image(ALPINE)
        self.stage_grant = self.grant()
        self.gid = self.stage_grant["grant_id"]
        # a claim the grant's admission counted on, written as acquire writes it (protocol §4 "Disk reserves")
        diskledger.claim(self.site.image_store, self.site.root, self.gid, diskledger.filesystem(self.site.root),
                         1 << 20)
        self.ledger = [diskledger.reserve_path(self.site.image_store, self.site.root, self.gid),
                       diskledger.claim_path(self.site.image_store, self.site.root, self.gid)]
        self.assertEqual([path.exists() for path in self.ledger], [True, True])
        self.uses = imagestage.uses_path(self.site.image_store, self.site.root, self.gid)
        self.seen = {}

    def builders(self):
        """The names of the containers and networks labelled `progon.role=image-build` on the daemon."""
        docker = self.site.docker
        return (sorted(info["Name"].lstrip("/") for info in docker.containers.values()
                       if info["Config"]["Labels"].get("progon.role") == "image-build"),
                sorted(info["Name"] for info in docker.networks.values()
                       if info["Labels"].get("progon.role") == "image-build"))

    def test_a_stage_path_that_cannot_be_listed_does_not_stop_gc(self):
        bound = imagestore.bind(config.load(self.site.root), self.site.docker)
        path = imagestage.stages_dir(self.site.root)
        path.write_text("not a directory")
        document = self.site.ok(self.site.call("gc"))
        self.assertEqual(document["history"]["errors"], [])
        self.assertIsInstance(document["image_store"]["removed"], dict)
        self.assertEqual(imagedisk.read_inventory(bound.path)["measured_at"], store.iso(self.site.clock()))
        self.assertEqual(path.read_text(), "not a directory")

    def test_release_waits_for_the_executor_even_with_a_pending_builder_pull(self):
        self.begin(self.stage_grant, CHAIN, "app", send=False)
        job_id = "a" * 24
        cred = self.site.cred(self.stage_grant)
        pid = os.getpid()
        write_job(self.site.root, job_id, self.gid, state="running", pid=pid, pid_start_ticks=process_start_ticks(pid),
                  reference="moby/buildkit:rootless")
        before = self.site.clock()
        with imagestore.attempt(imagestage._run_lock_path(self.site.root, self.gid), shared=False) as held:
            self.assertTrue(held)
            code, document, _ = self.site.call("release", *cred)
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["cause"]),
                         (10, "cleanup_pending", "image_stage_running"))
        self.assertEqual(self.site.clock() - before, imagestage.STOP_SECONDS)
        self.assertTrue(self.site.stored(self.stage_grant)["cleanup_pending"])
        self.assertEqual(self.site.broker.cleaned, [])
        code, document, _ = self.site.call("release", *cred)
        self.assertEqual((code, document["error"]["code"]), (10, "preparation_pending"))
        write_job(self.site.root, job_id, self.gid, state="failed", pid=None)
        self.assertEqual(self.site.ok(self.site.call("release", *cred))["state"], "released")

    def close_while_app_builds(self, close):
        """Run the stage of the chain base → app. While app builds, its builder's container and network up and
        labelled as the image builder labels them, `close()` runs in a thread of its own; the build goes on until the
        grant is closed and then stops at its stop, as the builder does. Returns what `close` returned and whether the
        executor had ended by then."""
        ended = threading.Event()
        closer = {}

        def closing():
            try:
                closer["result"] = close()
            finally:
                closer["executor_ended"] = ended.is_set()
        thread = threading.Thread(target=closing, daemon=True)

        def closed():
            return store.is_closing(self.site.root, self.site.stored(self.stage_grant))

        def waits(_seconds):
            if threading.current_thread() is thread and closed():  # the closing side waits: the executor runs
                ended.wait(30)
        self.on_sleep = waits

        def during(job):
            if job.folder == "base":
                self.seen["base"] = job.key
                return
            reference = imagestore.image_reference(self.seen["base"])
            self.seen.update(key=job.key, image=self.site.docker.image_inspect(reference)["Id"],
                             record=self.store().read_record(self.seen["base"]), uses=self.uses.exists())
            labels = imagebuilder.labels(job.grant, "0" * 16, job.key)
            self.site.docker.create_network(imagebuilder.name(self.gid), labels)
            self.site.docker.add_container(imagebuilder.name(self.gid), labels)
            self.seen["builders"] = self.builders()
            thread.start()
            deadline = time.monotonic() + 30
            while not closed():
                if time.monotonic() > deadline:
                    raise AssertionError("the grant was not closed")
                time.sleep(0.01)
            self.seen["stop"] = job.stop()
            raise imagestore.Stopped(self.seen["stop"])
        self.builder.during = during
        self.begin(self.stage_grant, CHAIN, "app")
        self.assertEqual(self.poll(self.stage_grant)["state"], "running")
        try:
            self.execute(self.stage_grant)
        finally:
            ended.set()
        thread.join(60)
        self.assertFalse(thread.is_alive())
        return closer

    def assert_nothing_of_the_grant_runs_and_the_key_image_stays(self, closer):
        name = imagebuilder.name(self.gid)
        self.assertEqual(self.seen["builders"], ([name], [name]))
        self.assertTrue(self.seen["uses"])
        self.assertEqual(self.seen["stop"], "grant_closed")
        self.assertTrue(closer["executor_ended"])  # the cleanup went on only once the executor had ended
        self.assertEqual(self.builders(), ([], []))
        self.assertEqual([path.exists() for path in [self.uses] + self.ledger], [False, False, False])
        self.assertIsNone(self.record(self.stage_grant))
        base = self.seen["base"]
        self.assertEqual(self.site.docker.image_inspect(imagestore.image_reference(base))["Id"], self.seen["image"])
        self.assertEqual(self.store().read_record(base), self.seen["record"])

    def test_release_stops_the_executor_and_removes_the_builder_and_the_grants_lines_and_keeps_key_images(self):
        closer = self.close_while_app_builds(lambda: self.site.call("release", *self.site.cred(self.stage_grant)))
        code, document, _ = closer["result"]
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assert_nothing_of_the_grant_runs_and_the_key_image_stays(closer)
        live = self.grant()  # a live grant's stage, beside what is left of the released one
        self.begin(live, CHAIN, "app", send=False)
        # what is left after the cleanup: the flock file of an `image-stage` started late, a log line it wrote, an
        # attempt at the key that no build runs
        self.assertEqual(self.execute(self.stage_grant), {"grant_id": self.gid, "skipped": "stage_ended"})
        imagestage.Log(imagestage.logs_dir(self.site.root, self.gid), "app").write(b"a line after the cleanup\n")
        left = sorted(name for name in os.listdir(imagestage.stages_dir(self.site.root)) if name.startswith(self.gid))
        self.assertEqual(left, [self.gid, self.gid + ".run"])
        orphan = self.store().attempt_dir(self.seen["key"], "f" * 16)
        orphan.mkdir(parents=True)
        (orphan / "build.head").write_bytes(b"#1 step 1\n")
        document = self.site.ok(self.site.call("gc"))
        self.assertEqual(document["image_store"]["removed"]["attempts"], 1)
        self.assertFalse(orphan.exists())
        self.assertEqual([name for name in os.listdir(imagestage.stages_dir(self.site.root))
                          if name.startswith(self.gid)], [])
        self.assertEqual(self.record(live)["grant_id"], live["grant_id"])
        base = self.seen["base"]
        self.assertEqual(self.site.docker.image_inspect(imagestore.image_reference(base))["Id"], self.seen["image"])
        self.assertEqual(self.store().read_record(base), self.seen["record"])

    def test_gc_removes_a_poll_heartbeat_left_on_disk_after_release(self):
        self.begin(self.stage_grant, CHAIN, "app", send=False)
        self.assertEqual(self.poll(self.stage_grant)["state"], "running")
        heartbeat = store.image_heartbeat_path(self.site.root, self.gid)
        saved = heartbeat.read_bytes()
        self.site.ok(self.site.call("release", *self.site.cred(self.stage_grant)))
        self.assertFalse(heartbeat.exists())
        heartbeat.write_bytes(saved)  # a crash may lose the unlink after the release was recorded

        self.site.ok(self.site.call("gc"))

        self.assertFalse(heartbeat.exists())

    def test_expiry_by_the_gc_pass_of_an_acquire_gives_the_guarantees_of_release(self):
        def expire():
            activation = store.epoch(self.site.stored(self.stage_grant)["activation_deadline"])
            self.site.clock.advance(activation - self.site.clock() + 1)
            return self.site.acquire(key="request-after")  # its gc pass (Site.spawn_gc, run in place) expires it

        closer = self.close_while_app_builds(expire)
        self.assertEqual(closer["result"][0], 0, closer["result"])
        stored = self.site.stored(self.stage_grant)
        self.assertEqual((stored["state"], stored["expired_reason"], stored["cleanup_pending"]),
                         ("expired", "activation", False))
        self.assert_nothing_of_the_grant_runs_and_the_key_image_stays(closer)


if __name__ == "__main__":
    unittest.main()
