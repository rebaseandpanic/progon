"""The external images of a build resolved without their bytes (protocol §2 "Image store"): the outcomes of a tag by
its record in `externals/tags` and its registry's answer, pinned digests, ONBUILD knowledge, no disk step."""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import docker, imagestore, preparation, store
from progon_server.errors import ProgonError
from progon_server.imageresolve import (FOUND, MISSING, UNAVAILABLE, Answer, Registry, parse_inspect, pinned_digest,
                                        resolve)

NOW = 1_800_000_000.0
CHECK_SECONDS = 3600
ALPINE = "docker.io/library/alpine:3.20"
BUSYBOX = "docker.io/library/busybox:latest"


def digest(char):
    return "sha256:" + char * 64


class FakeRegistry:
    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.calls = []

    def inspect(self, reference, stop=imagestore.never):
        self.calls.append(reference)
        return self.answers.get(reference, Answer(UNAVAILABLE, message="dial tcp: connection refused"))


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store = imagestore.Store(self.dir / "store", "daemon-1")

    def record(self, reference, manifest, config, age):
        self.store.write_tag(reference, manifest, config, store.iso(NOW - age))

    def resolve(self, references, registry):
        return resolve(self.store, references, registry, CHECK_SECONDS, NOW)

    def refused(self, references, registry):
        with self.assertRaises(ProgonError) as caught:
            self.resolve(references, registry)
        return caught.exception


class OutcomesTest(Case):
    """The rows of a tag's outcomes: registry, record, answer."""

    def test_a_tag_the_registry_answers_gets_its_digest_and_is_recorded(self):
        registry = FakeRegistry({ALPINE: Answer(FOUND, digest("a"), digest("c"))})
        found = self.resolve([ALPINE], registry)[ALPINE]
        self.assertEqual((found.manifest_digest, found.config_digest, found.registry_checked),
                         (digest("a"), digest("c"), True))
        self.assertEqual(self.store.read_tag(ALPINE), {"ref": ALPINE, "manifest_digest": digest("a"),
                                                       "config_digest": digest("c"), "checked_at": store.iso(NOW)})

    def test_an_unreachable_registry_falls_back_on_the_recorded_digest_unchecked(self):
        self.record(ALPINE, digest("a"), digest("c"), age=CHECK_SECONDS + 1)
        found = self.resolve([ALPINE], FakeRegistry())[ALPINE]
        self.assertEqual((found.manifest_digest, found.registry_checked), (digest("a"), False))
        self.assertEqual(self.store.read_tag(ALPINE)["checked_at"], store.iso(NOW - CHECK_SECONDS - 1))

    def test_an_unreachable_registry_without_a_record_is_registry_unavailable(self):
        error = self.refused([ALPINE], FakeRegistry())
        self.assertEqual((error.code, error.details["ref"]), ("image_registry_unavailable", ALPINE))

    def test_no_such_manifest_is_base_not_found_with_or_without_a_record(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                if recorded:
                    self.record(ALPINE, digest("a"), digest("c"), age=CHECK_SECONDS + 1)
                registry = FakeRegistry({ALPINE: Answer(MISSING, message="no such manifest: " + ALPINE)})
                error = self.refused([ALPINE], registry)
                self.assertEqual((error.code, error.details["ref"]), ("image_base_not_found", ALPINE))

    def test_a_pinned_digest_is_used_without_the_registry(self):
        reference = "docker.io/library/alpine@" + digest("d")
        registry = FakeRegistry()
        found = self.resolve([reference], registry)[reference]
        self.assertEqual((found.manifest_digest, found.registry_checked), (digest("d"), True))
        self.assertEqual(registry.calls, [])

    def test_an_image_of_the_daemon_is_never_an_external_image(self):
        refuse = mock.Mock(side_effect=AssertionError("the daemon was asked"))
        with mock.patch.object(docker.Docker, "image_inspect", refuse), \
                mock.patch.object(docker.Docker, "run", refuse):
            missing = self.refused([ALPINE], FakeRegistry({ALPINE: Answer(MISSING, message="no such manifest")}))
            unavailable = self.refused([BUSYBOX], FakeRegistry())
        self.assertEqual((missing.code, unavailable.code), ("image_base_not_found", "image_registry_unavailable"))

    def test_freshness_is_per_reference(self):
        self.record(ALPINE, digest("a"), digest("c"), age=10)
        self.record(BUSYBOX, digest("b"), digest("e"), age=CHECK_SECONDS + 1)
        registry = FakeRegistry({BUSYBOX: Answer(FOUND, digest("f"), digest("9"))})  # the tag moved
        found = self.resolve([ALPINE, BUSYBOX], registry)
        self.assertEqual(registry.calls, [BUSYBOX])
        self.assertEqual((found[ALPINE].manifest_digest, found[BUSYBOX].manifest_digest), (digest("a"), digest("f")))
        self.assertEqual(self.store.read_tag(BUSYBOX)["manifest_digest"], digest("f"))

    def test_a_record_from_the_future_is_not_fresh(self):
        self.record(ALPINE, digest("a"), digest("c"), age=-10)
        registry = FakeRegistry({ALPINE: Answer(FOUND, digest("f"), digest("9"))})
        self.assertEqual(self.resolve([ALPINE], registry)[ALPINE].manifest_digest, digest("f"))

    def test_the_worst_outcome_of_the_references_wins(self):
        registry = FakeRegistry({BUSYBOX: Answer(MISSING, message="no such manifest")})
        error = self.refused([ALPINE, BUSYBOX], registry)
        self.assertEqual((error.code, error.details["ref"]), ("image_base_not_found", BUSYBOX))

    def test_a_reference_listed_twice_is_asked_once(self):
        registry = FakeRegistry({ALPINE: Answer(FOUND, digest("a"), digest("c"))})
        self.resolve([ALPINE, ALPINE], registry)
        self.assertEqual(registry.calls, [ALPINE])


class OnbuildTest(Case):
    def test_an_image_whose_config_was_read_carries_its_triggers(self):
        store.write_json(self.store.manifest_path(digest("a")),
                         {"config_digest": digest("c"), "onbuild": ["COPY . /app"], "size": 10})
        found = self.resolve([ALPINE], FakeRegistry({ALPINE: Answer(FOUND, digest("a"), digest("c"))}))[ALPINE]
        self.assertEqual((found.onbuild, found.needs_materialization), (["COPY . /app"], False))

    def test_an_image_whose_config_is_unknown_needs_materialization_before_its_key(self):
        store.write_json(self.store.manifest_path(digest("a")),
                         {"config_digest": digest("e"), "onbuild": [], "size": 1})
        for registry in (FakeRegistry({ALPINE: Answer(FOUND, digest("a"), digest("c"))}),  # another config
                         FakeRegistry({BUSYBOX: Answer(FOUND, digest("b"), digest("c"))})):  # never read
            with self.subTest():
                for found in self.resolve([next(iter(registry.answers))], registry).values():
                    self.assertEqual((found.onbuild, found.needs_materialization), (None, True))


class NoDiskStepTest(Case):
    """Bytes evicted, registry unreachable, the check stale, the disk below its floor: known references still resolve,
    and nothing pulls, admits, waits for a lock or measures the disk."""

    def test_known_references_resolve_without_a_single_disk_step(self):
        self.record(ALPINE, digest("a"), digest("c"), age=CHECK_SECONDS * 5)
        self.record(BUSYBOX, digest("b"), digest("e"), age=CHECK_SECONDS * 5)
        store.write_json(self.store.manifest_path(digest("a")), {"config_digest": digest("c"), "onbuild": [],
                                                                 "size": 1})
        forbidden = mock.Mock(side_effect=AssertionError("a disk step"))
        with mock.patch.object(preparation, "pull", forbidden), mock.patch.object(preparation, "_admit", forbidden), \
                mock.patch.object(imagestore, "hold", forbidden), mock.patch.object(imagestore, "attempt", forbidden), \
                mock.patch.object(os, "statvfs", forbidden), mock.patch.object(shutil, "disk_usage", forbidden):
            found = self.resolve([ALPINE, BUSYBOX], FakeRegistry())
        self.assertEqual(forbidden.call_count, 0)
        self.assertEqual({ref: (item.manifest_digest, item.registry_checked, item.needs_materialization)
                          for ref, item in found.items()},
                         {ALPINE: (digest("a"), False, False), BUSYBOX: (digest("b"), False, True)})
        self.assertFalse((self.dir / "store" / "oci").exists())


class InspectAnswerTest(unittest.TestCase):
    """The output of `docker manifest inspect --verbose`, in the shape the registry tool gives it."""

    @staticmethod
    def entry(manifest, config, platform=None, kind="OCIManifest"):
        descriptor = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": manifest, "size": 480}
        if platform is not None:
            descriptor["platform"] = platform
        return {"Ref": "docker.io/library/alpine:3.20@" + manifest, "Descriptor": descriptor, "Raw": "e30=",
                kind: {"schemaVersion": 2, "config": {"digest": config, "size": 1471}, "layers": []}}

    def test_the_linux_amd64_manifest_of_an_index_is_chosen(self):
        output = json.dumps([
            self.entry(digest("1"), digest("2"), {"architecture": "arm64", "os": "linux", "variant": "v8"}),
            self.entry(digest("3"), digest("4"), {"architecture": "amd64", "os": "linux"}),
            self.entry(digest("5"), digest("6"), {"architecture": "unknown", "os": "unknown"}),
        ]).encode()
        answer = parse_inspect(output)
        self.assertEqual((answer.state, answer.manifest_digest, answer.config_digest),
                         (FOUND, digest("3"), digest("4")))

    def test_a_lone_manifest_is_taken_from_either_schema(self):
        for kind in ("OCIManifest", "SchemaV2Manifest"):
            with self.subTest(kind):
                answer = parse_inspect(json.dumps(self.entry(digest("7"), digest("8"), kind=kind)).encode())
                self.assertEqual((answer.state, answer.manifest_digest), (FOUND, digest("7")))

    def test_an_index_without_linux_amd64_is_missing(self):
        for entries in ([], [self.entry(digest("1"), digest("2"))],
                        [self.entry(digest("1"), digest("2"), {"architecture": "arm64", "os": "linux"})]):
            with self.subTest(entries=entries):
                self.assertEqual(parse_inspect(json.dumps(entries).encode()).state, MISSING)

    def test_a_lone_manifest_for_another_platform_is_missing(self):
        entry = self.entry(digest("1"), digest("2"), {"architecture": "arm64", "os": "linux"})
        self.assertEqual(parse_inspect(json.dumps(entry).encode()).state, MISSING)

    def test_an_answer_without_digests_is_no_answer(self):
        for output in (b"not json", b"{}", b"[null]", json.dumps(self.entry("sha256:12", digest("2"))).encode()):
            with self.subTest(output=output[:20]):
                self.assertEqual(parse_inspect(output).state, UNAVAILABLE)

    def test_pinned_digests(self):
        self.assertEqual(pinned_digest("docker.io/library/alpine:3@" + digest("a")), digest("a"))
        self.assertIsNone(pinned_digest(ALPINE))


@unittest.skipUnless(shutil.which("sh"), "sh is missing")
class RegistryCommandTest(unittest.TestCase):
    """The docker CLI is replaced by a script that answers as it did on a VM."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def tool(self, stdout=b"", stderr=b"", code=0, sleep=0):
        (self.dir / "out").write_bytes(stdout)
        (self.dir / "err").write_bytes(stderr)
        script = self.dir / "docker"
        script.write_text("#!/bin/sh\n%scat '%s'\ncat '%s' >&2\nexit %d\n"
                          % ("sleep %d\n" % sleep if sleep else "", self.dir / "out", self.dir / "err", code))
        script.chmod(0o755)
        return Registry(binary=str(script))

    def test_answers_are_told_apart_as_the_registry_words_them(self):
        found = json.dumps(InspectAnswerTest.entry(digest("a"), digest("c"))).encode()
        for stdout, stderr, code, state in (
                (found, b"", 0, FOUND),
                (b"", b"no such manifest: docker.io/library/alpine:no-such-tag", 1, MISSING),
                (b"", b"errors:\ndenied: requested access to the resource is denied\n"
                      b"unauthorized: authentication required", 1, UNAVAILABLE),
                (b"", b"failed to configure transport: error pinging v2 registry: dial tcp: no such host", 1,
                 UNAVAILABLE)):
            with self.subTest(stderr=stderr[:30]):
                self.assertEqual(self.tool(stdout, stderr, code).inspect(ALPINE).state, state)

    def test_a_missing_tool_is_an_unavailable_registry(self):
        self.assertEqual(Registry(binary=str(self.dir / "absent")).inspect(ALPINE).state, UNAVAILABLE)

    def test_a_stop_kills_a_running_inquiry_within_two_seconds(self):
        registry = self.tool(sleep=30)
        started = time.monotonic()
        with self.assertRaises(imagestore.Stopped) as caught:
            registry.inspect(ALPINE, stop=lambda: "cancelled" if time.monotonic() - started > 0.3 else None)
        self.assertEqual(caught.exception.reason, "cancelled")
        self.assertLess(time.monotonic() - started, 2.0)

    def test_an_inquiry_past_its_limit_is_an_unavailable_registry(self):
        registry = self.tool(sleep=30)
        registry.seconds = 0.3
        started = time.monotonic()
        self.assertEqual(registry.inspect(ALPINE).state, UNAVAILABLE)
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
