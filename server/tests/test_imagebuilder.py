"""The builder of a folder's image (protocol §5 "Building a folder"): the attempt's container, `buildctl` in it, its
output made the folder's log, the failures it is classified into, and the import of the image it wrote. The image
stage runs as in test_imagestage, with the real builder; `docker exec buildctl` plays the streams the builder printed
on the VMs (`fixtures/buildctl/`) and writes the image archive in the form it writes (`type=docker`)."""

import base64
import errno
import hashlib
import io
import json
import os
import shutil
import tarfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import imagebuilder, imagecontext, imagedisk, imageinputs, imageoci, imagestage, imagestore, store
from progon_server.errors import ProgonError
from tests.test_imageexternal import OCI_INDEX, OCI_MANIFEST
from tests.test_imagestage import ALPINE, CHAIN, NONE_LEFT, PLENTY, Case as StageCase

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "buildctl"
SUCCESS = (FIXTURES / "success.rawjson").read_bytes()
FAILED_STEP = (FIXTURES / "failed-step.rawjson").read_bytes()
DENY = (FIXTURES / "deny.txt").read_bytes()
BUSYBOX = "docker.io/library/busybox:1.36.1"
LAYER_MEDIA_TYPE = "application/vnd.oci.image.layer.v1.tar"
CONFIG_MEDIA_TYPE = "application/vnd.oci.image.config.v1+json"
FRONTEND_REFUSED = (b'{"vertexes":[{"digest":"sha256:' + b"1" * 64 + b'","name":"[internal] load build definition from '
                    b'Dockerfile","started":"2026-12-09T00:03:01Z","completed":"2026-12-09T00:03:01Z"}]}\n'
                    b"error: failed to solve: failed to parse stage name \"progon.invalid/x0:\": invalid reference "
                    b"format\n")


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def docker_archive(name, layers, architecture="amd64", onbuild=()):
    """(bytes, root manifest digest) of an image archive as `buildctl --output type=docker,dest=...,name=<name>` writes
    it: `blobs/`, `blobs/sha256/`, `index.json` whose one root is the image manifest, `manifest.json`, `oci-layout`."""
    blobs = {}

    def blob(data):
        blobs[_digest(data)] = data
        return {"digest": _digest(data), "size": len(data)}
    layer_descriptors = [dict(blob(layer), mediaType=LAYER_MEDIA_TYPE) for layer in layers]
    config = json.dumps({"architecture": architecture, "os": "linux",
                         "config": {"Labels": {"progon.image.format": "1"}, "OnBuild": list(onbuild)},
                         "rootfs": {"type": "layers", "diff_ids": [d["digest"] for d in layer_descriptors]}}).encode()
    config_descriptor = dict(blob(config), mediaType=CONFIG_MEDIA_TYPE)
    manifest = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST, "config": config_descriptor,
                           "layers": layer_descriptors}).encode()
    repository, _, tag = name.rpartition(":")
    root = dict(blob(manifest), mediaType=OCI_MANIFEST, platform={"architecture": architecture, "os": "linux"},
                annotations={"io.containerd.image.name": "docker.io/library/" + name,
                             "org.opencontainers.image.ref.name": tag})
    files = [("oci-layout", json.dumps({"imageLayoutVersion": "1.0.0"}).encode()),
             ("index.json", json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [root]}).encode()),
             ("manifest.json", json.dumps([{
                 "Config": "blobs/sha256/" + config_descriptor["digest"][7:], "RepoTags": [name],
                 "Layers": ["blobs/sha256/" + d["digest"][7:] for d in layer_descriptors]}]).encode())]
    files += [("blobs/sha256/" + digest[7:], data) for digest, data in blobs.items()]
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for directory in ("blobs", "blobs/sha256"):
            member = tarfile.TarInfo(directory)
            member.type, member.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(member)
        for path, data in files:
            member = tarfile.TarInfo(path)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return raw.getvalue(), root["digest"]


def rawjson_log(vertex, text):
    """A `logs` line of buildctl's rawjson stream: what a step printed on its stdout."""
    return json.dumps({"logs": [{"vertex": vertex, "stream": 1, "data": base64.b64encode(text.encode()).decode(),
                                 "timestamp": "2026-12-09T00:03:02Z"}]}).encode() + b"\n"


class Builder(StageCase):
    """The stage with the real builder; `docker exec buildctl` is `self.buildctl`."""

    def setUp(self):
        super().setUp()
        self.builder = imagebuilder
        self.daemon.docker = self.site.docker
        self.site.docker.exec_handler = self.buildctl
        self.attempts = []  # what each `docker exec buildctl` saw
        self.stream = {}  # folder → the bytes buildctl prints (default: the successful build of the spike)
        self.early_stream = {}  # folder → bytes printed before the optional pause in buildctl
        self.exit_codes = {}  # folder → buildctl's exit code (default 0)
        self.layers = {}  # folder → the layers of the image it writes (default: one marker layer of the folder)
        self.architecture = {}  # folder → the architecture of the image it writes
        self.during = None  # called with (attempt, stopped) while buildctl runs; its non-None result is the exit code

    def buildctl(self, cid, command, output, stopped):
        mounts = self.site.docker.mounts(cid)
        dockerfile_dir = Path(mounts[imagebuilder.DOCKERFILE_DIR][0])
        key = dockerfile_dir.parent.parent.name
        folder = next(name for name, (_, tree, _) in self.sent.items()
                      if str(mounts[imagebuilder.CONTEXT_DIR][0]).endswith(tree[7:]))
        output_option = command[command.index("--output") + 1]
        options = dict(item.partition("=")[::2] for item in output_option.split(","))
        attempt = {"key": key, "folder": folder, "command": list(command), "mounts": mounts, "cid": cid,
                   "dockerfile": (dockerfile_dir / "Dockerfile").read_text(),
                   "policy": json.loads(Path(mounts[imagebuilder.POLICY_FILE][0]).read_text()),
                   "options": options, "user": self.site.docker.execs[-1][1],
                   "contexts": [command[index + 1][len("context:"):] for index, word in enumerate(command)
                                if word == "--opt" and command[index + 1].startswith("context:")]}
        self.attempts.append(attempt)
        if folder in self.early_stream:
            output(self.early_stream[folder])
        if self.during is not None:
            code = self.during(attempt, stopped)
            if stopped():
                return None
            if code is not None:
                return code
        output(self.stream.get(folder, SUCCESS))
        code = self.exit_codes.get(folder, 0)
        if code == 0:
            data, attempt["root"] = docker_archive(
                options["name"], self.layers.get(folder, [("marker " + folder).encode()]),
                self.architecture.get(folder, "amd64"))
            out = Path(mounts[imagebuilder.OUT_DIR][0])
            (out / options["dest"][len(imagebuilder.OUT_DIR) + 1:]).write_bytes(data)
        return code

    def build(self, folders, final="app", grant=None):
        grant = grant or self.grant()
        answer = self.run_stage(grant, folders, final)
        return grant, answer

    def assert_nothing_under(self, key, failed=False):
        """No image, record, keymeta, temporary name, attempt or attempt container is left of `key`; of a failure
        (`failed`) the failed attempt's directory is left, with its outcome and its log, which the stages that waited
        for it read, and nothing else."""
        image_store = self.store()
        reference = imagestore.image_reference(key)
        self.assertIsNone(image_store.read_record(key))
        self.assertFalse(image_store.keymeta_path(key).exists())
        self.assertNotIn(reference, self.site.docker.images)
        self.assertNotIn(reference, self.daemon.ids)
        self.assertEqual([name for name in self.daemon.ids if name.startswith(imagebuilder.ATTEMPT_REPOSITORY)], [])
        attempts = Path(self.site.image_store) / "attempts" / key
        left = sorted(attempts.iterdir()) if attempts.exists() else []
        if not failed:
            self.assertEqual(left, [])
        else:
            self.assertEqual(len(left), 1, left)  # the failed attempt's directory
            names = {item.name for item in left[0].iterdir()}
            self.assertLessEqual({"outcome.json", "build.head"}, names)  # its outcome and its log ...
            self.assertLessEqual(names, {"outcome.json", "steps.json", "build.head", "build.tail", "build.dropped"})
        self.assert_no_attempt_objects()

    def assert_no_attempt_objects(self):
        names = [info["Name"] for info in self.site.docker.containers.values()]
        names += [info["Name"] for info in self.site.docker.networks.values()]
        self.assertEqual([name for name in names if name.endswith(imagebuilder.SUFFIX)], [])


class StreamTest(unittest.TestCase):
    """buildctl's rawjson stream as the folder's log and the stage's step."""

    def stream(self, data, restore=lambda text: text):
        self.lines, self.steps = [], []
        stream = imagebuilder.Stream(restore, lambda data: self.lines.append(data.decode()),
                                     lambda step, steps: self.steps.append((step, steps)))
        for start in range(0, len(data), 37):  # in pieces cut anywhere, as a pipe gives them
            stream.feed(data[start:start + 37])
        stream.close()
        return stream

    def test_the_successful_build_is_a_plain_log_with_its_steps_and_their_output(self):
        stream = self.stream(SUCCESS, lambda text: text.replace("progon.invalid/x0", "alpine:3.20"))
        log = "".join(self.lines)
        self.assertNotIn("{", log)
        self.assertNotIn("progon.invalid", log)
        self.assertEqual(self.steps, [(1, 2), (1, 5), (2, 5), (3, 5), (4, 5)])
        self.assertEqual(stream.step, (4, 5))
        numbers = {line.split(" ", 1)[1].rstrip("\n"): line.split(" ", 1)[0] for line in self.lines
                   if line.startswith("#") and "[" in line}
        last = numbers["[stage-1 4/5] RUN echo two; echo to-stderr >&2"]
        self.assertIn("%s two\n" % last, self.lines)
        self.assertIn("%s to-stderr\n" % last, self.lines)
        self.assertIn("%s DONE\n" % last, self.lines)
        self.assertIn("%s one\n" % numbers["[stage-1 2/5] RUN echo one && sleep 1"], self.lines)
        self.assertIn("#2 [context alpine:3.20] load metadata for alpine:3.20@sha256:"
                      "d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc\n", self.lines)
        self.assertIsNone(stream.failed)

    def test_a_failed_step_is_its_number_and_its_error(self):
        stream = self.stream(FAILED_STEP)
        self.assertEqual(self.steps, [(2, 4)])
        failure = stream.failure("app", 1)
        self.assertEqual(failure.code, "image_build_failed")
        self.assertEqual((failure.details["step"], failure.details["steps"]), (2, 4))
        self.assertEqual(failure.details["instruction"], "[2/4] RUN echo failing-step >&2; exit 3")
        self.assertIn("exit code: 3", failure.details["error"])
        self.assertIn("#1 failing-step\n", self.lines)
        self.assertEqual(self.lines[-3:], [
            "   5 |     \n", "--------------------\n",
            'error: failed to solve: process "/bin/sh -c echo failing-step >&2; exit 3" did not complete '
            'successfully: exit code: 3\n'])

    def test_a_denied_source_is_the_reference_the_policy_denied(self):
        stream = self.stream(DENY)
        failure = stream.failure("app", 1)
        self.assertEqual(failure.code, "image_build_invalid")
        self.assertEqual(failure.details, {"rule": "source_denied", "ref": "docker.io/library/alpine:3.20",
                                           "folder": "app"})
        self.assertFalse(any("fsverity" in line for line in self.lines))

    def test_a_refusal_before_any_step_is_the_frontends(self):
        failure = self.stream(FRONTEND_REFUSED).failure("app", 1)
        self.assertEqual(failure.code, "image_build_invalid")
        self.assertEqual(failure.details["rule"], "frontend_refused")

    def test_output_without_its_line_end_is_kept_and_the_fsverity_warning_dropped(self):
        noise = (b'time="2026-12-09T00:03:01Z" level=warning msg="failed check for fsverity support" '
                 b'error="enable fsverity failed: operation not supported" path=/in/oci\n')
        self.stream(noise + rawjson_log("sha256:" + "2" * 64, "no line end"))
        self.assertEqual(self.lines, ["#1 no line end\n"])


class AttemptTest(Builder):
    def test_a_fresh_store_can_build_without_any_oci_inputs(self):
        create = self.site.docker.create_container

        def create_with_bind_checks(args):
            for index, option in enumerate(args):
                if option == "--mount":
                    source = next(part[4:] for part in args[index + 1].split(",") if part.startswith("src="))
                    if not Path(source).exists():
                        raise ProgonError("docker_error", "bind source is absent", {})
            return create(args)

        self.site.docker.create_container = create_with_bind_checks
        _, answer = self.build({"app": "FROM scratch\n"})
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertNotIn("--oci-layout", self.attempts[0]["command"])

    def test_a_rebuilt_neighbour_replaces_the_export_left_by_docker_disk_eviction(self):
        self.image(ALPINE)
        first, initial = self.build(CHAIN)
        old = initial["outcome"]["images"][0]
        self.site.ok(self.site.call("release", *self.site.cred(first)))
        next_grant = self.grant()
        self.begin(next_grant, CHAIN, "app")
        root = imageoci.root_name("key", old["key"])
        self.assertEqual(imageoci.roots(self.store())[root]["digest"], old["image_id"])
        self.site.docker.info["DockerRootDir"] = str(self.site.root)
        imagedisk.evict(self.store(), self.site.docker,
                       lambda path: KEYS_FS if str(path) == str(self.site.root) else ONE_FS,
                       KEYS_FS, lambda: 0, 1, "demo")
        self.assertIsNone(self.store().read_record(old["key"]))
        self.assertEqual(imageoci.roots(self.store())[root]["digest"], old["image_id"])
        self.layers["base"] = [b"a different build of the same key"]
        self.execute(next_grant)
        new = self.poll(next_grant)["outcome"]["images"][0]
        self.assertEqual(new["key"], old["key"])
        self.assertNotEqual(new["image_id"], old["image_id"])
        self.assertEqual(imageoci.roots(self.store())[root]["digest"], new["image_id"])
        self.assertTrue(any(new["image_id"] in value for value in self.attempts[-1]["contexts"]))

    def test_the_attempts_container_is_the_builder_capped_by_the_grant_that_builds_on_a_network_of_its_own(self):
        """Limits of the grant that builds (the second, after the first one's build failed), its own network,
        the grant's labels, read-only inputs, nothing of the host's credentials."""
        self.image(ALPINE)
        folders = {"app": "FROM %s\nRUN true\n" % ALPINE}
        self.exit_codes["app"] = 1
        self.stream["app"] = FAILED_STEP
        first = self.grant()
        _, failed = self.build(folders, grant=first)
        self.assertEqual(failed["outcome"]["error"]["code"], "image_build_failed")
        del self.exit_codes["app"], self.stream["app"]
        code, second, _ = self.site.call("acquire", "--owner", "bob", "--request-key", "second", "--project", "demo",
                                         "--task", "unit", "--cpu", "1", "--memory-mib", "1024", "--disk-mib", "1024",
                                         "--image-build")
        self.assertEqual(code, 0, second)
        _, answer = self.build(folders, grant=second)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(self.attempts[0]["key"], self.attempts[1]["key"])
        for grant, attempt, cpu, memory in ((first, self.attempts[0], "2.0", 2048), (second, self.attempts[1], "1.0",
                                                                                     1024)):
            arguments = next(args for args in self.site.docker.created if "--mount" in args
                             and args[args.index("--label") + 1] == "progon.grant=" + grant["grant_id"])
            options = dict(zip(arguments[:arguments.index("--mount")][::2],
                               arguments[:arguments.index("--mount")][1::2]))
            prefix = store.name_prefix(grant["grant_id"])
            self.assertEqual(options["--name"], prefix + "imgbuild")
            self.assertEqual(options["--network"], prefix + "imgbuild")
            self.assertEqual((options["--cpus"], options["--memory"], options["--memory-swap"]),
                             (cpu, str(memory << 20), str(memory << 20)))
            self.assertEqual(options["--user"], "4321:4322")
            labels = dict(value.partition("=")[::2] for flag, value in zip(arguments, arguments[1:])
                          if flag == "--label")
            self.assertEqual(labels, {"progon.grant": grant["grant_id"], "progon.owner": grant_owner(self, grant),
                                      "progon.role": "image-build", "progon.image.attempt": labels.get(
                                          "progon.image.attempt"),
                                      "progon.image.keyhash": hashlib.sha256(attempt["key"].encode()).hexdigest()})
            self.assertRegex(labels["progon.image.attempt"], r"^[0-9a-f]{16}$")
            self.assertNotIn("--env", arguments)
            self.assertEqual(arguments.count("--network"), 1)
            builder = arguments[-3]
            self.assertIn(builder, [info["Id"] for tag, info in self.site.docker.images.items()
                                    if tag.startswith("progon-buildkit:")])
            record = self.store().read_record(attempt["key"])
            self.assertEqual(record["root"], imagestage.root_hash(self.site.root))
            self.assertEqual(record["builder"], builder)
            self.assertEqual(arguments[-2:], ["--addr", "tcp://127.0.0.1:1234"])
            mounts = attempt["mounts"]
            self.assertEqual(sorted(mounts), ["/in/context", "/in/dockerfile", "/in/oci", "/in/policy.json", "/out"])
            self.assertEqual({target for target, (_, read_only) in mounts.items() if not read_only}, {"/out"})
            for source, _ in mounts.values():
                self.assertTrue(Path(source).is_relative_to(self.site.image_store), source)
                self.assertNotIn(".docker", source)
                self.assertNotIn("netrc", source)
            self.assertEqual(attempt["user"], "%d:%d" % (os.getuid(), os.getgid()))
        self.assert_no_attempt_objects()

    def test_buildctl_is_given_the_rewritten_dockerfile_the_deny_policy_and_only_synthetic_or_trigger_contexts(self):
        """The policy of every folder of the chain: the collisions of names with stages."""
        self.image(ALPINE, onbuild=["COPY --from=%s /bin/busybox /busybox" % "busybox:1.36.1"])
        self.image(BUSYBOX)
        base = ("FROM %s AS alpine\nRUN true\nFROM alpine:3.20\nCOPY --from=0 /a /a\nCOPY --from=alpine /b /b\n"
                % "alpine:3.20")
        app = "FROM progon.local/base AS base\nFROM alpine:3.20 AS busybox\nFROM base\nCOPY --from=busybox /c /c\n"
        _, answer = self.build({"base": base, "app": app})
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual([attempt["folder"] for attempt in self.attempts], ["base", "app"])
        for attempt, original in zip(self.attempts, (base, app)):
            command = attempt["command"]
            self.assertEqual(attempt["policy"], imageinputs.POLICY)
            self.assertEqual(command[command.index("--source-policy-file") + 1], "/in/policy.json")
            self.assertNotEqual(attempt["dockerfile"], original)
            self.assertEqual(len(attempt["dockerfile"].split("\n")), len(original.split("\n")))
            stages = {"alpine", "base", "busybox"}
            for context in attempt["contexts"]:
                name = context.split("=", 1)[0]
                self.assertNotIn(name, stages)
                self.assertTrue(name.startswith("progon.invalid/x") or name == "busybox:1.36.1", name)
                self.assertRegex(context.split("=", 1)[1], r"^oci-layout://store@sha256:[0-9a-f]{64}$")
            self.assertEqual(command[command.index("--oci-layout") + 1], "store=/in/oci")
            self.assertIn("platform=linux/amd64", command)
            self.assertIn("label:progon.image.format=1", command)
        base_lines = self.attempts[0]["dockerfile"].split("\n")
        self.assertEqual(base_lines[:5], ["FROM progon.invalid/x0 AS alpine", "RUN true", "FROM progon.invalid/x0",
                                          "COPY --from=0 /a /a", "COPY --from=alpine /b /b"])
        # the trigger's reference is a context only where no stage has its name
        self.assertIn("busybox:1.36.1", [c.split("=", 1)[0] for c in self.attempts[0]["contexts"]])

    def test_the_image_is_tagged_once_its_id_is_the_archives_root_and_a_stale_tag_is_replaced(self):
        """Success: the archive's root loaded under a temporary name, checked, tagged; a tag of the
        key that was there before without a record is not adopted. The child gets the parent through the daemon."""
        self.image(ALPINE, layer=b"marker alpine")
        alpine_layer = (b"marker alpine" * 16)
        self.layers["base"] = [alpine_layer, b"marker base"]
        stale = "sha256:" + "5" * 64

        def plant_stale_tag(attempt, _stopped):
            if attempt["folder"] == "base":
                reference = imagestore.image_reference(attempt["key"])
                self.site.docker.images[reference] = {"Id": stale, "Config": {"Env": []}}
                self.daemon.ids[reference] = stale
            else:  # the child: the parent's image is a root of `oci/` exported from the daemon
                roots = imageoci.roots(self.store())
                parent = roots[imageoci.root_name("key", self.attempts[0]["key"])]["digest"]
                attempt["parent_root"] = parent
                attempt["blobs"] = {digest: (Path(self.site.image_store) / "oci" / "blobs" / "sha256" / digest[7:])
                                    .is_file() for digest in (_digest(alpine_layer), _digest(b"marker base"))}
            return None
        self.during = plant_stale_tag
        _, answer = self.build({"base": "FROM %s\nRUN echo base > /m-base\n" % ALPINE,
                                "app": "FROM progon.local/base\nRUN true\n"})
        self.assertEqual(answer["state"], "succeeded", answer)
        base, app = self.attempts
        image_id = base["root"]
        self.assertEqual(answer["outcome"]["images"][0]["image_id"], image_id)
        record = self.store().read_record(base["key"])
        self.assertEqual(record["image_id"], image_id)
        self.assertEqual(record["projects"], [["demo", "base"]])
        self.assertEqual(self.site.docker.images[imagestore.image_reference(base["key"])]["Id"], image_id)
        keymeta = json.loads(self.store().keymeta_path(base["key"]).read_text())
        self.assertEqual((keymeta["key"], keymeta["onbuild"]), (base["key"], []))
        calls = [call[0] for call in self.daemon.calls if call[0] in ("load", "image_id", "tag")]
        self.assertEqual(calls[:3], ["load", "image_id", "tag"])
        self.assertEqual(app["parent_root"], image_id)
        self.assertIn("progon.invalid/x0=oci-layout://store@" + image_id, app["contexts"])
        self.assertEqual(app["blobs"], {_digest(alpine_layer): True, _digest(b"marker base"): True})
        self.assertIn(("export", imagestore.image_reference(base["key"])), self.daemon.calls)
        self.assert_no_attempt_objects()
        self.assertEqual([name for name in self.daemon.ids if name.startswith("progon-attempt:")], [])


class FailureTest(Builder):
    """Every failure leaves nothing under the key."""

    FOLDERS = {"app": "FROM %s\nRUN true\n" % ALPINE}

    def build_failure(self, **setup):
        self.image(ALPINE)
        for name, value in setup.items():
            getattr(self, name)["app"] = value
        _, answer = self.build(self.FOLDERS)
        self.assertEqual(answer["state"], "failed", answer)
        self.assert_nothing_under(self.attempts[-1]["key"], failed=True)
        return answer["outcome"]["error"]

    def test_a_failed_step(self):
        error = self.build_failure(stream=FAILED_STEP, exit_codes=1)
        self.assertEqual(error["code"], "image_build_failed")
        self.assertEqual((error["details"]["step"], error["details"]["steps"]), (2, 4))
        self.assertEqual(error["details"]["folder"], "app")

    def test_a_source_the_policy_denies_is_an_invalid_description_naming_the_reference(self):
        error = self.build_failure(stream=DENY, exit_codes=1)
        self.assertEqual(error["code"], "image_build_invalid")
        self.assertEqual((error["details"]["rule"], error["details"]["ref"], error["details"]["folder"]),
                         ("source_denied", "docker.io/library/alpine:3.20", "app"))

    def test_a_refusal_of_the_frontend_before_any_step(self):
        error = self.build_failure(stream=FRONTEND_REFUSED, exit_codes=1)
        self.assertEqual(error["code"], "image_build_invalid")
        self.assertEqual(error["details"]["rule"], "frontend_refused")

    def test_an_image_for_another_platform(self):
        error = self.build_failure(architecture="arm64")
        self.assertEqual(error["code"], "image_build_failed")
        self.assertEqual((error["details"]["reason"], error["details"]["platform"]), ("platform", "linux/arm64"))
        self.assertNotIn(("load",), [call[:1] for call in self.daemon.calls])

    def test_a_cancel_during_the_build(self):
        grant = self.grant()

        def cancel(_attempt, stopped):
            self.ok(grant, "--cancel")
            self.assertEqual(stopped(), "cancelled")
            return None
        self.during = cancel
        self.image(ALPINE)
        _, answer = self.build(self.FOLDERS, grant=grant)
        error = answer["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["reason"]), ("image_grant_closed", "cancelled"))
        self.assert_nothing_under(self.attempts[-1]["key"])

    def test_an_import_the_daemon_refuses(self):
        self.daemon.load_error = ProgonError("docker_error", "the daemon refused the image", {"command": "images/load"})
        error = self.build_failure()
        self.assertEqual(error["code"], "docker_error")

    def test_a_completed_load_followed_by_a_stop_removes_the_temporary_tag(self):
        load = self.daemon.load

        def stop_after_load(*args):
            load(*args)
            raise imagestore.Stopped("cancelled")

        self.daemon.load = stop_after_load
        self.image(ALPINE)
        _, answer = self.build(self.FOLDERS)
        self.assertEqual(answer["outcome"]["error"]["details"]["reason"], "cancelled")
        self.assert_nothing_under(self.attempts[-1]["key"])

    def test_a_tag_written_before_a_lost_reply_is_removed(self):
        tag = self.daemon.tag

        def lost_reply(*args):
            tag(*args)
            raise ProgonError("docker_unavailable", "lost tag reply", {})

        self.daemon.tag = lost_reply
        self.assertEqual(self.build_failure()["code"], "docker_unavailable")

    def test_a_renamed_key_record_is_removed_if_its_directory_sync_fails(self):
        sync_directory = store.sync_directory

        def fail_after_record_rename(path):
            if self.attempts and self.store().record_path(self.attempts[-1]["key"]).is_file() \
                    and Path(path) == self.store().record_path(self.attempts[-1]["key"]).parent:
                raise OSError(errno.ENOSPC, "disk full")
            sync_directory(path)

        self.image(ALPINE)
        with mock.patch.object(store, "sync_directory", side_effect=fail_after_record_rename):
            _, answer = self.build(self.FOLDERS)
        self.assertEqual(answer["state"], "failed")
        self.assert_nothing_under(self.attempts[-1]["key"])

    def test_the_final_log_failing_does_not_leave_a_ready_key(self):
        write = imagestage.Log.write

        def fail_final_log(log, data):
            if data.startswith(b"built: "):
                raise OSError(errno.ENOSPC, "disk full")
            write(log, data)

        self.image(ALPINE)
        with mock.patch.object(imagestage.Log, "write", fail_final_log):
            _, answer = self.build(self.FOLDERS)
        self.assertEqual(answer["state"], "failed")
        self.assert_nothing_under(self.attempts[-1]["key"])

    def test_a_loaded_image_that_is_not_the_archives_root_is_never_tagged(self):
        self.daemon.loaded_id = "sha256:" + "e" * 64
        error = self.build_failure()
        self.assertEqual((error["code"], error["details"]["reason"]), ("docker_error", "image_mismatch"))
        self.assertNotIn("tag", [call[0] for call in self.daemon.calls])

    def test_the_tail_is_the_end_of_the_log_in_short_lines(self):
        """At most 20 lines of at most 200 characters, from the end."""
        failing = "sha256:957f87bae226111f974bf079d72ba99ab08a012727db6e2eddca01db8f587751"  # the failing step
        long_line = rawjson_log(failing, "x" * 500 + "\n")
        lines = FAILED_STEP.split(b"\n")
        stream = SUCCESS + b"\n".join(lines[:3]) + b"\n" + long_line + b"\n".join(lines[3:])
        error = self.build_failure(stream=stream, exit_codes=1)
        tail = error["details"]["tail"]
        self.assertLessEqual(len(tail), 20)
        self.assertTrue(all(len(line) <= 200 for line in tail))
        self.assertEqual([len(line) for line in tail if "x" * 100 in line], [200])  # the long line, cut
        self.assertTrue(tail[-1].startswith("error: [2/4] RUN echo failing-step"), tail[-1])
        self.assertIn('error: failed to solve: process "/bin/sh -c echo failing-step >&2; exit 3" did not complete '
                      'successfully: exit code: 3', tail)
        self.assertEqual(len(tail), 20)


class HealthTest(Builder):
    def test_a_builder_that_does_not_start_is_recorded_and_the_next_start_clears_it(self):
        """health.json through the real path; `status` says builder_failed, then ready."""
        self.site.spawned = []  # a gc pass status starts is recorded, not run: it would sweep what the build left
        self.image(ALPINE)
        first, second = self.grant(), self.grant()
        self.site.docker.image_builder_exit_code = 1
        _, failed = self.build(self.FOLDERS, grant=first)
        error = failed["outcome"]["error"]
        self.assertEqual((error["code"], error["details"]["reason"]), ("image_builder_unavailable", "builder_failed"))
        health = json.loads((Path(self.site.image_store) / "health.json").read_text())
        self.assertFalse(health["builder"]["ok"])
        self.assertIn("rootlesskit", health["builder"]["message"])
        field = self.site.ok(self.site.call("status", "--owner", "alice"))["image_build"]
        self.assertEqual(field["reason"], "builder_failed")
        self.assert_no_attempt_objects()
        self.site.docker.image_builder_exit_code = None
        _, answer = self.build(self.FOLDERS, grant=second)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertTrue(json.loads((Path(self.site.image_store) / "health.json").read_text())["builder"]["ok"])
        field = self.site.ok(self.site.call("status", "--owner", "alice"))["image_build"]
        self.assertEqual((field["state"], field["reason"]), ("ready", None))

    FOLDERS = FailureTest.FOLDERS


FLOOR = 5120 << 20  # reserve.disk_mib of the site's server.toml: the line of a grant alone on its filesystem
ONE_FS, KEYS_FS = 10 ** 12 + 1, 10 ** 12 + 2  # filesystems no reserve published at `acquire` names


class DiskLineTest(Builder):
    """A build's disk line (protocol §4 "Disk reserves") on the real stage and builder paths: the daemon's and the
    image store's filesystems are one filesystem here, the daemon's key images lie on another; `self.disk()` is what
    that one filesystem has free."""

    FIRST = {"app": "FROM %s\nRUN true\n" % ALPINE}
    COLD = {"app": "FROM %s\nRUN make\n" % ALPINE}

    def setUp(self):
        super().setUp()
        self.disk = lambda: PLENTY
        built = self.site.context

        def context(root, site_config):
            ctx = built(root, site_config)
            ctx.statvfs = lambda _path: self.disk()
            ctx.device = lambda path: KEYS_FS if str(path) == self.site.docker.info["DockerRootDir"] else ONE_FS
            return ctx
        self.site.context = context

    def cold_stage(self):
        """(grant, tree): a stage begun on a key no stage built, its folder sent and its base already stored by an
        earlier stage, released since, whose folder `tree` is left unused in the image store."""
        self.image(ALPINE)
        grant, answer = self.build(self.FIRST)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        tree = self.sent["app"][1]
        grant = self.grant()
        self.begin(grant, self.COLD, "app")
        return grant, tree

    def test_a_cold_build_below_the_line_evicts_on_its_filesystem_first_and_builds(self):
        grant, tree = self.cold_stage()
        earlier = imagecontext.content_path(self.store(), tree)
        self.disk = lambda: NONE_LEFT if earlier.is_dir() else PLENTY  # short until the unused folder goes
        self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertFalse(earlier.exists())
        self.assertTrue(imagecontext.meta_path(self.store(), tree).is_file())  # its graph stays
        image = answer["outcome"]["images"][0]
        self.assertEqual((image["result"], image["evicted"]["count"]), ("built", 1))
        self.assertEqual(len(self.attempts), 2)

    def test_a_cold_build_below_the_line_with_nothing_to_evict_is_refused_with_the_numbers_before_it_starts(self):
        grant, tree = self.cold_stage()
        shutil.rmtree(imagecontext.content_path(self.store(), tree))  # nothing is left to evict on the filesystem
        self.disk = lambda: NONE_LEFT
        self.execute(grant)
        answer = self.poll(grant)
        error = answer["outcome"]["error"]
        self.assertEqual(error["code"], "image_insufficient_disk", error)
        self.assertEqual({name: error["details"][name] for name in
                          ("fs", "available_bytes", "required_bytes", "evictable_bytes", "folder")},
                         {"fs": "docker", "available_bytes": 0, "required_bytes": FLOOR, "evictable_bytes": 0,
                          "folder": "app"})
        self.assertEqual(len(self.attempts), 1)  # the builder never ran for it
        self.assert_no_attempt_objects()

    def test_a_build_the_watch_stops_fails_with_the_filesystem_and_its_numbers_which_its_waiters_read(self):
        def fill(_attempt, _stopped):
            self.disk = lambda: NONE_LEFT
            self.site.clock.advance(imagedisk.WATCH_SECONDS)  # the watch measures again
            return None
        self.during = fill
        self.image(ALPINE)
        _, answer = self.build(self.FIRST)
        error = answer["outcome"]["error"]
        expected = {"fs": "docker", "available_bytes": 0, "required_bytes": FLOOR, "folder": "app"}
        self.assertEqual(error["code"], "image_disk_full", error)
        self.assertEqual({name: error["details"][name] for name in expected}, expected)
        key = self.attempts[-1]["key"]
        shared = self.store().read_outcome(key, self.store().read_attempt(key))  # what a stage waiting for it ends with
        self.assertEqual(shared["code"], "image_disk_full")
        self.assertEqual({name: shared["details"][name] for name in expected}, expected)
        self.assert_nothing_under(key, failed=True)

    def below_line_after_load(self, reclaims):
        grant, tree = self.cold_stage()
        earlier = imagecontext.content_path(self.store(), tree)
        load = self.daemon.load

        def fill_after_load(archive, stop):
            load(archive, stop)
            self.disk = lambda: PLENTY if reclaims and not earlier.exists() else NONE_LEFT

        self.daemon.load = fill_after_load
        self.execute(grant)
        self.assertFalse(earlier.exists())
        return self.poll(grant)["outcome"]

    def test_import_preflight_can_evict_after_the_last_build_watch_sample(self):
        grant, tree = self.cold_stage()
        earlier = imagecontext.content_path(self.store(), tree)
        execute = self.site.docker.exec_handler

        def finish_below_line(*args):
            code = execute(*args)
            self.disk = lambda: NONE_LEFT if earlier.exists() else PLENTY
            self.site.clock.advance(imagedisk.WATCH_SECONDS)
            return code

        self.site.docker.exec_handler = finish_below_line
        self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertFalse(earlier.exists())
        self.assertEqual(answer["outcome"]["images"][0]["evicted"]["count"], 1)

    def test_import_preflight_reclaims_a_separate_image_store_before_load(self):
        self.daemon.root = str(self.site.root)
        self.site.docker.info["DockerRootDir"] = str(self.site.root)
        make_context = self.site.context

        def context(root, site_config):
            ctx = make_context(root, site_config)
            ctx.statvfs = lambda path: PLENTY if Path(path) == self.site.root else self.disk()
            return ctx

        self.site.context = context
        grant, tree = self.cold_stage()
        earlier = imagecontext.content_path(self.store(), tree)
        execute = self.site.docker.exec_handler
        load = self.daemon.load

        def finish_below_line(*args):
            result = execute(*args)
            self.disk = lambda: NONE_LEFT if earlier.exists() else PLENTY
            self.site.clock.advance(imagedisk.WATCH_SECONDS)
            return result

        def load_after_the_reclaim(archive, stop):
            if reason := stop():
                raise imagestore.Stopped(reason)
            self.assertFalse(earlier.exists())
            load(archive, stop)

        self.site.docker.exec_handler = finish_below_line
        self.daemon.load = load_after_the_reclaim
        self.execute(grant)
        answer = self.poll(grant)
        self.assertEqual(answer["state"], "succeeded", answer)
        self.assertEqual(answer["outcome"]["images"][0]["evicted"]["count"], 1)

    def test_after_import_eviction_makes_room_to_publish_the_image(self):
        outcome = self.below_line_after_load(reclaims=True)
        self.assertEqual(outcome["images"][0]["evicted"]["count"], 1)

    def test_an_import_that_cannot_make_room_does_not_publish_the_image(self):
        outcome = self.below_line_after_load(reclaims=False)
        self.assertEqual(outcome["error"]["code"], "image_disk_full")
        self.assert_nothing_under(self.attempts[-1]["key"], failed=True)


class NeighbourUseTest(Builder):
    def test_a_warm_neighbour_is_used_even_if_the_child_fails_or_is_cancelled(self):
        self.image(ALPINE)
        first, prepared = self.build({"base": CHAIN["base"]}, final="base")
        key = prepared["outcome"]["images"][0]["key"]
        self.site.ok(self.site.call("release", *self.site.cred(first)))
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                self.site.clock.advance(30)
                grant = self.grant()
                self.exit_codes["app"] = 1
                def cancel(_attempt, _stopped):
                    self.ok(grant, "--cancel")

                self.during = cancel if cancelled else None
                _, answer = self.build(CHAIN, grant=grant)
                self.assertEqual(answer["outcome"]["error"]["code"],
                                 "image_grant_closed" if cancelled else "image_build_failed")
                self.assertEqual(self.store().read_record(key)["used_at"], store.iso(self.site.clock()))


def grant_owner(case, grant):
    return store.read_grant(case.site.root, grant["grant_id"])["owner"]


if __name__ == "__main__":
    unittest.main()
