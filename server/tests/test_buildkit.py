"""The grant's BuildKit daemon (protocol §6, runner spec `buildkit`): created by the server, confined, counted, removed."""

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from progon_server import buildkit, config, imageownership, imagestore, store
from progon_server.errors import ProgonError
from tests.support import SERVER_TOML, Site, option_values

BUILDKIT_IMAGE = "moby/buildkit:v0.35.1-rootless"
BUILDKIT_TOML = SERVER_TOML.replace("logs_max_bytes = 4096\n",
                                    'logs_max_bytes = 4096\nbuildkit_image = "%s"\n' % BUILDKIT_IMAGE)
BUILDKIT = {"cpu": 1, "memory_mib": 512}
MIB = 1024 * 1024


# The host's subordinate id files: other users first, the runner (runner_uid 4321 of SERVER_TOML) by number.
SUBUID = "sander:100000:65536\nawx:165536:65536\n4321:300000:65536\n"
SUBGID = "sander:100000:65536\n4321:400000:70000\n"


class BuildkitCase(unittest.TestCase):
    toml = BUILDKIT_TOML
    subuid = SUBUID
    subgid = SUBGID

    def setUp(self):
        files = Path(tempfile.mkdtemp(prefix="progon-subid-"))
        self.addCleanup(shutil.rmtree, files)
        for name, text in (("subuid", self.subuid), ("subgid", self.subgid)):
            (files / name).write_text(text)
            patcher = mock.patch.object(buildkit, "SUB%s_FILE" % name[3:].upper(), str(files / name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.site = Site(self, toml=self.toml)
        self.site.docker.images[BUILDKIT_IMAGE] = {"Id": "sha256:" + "9" * 64, "Config": {"Env": []}}
        self.grant = self.site.grant(cpu="3", memory="2560")
        self.gid = self.grant["grant_id"]
        self.prefix = "pg-%s-" % self.gid[:12]

    def start(self, **overrides):
        spec = dict(cpu=2, memory_mib=2048, broker=True, network="grant", buildkit=BUILDKIT)
        spec.update(overrides)
        return self.site.start(self.grant, **spec)

    def created(self, name):
        return [args for args in self.site.docker.created if option_values(args, "--name") == [self.prefix + name]]


class DerivedImageUseTest(BuildkitCase):
    toml = "image_gc_keep_seconds = 60\n" + BUILDKIT_TOML

    def setUp(self):
        super().setUp()
        self.docker = self.site.docker
        self.docker.info.update(DockerRootDir=str(self.site.root), DriverStatus=[])
        imagestore.register_root(self.site.image_store, self.site.root)
        self.ctx = self.site.context(self.site.root, config.load(self.site.root))
        self.record = store.read_grant(self.site.root, self.gid)
        self.base = self.docker.image_inspect(BUILDKIT_IMAGE)

    def use(self, stop=None):
        return buildkit.runner_image(self.ctx, self.record, self.base, stop=stop)

    def built_image(self):
        [(tag, _, _)] = self.docker.builds
        image = self.docker.images[tag]
        image["CreatedEpoch"] = int(self.site.clock.now)
        return image

    def eligible(self):
        return self.site.ok(self.site.call("gc", "--dry-run"))["owned_images"]["eligible"]

    def assert_reuse_restores_collection(self, expected_id):
        self.site.clock.advance(61)
        self.assertEqual(self.use()["Id"], expected_id)
        self.assertEqual(len(self.docker.builds), 1)
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        self.assertEqual(self.eligible(), 0)
        self.site.clock.advance(61)
        self.assertEqual(self.eligible(), 1)

    def test_reuse_recovers_a_mark_when_cancellation_interrupts_the_first_inspection(self):
        inspect = self.docker.image_inspect

        def inspect_with_cancellation(ref, stop=None):
            if stop is not None:
                imagestore.check_stop(stop)
            return inspect(ref, stop=stop)

        with mock.patch.object(self.docker, "image_inspect", inspect_with_cancellation):
            with self.assertRaises(imagestore.Stopped) as caught:
                self.use(stop=lambda: "cancelled" if self.docker.builds else None)
        self.assertEqual(caught.exception.reason, "cancelled")
        self.assert_reuse_restores_collection(self.built_image()["Id"])

    def test_reuse_recovers_a_mark_when_the_first_write_could_not_open_the_stamp(self):
        touch = Path.touch

        def unavailable_stamp(path, *args, **kwargs):
            if path.parent.name == imageownership.DERIVED_USES:
                raise PermissionError("image store unavailable")
            return touch(path, *args, **kwargs)

        with mock.patch.object(Path, "touch", unavailable_stamp):
            image_id = self.use()["Id"]
        self.assertEqual(self.built_image()["Id"], image_id)
        self.assert_reuse_restores_collection(image_id)

    def test_reuse_does_not_make_an_image_for_a_different_base_collectible(self):
        # A cache hit at the expected tag has labels for a different base and no usage mark in this store.
        with mock.patch.object(Path, "touch", side_effect=PermissionError("image store unavailable")):
            self.use()
        image = self.built_image()
        image["Config"]["Labels"][buildkit.DERIVED_LABEL] = "sha256:" + "8" * 64
        self.assertEqual(self.use()["Id"], image["Id"])
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        self.site.clock.advance(61)
        self.assertEqual(self.eligible(), 0)

    def test_reusing_a_derivation_postpones_collection_of_its_owned_base(self):
        now = self.site.clock.now
        self.docker.images[BUILDKIT_IMAGE]["Metadata"] = {"LastTagTime": store.iso(now)}
        self.base = self.docker.image_inspect(BUILDKIT_IMAGE)
        cache = imageownership.cache_path(self.site.root)
        imageownership.note_pull(cache, self.site.root, self.base, BUILDKIT_IMAGE, None,
                                 (self.docker.info["ID"], set()), now)
        derived = self.use()["Id"]
        self.assertEqual(self.built_image()["Id"], derived)

        self.site.clock.advance(55)
        self.assertEqual(self.use()["Id"], derived)
        self.assertEqual(len(self.docker.builds), 1)
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        self.site.clock.advance(6)
        self.assertEqual(self.eligible(), 0)
        self.site.clock.advance(55)
        self.assertEqual(self.eligible(), 2)


class StartTest(BuildkitCase):
    def test_a_release_cannot_finish_while_the_daemon_volume_is_made(self):
        # A release that comes between the start's "grant open" check and its volume must wait for the volume and
        # remove it, not finish (and let `drain --status` say empty) before the volume exists.
        real_create_volume = self.site.docker.create_volume
        outcome = {}

        def release():
            outcome["release"] = self.site.call("release", *self.site.cred(self.grant))[:2]

        releaser = threading.Thread(target=release)

        def create_volume(name, labels):
            releaser.start()
            releaser.join(3)
            outcome["released_before_the_volume"] = not releaser.is_alive()
            return real_create_volume(name, labels)

        self.site.docker.create_volume = create_volume
        code, document, _ = self.start()
        releaser.join(30)
        self.assertFalse(outcome["released_before_the_volume"])
        self.assertEqual(outcome["release"][0], 0, outcome["release"])
        # The start may still win its last phase (then the release removes the run as well) or lose it.
        self.assertIn(code, (0, 4, 10), document)  # 4: released by then, 10: being released
        self.assertEqual((self.site.docker.volumes, self.site.docker.containers), ({}, {}))
        _, status, _ = self.site.call("drain", "--status")
        self.assertTrue(status["empty"])

    def test_a_release_during_the_image_build_leaves_no_daemon_volume(self):
        # The daemon's image is derived first, which may take minutes; the grant is released meanwhile, and a
        # failure after its volume would be made must leave nothing of it either.
        real_build = self.site.docker.build_image
        real_create = self.site.docker.create_container

        def build_image(tag, dockerfile, labels, timeout):
            self.assertEqual(self.site.call("release", *self.site.cred(self.grant))[0], 0)
            return real_build(tag, dockerfile, labels, timeout)

        def create_container(args):
            if "progon.role=buildkit" in args:
                raise ProgonError("docker_error", "docker create failed", {"command": "create"})
            return real_create(args)

        self.site.docker.build_image = build_image
        self.site.docker.create_container = create_container
        code, document, _ = self.start()
        self.assertNotEqual(code, 0, document)
        self.assertEqual(self.site.docker.volumes, {})
        _, status, _ = self.site.call("drain", "--status")
        self.assertEqual((status["live_grants"], status["empty"]), (0, True))

    def test_daemon_is_the_grants_confined_capped_and_on_the_grant_network_only(self):
        self.site.ok(self.start())
        [arguments] = self.created("buildkit")
        self.assertEqual(sorted(option_values(arguments, "--label")),
                         ["progon.grant=" + self.gid, "progon.owner=alice", "progon.role=buildkit"])
        self.assertEqual(option_values(arguments, "--cpus"), ["1.0"])
        self.assertEqual(option_values(arguments, "--memory"), [str(512 * MIB)])
        self.assertEqual(option_values(arguments, "--memory-swap"), [str(512 * MIB)])
        self.assertEqual(option_values(arguments, "--cap-drop"), ["ALL"])
        self.assertEqual(option_values(arguments, "--cap-add"), ["SETUID", "SETGID"])
        self.assertEqual(option_values(arguments, "--security-opt"),
                         ["seccomp=unconfined", "apparmor=unconfined", "systempaths=unconfined"])
        self.assertEqual(option_values(arguments, "--network"), [self.prefix + "net"])
        self.assertNotIn("--privileged", arguments)
        self.assertNotIn("--cgroup-parent", arguments)
        self.assertEqual(option_values(arguments, "--mount"),
                         ["type=volume,src=%sbuildkit,dst=/home/user/.local/share/buildkit" % self.prefix])
        [(tag, _, _)] = self.site.docker.builds
        image = arguments.index(self.site.docker.images[tag]["Id"])
        self.assertEqual(arguments[image + 1:], ["--addr", "tcp://0.0.0.0:1234"])  # no insecure entitlement
        volume = self.site.docker.volumes[self.prefix + "buildkit"]
        self.assertEqual(volume["Labels"], {"progon.grant": self.gid, "progon.owner": "alice",
                                            "progon.role": "buildkit"})

    def test_daemon_runs_as_the_runner_with_the_runner_users_subordinate_ids(self):
        self.site.ok(self.start())
        [arguments] = self.created("buildkit")
        self.assertEqual(option_values(arguments, "--user"), ["4321:4322"])
        [(tag, dockerfile, labels)] = self.site.docker.builds
        self.assertTrue(tag.startswith("progon-buildkit:"))
        self.assertEqual(labels["progon.buildkit.base"], "sha256:" + "9" * 64)
        self.assertRegex(labels["progon.image.root"], r"^[0-9a-f]{16}$")
        lines = dockerfile.splitlines()
        self.assertEqual((lines[0], lines[1], lines[-1]), ("FROM " + BUILDKIT_IMAGE, "USER 0:0", "USER 4321:4322"))
        script = json.loads(lines[2][len("RUN "):])[2]
        for part in ("$1==\"user\"{$3=4321;$4=4322}", "echo user:300000:65536 > /etc/subuid",
                     "echo user:400000:70000 > /etc/subgid", "chown -R 4321:4322 /home/user /run/user/1000"):
            self.assertIn(part, script)

    def test_the_derived_image_is_built_once_and_again_for_a_new_base(self):
        self.site.ok(self.start())
        other = self.site.grant(key="request-2", cpu="3", memory="2560")
        self.site.ok(self.site.start(other, cpu=2, memory_mib=2048, broker=True, network="grant", buildkit=BUILDKIT))
        self.assertEqual(len(self.site.docker.builds), 1)
        self.site.docker.images[BUILDKIT_IMAGE] = {"Id": "sha256:" + "8" * 64, "Config": {"Env": []}}
        third = self.site.grant(key="request-3", cpu="3", memory="2560")
        self.site.ok(self.site.start(third, cpu=2, memory_mib=2048, broker=True, network="grant", buildkit=BUILDKIT))
        self.assertEqual([labels["progon.buildkit.base"] for _, _, labels in self.site.docker.builds],
                         ["sha256:" + "9" * 64, "sha256:" + "8" * 64])

    def test_a_failed_derive_is_reported_and_no_run_starts(self):
        self.site.docker.build_stderr = "ERROR: failed to solve: process did not complete successfully"
        code, document, _ = self.start()
        self.assertEqual((code, document["error"]["code"]), (12, "buildkit_failed"))
        self.assertEqual((document["error"]["details"]["reason"], document["error"]["details"]["stderr"]),
                         ("derive_failed", "ERROR: failed to solve: process did not complete successfully"))
        self.assertEqual(self.site.docker.created, [])

    def test_a_successful_derive_without_an_image_refuses_to_start_the_run(self):
        with mock.patch.object(self.site.docker, "build_image", return_value=None) as build:
            code, document, _ = self.start()

        build.assert_called_once()
        tag = build.call_args.args[0]
        self.assertTrue(tag.startswith("progon-buildkit:"))
        self.assertEqual((code, document["error"]["code"]), (12, "buildkit_failed"))
        details = document["error"]["details"]
        self.assertEqual((details["reason"], details["image"]), ("derive_failed", tag))
        self.assertEqual(self.site.docker.created, [])

    def test_runner_is_told_the_daemon_address_and_the_builder(self):
        self.site.ok(self.start())
        daemon = self.site.docker.inspect_container(self.prefix + "buildkit")
        address = daemon["NetworkSettings"]["Networks"][self.prefix + "net"]["IPAddress"]
        [runner] = self.created("run")
        environment = option_values(runner, "--env")
        for entry in ("PROGON_BUILDKIT_HOST=tcp://%s:1234" % address, "BUILDX_BUILDER=progon",
                      "BUILDX_CONFIG=/work/home/.docker/buildx"):
            self.assertIn(entry, environment)
        stored = self.site.stored(self.grant)
        self.assertIn(daemon["Id"], stored["containers"])
        self.assertIn(self.prefix + "buildkit", stored["volumes"])

    def test_replayed_start_keeps_one_daemon(self):
        self.site.ok(self.start())
        self.site.ok(self.start())
        self.assertEqual(len(self.created("buildkit")), 1)

    def test_daemon_and_runner_together_must_fit_the_grant(self):
        code, document, _ = self.start(buildkit={"cpu": 1.5, "memory_mib": 512})
        self.assertEqual((code, document["error"]["code"]), (10, "budget_exceeded"))
        self.assertEqual(document["error"]["details"]["requested"], {"cpu": 3.5, "memory_mib": 2560})
        self.assertEqual(self.site.docker.created, [])

    def test_absent_image_is_pulled(self):
        image = self.site.docker.images.pop(BUILDKIT_IMAGE)
        self.site.docker.registry[BUILDKIT_IMAGE] = image
        self.site.ok(self.start())
        self.assertEqual(self.site.docker.pulls, [(BUILDKIT_IMAGE, "linux/amd64")])

    def test_failed_pull_is_reported_with_its_reason(self):
        self.site.docker.images.pop(BUILDKIT_IMAGE)
        self.site.docker.pull_stderr = "Error response from daemon: toomanyrequests: rate limit"
        code, document, _ = self.start()
        self.assertEqual((code, document["error"]["code"]), (12, "buildkit_failed"))
        self.assertEqual(document["error"]["details"]["reason"], "registry_rate_limited")
        self.assertEqual(self.created("run"), [])

    def test_daemon_that_exits_at_start_up_is_reported_and_no_run_starts(self):
        self.site.docker.buildkit_exit_code = 1
        code, document, _ = self.start()
        self.assertEqual((code, document["error"]["code"]), (12, "buildkit_failed"))
        self.assertEqual(document["error"]["details"]["exit_code"], 1)
        self.assertEqual(self.created("run"), [])

    def test_release_removes_the_daemon_and_its_volume(self):
        self.site.ok(self.start())
        self.site.ok(self.site.call("release", *self.site.cred(self.grant)))
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.docker.volumes, {})


class SubordinateIdsTest(BuildkitCase):
    def test_runner_user_without_enough_subordinate_ids_is_refused(self):
        cases = {"no range": "sander:100000:65536\n", "too small": "4321:300000:1000\n"}
        for label, text in cases.items():
            with self.subTest(label), mock.patch.object(buildkit, "SUBGID_FILE", self.write(text)):
                code, document, _ = self.start()
                self.assertEqual((code, document["error"]["code"]), (4, "buildkit_unavailable"))
                self.assertEqual(document["error"]["details"]["reason"], "no_subordinate_ids")
        self.assertEqual((self.site.docker.created, self.site.docker.builds), ([], []))

    def test_the_range_is_found_by_login_name_or_number(self):
        path = self.write("other:1:65536\nrunner:500000:65536\n4321:600000:65536\n4322:700000:65536\n")

        def getpwuid(uid):
            if uid == 4321:
                return mock.Mock(pw_name="runner")
            raise KeyError(uid)

        with mock.patch.object(buildkit.pwd, "getpwuid", getpwuid):
            self.assertEqual(buildkit.subordinate_ids(path, 4321), (500000, 65536))  # the first of its ranges
            self.assertEqual(buildkit.subordinate_ids(path, 4322), (700000, 65536))  # no login name: its number
            self.assertIsNone(buildkit.subordinate_ids(path, 4323))
            self.assertIsNone(buildkit.subordinate_ids(str(Path(path).parent / "absent"), 4321))

    def write(self, text):
        directory = Path(tempfile.mkdtemp(prefix="progon-subid-"))
        self.addCleanup(shutil.rmtree, directory)
        (directory / "file").write_text(text)
        return str(directory / "file")


class RootRunnerTest(BuildkitCase):
    toml = BUILDKIT_TOML.replace("runner_uid = 4321", "runner_uid = 0")

    def test_a_root_runner_is_refused(self):
        code, document, _ = self.start()
        self.assertEqual((code, document["error"]["code"]), (4, "buildkit_unavailable"))
        self.assertEqual(document["error"]["details"]["reason"], "runner_is_root")
        self.assertEqual(self.site.docker.created, [])


class SpecTest(BuildkitCase):
    def test_invalid_buildkit_specs_are_refused(self):
        cases = {
            "without the broker": dict(broker=False),
            "without the grant network": dict(network="none"),
            "not an object": dict(buildkit=True),
            "missing memory": dict(buildkit={"cpu": 1}),
            "unknown key": dict(buildkit=dict(BUILDKIT, privileged=True)),
            "zero cpu": dict(buildkit={"cpu": 0, "memory_mib": 512}),
            "too little memory": dict(buildkit={"cpu": 1, "memory_mib": 64}),
            "BUILDX_BUILDER set": dict(environment={"BUILDX_BUILDER": "default"}),
            "PROGON_BUILDKIT_HOST set": dict(environment={"PROGON_BUILDKIT_HOST": "tcp://10.0.0.1:1234"}),
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                code, document, _ = self.start(**overrides)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
        self.assertEqual(self.site.docker.created, [])


class UnconfiguredHostTest(BuildkitCase):
    toml = SERVER_TOML

    def test_host_without_buildkit_image_refuses_buildkit(self):
        code, document, _ = self.start()
        self.assertEqual((code, document["error"]["code"]), (4, "buildkit_unavailable"))
        self.assertEqual(self.site.docker.created, [])


if __name__ == "__main__":
    unittest.main()
