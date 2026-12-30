"""The root's build cache (protocol §2 "Build cache"): the untagged steps a build made are recorded, those it reused
marked used; they go least recently used first and children first, by gc once unused for `build_cache_keep_seconds`
and before an ordinary preparation step is refused for disk; never an image someone named, uses or built on."""

import contextlib
import errno
import itertools
import fcntl
import json
import os
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from progon_server import buildcache, preparation, store
from progon_server.broker.errors import BrokerError
from progon_server.errors import ProgonError
from tests.broker_fakes import GID, FakeNative, image_id, make_root, remove_root, tar_bytes, write_grant
from tests.support import SERVER_TOML, START, FakeClock, FakeDocker, Site, failing_open, host_sample

GIB = 1024 ** 3


RUNNING, REMOVED = " ---> Running in 0123456789ab\n", " ---> Removed intermediate container 0123456789ab\n"
RUNNING_NEXT, REMOVED_NEXT = RUNNING.replace("0123", "fedc"), REMOVED.replace("0123", "fedc")
HIT = " ---> Using cache\n"


def shown(char):
    """The image line the classic builder prints after a step."""
    return " ---> %s\n" % (char * 12)


def stage_end(char):
    """The daemon's message at the end of a stage."""
    return {"aux": {"ID": image_id(char)}}


def entry(parent, used_at):
    return {"parent": parent, "created_at": used_at, "used_at": used_at}


class BuildRecordTest(unittest.TestCase):
    """A build of the classic builder: base ← steps it reused ← steps it made ← `LABEL progon.grant` ← its result."""

    def setUp(self):
        self.root = make_root(cpu=4, memory_mib=4096, disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = write_grant(self.root, cpu=4, memory_mib=4096, disk_mib=1024)
        self.native = FakeNative()
        self.started = self.native.time
        self.context = tar_bytes([("Dockerfile", "file", b"FROM python:3\nRUN make\n")])
        self.native.images["python:3"] = {"Id": image_id("0"), "RepoTags": ["python:3"], "RepoDigests": [],
                                          "Created": store.iso(self.started - 9000), "Config": {}}

    def step(self, char, parent, created, labels=None):
        self.native.images[image_id(char)] = {"Id": image_id(char), "Parent": parent, "Created": store.iso(created),
                                              "RepoTags": [], "RepoDigests": [], "Config": {"Labels": labels or {}}}

    def build(self):
        return preparation.build(self.root, self.grant, self.context, preparation.parse_build_query({"t": ["app:1"]}),
                                 native=self.native, caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net",
                                 on_output=lambda chunk: None)

    def test_a_build_records_the_steps_it_made_and_neither_reused_nor_grant_steps(self):
        self.step("1", image_id("0"), self.started - 100)  # reused: older than the build
        self.step("2", image_id("1"), self.started + 1)
        self.step("3", image_id("2"), self.started + 2)
        self.step("4", image_id("3"), self.started + 3, {"progon.grant": GID})  # the grant's: goes with it
        self.native.build_parent = image_id("4")
        self.build()
        entries = buildcache.read(self.root)
        self.assertEqual(sorted(entries), [image_id("2"), image_id("3")])
        self.assertEqual(entries[image_id("3")]["parent"], image_id("2"))
        self.assertEqual(entries[image_id("2")]["parent"], image_id("1"))

    def test_a_step_the_project_labelled_with_another_grant_is_the_roots_like_any_other(self):
        # `LABEL $KEY=<another grant>`, or a base image that carries one: the build made the step all the same
        self.step("2", image_id("0"), self.started + 1, {"progon.grant": "f" * 32})
        self.step("4", image_id("2"), self.started + 2, {"progon.grant": GID})
        self.native.build_parent = image_id("4")
        self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2")])
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["grant_steps"], [image_id("4")])

    def test_a_build_records_on_its_job_the_ids_of_the_grants_steps_from_the_top_down(self):
        # what its release removes by id: `LABEL progon.grant` and the steps above it, not the steps under them
        self.step("2", image_id("0"), self.started + 1)
        self.step("4", image_id("2"), self.started + 2, {"progon.grant": GID})
        self.step("5", image_id("4"), self.started + 3, {"progon.grant": GID, "progon.owner": "alice"})
        self.native.build_parent = image_id("5")
        self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["grant_steps"], [image_id("5"), image_id("4")])

    def test_a_build_whose_steps_the_daemon_did_not_answer_leaves_the_grants_steps_unknown(self):
        self.step("4", image_id("0"), self.started + 1, {"progon.grant": GID})
        self.native.build_parent = image_id("4")
        answering = self.native.image_inspect

        def inspect(reference):
            if reference == image_id("4"):
                raise TimeoutError("timed out")
            return answering(reference)

        self.native.image_inspect = inspect
        self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["state"], "succeeded")
        self.assertNotIn("grant_steps", job)  # its release lists the grant's untagged images instead

    def test_a_build_the_release_closed_before_native_work_has_no_step_of_the_grant(self):
        grant_path = self.root / "state" / "grants" / f"{GID}.json"

        def release_starts(path):  # the last step of the admission: the release closes the grant right after it
            grant_path.write_text(json.dumps(dict(json.loads(grant_path.read_text()), closing="released")))
            return 100 * GIB

        self.native.disk_free = release_starts
        with self.assertRaises(BrokerError) as caught:
            self.build()
        self.assertEqual(caught.exception.code, "grant_closed")
        self.assertEqual(self.native.builds, [])
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["grant_steps"], [])

    def test_a_build_the_daemon_failed_records_the_grants_steps_its_output_reported(self):
        self.step("4", image_id("0"), self.started + 1, {"progon.grant": GID})
        self.native.build_output = [shown("0"), shown("4")]
        self.native.build_error = "RUN failed"
        with self.assertRaises(BrokerError):
            self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["grant_steps"], [image_id("4")])

    def test_a_build_whose_output_was_cut_short_leaves_the_grants_steps_unknown(self):
        # the daemon may build on after the stream ends: steps it makes then are reported nowhere
        def cut():
            raise TimeoutError("build deadline")

        self.native.during_native = cut
        with self.assertRaises(BrokerError):
            self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["state"], "failed")
        self.assertEqual((job["grant_steps"], job["grant_steps_complete"]), ([], False))

    def test_a_build_cut_short_keeps_the_grants_steps_its_output_reported_as_incomplete(self):
        self.step("4", image_id("0"), self.started + 1, {"progon.grant": GID})

        def cut_after_a_step(query, context, on_output, timeout):
            for line in (shown("0"), shown("4")):
                on_output(json.dumps({"stream": line}).encode() + b"\n")
            raise TimeoutError("build deadline")

        self.native.build = cut_after_a_step
        with self.assertRaises(BrokerError):
            self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual((job["grant_steps"], job["grant_steps_complete"]), ([image_id("4")], False))

    def test_a_quiet_build_knows_all_the_grants_steps_so_its_release_lists_nothing(self):
        self.step("4", image_id("0"), self.started + 1, {"progon.grant": GID})
        self.native.build_parent = image_id("4")
        preparation.build(self.root, self.grant, self.context,
                          preparation.parse_build_query({"t": ["app:1"], "q": ["1"]}), native=self.native,
                          caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net", on_output=lambda chunk: None)
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["state"], "succeeded")
        self.assertNotIn("grant_steps_complete", job)
        self.assertEqual(job["grant_steps"], [image_id("4")])

    def test_a_quiet_builds_stage_beside_its_result_is_recorded(self):
        # a compiler stage copied into a runtime base: no chain of parents leads from the result to it
        self.step("2", image_id("0"), self.started + 1)
        self.native.build_output = [shown("0"), shown("2"), stage_end("2"), shown("0"), shown("4"), stage_end("d")]

        def daemon(query, context, on_output, timeout, build=self.native.build):
            return build(query, context, (lambda chunk: None) if query.get("q") else on_output, timeout)

        self.native.build = daemon
        preparation.build(self.root, self.grant, self.context,
                          preparation.parse_build_query({"t": ["app:1"], "q": ["1"]}), native=self.native,
                          caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net", on_output=lambda chunk: None)
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2")])

    def test_a_dockerfile_too_long_to_be_read_for_its_labels_is_refused(self):
        self.context = tar_bytes([("Dockerfile", "file", b"FROM python:3\n" + b"#" * 64 + b"\nLABEL progon.grant=x\n")])
        with mock.patch.object(preparation, "MAX_DOCKERFILE", 64), self.assertRaises(BrokerError) as caught:
            self.build()
        self.assertEqual((caught.exception.code, caught.exception.details["field"]), ("invalid_build", "dockerfile"))

    def full_record(self):
        """A record a build cannot add to: 5 entries, and a limit just above their file's size."""
        old = {image_id(char): entry(None, float(n)) for n, char in enumerate("56789")}
        buildcache.write(self.root, old)
        limit = mock.patch.object(buildcache, "READ_LIMIT", buildcache.path(self.root).stat().st_size + 20)
        limit.start()
        self.addCleanup(limit.stop)
        self.step("2", image_id("0"), self.started + 1)
        self.native.build_parent = image_id("2")
        return old

    def test_a_record_as_long_as_it_may_be_is_not_replaced_by_one_nobody_reads(self):
        old = self.full_record()
        self.build()
        self.assertEqual(buildcache.read(self.root), old)

    def test_a_mark_of_use_that_makes_the_record_too_long_is_left_out(self):
        old = self.full_record()
        buildcache.record(self.root, [], list(old), 1234567890.125)
        self.assertEqual(buildcache.read(self.root), old)

    def test_a_build_makes_room_in_a_record_that_is_nearly_full(self):
        old = self.full_record()
        self.native.eviction_docker = docker = FakeDocker(FakeClock())
        docker.info["DockerRootDir"] = str(self.root)
        for image in old:
            docker.images[image] = {"Id": image, "Config": {}}
        self.build()
        self.assertEqual(list(buildcache.read(self.root)), [image_id("2")])

    def test_a_build_reporting_more_steps_than_the_record_walks_leaves_the_grants_steps_unknown(self):
        self.native.build_output = [" ---> %012x\n" % index for index in range(3)]
        with mock.patch.object(buildcache, "MAX_REPORTED", 2):
            self.build()
        (job,) = preparation.grant_jobs(self.root, GID)
        self.assertEqual(job["grant_steps_complete"], False)

    def test_a_cache_hit_past_the_steps_the_record_reads_is_not_taken_for_a_step_made(self):
        self.step("2", image_id("0"), self.started + 1)  # another root's build made it meanwhile
        self.native.build_parent = image_id("2")
        self.native.build_output = [shown("0"), HIT, shown("2"), stage_end("2")]
        with mock.patch.object(buildcache, "MAX_REPORTED", 1):
            self.build()
        self.assertEqual(buildcache.read(self.root), {})

    def test_a_later_build_that_reuses_a_step_marks_it_used_and_leaves_the_others(self):
        self.step("2", image_id("0"), self.started - 50)
        self.step("3", image_id("2"), self.started - 40)
        buildcache.write(self.root, {image_id("2"): entry(image_id("0"), 1000.0),
                                     image_id("3"): entry(image_id("2"), 1000.0)})
        self.step("5", image_id("2"), self.started + 1, {"progon.grant": GID})
        self.native.build_parent = image_id("5")
        self.build()
        entries = buildcache.read(self.root)
        self.assertEqual(entries[image_id("2")]["used_at"], self.native.time)
        self.assertEqual(entries[image_id("3")]["used_at"], 1000.0)

    def test_a_step_reused_gets_the_filesystem_the_daemon_keeps_its_images_on_now(self):
        buildcache.write(self.root, {image_id("1"): dict(entry(None, 1.0), fs=7)})
        buildcache.record(self.root, [], [image_id("1")], 2.0, 8)
        self.assertEqual(buildcache.read(self.root)[image_id("1")]["fs"], 8)

    def test_a_failed_build_records_the_steps_under_the_last_step_it_reported(self):
        self.step("2", image_id("0"), self.started + 1)
        self.step("3", image_id("2"), self.started + 2)
        self.native.build_output = [shown("0"), RUNNING, REMOVED, shown("2"), RUNNING_NEXT, REMOVED_NEXT, shown("3"),
                                    " ---> Running in 456789abcdef\n"]
        self.native.build_error = "The command '/bin/sh -c make' returned a non-zero code: 2"
        with self.assertRaises(BrokerError):
            self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2"), image_id("3")])

    def test_the_stages_beside_the_result_are_recorded_from_the_steps_the_output_reported(self):
        # stage 1 (compile): 0 ← 2 ← 3, left beside the result; stage 2 (runtime): 0 ← 6 ← 7 (grant) ← result
        self.step("2", image_id("0"), self.started + 1)
        self.step("3", image_id("2"), self.started + 2)
        self.step("6", image_id("0"), self.started + 3)
        self.step("7", image_id("6"), self.started + 4, {"progon.grant": GID})
        self.native.build_parent = image_id("7")
        self.native.build_output = [" ---> %s\n" % ("0" * 12), " ---> %s\n" % ("2" * 12), " ---> %s\n" % ("3" * 12),
                                    " ---> %s\n" % ("0" * 12), " ---> %s\n" % ("6" * 12), " ---> %s\n" % ("7" * 12)]
        self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2"), image_id("3"), image_id("6")])

    def test_a_step_the_output_reports_as_a_cache_hit_is_not_the_builds_even_when_new(self):
        # another build (another root, another user) made 2 after this one started; this one's cache hit reused it
        self.step("2", image_id("0"), self.started + 1)
        self.step("3", image_id("2"), self.started + 2)
        self.native.build_parent = image_id("3")
        self.native.build_output = [" ---> Using cache\n", " ---> %s\n" % ("2" * 12),
                                    " ---> Running in 0123456789ab\n", " ---> %s\n" % ("3" * 12)]
        self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("3")])

    def test_a_later_stage_hit_on_a_step_this_build_made_keeps_it_the_builds(self):
        # a cold cache: stage 1 makes 2 on the base, stage 2 runs the same step on the same base and hits 2
        self.step("2", image_id("0"), self.started + 1)
        self.step("3", image_id("2"), self.started + 2)
        self.native.build_parent = image_id("3")
        self.native.build_output = [" ---> %s\n" % ("0" * 12), " ---> Running in 0123456789ab\n",
                                    " ---> %s\n" % ("2" * 12), " ---> %s\n" % ("0" * 12), " ---> Using cache\n",
                                    " ---> %s\n" % ("2" * 12), " ---> %s\n" % ("3" * 12)]
        self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2"), image_id("3")])

    def test_lines_a_command_prints_change_nothing_of_the_record(self):
        # 5 is a step another root's build made meanwhile; a RUN step names it as an image of the build, and then says
        # its own step was a cache hit
        self.step("5", image_id("0"), self.started + 1)
        self.step("2", image_id("0"), self.started + 1)
        lines = [shown("5"), HIT, "no end of line"]
        # ... also behind the builder's own line about its container, or about one it names itself
        cases = [(lines, True), ([REMOVED, REMOVED_NEXT, *lines], True),
                 ([REMOVED, REMOVED_NEXT, shown("5"), " ---> Running in 0123456789ab\n", *lines], True),
                 (lines, False)]
        for (printed, ends), (name, error) in itertools.product(cases, (("a build that succeeds", None),
                                                                       ("one that fails", "RUN failed"))):
            end = [RUNNING_NEXT, *printed] + [REMOVED_NEXT] * ends if error else [stage_end("2")]
            with self.subTest(name, printed=printed, ends=ends):
                buildcache.write(self.root, {})
                self.native.build_parent, self.native.build_error = image_id("2"), error
                self.native.images.pop("pg-0123456789ab/build:result", None)
                self.native.build_output = [shown("0"), RUNNING, *printed, REMOVED, shown("2"), *end]
                with contextlib.suppress(BrokerError):
                    self.build()
                self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2")])

    def test_of_inherited_triggers_the_steps_after_the_cache_hits_are_the_builds(self):
        # the base has three ONBUILD triggers and one image line follows them all: the first was a hit on 2, which
        # another build made after this one started, the others made 3 and 4; the header takes three messages
        for char, parent in (("2", "0"), ("3", "2"), ("4", "3"), ("6", "4")):
            self.step(char, image_id(parent), self.started + 1)
        header = ["# Executing 3 build trigger", "s", "\n"]
        for name, lines, made in (("hits, then steps", [HIT, RUNNING, REMOVED], "346"),
                                  ("hits alone", [HIT, HIT, HIT], "6"), ("steps alone", [RUNNING, REMOVED], "2346")):
            for error in (None, "RUN failed"):
                with self.subTest(name, error=error):
                    buildcache.write(self.root, {})
                    self.native.build_parent, self.native.build_error = image_id("6"), error
                    self.native.build_output = [*header, *lines, shown("4"), RUNNING_NEXT, REMOVED_NEXT, shown("6")] \
                        + ([] if error else [stage_end("6")])
                    with contextlib.suppress(BrokerError):
                        self.build()
                    self.assertEqual(sorted(buildcache.read(self.root)), [image_id(char) for char in made])

    def test_a_failed_builds_steps_on_an_empty_base_are_recorded(self):
        self.step("2", None, self.started + 1)
        self.step("3", image_id("2"), self.started + 1)
        self.native.build_output = [" ---> \n", shown("2"), shown("2"), shown("3")]  # the second is an ARG's
        self.native.build_error = "RUN failed"
        with self.assertRaises(BrokerError):
            self.build()
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("2"), image_id("3")])

    def test_a_daemon_that_does_not_say_its_filesystem_still_gets_the_steps_recorded(self):
        self.step("2", image_id("0"), self.started + 1)
        self.native.build_parent = image_id("2")
        docker = FakeDocker(FakeClock())

        def no_info():
            raise ProgonError("docker_unavailable", "docker info timed out after 120 s", {"command": "info"})
        docker.daemon_info = no_info
        self.native.eviction_docker = docker
        self.build()
        self.assertEqual(buildcache.read(self.root)[image_id("2")]["fs"], None)

    def test_an_entry_keeps_its_own_size_and_the_filesystem_of_the_daemon(self):
        self.native.images["python:3"]["Size"] = 100
        self.step("2", image_id("0"), self.started + 1)
        self.native.images[image_id("2")]["Size"] = 350
        self.step("3", image_id("2"), self.started + 2)
        self.native.images[image_id("3")]["Size"] = 360
        self.native.build_parent = image_id("3")
        docker = FakeDocker(FakeClock())
        docker.info["DockerRootDir"] = str(self.root)
        self.native.eviction_docker = docker
        self.build()
        entries = buildcache.read(self.root)
        fs = os.stat(self.root).st_dev
        self.assertEqual((entries[image_id("2")]["bytes"], entries[image_id("3")]["bytes"]), (250, 10))
        self.assertEqual((entries[image_id("2")]["fs"], entries[image_id("3")]["fs"]), (fs, fs))
        self.assertEqual(buildcache.estimate(self.root, fs), 260)
        self.assertEqual(buildcache.estimate(self.root, fs + 1), 0)

    def test_a_chain_deeper_than_512_steps_is_recorded_whole(self):
        parent = image_id("0")
        ids = ["sha256:%064x" % (n + 1) for n in range(600)]
        for n, step in enumerate(ids):
            self.native.images[step] = {"Id": step, "Parent": parent, "Created": store.iso(self.started + 1),
                                        "RepoTags": [], "RepoDigests": [], "Config": {"Labels": {}}}
            parent = step
        self.native.build_parent = ids[-1]
        self.build()
        self.assertEqual(len(buildcache.read(self.root)), 600)

    def test_a_build_whose_record_cannot_be_written_still_succeeds(self):
        self.step("2", image_id("0"), self.started + 1)
        self.native.build_parent = image_id("2")
        real = store.write_json

        def refusing(path, document):
            if path.name == buildcache.FILE:
                raise OSError(28, "No space left on device")
            return real(path, document)

        with mock.patch.object(store, "write_json", refusing):
            result = self.build()
        self.assertTrue(result["image_tag"].startswith("pg-0123456789ab/build:"))
        self.assertEqual(buildcache.read(self.root), {})


class ReclaimTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.docker = FakeDocker(FakeClock())

    def image(self, char, parent=None):
        self.docker.images[image_id(char)] = {"Id": image_id(char), "Parent": parent, "Config": {}}

    def test_least_recently_used_first_children_first_and_a_refused_one_stays(self):
        self.image("6")
        self.image("7", image_id("6"))
        self.image("8")
        self.image("f")
        self.docker.images_in_use.add(image_id("f"))
        self.image("e")
        self.docker.images["team/kept:1"] = self.docker.images[image_id("e")]  # someone named it
        buildcache.write(self.root, {
            image_id("6"): entry(None, 10.0), image_id("7"): entry(image_id("6"), 30.0),
            image_id("8"): entry(None, 20.0), image_id("9"): entry(None, 5.0),  # its image is gone
            image_id("e"): entry(None, 6.0), image_id("f"): entry(None, 8.0)})
        report = buildcache.reclaim(self.root, self.docker)
        self.assertEqual(report, {"removed": 3, "kept": 1})
        self.assertEqual(self.docker.removed_by_id, [image_id("f"), image_id("8"), image_id("7"), image_id("6")])
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("f")])
        self.assertIn("team/kept:1", self.docker.images)

    def test_only_entries_unused_since_the_moment_and_no_more_than_the_limit(self):
        for char, used in (("6", 10.0), ("7", 20.0), ("8", 30.0), ("9", 99.0)):
            self.image(char)
        buildcache.write(self.root, {image_id(c): entry(None, u) for c, u in
                                     (("6", 10.0), ("7", 20.0), ("8", 30.0), ("9", 99.0))})
        self.assertEqual(buildcache.reclaim(self.root, self.docker, unused_before=50.0, limit=2),
                         {"removed": 2, "kept": 0})
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("8"), image_id("9")])

    def test_a_parent_freed_by_its_last_child_goes_before_a_newer_image(self):
        self.image("6")
        self.image("7", image_id("6"))
        self.image("8")
        buildcache.write(self.root, {image_id("6"): entry(None, 1.0), image_id("7"): entry(image_id("6"), 2.0),
                                     image_id("8"): entry(None, 3.0)})
        self.assertEqual(buildcache.reclaim(self.root, self.docker, enough=lambda: len(self.docker.removed_by_id) >= 2),
                         {"removed": 2, "kept": 0})
        self.assertEqual(self.docker.removed_by_id, [image_id("7"), image_id("6")])
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("8")])

    def test_an_image_with_a_child_outside_the_cache_stays(self):
        # A later image (a foreign build that reused the step, or a grant's result) has it as its parent.
        self.image("6")
        self.image("5", image_id("6"))
        buildcache.write(self.root, {image_id("6"): entry(None, 1.0)})
        self.assertEqual(buildcache.reclaim(self.root, self.docker), {"removed": 0, "kept": 1})
        self.assertIn(image_id("6"), self.docker.images)

    def test_the_ancestors_of_a_newly_named_image_survive_later_reclaims(self):
        self.docker.parent_with_child_refused = False
        for name, (base, parent, child) in (("team/kept:1", "678"), ("team/kept@" + image_id("e"), "9cd")):
            with self.subTest(reference=name):
                self.image(base)
                self.image(parent, image_id(base))
                self.image(child, image_id(parent))
                self.docker.images[name] = self.docker.images[image_id(child)]
                info = self.docker.image_inspect(image_id(child))
                self.assertEqual(info.get("RepoTags"), [] if "@" in name else [name])
                buildcache.write(self.root, {image_id(base): entry(None, 1.0),
                                             image_id(parent): entry(image_id(base), 2.0),
                                             image_id(child): entry(image_id(parent), 3.0)})
                for _ in range(2):
                    self.assertEqual(buildcache.reclaim(self.root, self.docker)["removed"], 0)
                self.assertIn(name, self.docker.images)
                self.assertIn(image_id(parent), self.docker.images)
                self.assertIn(image_id(base), self.docker.images)
                self.assertEqual(buildcache.read(self.root), {})

    def test_it_stops_once_there_is_enough(self):
        for char in "678":
            self.image(char)
        buildcache.write(self.root, {image_id(c): entry(None, float(i)) for i, c in enumerate("678")})
        self.assertEqual(buildcache.reclaim(self.root, self.docker, enough=lambda: len(self.docker.removed_by_id) >= 1),
                         {"removed": 1, "kept": 0})
        self.assertEqual(self.docker.removed_by_id, [image_id("6")])

    def test_enough_is_asked_again_after_the_inspect_before_a_removal(self):
        self.image("6")
        buildcache.write(self.root, {image_id("6"): entry(None, 1.0)})
        answers = iter([False, True])  # before the inspect: not yet; after it (the time ran out meanwhile): enough
        self.assertEqual(buildcache.reclaim(self.root, self.docker, enough=lambda: next(answers)),
                         {"removed": 0, "kept": 0})
        self.assertEqual(self.docker.removed_by_id, [])
        self.assertEqual(list(buildcache.read(self.root)), [image_id("6")])


class AdmissionTest(unittest.TestCase):
    """Short of the ordinary threshold, the build cache on the root's filesystem goes before the refusal."""

    def setUp(self):
        self.root = make_root(disk_mib=1024)
        self.addCleanup(remove_root, self.root)
        self.grant = preparation.Grant.from_record(write_grant(self.root, disk_mib=1024))
        self.docker = FakeDocker(FakeClock())
        self.docker.info["DockerRootDir"] = str(self.root)
        self.native = FakeNative()
        self.native.eviction_docker = self.docker
        self.required = preparation.disk_required(self.grant)
        self.native.free_bytes = self.required - 2 * GIB
        remove = self.docker.remove_image

        def freeing(image_id_):
            done = remove(image_id_)
            if done:
                self.native.free_bytes += GIB
            return done

        self.docker.remove_image = freeing
        for i, char in enumerate("678"):
            self.docker.images[image_id(char)] = {"Id": image_id(char), "Config": {}}
        buildcache.write(self.root, {image_id(c): entry(None, float(i)) for i, c in enumerate("678")})

    def events(self):
        record = json.loads((self.root / "state" / "grants" / ("%s.json" % GID)).read_text())
        return [event for event in record.get("events", []) if event["kind"] == "build_cache_evicted"]

    def test_the_least_recently_used_go_until_the_step_fits(self):
        preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("8")])
        self.assertEqual(self.events()[0]["details"], {"removed": 2, "kept": 0, "freed_bytes": 2 * GIB})

    def test_a_pull_under_the_preparation_lock_reclaims_to_exactly_the_threshold(self):
        configured = self.root / "configured-images"
        configured.mkdir()
        config = self.root / "server.toml"
        config.write_text("docker_image_dir = %s\n%s" % (json.dumps(str(configured)), config.read_text()))
        self.docker.info["DockerRootDir"] = "/proc"

        result = preparation.pull(self.root, self.grant, "alpine:3.20", native=self.native)

        self.assertTrue(result["pulled"])
        self.assertEqual(self.native.disk_free(self.root), self.required)
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("8")])
        self.assertEqual(self.events()[0]["details"]["freed_bytes"], 2 * GIB)

    def test_a_daemon_that_does_not_answer_its_info_leaves_a_step_that_fits_to_go_on(self):
        self.native.free_bytes = self.required

        def no_info():
            raise ProgonError("docker_unavailable", "docker info timed out after 120 s", {"command": "info"})
        self.docker.daemon_info = no_info
        preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(len(buildcache.read(self.root)), 3)

    def test_a_daemon_on_another_filesystem_keeps_its_cache_and_the_step_is_refused(self):
        self.docker.info["DockerRootDir"] = "/proc"
        self.native.disk_free = lambda path: self.required if str(path) == "/proc" else self.required - 2 * GIB
        with self.assertRaises(BrokerError) as caught:
            preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(caught.exception.code, "insufficient_disk")
        self.assertEqual(len(buildcache.read(self.root)), 3)

    def test_a_daemon_on_its_own_filesystem_gets_its_cache_back_there_and_the_step_goes_on(self):
        self.docker.info["DockerRootDir"] = "/proc"
        frees = {"/proc": self.required - GIB, str(self.root): self.required}
        self.native.disk_free = lambda path: frees[str(path)]
        remove = self.docker.remove_image

        def freeing(image_id_):
            done = remove(image_id_)
            if done:
                frees["/proc"] += GIB
            return done

        self.docker.remove_image = freeing
        preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("7"), image_id("8")])
        self.assertEqual(self.events()[0]["details"], {"removed": 1, "kept": 0, "freed_bytes": GIB})

    def test_a_daemon_on_its_own_full_filesystem_refuses_nothing(self):
        self.docker.info["DockerRootDir"] = "/proc"
        frees = {"/proc": 0, str(self.root): self.required}
        self.native.disk_free = lambda path: frees[str(path)]
        self.docker.remove_image = lambda image_id_: False
        preparation.admit_disk(self.root, self.grant, self.native)  # the root has its threshold: no refusal
        self.assertEqual(len(buildcache.read(self.root)), 3)

    def test_while_another_preparation_holds_the_flock_the_cache_stays(self):
        fd = os.open(preparation.lock_path(self.root), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(preparation, "RECLAIM_WAIT_SECONDS", 0.2, create=True), self.assertRaises(BrokerError):
            preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(len(buildcache.read(self.root)), 3)

    def test_a_step_waits_out_a_short_holder_of_the_flock_and_goes_on(self):
        # a gc pass holds it for its removals: the step gets the cache once the pass ends instead of its refusal
        fd = os.open(preparation.lock_path(self.root), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        pass_ends = threading.Timer(0.3, os.close, (fd,))
        pass_ends.start()
        self.addCleanup(pass_ends.join)
        preparation.admit_disk(self.root, self.grant, self.native)
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("8")])

    def test_with_a_time_budget_no_removal_starts_after_it(self):
        # 0 at the call (until 5); 1 before the first inspect and 2 before its removal: one removal; then 6: no more
        ticks = iter([0, 1, 2, 6, 7, 8, 9])
        preparation.reclaim_build_cache(self.root, None, self.docker, os.stat(self.root).st_dev,
                                        lambda: self.native.free_bytes, self.required, seconds=5,
                                        monotonic=lambda: next(ticks))
        self.assertEqual(sorted(buildcache.read(self.root)), [image_id("7"), image_id("8")])


    def test_a_reclaim_says_what_kept_it_from_freeing_enough(self):
        def reclaim(required=self.required, docker=self.docker, **options):
            return preparation.reclaim_build_cache(self.root, None, docker, os.stat(self.root).st_dev,
                                                   lambda: self.native.free_bytes, required, **options)

        self.assertIsNone(reclaim(required=0))
        self.assertIsNone(reclaim(stop=lambda: "cancelled"))
        self.assertEqual(reclaim(docker=None), "unavailable")
        with preparation.preparation_lock(self.root, None, 0):
            self.assertEqual(reclaim(), "busy")
        with mock.patch.object(preparation, "no_build_reuses_steps", lambda *_: contextlib.nullcontext(False)):
            self.assertEqual(reclaim(), "busy")
        with mock.patch.object(self.docker, "daemon_info", side_effect=ProgonError("docker_unavailable", "down")):
            self.assertEqual(reclaim(), "unavailable")
        ticks = iter([0, 6, 7, 8, 9])
        self.assertEqual(reclaim(seconds=5, monotonic=lambda: next(ticks)), "timeout")
        self.assertEqual(len(buildcache.read(self.root)), 3)
        self.assertIsNone(reclaim())  # it freed enough
        self.assertEqual(reclaim(required=10 ** 18), "no_candidates")  # the rest went, still short
        self.assertEqual(reclaim(required=10 ** 18), "no_candidates")  # an empty cache


class OtherRootTest(unittest.TestCase):
    """Two roots on one daemon share the image store's `builds.lock`: while a build of one runs, which may have found a
    step of the other in the layer cache, the other removes none."""

    def setUp(self):
        self.roots = [make_root(cpu=4, memory_mib=4096, disk_mib=1024) for _ in range(2)]
        for root in self.roots:
            self.addCleanup(remove_root, root)
            text = (root / "server.toml").read_text()
            (root / "server.toml").write_text(text.replace(str(root / "image-store"),
                                                           str(self.roots[0] / "image-store")))
        self.building, self.reclaiming = self.roots
        self.docker = FakeDocker(FakeClock())
        self.docker.info["DockerRootDir"] = str(self.reclaiming)
        self.docker.images[image_id("6")] = {"Id": image_id("6"), "Config": {}}
        buildcache.write(self.reclaiming, {image_id("6"): entry(None, 1.0)})

    def reclaim(self):
        preparation.reclaim_build_cache(self.reclaiming, None, self.docker, os.stat(self.reclaiming).st_dev,
                                        lambda: 0, 1)
        return sorted(buildcache.read(self.reclaiming))

    def while_peer_builds(self, action):
        from progon_server import config, imagestore

        imagestore.bind(config.load(self.building), self.docker)
        native = FakeNative()
        native.eviction_docker = self.docker
        native.during_native = action
        grant = write_grant(self.building, cpu=4, memory_mib=4096, disk_mib=1024)
        preparation.build(self.building, grant, tar_bytes([("Dockerfile", "file", b"FROM python:3\n")]),
                          preparation.parse_build_query({}), native=native, caps=lambda: (1.0, 512 * 1024 * 1024),
                          network="pg-net", on_output=lambda chunk: None)

    def test_no_step_goes_while_a_build_of_another_root_runs(self):
        self.while_peer_builds(lambda: self.assertEqual(self.reclaim(), [image_id("6")]))
        self.assertEqual(self.reclaim(), [])  # the build ended

    def test_a_peer_build_is_protected_when_the_builds_lock_cannot_be_opened(self):
        def while_building():
            target = self.building / "image-store" / "builds.lock"
            open_file = os.open

            def unavailable_lock(path, *args, **kwargs):
                if path == target:
                    raise PermissionError(errno.EACCES, "lock unavailable")
                return open_file(path, *args, **kwargs)

            with mock.patch.object(os, "open", unavailable_lock):
                kept = self.reclaim()
            self.assertEqual(kept, [image_id("6")])

        self.while_peer_builds(while_building)
        self.assertEqual(self.reclaim(), [])

    def test_a_peer_build_is_protected_when_the_configuration_cannot_be_read(self):
        from progon_server import config

        def while_building():
            with mock.patch.object(
                    config, "open", side_effect=PermissionError(errno.EACCES, "configuration unavailable"), create=True):
                kept = self.reclaim()
            self.assertEqual(kept, [image_id("6")])

        self.while_peer_builds(while_building)
        self.assertEqual(self.reclaim(), [])

    def test_a_peer_build_is_protected_when_the_reclaiming_root_cannot_use_its_store(self):
        configuration = self.reclaiming / "server.toml"
        shared = configuration.read_text()
        different_store = shared.replace(str(self.building / "image-store"), str(self.reclaiming / "image-store"))

        def while_building():
            configuration.write_text(different_store)
            self.assertEqual(self.reclaim(), [image_id("6")])
            self.assertIn(image_id("6"), self.docker.images)

            configuration.write_text(SERVER_TOML)
            with mock.patch("progon_server.imagestore.os.path.expanduser", return_value="~"):
                self.assertEqual(self.reclaim(), [image_id("6")])
            self.assertIn(image_id("6"), self.docker.images)
            configuration.write_text(shared)

        self.while_peer_builds(while_building)
        self.assertEqual(self.reclaim(), [])
        self.assertNotIn(image_id("6"), self.docker.images)

    def test_a_root_without_a_shared_store_can_reclaim_its_cache(self):
        (self.reclaiming / "server.toml").write_text(SERVER_TOML)
        with mock.patch("progon_server.imagestore.os.path.expanduser", return_value="~"):
            self.assertEqual(self.reclaim(), [])

    def test_a_classic_build_runs_when_there_is_no_shared_store(self):
        (self.building / "server.toml").write_text(SERVER_TOML)
        native = FakeNative()
        native.eviction_docker = self.docker
        grant = write_grant(self.building, cpu=4, memory_mib=4096, disk_mib=1024)
        with mock.patch("progon_server.imagestore.os.path.expanduser", return_value="~"):
            result = preparation.build(self.building, grant, tar_bytes([("Dockerfile", "file", b"FROM python:3\n")]),
                                       preparation.parse_build_query({}), native=native,
                                       caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net", on_output=lambda _: None)
        self.assertEqual(result["image_id"], image_id("d"))

    def test_a_grant_released_while_its_build_waits_for_a_removal_builds_nothing(self):
        native = FakeNative()
        grant = write_grant(self.building, cpu=4, memory_mib=4096, disk_mib=1024)

        def released(path):  # the end of the build's admission, while the other root removes steps
            record = dict(grant, closing="released")
            (self.building / "state" / "grants" / ("%s.json" % GID)).write_text(json.dumps(record))
            return 100 * GIB

        native.disk_free = released
        with preparation.no_build_reuses_steps(self.reclaiming) as free, self.assertRaises(BrokerError) as caught:
            self.assertTrue(free)
            preparation.build(self.building, grant, tar_bytes([("Dockerfile", "file", b"FROM python:3\n")]),
                              preparation.parse_build_query({}), native=native,
                              caps=lambda: (1.0, 512 * 1024 * 1024), network="pg-net", on_output=lambda chunk: None)
        self.assertEqual((caught.exception.code, native.builds), ("grant_closed", []))


class GrantAdmissionTest(unittest.TestCase):
    """The cache counts in `status` room as an estimate; a grant that needs it is admitted only on the free space
    measured after the cache went."""

    MIB = 1024 * 1024

    def setUp(self):
        self.site = Site(self)
        self.site.sample = host_sample(disk_free_mib=5120 + 500)  # 500 MiB beyond the reserve
        self.site.docker.info["DockerRootDir"] = str(self.site.root)
        step = image_id("6")
        self.site.docker.images[step] = {"Id": step, "Config": {}}
        (self.site.root / "state").mkdir(exist_ok=True)
        buildcache.write(self.site.root, {step: dict(entry(None, self.site.clock.now), bytes=2048 * self.MIB,
                                                     fs=os.stat(self.site.root).st_dev)})
        remove = self.site.docker.remove_image

        def freeing(image_id_):
            done = remove(image_id_)
            if done:
                self.site.sample = host_sample(disk_free_mib=5120 + 500 + 2048)
            return done

        self.site.docker.remove_image = freeing

    def test_status_counts_the_cache_and_a_grant_that_needs_it_is_admitted_once_it_went(self):
        code, document, _ = self.site.call("status", "--owner", "alice")
        self.assertEqual(document["room"]["disk_mib"], 500 + 2048)
        code, grant = self.site.acquire(disk="1024")
        self.assertEqual(code, 0, grant)
        self.assertEqual(buildcache.read(self.site.root), {})

    def test_acquire_reclaims_from_the_configured_docker_image_directory(self):
        self.site.docker.info["DockerRootDir"] = str(self.site.root / "other-docker")
        (self.site.root / "server.toml").write_text(
            "docker_image_dir = %s\n%s" % (json.dumps(str(self.site.root)), self.site.toml))

        code, grant = self.site.acquire(disk="1024")
        self.assertEqual(code, 0, grant)
        self.assertNotIn(image_id("6"), self.site.docker.images)

    def test_a_cache_that_cannot_go_admits_nothing_on_its_estimate(self):
        self.site.docker.images_in_use.add(image_id("6"))
        code, document = self.site.acquire(disk="1024")
        self.assertEqual(code, 10, document)
        self.assertEqual((document["error"]["details"]["kind"], document["error"]["details"]["resources"]),
                         ("transient_shortage", ["disk_mib"]))
        self.assertEqual(list(buildcache.read(self.site.root)), [image_id("6")])

    def test_a_part_of_a_mib_short_takes_no_more_of_the_cache_than_it_needs(self):
        older, newer = image_id("6"), image_id("7")
        self.site.docker.images[newer] = {"Id": newer, "Config": {}}
        buildcache.write(self.site.root, dict(buildcache.read(self.site.root),
                                              **{newer: entry(None, self.site.clock.now + 1)}))
        self.site.sample = host_sample(disk_free_mib=5120 + 1023.5)
        remove = type(self.site.docker).remove_image

        def freeing(image_id_):  # each gives back half a MiB
            self.site.sample = host_sample(disk_free_mib=self.site.sample.disk_free_mib + 0.5)
            return remove(self.site.docker, image_id_)

        self.site.docker.remove_image = freeing
        code, grant = self.site.acquire(disk="1024")
        self.assertEqual(code, 0, grant)
        self.assertEqual(list(buildcache.read(self.site.root)), [newer])

    def test_a_cache_goes_for_an_inode_shortage_until_the_inodes_suffice(self):
        older, newer = image_id("6"), image_id("7")
        self.site.docker.images[newer] = {"Id": newer, "Config": {}}
        buildcache.write(self.site.root, dict(buildcache.read(self.site.root),
                                              **{newer: entry(None, self.site.clock.now + 1)}))
        self.site.sample = host_sample(inodes_free=100)
        remove = type(self.site.docker).remove_image

        def freeing(image_id_):
            self.site.sample = host_sample(inodes_free=50_000)
            return remove(self.site.docker, image_id_)

        self.site.docker.remove_image = freeing
        code, grant = self.site.acquire(disk="1024")
        self.assertEqual(code, 0, grant)
        self.assertEqual(list(buildcache.read(self.site.root)), [newer])

    def test_a_cache_frees_inodes_before_acquire_creates_the_workdir(self):
        self.site.sample = host_sample(inodes_free=0)
        make_private_dir = store.make_private_dir

        def needs_inode(path, *args, **kwargs):
            if path.parent == self.site.root / "runs" and not self.site.sample.inodes_free:
                raise OSError(errno.ENOSPC, "no free inode")
            return make_private_dir(path, *args, **kwargs)

        with mock.patch.object(store, "make_private_dir", side_effect=needs_inode):
            code, document = self.site.acquire(disk="1")
        self.assertEqual(code, 0, document)
        self.assertEqual(buildcache.read(self.site.root), {})

    def test_a_cache_whose_estimate_counts_too_little_is_still_given_back_and_admits(self):
        step = image_id("6")
        entries = buildcache.read(self.site.root)
        entries[step]["bytes"] = 10 * self.MIB  # removing it frees 2048 MiB
        buildcache.write(self.site.root, entries)
        code, document, _ = self.site.call("status", "--owner", "alice")
        self.assertEqual(document["room"]["disk_mib"], 500 + 10)
        self.assertEqual(document["room_provisional"], ["disk_mib"])  # so a client asks although it reads as short
        code, grant = self.site.acquire(disk="1024")
        self.assertEqual(code, 0, grant)
        code, document, _ = self.site.call("status", "--owner", "alice")
        self.assertEqual(document["room_provisional"], [])  # the cache went: the room is measured
        self.assertEqual(buildcache.read(self.site.root), {})

    def test_a_grant_that_fits_without_the_cache_leaves_it(self):
        code, grant = self.site.acquire(disk="400")
        self.assertEqual(code, 0, grant)
        self.assertEqual(list(buildcache.read(self.site.root)), [image_id("6")])

    def test_a_sufficient_ledger_measurement_admits_even_if_room_changes_afterward(self):
        site = self.site
        site.spawned = []
        sufficient = site.sampled_statvfs(site.root)
        depleted = SimpleNamespace(f_bavail=0, f_frsize=1, f_favail=sufficient.f_favail)
        # A writer fills the filesystem after the workdir check and the under-ledger sample. The acquire that
        # already fits at the ledger check should succeed, even with a build cache available to consider.
        samples = iter((sufficient, sufficient))
        site.sampled_statvfs = lambda path: next(samples, depleted)

        code, grant = site.acquire(disk="500")

        self.assertEqual(code, 0, grant)
        self.assertEqual(site.stored(grant)["state"], "offered")
        self.assertEqual(list(buildcache.read(site.root)), [image_id("6")])


class ReclaimBoundaryTest(unittest.TestCase):
    def test_acquire_keeps_cache_after_the_short_resources_are_replenished(self):
        from progon_server import admission, diskledger

        mib = 1024 * 1024
        budget_and_reserve = (5120 + 1 + 1024) * mib
        older, newer = image_id("6"), image_id("7")
        cases = (
            # Block size, bytes and inodes relative to the target, changes on each removal, survivors, shortfall.
            ("fits", 1, 0, 10, [(0, 0), (0, 0)], [older, newer], []),
            ("one byte short", 1, -1, 10, [(1, -1), (0, 0)], [newer], []),
            ("one block short", 4096, -4096, 10, [(4096, 0), (0, 0)], [newer], []),
            ("one inode short", 1, 256, 0, [(-256, 1), (0, 0)], [newer], []),
            ("both short", 4096, -4096, 0, [(4096, 0), (0, 1)], [], []),
            ("still one byte short after eviction", 1, -2, 10, [(1, 0), (0, 0)], [], ["disk_mib"]),
            ("bytes exhausted during inode reclaim", 1, 256, 0,
             [(-budget_and_reserve - 256, 1), (budget_and_reserve, 0)], [newer], ["disk_mib"]),
            ("inodes exhausted during byte reclaim", 1, -1, 10,
             [(1, -admission.MIN_FREE_INODES - 10), (0, admission.MIN_FREE_INODES + 1)], [newer], ["inodes"]),
        )
        for label, block_size, bytes_delta, inodes_delta, changes, remaining, shortfall in cases:
            with self.subTest(shortfall=label):
                site = Site(self)
                site.spawned = []
                site.docker.info["DockerRootDir"] = str(site.root)
                fs = os.stat(site.root).st_dev
                writer = site.grant(key="writer", disk="1")
                # The writer still needs one inode. The kernel reports it free until its write lands.
                diskledger.source_write_begin(site.image_store, site.root, writer["grant_id"], "write", fs,
                                              0, 1, None, None)
                buildcache.write(site.root, {ref: dict(entry(None, START + age), bytes=mib, fs=fs)
                                             for age, ref in enumerate((older, newer))})
                for ref in (older, newer):
                    site.docker.images[ref] = {"Id": ref, "Config": {}}
                raw_bytes = budget_and_reserve + bytes_delta
                raw_inodes = admission.MIN_FREE_INODES + inodes_delta
                site.sample = host_sample(disk_free_mib=raw_bytes / mib, inodes_free=raw_inodes)

                def measure(path):
                    if path != site.root:
                        return os.statvfs(path)
                    return SimpleNamespace(f_bavail=raw_bytes // block_size, f_frsize=block_size, f_favail=raw_inodes)

                remove = site.docker.remove_image
                effects = dict(zip((older, newer), changes))

                def reclaim(ref):
                    nonlocal raw_bytes, raw_inodes
                    done = remove(ref)
                    if done:
                        freed_bytes, freed_inodes = effects[ref]
                        raw_bytes += freed_bytes
                        raw_inodes += freed_inodes
                    return done

                site.sampled_statvfs = measure
                site.docker.remove_image = reclaim
                code, document = site.acquire(key="new", disk="1024")
                if shortfall:
                    error = document.get("error", {})
                    self.assertEqual((code, error.get("code")), (10, "insufficient_capacity"), document)
                    self.assertEqual(error["details"]["resources"], shortfall)
                    self.assertEqual(store.list_grant_ids(site.root), [writer["grant_id"]])
                else:
                    self.assertEqual(code, 0, document)
                self.assertEqual(sorted(buildcache.read(site.root)), remaining)
                self.assertEqual(sorted(ref for ref in (older, newer) if ref in site.docker.images), remaining)


class GcTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        now = self.site.clock.now
        for char in "67":
            self.site.docker.images[image_id(char)] = {"Id": image_id(char), "Config": {}}
        (self.site.root / "state").mkdir(exist_ok=True)
        buildcache.write(self.site.root, {image_id("6"): entry(None, now - 7 * 86400 - 1),
                                          image_id("7"): entry(None, now - 7 * 86400 + 60)})

    def test_gc_removes_what_was_unused_for_the_keep_time(self):
        code, document, _ = self.site.call("gc")
        self.assertEqual((code, document["build_cache"]), (0, {"removed": 1, "kept": 0}))
        self.assertNotIn(image_id("6"), self.site.docker.images)
        self.assertEqual(sorted(buildcache.read(self.site.root)), [image_id("7")])

    def test_no_removal_of_a_gc_pass_starts_past_its_time(self):
        # each removal takes 3 s: the pass keeps the flock for one, the next pass goes on
        remove = self.site.docker.remove_image

        def slow(reference):
            self.site.clock.advance(3)
            return remove(reference)

        self.site.docker.remove_image = slow
        old = self.site.clock.now - 8 * 86400
        buildcache.write(self.site.root, {image_id("6"): entry(None, old), image_id("7"): entry(None, old + 1)})
        code, document, _ = self.site.call("gc")
        self.assertEqual((code, document["build_cache"]), (0, {"removed": 1, "kept": 0}))
        self.assertEqual(sorted(buildcache.read(self.site.root)), [image_id("7")])

    def test_gc_leaves_the_cache_while_another_roots_build_runs(self):
        fd = os.open(self.site.image_store / "builds.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH)
        code, document, _ = self.site.call("gc")
        self.assertEqual((code, document["build_cache"]), (0, {"skipped": "builds_running"}))
        self.assertEqual(len(buildcache.read(self.site.root)), 2)

    def test_gc_reports_an_unavailable_build_lock_and_keeps_old_steps(self):
        lock = str(self.site.image_store / "builds.lock")
        with failing_open(lambda path: path == lock, error=errno.EIO):
            code, document, _ = self.site.call("gc")
        self.assertEqual((code, document["build_cache"]), (0, {"skipped": "build_lock_unavailable"}))
        self.assertIn(image_id("6"), self.site.docker.images)
        self.assertIn(image_id("6"), buildcache.read(self.site.root))

        self.site.ok(self.site.call("gc"))
        self.assertNotIn(image_id("6"), self.site.docker.images)

    def test_gc_leaves_the_cache_while_a_preparation_holds_the_flock(self):
        fd = os.open(preparation.lock_path(self.site.root), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        code, document, _ = self.site.call("gc")
        self.assertEqual((code, document["build_cache"]), (0, {"skipped": "preparation_busy"}))
        self.assertEqual(len(buildcache.read(self.site.root)), 2)


if __name__ == "__main__":
    unittest.main()
