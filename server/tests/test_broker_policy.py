"""Broker policy (protocol §6): allow-list, create policy, Σ caps, ownership, leak fixes."""

import hashlib
import io
import json
import os
import tarfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from progon_server import preparation, store
from progon_server.broker import policy
from progon_server.broker.context import process_start_ticks
from progon_server.broker.errors import BrokerError
from progon_server.broker.policy import Broker, Forward, Request
from tests.broker_fakes import (
    GID,
    MIB,
    OWNER,
    PREFIX,
    RUNNER_IMAGE,
    FakeDocker,
    FakeNative,
    foreign_labels,
    image_id,
    make_root,
    oci_archive,
    oci_members,
    own_labels,
    remove_root,
    tar_bytes,
    write_grant,
)


class PolicyCase(unittest.TestCase):
    cpu = 2.0
    memory_mib = 2048
    features = {}

    def setUp(self):
        self.root = make_root(cpu=self.cpu, memory_mib=self.memory_mib)
        self.addCleanup(remove_root, self.root)
        self.docker = FakeDocker()
        self.network_id = self.docker.add_network(PREFIX + "net", own_labels(), gateway="172.30.0.1")
        self.native = FakeNative(self.docker)
        self.broker = Broker(self.root, GID, self.docker, features=dict(self.features), native=self.native,
                             port_listening=lambda port, proto: False, host_routes=lambda: [])

    def handle(self, method, target, body=None, headers=None):
        raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        return self.broker.handle(Request(method, target, headers or {}, raw))

    def refused(self, method, target, body=None):
        with self.assertRaises(BrokerError) as caught:
            self.handle(method, target, body)
        return caught.exception

    def create(self, body, name="db"):
        body = dict({"Image": RUNNER_IMAGE}, **body)
        return self.handle("POST", f"/v1.43/containers/create?name={name}", body)

    def saved(self, target):
        """What a save delivers to the run: the archive's members by name (a file's bytes, None for anything else)."""
        stream = self.handle("GET", target)
        chunks = []
        with stream.producer() as produce:
            produce(chunks.append)
        with tarfile.open(fileobj=io.BytesIO(b"".join(chunks))) as archive:
            return {member.name: archive.extractfile(member).read() if member.isreg() else None for member in archive}

    def save_requests(self, start=0):
        """The paths of the saves that reached the daemon since its request number `start`."""
        return [path for method, path, _ in self.docker.requests[start:]
                if method == "GET" and urllib.parse.urlsplit(path).path.endswith("/get")]


class CreatePolicyTest(PolicyCase):
    def test_create_is_hardened_labelled_and_renamed(self):
        reply = self.create({"Cmd": ["sleep", "1"], "Labels": {"app": "db"},
                             "HostConfig": {"PortBindings": {"5432/tcp": [{"HostPort": ""}]}}})
        self.assertEqual(reply.status, 201)
        sent = self.docker.last_create()
        host = sent["HostConfig"]
        self.assertEqual(self.docker.created_name(), PREFIX + "db")
        self.assertEqual(sent["Labels"],
                         {"app": "db", "progon.grant": GID, "progon.owner": OWNER})
        self.assertEqual(self.docker.effective_caps(reply.body["Id"]), {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"})
        self.assertFalse(host.get("CapAdd"))
        self.assertEqual(host["SecurityOpt"], ["no-new-privileges"])
        self.assertEqual(host["NanoCpus"], 1_000_000_000)  # default min(1 CPU, grant)
        self.assertEqual(host["Memory"], 512 * MIB)  # default min(512 MiB, grant)
        self.assertEqual(host["MemorySwap"], 512 * MIB)
        self.assertEqual(host["PidsLimit"], 256)
        self.assertEqual(host["RestartPolicy"], {"Name": "no"})
        self.assertEqual(host["Ulimits"], [{"Name": "core", "Soft": 0, "Hard": 0}])
        self.assertEqual(host["PortBindings"], {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]})
        self.assertEqual(host["NetworkMode"], PREFIX + "net")

    def test_the_shared_group_is_the_one_group_a_container_may_add(self):
        shared = str(os.getgid())  # the server's primary gid: what the runner sees as PROGON_SHARED_GID
        self.assertEqual(self.create({"HostConfig": {"GroupAdd": [shared]}}).status, 201)
        self.assertEqual(self.docker.last_create()["HostConfig"]["GroupAdd"], [shared])
        other = str(os.getgid() + 1)
        error = self.refused("POST", "/containers/create?name=x",
                             {"Image": RUNNER_IMAGE, "HostConfig": {"GroupAdd": [shared, other]}})
        self.assertEqual((error.code, error.details), ("unsafe_group", {"allowed": [shared]}))

    def test_no_new_privileges_is_forced_unless_the_caller_opts_out(self):
        cases = [
            ("absent", None, ["no-new-privileges"]),
            ("label only", ["label=disable"], ["no-new-privileges", "label=disable"]),
            ("opt-out", ["no-new-privileges=false"], ["no-new-privileges=false"]),
            ("opt-out, colon form", ["no-new-privileges:false"], ["no-new-privileges=false"]),
            ("opt-out with label", ["label=disable", "no-new-privileges=false"],
             ["no-new-privileges=false", "label=disable"]),
        ]
        for number, (label, options, expected) in enumerate(cases):
            with self.subTest(label):
                host = {"NanoCpus": 100_000_000, "Memory": 64 * MIB}
                if options is not None:
                    host["SecurityOpt"] = options
                self.assertEqual(self.create({"HostConfig": host}, name=f"c{number}").status, 201)
                self.assertEqual(self.docker.last_create()["HostConfig"]["SecurityOpt"], expected)

    def test_capabilities_are_the_base_set_minus_what_the_request_drops_plus_allowed_extras(self):
        base = {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"}
        cases = [
            ("nothing asked", None, {}, base, []),
            ("drop all", None, {"CapDrop": ["ALL"]}, set(), []),
            ("drop all, lower case", None, {"CapDrop": ["all"]}, set(), []),
            ("drop two of the base", None, {"CapDrop": ["CHOWN", "cap_setuid"]}, {"DAC_OVERRIDE", "FOWNER", "SETGID"}, []),
            ("drop one the base lacks", None, {"CapDrop": ["NET_RAW"]}, base, []),
            ("root adds ptrace", "0", {"CapAdd": ["SYS_PTRACE"]}, base | {"SYS_PTRACE"}, ["SYS_PTRACE"]),
            ("root adds chroot", "root", {"CapAdd": ["CAP_SYS_CHROOT"]}, base | {"SYS_CHROOT"}, ["SYS_CHROOT"]),
            ("root drops all, adds chroot", "0", {"CapDrop": ["ALL"], "CapAdd": ["SYS_CHROOT"]}, {"SYS_CHROOT"},
             ["SYS_CHROOT"]),
            ("user adds ptrace", "1000", {"CapAdd": ["SYS_PTRACE"]}, base | {"SYS_PTRACE"}, ["SYS_PTRACE"]),
        ]
        for number, (label, user, caps, effective, shown_add) in enumerate(cases):
            with self.subTest(label):
                body = {"HostConfig": dict(caps, NanoCpus=100_000_000, Memory=64 * MIB)}
                if user is not None:
                    body["User"] = user
                reply = self.create(body, name=f"c{number}")
                self.assertEqual(reply.status, 201)
                self.assertEqual(self.docker.effective_caps(reply.body["Id"]), effective)
                self.assertEqual(self.docker.last_create()["HostConfig"].get("CapAdd") or [], shown_add)

    def test_capabilities_outside_the_rules_are_refused(self):
        cases = [
            ("unknown drop", {"CapDrop": ["SYS_BOGUS"]}, "CapDrop"),
            ("drop not a list", {"CapDrop": "ALL"}, "CapDrop"),
            ("drop not a string", {"CapDrop": [1]}, "CapDrop"),
            ("add beyond the extras", {"CapAdd": ["NET_ADMIN"]}, "CapAdd"),
            ("add all", {"CapAdd": ["ALL"]}, "CapAdd"),
        ]
        for label, caps, field in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    self.create({"User": "0", "HostConfig": caps})
                self.assertEqual((caught.exception.code, caught.exception.details), ("unsafe_hostconfig", {"field": field}))
        with self.assertRaises(BrokerError) as caught:
            self.create({"User": "1000", "HostConfig": {"CapAdd": ["SYS_CHROOT"]}})
        self.assertEqual((caught.exception.code, caught.exception.details), ("unsafe_hostconfig", {"field": "CapAdd"}))
        self.assertIsNone(self.docker.last_create())

    def test_other_security_options_are_refused(self):
        cases = [
            ("seccomp", ["seccomp=unconfined"]),
            ("apparmor", ["apparmor=unconfined"]),
            ("no-new-privileges on", ["no-new-privileges=true"]),
            ("bare no-new-privileges", ["no-new-privileges"]),
            ("other false spelling", ["no-new-privileges=0"]),
            ("opt-out twice", ["no-new-privileges=false", "no-new-privileges:false"]),
            ("label twice", ["label=disable", "label=disable"]),
            ("opt-out beside seccomp", ["no-new-privileges=false", "seccomp=unconfined"]),
            ("not a list", "no-new-privileges=false"),
            ("not a string", [False]),
        ]
        for label, options in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    self.create({"HostConfig": {"SecurityOpt": options}})
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ("unsafe_hostconfig", {"field": "SecurityOpt"}))
        self.assertIsNone(self.docker.last_create())

    def test_publish_all_ports_publishes_on_loopback_only(self):
        self.create({"ExposedPorts": {"80/tcp": {}}, "HostConfig": {"PublishAllPorts": True}})
        self.assertEqual(self.docker.last_create()["HostConfig"]["PortBindings"],
                         {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]})

    def test_dangerous_requests_are_refused(self):
        cases = [
            ("privileged", {"HostConfig": {"Privileged": True}}, "unsafe_hostconfig"),
            ("host pid", {"HostConfig": {"PidMode": "host"}}, "unsafe_hostconfig"),
            ("devices", {"HostConfig": {"Devices": [{"PathOnHost": "/dev/kvm"}]}}, "unsafe_hostconfig"),
            ("cap add", {"HostConfig": {"CapAdd": ["SYS_ADMIN"]}}, "unsafe_hostconfig"),
            ("seccomp off", {"HostConfig": {"SecurityOpt": ["seccomp=unconfined"]}}, "unsafe_hostconfig"),
            ("restart always", {"HostConfig": {"RestartPolicy": {"Name": "always"}}}, "unsafe_hostconfig"),
            ("host network", {"HostConfig": {"NetworkMode": "host"}}, "unsafe_network"),
            ("public port", {"HostConfig": {"PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0"}]}}}, "unsafe_port"),
            ("exec tmpfs", {"HostConfig": {"Tmpfs": {"/t": "rw,exec"}}}, "unsafe_tmpfs"),
            ("pids", {"HostConfig": {"PidsLimit": 100000}}, "invalid_pids_limit"),
            ("unknown field", {"Platform": "linux"}, "unsupported_config"),
            ("reserved label", {"Labels": {"progon.grant": "other"}}, "reserved_label"),
            ("foreign group", {"HostConfig": {"GroupAdd": ["0"]}}, "unsafe_group"),
            ("one container over the grant", {"HostConfig": {"NanoCpus": 3_000_000_000}}, "budget_exceeded"),
        ]
        if os.getgid() == 0:
            cases = [case for case in cases if case[0] != "foreign group"]
        for label, body, code in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    self.create(body)
                self.assertEqual(caught.exception.code, code)
        self.assertIsNone(self.docker.last_create())

    def test_sum_of_caps_over_labelled_containers_is_enforced(self):
        self.docker.add_container(PREFIX + "run", own_labels(), state="running", cpu=1.5, memory=256 * MIB)
        self.docker.add_container(PREFIX + "old", own_labels(), state="exited", cpu=2.0, memory=2048 * MIB)
        self.docker.add_container("other", foreign_labels(), state="running", cpu=2.0, memory=2048 * MIB)
        error = self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE,
                                                                   "HostConfig": {"NanoCpus": 1_000_000_000}})
        self.assertEqual(error.code, "budget_exceeded")
        self.assertEqual(error.http_status, 403)
        reply = self.create({"HostConfig": {"NanoCpus": 500_000_000, "Memory": 1792 * MIB}})
        self.assertEqual(reply.status, 201)
        error = self.refused("POST", "/containers/create?name=y", {"Image": RUNNER_IMAGE,
                                                                   "HostConfig": {"NanoCpus": 100_000_000}})
        self.assertEqual(error.code, "budget_exceeded")

    def test_two_creates_at_once_cannot_both_take_the_same_room(self):
        # `docker compose up` creates services in parallel: the second create must count the first one.
        in_daemon, entered, release_first = threading.Event(), threading.Event(), threading.Event()
        real_call = self.docker.call

        def call(method, path, body=None, **kwargs):
            if method == "POST" and "/containers/create" in path and "first" in path:
                in_daemon.set()
                release_first.wait(10)  # the first create is inside the daemon
            return real_call(method, path, body, **kwargs)

        class Watched:
            """The broker's budget lock; `entered` once the second request asks for it."""

            def __init__(self, lock):
                self.lock = lock

            def __enter__(self):
                if threading.current_thread() is second:
                    entered.set()
                return self.lock.__enter__()

            def __exit__(self, *exc):
                return self.lock.__exit__(*exc)

        self.docker.call = call
        self.broker.budget_lock = Watched(self.broker.budget_lock)
        outcomes = {}

        def create(name):
            body = {"Image": RUNNER_IMAGE, "HostConfig": {"NanoCpus": 1_500_000_000, "Memory": 256 * MIB}}
            try:
                outcomes[name] = self.handle("POST", f"/containers/create?name={name}", body).status
            except BrokerError as error:
                outcomes[name] = error.code

        first = threading.Thread(target=create, args=("first",))
        second = threading.Thread(target=create, args=("second",))
        first.start()
        while not in_daemon.is_set() and first.is_alive():
            in_daemon.wait(0.01)
        second.start()
        while not entered.is_set() and second.is_alive():
            entered.wait(0.01)
        release_first.set()
        first.join(10)
        second.join(10)
        self.assertEqual(outcomes, {"first": 201, "second": "budget_exceeded"})

    def test_a_build_reserves_only_what_a_create_running_at_once_leaves(self):
        # A build takes the grant's remainder as its caps: a create that is under way must be counted, not raced.
        in_daemon, entered, release_create = threading.Event(), threading.Event(), threading.Event()
        real_call = self.docker.call

        def call(method, path, body=None, **kwargs):
            if method == "POST" and "/containers/create" in path:
                in_daemon.set()
                release_create.wait(10)
            return real_call(method, path, body, **kwargs)

        class Watched:
            def __init__(self, lock):
                self.lock = lock

            def __enter__(self):
                if threading.current_thread() is builder:
                    entered.set()
                return self.lock.__enter__()

            def __exit__(self, *exc):
                return self.lock.__exit__(*exc)

        self.docker.call = call
        self.broker.budget_lock = Watched(self.broker.budget_lock)
        outcomes = {}

        def create():
            body = {"Image": RUNNER_IMAGE, "HostConfig": {"NanoCpus": 1_500_000_000, "Memory": 256 * MIB}}
            outcomes["create"] = self.handle("POST", "/containers/create?name=web", body).status

        def build():
            context = tar_bytes([("Dockerfile", "file", b"FROM scratch\n")])
            self.handle("POST", "/v1.43/build?t=app%3A1&dockerfile=Dockerfile&version=1", context).produce(
                lambda chunk: None)

        creator = threading.Thread(target=create)
        builder = threading.Thread(target=build)
        creator.start()
        while not in_daemon.is_set() and creator.is_alive():
            in_daemon.wait(0.01)
        builder.start()
        while not entered.is_set() and builder.is_alive():
            entered.wait(0.01)
        release_create.set()
        creator.join(10)
        builder.join(10)
        self.assertEqual(outcomes, {"create": 201})
        self.assertEqual([query["cpuquota"] for query in self.native.builds], ["50000"])  # 2 CPUs - 1.5 created

    def test_a_create_cannot_take_the_room_of_a_container_being_restarted(self):
        # `docker restart` stops the container for a moment: a create in that gap must not count it out.
        restarting = self.docker.add_container(PREFIX + "b", own_labels(), state="running", cpu=1.0)
        in_daemon, entered, release_restart = threading.Event(), threading.Event(), threading.Event()
        real_call = self.docker.call

        def call(method, path, body=None, **kwargs):
            if method == "POST" and path.endswith(f"/containers/{restarting}/restart"):
                self.docker.containers[restarting]["State"].update(Status="exited", Running=False)  # the stop
                in_daemon.set()
                release_restart.wait(10)
            return real_call(method, path, body, **kwargs)

        class Watched:
            def __init__(self, lock):
                self.lock = lock

            def __enter__(self):
                if threading.current_thread() is creator:
                    entered.set()
                return self.lock.__enter__()

            def __exit__(self, *exc):
                return self.lock.__exit__(*exc)

        self.docker.call = call
        self.broker.budget_lock = Watched(self.broker.budget_lock)
        outcomes = {}

        def restart():
            outcomes["restart"] = self.handle("POST", f"/containers/{restarting}/restart").status

        def create():
            body = {"Image": RUNNER_IMAGE, "HostConfig": {"NanoCpus": 1_500_000_000, "Memory": 256 * MIB}}
            try:
                outcomes["create"] = self.handle("POST", "/containers/create?name=web", body).status
            except BrokerError as error:
                outcomes["create"] = error.code

        restarter = threading.Thread(target=restart)
        creator = threading.Thread(target=create)
        restarter.start()
        while not in_daemon.is_set() and restarter.is_alive():
            in_daemon.wait(0.01)
        creator.start()
        while not entered.is_set() and creator.is_alive():
            entered.wait(0.01)
        release_restart.set()
        restarter.join(10)
        creator.join(10)
        self.assertEqual(outcomes["create"], "budget_exceeded")

    def test_restarting_a_running_container_over_the_grant_is_refused(self):
        self.docker.add_container(PREFIX + "a", own_labels(), state="running", cpu=1.5)
        running = self.docker.add_container(PREFIX + "b", own_labels(), state="running", cpu=1.0)
        self.assertEqual(self.refused("POST", f"/containers/{running}/restart").code, "budget_exceeded")

    def test_starting_a_stopped_container_rechecks_the_sum(self):
        self.docker.add_container(PREFIX + "a", own_labels(), state="running", cpu=1.5)
        stopped = self.docker.add_container(PREFIX + "b", own_labels(), state="exited", cpu=1.0)
        self.assertEqual(self.refused("POST", f"/containers/{stopped}/start").code, "budget_exceeded")

    def test_held_build_reservation_counts_against_the_grant(self):
        directory = self.root / "state" / "preparations"
        directory.mkdir(parents=True)
        own = os.getpid()
        (directory / ("f" * 24 + ".json")).write_text(json.dumps({
            "job_id": "f" * 24, "grant_id": GID, "kind": "build", "state": "running", "pid": own,
            "started_at": "2026-11-16T00:00:00+00:00", "reservation": {"cpu": 1.5, "memory_bytes": 256 * MIB}}))
        self.assertEqual(self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE}).code,
                         "budget_exceeded")

    def test_budget_refusal_reports_used_requested_and_limit(self):
        # The refusal keeps the numbers, held builds included.
        self.docker.add_container(PREFIX + "run", own_labels(), state="running", cpu=1.5, memory=256 * MIB)
        self.docker.add_container(PREFIX + "old", own_labels(), state="exited", cpu=2.0, memory=2048 * MIB)
        directory = self.root / "state" / "preparations"
        directory.mkdir(parents=True)
        (directory / ("f" * 24 + ".json")).write_text(json.dumps({
            "job_id": "f" * 24, "grant_id": GID, "kind": "build", "state": "running", "pid": os.getpid(),
            "started_at": "2026-11-16T00:00:00+00:00", "reservation": {"cpu": 0.25, "memory_bytes": 128 * MIB}}))
        error = self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE, "HostConfig": {
            "NanoCpus": 500_000_000, "Memory": 512 * MIB}})
        self.assertEqual((error.code, error.exit_code, error.http_status), ("budget_exceeded", 10, 403))
        self.assertEqual(error.details, {"used_cpu": 1.75, "used_memory_bytes": 384 * MIB, "requested_cpu": 0.5,
                                         "requested_memory_bytes": 512 * MIB, "limit_cpu": 2.0,
                                         "limit_memory_bytes": 2048 * MIB})

    def test_image_must_be_visible_to_the_grant(self):
        self.docker.add_image("someone/else:1", "9")
        error = self.refused("POST", "/containers/create?name=x", {"Image": "someone/else:1"})
        self.assertEqual((error.code, error.http_status), ("not_found", 404))
        preparation.pull(self.root, write_grant(self.root), "someone/else:1", native=self.native)
        self.assertEqual(self.create({"Image": "someone/else:1"}, name="x").status, 201)

    def test_extra_hosts(self):
        self.assertEqual(self.refused("POST", "/containers/create?name=x", {
            "Image": RUNNER_IMAGE, "HostConfig": {"ExtraHosts": ["host.docker.internal:host-gateway"]}}).code,
            "gateway_not_enabled")
        self.assertEqual(self.refused("POST", "/containers/create?name=x", {
            "Image": RUNNER_IMAGE, "HostConfig": {"ExtraHosts": ["db:10.0.0.5"]}}).code,
            "literal_extra_hosts_refused")


class GatewayEnabledTest(PolicyCase):
    features = {"gateway": True}

    def test_host_gateway_is_the_grant_bridge_gateway(self):
        self.create({"HostConfig": {"ExtraHosts": ["host.docker.internal:host-gateway"]}})
        self.assertEqual(self.docker.last_create()["HostConfig"]["ExtraHosts"], ["host.docker.internal:172.30.0.1"])


class MountPolicyTest(PolicyCase):
    def volumes_made(self):
        return [body for method, path, body in self.docker.requests if path.endswith("/volumes/create")]

    def create_paths(self):
        return [path for method, path, _ in self.docker.requests if path.split("?")[0].endswith("/containers/create")]

    def setUp(self):
        super().setUp()
        self.runner()

    def runner(self, uid=None, mounts=("repo", "results")):
        """Record a run container as the core makes it (runs.py): the workdir at /work, and repo/ and results/
        as mounts of their own, which the run can neither rename nor replace. `uid` defaults to the server's."""
        workdir = self.root / "runs" / GID
        self.docker.containers.pop(getattr(self, "runner_id", None), None)
        cid = self.docker.add_container(PREFIX + "run", dict(own_labels(), **{"progon.role": "run"}),
                                        cpu=0.1, memory=64 * MIB)
        uid = os.getuid() if uid is None else uid
        self.docker.containers[cid]["Config"]["User"] = f"{uid}:{uid}"
        self.docker.containers[cid]["Mounts"] = [{"Type": "bind", "Source": str(workdir), "Destination": "/work"}] + [
            {"Type": "bind", "Source": str(workdir / name), "Destination": "/work/" + name} for name in mounts]
        write_grant(self.root, cpu=self.cpu, memory_mib=self.memory_mib, run_container=cid)
        self.runner_id = cid
        return cid

    def test_a_bind_is_a_subpath_of_the_repo_or_results_volume(self):
        # The daemon resolves the subpath at every start and refuses a result outside the volume's directory;
        # that directory is repo/ or results/ itself, which the run cannot replace: they are mount points in the
        # run container (protocol §6).
        workdir = self.root / "runs" / GID
        (workdir / "repo" / "data").mkdir()
        (workdir / "results" / "out").mkdir()
        self.create({"HostConfig": {"Binds": ["/work/repo/data:/data:ro", "/work/repo:/src",
                                              "/var/run/docker.sock:/var/run/docker.sock"],
                                    "Mounts": [{"Type": "bind", "Source": str(workdir / "results" / "out"),
                                                "Target": "/out"}]}})
        sent = self.docker.last_create()
        mounts = {m["Target"]: m for m in sent["HostConfig"]["Mounts"]}
        self.assertEqual(mounts["/data"], {"Type": "volume", "Source": PREFIX + "bind-repo", "Target": "/data",
                                           "ReadOnly": True, "VolumeOptions": {"NoCopy": True, "Subpath": "data"}})
        self.assertEqual(mounts["/src"], {"Type": "volume", "Source": PREFIX + "bind-repo", "Target": "/src",
                                          "ReadOnly": False, "VolumeOptions": {"NoCopy": True}})
        self.assertEqual(mounts["/out"], {"Type": "volume", "Source": PREFIX + "bind-results", "Target": "/out",
                                          "ReadOnly": False, "VolumeOptions": {"NoCopy": True, "Subpath": "out"}})
        self.assertEqual(mounts["/var/run/docker.sock"]["Source"], str(self.root / "proxies" / GID / "docker.sock"))
        self.assertNotIn(str(workdir), json.dumps(sent))
        role = dict(own_labels(), **{"progon.role": "workdir-binds"})
        for name, device in (("bind-repo", workdir / "repo"), ("bind-results", workdir / "results")):
            with self.subTest(name):
                volume = self.docker.volumes[PREFIX + name]
                self.assertEqual((volume["Options"], volume["Labels"]),
                                 ({"type": "none", "o": "bind", "device": str(device)}, role))
        # VolumeOptions.Subpath needs API v1.45: an older caller's create goes to the daemon at v1.45.
        self.assertTrue(self.create_paths()[-1].startswith("/v1.45/containers/create?"), self.create_paths()[-1])

    def test_the_volume_does_not_depend_on_the_runners_uid(self):
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        self.runner(uid=os.getuid() + 1)
        self.create({"HostConfig": {"Binds": ["/work/repo/data:/data"]}})
        self.assertEqual([(m["Source"], m["VolumeOptions"]) for m in self.docker.last_create()["HostConfig"]["Mounts"]],
                         [(PREFIX + "bind-repo", {"NoCopy": True, "Subpath": "data"})])

    def test_a_run_container_without_repo_and_results_of_its_own_refuses_workdir_binds(self):
        # Without those mount points the run could rename repo/ and have the daemon mount whatever it put in its
        # place (the device is resolved at every start): fail closed, never widen the volume to the workdir.
        workdir = self.root / "runs" / GID
        (workdir / "repo" / "data").mkdir()
        cases = [("no run container recorded", None), ("the run container is gone", "gone"),
                 ("only the workdir mounted", ()), ("results/ missing", ("repo",)),
                 ("repo/ from elsewhere", "foreign")]
        for label, mounts in cases:
            with self.subTest(label):
                if mounts is None:
                    write_grant(self.root, cpu=self.cpu, memory_mib=self.memory_mib, run_container=None)
                elif mounts == "gone":
                    self.docker.containers.pop(self.runner(), None)
                elif mounts == "foreign":
                    cid = self.runner()
                    self.docker.containers[cid]["Mounts"][1]["Source"] = str(self.root / "elsewhere")
                else:
                    self.runner(mounts=mounts)
                error = self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE, "HostConfig": {
                    "Binds": ["/work/repo/data:/data"], "NanoCpus": 100_000_000, "Memory": 64 * MIB}})
                self.assertEqual((error.code, error.http_status), ("binds_unavailable", 503))
        self.assertEqual(self.volumes_made(), [])
        self.assertIsNone(self.docker.last_create())
        # The broker socket is not below the workdir.
        self.assertEqual(self.create({"HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"],
                                                     "NanoCpus": 100_000_000, "Memory": 64 * MIB}}).status, 201)

    def test_a_testcontainers_style_create_at_v1_32_reaches_the_daemon_at_v1_45_only_with_a_workdir_bind(self):
        # Testcontainers sends its API version in the path (v1.32): a subpath needs v1.45 at the daemon.
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        body = {"Image": RUNNER_IMAGE, "Cmd": ["sleep", "60"], "ExposedPorts": {"5432/tcp": {}},
                "Labels": {"org.testcontainers": "true"},
                "HostConfig": {"Binds": ["/work/repo/data:/data:rw"], "PortBindings": {"5432/tcp": [{"HostPort": ""}]},
                               "NanoCpus": 100_000_000, "Memory": 64 * MIB}}
        self.assertEqual(self.handle("POST", "/v1.32/containers/create?name=tc1", body).status, 201)
        self.assertTrue(self.create_paths()[-1].startswith("/v1.45/containers/create?"), self.create_paths()[-1])
        self.assertEqual(self.docker.last_create()["HostConfig"]["Mounts"][0]["VolumeOptions"],
                         {"NoCopy": True, "Subpath": "data"})
        plain = dict(body, HostConfig=dict(body["HostConfig"], Binds=[]))
        self.assertEqual(self.handle("POST", "/v1.32/containers/create?name=tc2", plain).status, 201)
        self.assertTrue(self.create_paths()[-1].startswith("/v1.32/containers/create?"), self.create_paths()[-1])
        self.assertEqual(self.handle("POST", "/v1.47/containers/create?name=tc3", body).status, 201)
        self.assertTrue(self.create_paths()[-1].startswith("/v1.47/containers/create?"), self.create_paths()[-1])

    def test_a_daemon_older_than_engine_26_refuses_a_workdir_bind_with_the_brokers_own_code(self):
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        self.docker.api_version = "1.44"
        error = self.refused("POST", "/containers/create?name=x",
                             {"Image": RUNNER_IMAGE, "HostConfig": {"Binds": ["/work/repo/data:/data"]}})
        self.assertEqual((error.code, error.http_status, error.details),
                         ("docker_engine_too_old", 503, {"api_version": "1.44", "required": "1.45"}))
        self.assertIsNone(self.docker.last_create())
        self.assertEqual(self.volumes_made(), [])
        # The broker socket and repo/ itself need no subpath.
        self.assertEqual(self.create({"HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock",
                                                               "/work/repo:/src"]}}).status, 201)
        self.assertEqual(self.docker.last_create()["HostConfig"]["Mounts"][1]["VolumeOptions"], {"NoCopy": True})

    def test_the_bind_volume_is_made_once_and_must_be_the_grants(self):
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        small = {"NanoCpus": 100_000_000, "Memory": 64 * MIB, "Binds": ["/work/repo/data:/data"]}
        for name in ("a", "b"):
            self.assertEqual(self.create({"HostConfig": small}, name=name).status, 201)
        self.assertEqual(len(self.volumes_made()), 1)
        self.docker.volumes[PREFIX + "bind-repo"]["Options"]["device"] = "/"
        error = self.refused("POST", "/containers/create?name=c", {"Image": RUNNER_IMAGE, "HostConfig": small})
        self.assertEqual(error.code, "ownership_mismatch")

    def test_the_bind_volumes_are_hidden_from_the_run(self):
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        (self.root / "runs" / GID / "results" / "out").mkdir()
        self.create({"HostConfig": {"Binds": ["/work/repo/data:/data", "/work/results/out:/out"]}})
        self.assertEqual(self.handle("GET", "/volumes").body["Volumes"], [])
        for name in ("bind-repo", "bind-results"):
            with self.subTest(name):
                self.assertEqual(self.refused("GET", f"/volumes/{name}").code, "not_found")
                self.assertEqual(self.refused("DELETE", f"/volumes/{name}").code, "not_found")
                error = self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE, "HostConfig": {
                    "Binds": [f"{name}:/w"], "NanoCpus": 100_000_000, "Memory": 64 * MIB}})
                self.assertEqual(error.code, "reserved_name")
                self.assertEqual(self.refused("POST", "/volumes/create", {"Name": name}).code, "reserved_name")

    def test_bind_sources_outside_the_rules_are_refused(self):
        repo = self.root / "runs" / GID / "repo"
        (repo / "real" / "sub").mkdir(parents=True)
        os.symlink("/etc", repo / "escape")
        os.symlink("/", repo / "up")
        os.symlink(repo / "real", repo / "inside")
        for label, bind in (("outside the workdir", "/etc:/x"), ("secret home", "/work/home:/x"),
                            ("workdir root", "/work:/x"), ("symlink at the leaf", "/work/repo/escape:/x"),
                            ("symlink in between", "/work/repo/up/etc:/x"),
                            ("symlink in between that stays inside", "/work/repo/inside/sub:/x"),
                            ("missing", "/work/repo/nothing:/x"), ("traversal", "/work/repo/../home:/x")):
            with self.subTest(label):
                error = self.refused("POST", "/containers/create?name=y",
                                     {"Image": RUNNER_IMAGE, "HostConfig": {"Binds": [bind]}})
                self.assertEqual(error.code, "unsafe_mount")
        self.assertIsNone(self.docker.last_create())

    def test_a_component_swapped_for_a_symlink_after_create_does_not_reach_the_host(self):
        # The run owns repo/: after create accepted /work/repo/a/b it may swap `a` for a symlink to /. The daemon
        # mounts the source at start, so that start must fail instead of mounting the host's /b.
        for label, uid in (("runner as the server's uid", None), ("runner of another uid", os.getuid() + 1)):
            with self.subTest(label):
                self.runner(uid=uid)
                repo = self.root / "runs" / GID / "repo" / label.replace(" ", "-").replace("'", "")
                (repo / "a" / "b").mkdir(parents=True)
                bind = f"/work/repo/{repo.name}/a/b:/data"
                cid = self.create({"HostConfig": {"Binds": [bind], "NanoCpus": 100_000_000, "Memory": 64 * MIB}},
                                  name=repo.name).body["Id"]
                (repo / "a").rename(repo / "a.old")
                os.symlink("/", repo / "a")
                reply = self.handle("POST", f"/containers/{cid}/start")
                self.assertEqual(reply.status, 400)
                self.assertFalse(self.docker.containers[cid]["State"]["Running"])

    def test_a_swap_cannot_lead_out_of_repo_into_the_workdir(self):
        # Docker follows a symlink that stays inside the volume's directory: that directory must be repo/, not
        # the workdir, or a swap after create would reach home/ (the netrc) and the server's files, whatever the
        # runner's uid.
        workdir = self.root / "runs" / GID
        for label, uid in (("runner as the server's uid", None), ("runner of another uid", os.getuid() + 1)):
            with self.subTest(label):
                self.runner(uid=uid)
                case = workdir / "repo" / ("c" + str(len(self.create_paths())))
                (case / "a" / "home").mkdir(parents=True)
                cid = self.create({"HostConfig": {"Binds": [f"/work/repo/{case.name}/a/home:/data"],
                                                  "NanoCpus": 100_000_000, "Memory": 64 * MIB}},
                                  name=case.name).body["Id"]
                (case / "a").rename(case / "a.old")
                os.symlink("../..", case / "a")  # repo/<case>/a/home is now the workdir's home/
                reply = self.handle("POST", f"/containers/{cid}/start")
                self.assertEqual(reply.status, 400)
                self.assertFalse(self.docker.containers[cid]["State"]["Running"])

    def test_inspect_shows_bind_sources_as_the_run_container_sees_them(self):
        # create accepted /work/... and the docker socket; inspect and the list show those, never a host path.
        # The daemon cleans a mount's Destination (`/data/`, `//data` → `/data`); HostConfig.Mounts keeps the
        # Target as sent.
        for label, uid in (("runner as the server's uid", None), ("runner of another uid", os.getuid() + 1)):
            with self.subTest(label):
                self.runner(uid=uid)
                (self.root / "runs" / GID / "repo" / "data").mkdir(exist_ok=True)
                name = "web" + str(len(self.create_paths()))
                target = "/data/" if uid is None else "//data"
                self.create({"HostConfig": {"Binds": [f"/work/repo/data:{target}:ro", "/run/docker.sock:/var/run/docker.sock"],
                                            "NanoCpus": 100_000_000, "Memory": 64 * MIB}}, name=name)
                inspected = self.handle("GET", f"/containers/{name}/json").body
                listed = [item for item in self.handle("GET", "/containers/json?all=1").body
                          if item["Names"] == ["/" + name]][0]
                expected = {"/data": ("bind", "/work/repo/data"), "/var/run/docker.sock": ("bind", "/var/run/docker.sock")}
                self.assertEqual({m["Destination"]: (m["Type"], m["Source"]) for m in inspected["Mounts"]}, expected)
                self.assertEqual({m["Destination"]: (m["Type"], m["Source"]) for m in listed["Mounts"]}, expected)
                self.assertEqual({"/" + m["Target"].strip("/"): (m["Type"], m["Source"])
                                  for m in inspected["HostConfig"]["Mounts"]}, expected)
                for view, value in (("inspect", inspected), ("list", listed)):
                    # `Created` of the fake echoes the create body the daemon got
                    shown = json.dumps({k: v for k, v in value.items() if k != "Created"})
                    self.assertNotIn(str(self.root), shown)
                    self.assertNotIn(PREFIX + "bind-", shown)

    def test_inspect_gives_bind_mounts_the_types_docker_gives_them(self):
        # A bind of HostConfig.Mounts without ReadOnly came back as `"ReadOnly": null`, which strict
        # clients refuse (Docker.DotNet: "The JSON value could not be converted to System.Boolean"). Docker leaves
        # a false ReadOnly out (`omitempty`) and gives every MountPoint a string Mode and Propagation and a bool RW.
        self.runner()
        for part in ("data", "ro"):
            (self.root / "runs" / GID / "repo" / part).mkdir(exist_ok=True)
        self.create({"HostConfig": {
            "Mounts": [{"Type": "bind", "Source": "/work/repo/data", "Target": "/data"},
                       {"Type": "bind", "Source": "/work/repo/ro", "Target": "/ro", "ReadOnly": True}],
            "Binds": ["/work/repo/data:/binds-rw", "/work/repo/ro:/binds-ro:ro", "/run/docker.sock:/var/run/docker.sock"],
            "NanoCpus": 100_000_000, "Memory": 64 * MIB}}, name="strict")
        inspected = self.handle("GET", "/containers/strict/json").body
        listed = [item for item in self.handle("GET", "/containers/json?all=1").body if item["Names"] == ["/strict"]][0]
        read_only = {"/data": False, "/ro": True, "/binds-rw": False, "/binds-ro": True, "/var/run/docker.sock": False}
        host_mounts = {m["Target"]: m for m in inspected["HostConfig"]["Mounts"]}
        self.assertEqual(sorted(host_mounts), sorted(read_only))
        for target, mount in host_mounts.items():
            with self.subTest(view="HostConfig.Mounts", target=target):
                self.assertNotIn(None, mount.values())
                self.assertEqual((mount["Type"], type(mount["Source"]), type(mount["Target"])), ("bind", str, str))
                if read_only[target]:
                    self.assertIs(mount["ReadOnly"], True)
                else:
                    self.assertNotIn("ReadOnly", mount)  # as Docker: a false ReadOnly is left out
                self.assertEqual(mount.get("BindOptions"), {"Propagation": "rprivate"})
                self.assertNotIn("VolumeOptions", mount)  # nothing of the hidden volume the bind stands on
        for view, value in (("inspect", inspected), ("list", listed)):
            points = {m["Destination"]: m for m in value["Mounts"]}
            self.assertEqual(sorted(points), sorted(read_only))
            for destination, point in points.items():
                with self.subTest(view=view, destination=destination):
                    self.assertNotIn(None, point.values())
                    # A bind's own Mode and Propagation, never the hidden volume's ("z", "").
                    self.assertEqual((point["Type"], type(point["Source"]), point["Mode"], point["Propagation"]),
                                     ("bind", str, "", "rprivate"))
                    self.assertIs(point["RW"], not read_only[destination])
                    self.assertFalse({"Name", "Driver"} & set(point))

    def test_a_container_gone_between_list_and_inspect_is_left_out_of_the_list(self):
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        cid = self.create({"HostConfig": {"Binds": ["/work/repo/data:/data"]}}, name="gone").body["Id"]
        listing = self.docker.call

        def call(method, path, body=None, **kwargs):
            reply = listing(method, path, body, **kwargs)
            if method == "GET" and path.split("?")[0].endswith("/containers/json"):
                self.docker.containers.pop(cid, None)  # removed by someone else before the broker inspects it
            return reply

        self.docker.call = call
        self.assertEqual([item["Names"] for item in self.handle("GET", "/containers/json?all=1").body],
                         [["/run"]])

    def test_inspect_of_the_run_container_shows_its_own_paths(self):
        # The core mounts the workdir at /work, the broker socket and the tools directory; Binds of the daemon
        # are SOURCE:TARGET[:OPTIONS] strings.
        host = self.root / "runs" / GID
        proxies = self.root / "proxies" / GID
        runner = self.docker.add_container(PREFIX + "run", own_labels())
        self.docker.containers[runner]["Mounts"] = [
            {"Type": "bind", "Source": str(host), "Destination": "/work"},
            {"Type": "bind", "Source": str(proxies / "docker.sock"), "Destination": "/var/run/docker.sock"},
            {"Type": "bind", "Source": str(proxies / "tools"), "Destination": "/work/.progon-tools"},
            {"Type": "volume", "Name": PREFIX + "cache", "Source": "/var/lib/docker/volumes/x/_data",
             "Destination": "/cache"}]
        self.docker.containers[runner]["HostConfig"]["Binds"] = [str(host / "home" / ".netrc") + ":/work/home/.netrc:ro",
                                                                 PREFIX + "cache:/cache"]
        body = self.handle("GET", f"/containers/{runner}/json").body
        self.assertEqual([m["Source"] for m in body["Mounts"]],
                         ["/work", "/var/run/docker.sock", "/work/.progon-tools", "/var/lib/docker/volumes/x/_data"])
        self.assertEqual(body["Mounts"][3]["Name"], "cache")
        self.assertEqual(body["HostConfig"]["Binds"], ["/work/home/.netrc:/work/home/.netrc:ro", PREFIX + "cache:/cache"])
        self.assertNotIn(str(self.root), json.dumps(body))

    def test_a_bind_at_an_image_volume_written_with_two_slashes_replaces_that_volume(self):
        # The daemon cleans `//data` to `/data`: an implicit volume there as well would be a second mount at the
        # same destination, which the daemon refuses.
        self.docker.images[RUNNER_IMAGE]["Config"]["Volumes"] = {"/data": {}}
        (self.root / "runs" / GID / "repo" / "data").mkdir()
        self.assertEqual(self.create({"HostConfig": {"Binds": ["/work/repo/data://data"]}}).status, 201)
        mounts = self.docker.last_create()["HostConfig"]["Mounts"]
        self.assertEqual([(m["Type"], m["Source"]) for m in mounts], [("volume", PREFIX + "bind-repo")])

    def test_named_and_image_volumes_become_owned_volumes(self):
        self.docker.images[RUNNER_IMAGE]["Config"]["Volumes"] = {"/var/lib/data": {}}
        self.create({"HostConfig": {"Binds": ["cache:/cache"]}})
        mounts = {m["Target"]: m["Source"] for m in self.docker.last_create()["HostConfig"]["Mounts"]}
        self.assertEqual(mounts["/cache"], PREFIX + "cache")
        self.assertTrue(mounts["/var/lib/data"].startswith(PREFIX + "anon-"))
        for name in mounts.values():
            self.assertEqual(self.docker.volumes[name]["Labels"], own_labels())


class OwnershipTest(PolicyCase):
    def test_foreign_objects_look_absent(self):
        foreign = self.docker.add_container("theirs", foreign_labels())
        foreign_net = self.docker.add_network("theirs-net", foreign_labels())
        for method, target in (("GET", f"/containers/{foreign}/json"), ("POST", f"/containers/{foreign}/stop"),
                               ("DELETE", f"/containers/{foreign}"), ("GET", "/containers/theirs/json"),
                               ("GET", f"/networks/{foreign_net}")):
            with self.subTest(target):
                error = self.refused(method, target)
                self.assertEqual((error.code, error.http_status), ("not_found", 404))
        self.assertEqual([m for m, p, _ in self.docker.requests if m in ("POST", "DELETE")], [])

    def test_lists_show_only_own_objects_under_caller_names(self):
        self.docker.add_container(PREFIX + "web", own_labels())
        self.docker.add_container("theirs", foreign_labels())
        reply = self.handle("GET", "/v1.43/containers/json?all=1")
        self.assertEqual([item["Names"] for item in reply.body], [["/web"]])
        reply = self.handle("GET", "/networks")
        self.assertEqual([item["Name"] for item in reply.body], ["net"])

    def test_own_container_by_caller_name(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        reply = self.handle("GET", "/containers/web/json")
        self.assertEqual((reply.body["Id"], reply.body["Name"]), (cid, "/web"))
        reply = self.handle("POST", "/containers/web/stop")
        self.assertEqual(reply.status, 204)

    def test_run_container_cannot_be_stopped_or_removed_through_the_broker(self):
        runner = self.docker.add_container(PREFIX + "run", own_labels())
        write_grant(self.root, containers=[runner], run_container=runner)
        for method, target in (("POST", f"/containers/{runner}/stop"), ("DELETE", f"/containers/{runner}"),
                               ("POST", f"/containers/{runner}/kill")):
            with self.subTest(target):
                self.assertEqual(self.refused(method, target).code, "runner_protected")

    def test_containers_the_server_attached_to_the_grant_stay_the_callers_own(self):
        # The core's reconcile lists every labelled container of the grant, fixtures included.
        runner = self.docker.add_container(PREFIX + "run", own_labels())
        fixture = self.docker.add_container(PREFIX + "pg", own_labels())
        write_grant(self.root, containers=[runner, fixture], run_container=runner)
        self.assertEqual(self.handle("POST", "/containers/pg/stop").status, 204)
        self.assertEqual(self.handle("DELETE", "/containers/pg?force=1&v=1").status, 204)

    def test_a_removed_container_leaves_its_last_state_for_the_diagnostics(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels(), state="exited")
        self.docker.containers[cid]["State"].update(ExitCode=2, OOMKilled=False)
        self.assertEqual(self.handle("DELETE", "/containers/web").status, 204)
        record = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())
        state = record["container_states"][cid[:12]]
        self.assertEqual({k: state[k] for k in ("name", "image", "state", "exit_code", "oom_killed")},
                         {"name": "web", "image": RUNNER_IMAGE, "state": "exited", "exit_code": 2, "oom_killed": False})

    def test_exec_privilege_escalation_is_refused(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        self.assertEqual(self.refused("POST", f"/containers/{cid}/exec", {"Cmd": ["sh"], "Privileged": True}).code,
                         "unsafe_exec")
        reply = self.handle("POST", f"/containers/{cid}/exec", {"Cmd": ["sh"]})
        self.assertEqual(reply.status, 201)
        started = self.handle("POST", f"/exec/{reply.body['Id']}/start", {"Detach": False})
        self.assertIsInstance(started, Forward)
        self.assertTrue(started.long_lived)

    def test_exec_may_run_as_any_user_but_not_privileged(self):
        # Root exec and a container created with any User are allowed, so another user adds no power: a probe
        # execs as another uid to check a socket's permissions.
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        for user in ("4321", "4321:4321", "nobody", "www-data:www-data", "0", "root"):
            with self.subTest(user):
                reply = self.handle("POST", f"/containers/{cid}/exec", {"Cmd": ["id"], "User": user})
                self.assertEqual(reply.status, 201)
                self.assertEqual(self.docker.requests[-1][2]["User"], user)
        for label, body, code in (("privileged", {"Privileged": True, "User": "4321"}, "unsafe_exec"),
                                  ("capabilities", {"CapAdd": ["SYS_ADMIN"]}, "unsafe_exec"),
                                  ("not a user", {"User": "-u"}, "invalid_exec_user"),
                                  ("three parts", {"User": "1:2:3"}, "invalid_exec_user"),
                                  ("a number", {"User": 4321}, "invalid_exec_user")):
            with self.subTest(label):
                sent = len(self.docker.requests)
                self.assertEqual(self.refused("POST", f"/containers/{cid}/exec", dict({"Cmd": ["id"]}, **body)).code,
                                 code)
                self.assertFalse([m for m, _, _ in self.docker.requests[sent:] if m == "POST"])

    def test_closed_grant_serves_nothing(self):
        write_grant(self.root, state="exited")
        self.assertEqual(self.refused("GET", "/_ping").code, "grant_closed")

    def test_a_running_grant_whose_release_has_started_serves_nothing(self):
        path = self.root / "state" / "grants" / f"{GID}.json"
        record = json.loads(path.read_text())
        path.write_text(json.dumps(dict(record, state="running", closing="released")))
        self.assertEqual(self.refused("GET", "/_ping").code, "grant_closed")


class ServerDaemonTest(PolicyCase):
    """The grant's BuildKit daemon (progon.role=buildkit) is the server's: hidden from the run, counted in its budget."""

    def setUp(self):
        super().setUp()
        labels = dict(own_labels(), **{"progon.role": "buildkit"})
        self.daemon = self.docker.add_container(PREFIX + "buildkit", labels, cpu=1.0, memory=512 * MIB)
        self.docker.volumes[PREFIX + "buildkit"] = {"Name": PREFIX + "buildkit", "Driver": "local", "Labels": labels}

    def test_the_daemon_and_its_volume_look_absent(self):
        for method, target, body in (("GET", f"/containers/{self.daemon}/json", None),
                                     ("GET", "/containers/buildkit/json", None),
                                     ("POST", f"/containers/{self.daemon}/exec", {"Cmd": ["sh"], "User": "0"}),
                                     ("POST", f"/containers/{self.daemon}/stop", None),
                                     ("DELETE", f"/containers/{self.daemon}", None),
                                     ("GET", "/volumes/buildkit", None),
                                     ("DELETE", "/volumes/buildkit", None),
                                     ("POST", "/networks/net/disconnect", {"Container": self.daemon})):
            with self.subTest(target):
                self.assertEqual(self.refused(method, target, body).code, "not_found")
        self.assertEqual(self.handle("GET", "/containers/json?all=1").body, [])
        self.assertEqual(self.handle("GET", "/volumes").body["Volumes"], [])
        self.assertEqual([m for m, p, _ in self.docker.requests if m in ("POST", "DELETE")], [])

    def test_its_volume_cannot_be_mounted_or_created_by_name(self):
        error = self.refused("POST", "/containers/create?name=x", {
            "Image": RUNNER_IMAGE, "HostConfig": {"Mounts": [{"Type": "volume", "Source": "buildkit", "Target": "/s"}]}})
        self.assertEqual(error.code, "reserved_name")
        self.assertEqual(self.refused("POST", "/volumes/create", {"Name": "buildkit"}).code, "reserved_name")
        self.assertIsNone(self.docker.last_create())

    def test_its_caps_count_in_the_grant_budget(self):
        error = self.refused("POST", "/containers/create?name=x", {"Image": RUNNER_IMAGE, "HostConfig": {
            "NanoCpus": 1_500_000_000, "Memory": 256 * MIB}})
        self.assertEqual((error.code, error.details["used_cpu"]), ("budget_exceeded", 1.0))
        self.assertEqual(self.create({"HostConfig": {"NanoCpus": 1_000_000_000, "Memory": 1536 * MIB}}).status, 201)


class NameFilterTest(PolicyCase):
    """A list's `name` filter matches the names the caller knows, as Docker's does: a regular expression, anywhere."""

    NAMES = ("cache", "cache-old", "my-cache")

    def setUp(self):
        super().setUp()
        for name in self.NAMES:
            self.docker.add_container(PREFIX + name, own_labels())
            self.docker.add_network(PREFIX + name, own_labels())
            self.docker.volumes[PREFIX + name] = {"Name": PREFIX + name, "Driver": "local", "Labels": own_labels()}

    def listed(self, kind, patterns):
        target = {"containers": "/containers/json?all=1&", "networks": "/networks?", "volumes": "/volumes?"}[kind]
        body = self.handle("GET", "/v1.43" + target + "filters="
                           + urllib.parse.quote(json.dumps({"name": patterns}))).body
        if kind == "containers":
            return sorted(item["Names"][0].removeprefix("/") for item in body)
        return sorted(item["Name"] for item in (body["Volumes"] if kind == "volumes" else body))

    def check(self, cases, kinds=("containers", "networks", "volumes")):
        for kind in kinds:
            for patterns, expected in cases:
                with self.subTest(kind=kind, patterns=patterns):
                    self.assertEqual(self.listed(kind, patterns), expected)

    def test_anchors_hold_at_the_ends_of_the_callers_name(self):
        self.check([
            (["^cache$"], ["cache"]),
            ({"^cache$": True}, ["cache"]),
            (["^cache"], ["cache", "cache-old"]),
            (["cache$"], ["cache", "my-cache"]),
            (["cache"], ["cache", "cache-old", "my-cache"]),
            (["^old"], []),
            (["^my-", "old$"], ["cache-old", "my-cache"]),
            (["(^|-)cache$"], ["cache", "my-cache"]),
            (["^my|^cache$"], ["cache", "my-cache"]),
            ([r"\Acache$"], ["cache"]),
            (["^absent$"], []),
            (["cac^he"], []),
            ([r"cac\Ahe"], []),
            (["cac^he|^my"], ["my-cache"]),
        ])

    def test_text_of_the_prefix_is_not_found_in_a_name(self):
        self.check([([PREFIX[:-1]], []), (["^pg-"], []), (["pg"], []), (["0"], [])])

    def test_a_caret_that_is_no_anchor_stays(self):
        self.check([
            (["^[^m]"], ["cache", "cache-old"]),
            (["[^e]$"], ["cache-old"]),
            (["^[]^m]y"], ["my-cache"]),
            ([r"[\]^c]ache$"], ["cache", "my-cache"]),
            ([r"\^cache"], []),
        ], kinds=("volumes",))

    def test_a_name_with_the_grants_prefix_is_found_as_before(self):
        self.check([([PREFIX + "cache"], ["cache", "cache-old"]), ([f"^{PREFIX}cache$"], ["cache"])])

    def test_a_containers_name_is_matched_with_its_slash_too(self):
        self.check([(["^/cache$"], ["cache"]), (["/cache"], ["cache", "cache-old"]), (["^/?cache$"], ["cache"]),
                    ([r"^\/my"], ["my-cache"]), (["/old"], []), (["cac/he"], []),
                    ([r"cac\/he"], [])], kinds=("containers",))
        self.check([(["/cache"], []), (["^/cache$"], [])], kinds=("networks", "volumes"))

    def test_a_malformed_pattern_finds_nothing(self):
        self.check([(["cache["], []), (["(cache"], []), (["cache\\"], []), (["[", "^cache$"], ["cache"])])

    def test_quoted_text_is_sent_as_it_is_and_closed(self):
        # Go has quoted text, which the fake daemon's regular expressions do not have.
        for pattern, sent in ((r"^\Qa^b\E$", r"(?:\b)\Qa^b\E$"), (r"^\Qa^b", r"(?:\b)\Qa^b\E"),
                              (r"^a\Qb", r"(?:\b)a\Qb\E"), (r"^a\Qb\E", r"(?:\b)a\Qb\E")):
            with self.subTest(pattern):
                self.listed("volumes", [pattern])
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.docker.requests[-1][1]).query)
                self.assertEqual(json.loads(query["filters"][0])["name"][0], f"^{PREFIX}(?:{sent})")

    def test_another_grants_objects_stay_out(self):
        self.docker.volumes["cache"] = {"Name": "cache", "Driver": "local", "Labels": foreign_labels()}
        self.check([(["^cache$"], ["cache"])], kinds=("volumes",))


class AllowListTest(PolicyCase):
    def test_endpoints_outside_the_allow_list_are_denied(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        for method, target in (("GET", "/system/df"), ("POST", "/containers/prune"), ("POST", "/images/prune"),
                               ("POST", f"/containers/{cid}/update"), ("GET", f"/containers/{cid}/export"),
                               ("POST", "/swarm/init"), ("POST", "/auth"), ("POST", "/session")):
            with self.subTest(target):
                error = self.refused(method, target)
                self.assertEqual((error.code, error.http_status), ("unsupported_endpoint", 403))

    def test_ping_and_streams_are_forwarded_with_the_callers_api_version(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        ping = self.handle("GET", "/v1.43/_ping")
        self.assertEqual((ping.method, ping.path, ping.long_lived), ("GET", "/v1.43/_ping", False))
        logs = self.handle("GET", f"/v1.43/containers/web/logs?follow=1&stdout=1")
        self.assertEqual(logs.path, f"/v1.43/containers/{cid}/logs?follow=1&stdout=1")
        self.assertTrue(logs.long_lived)

    def test_events_are_scoped_to_the_grant(self):
        forward = self.handle("GET", "/events?filters=" + json.dumps({"type": {"container": True}}))
        filters = json.loads(urllib.parse.parse_qs(forward.path.split("?", 1)[1])["filters"][0])
        self.assertEqual(filters["type"], ["container"])
        self.assertIn(f"progon.grant={GID}", filters["label"])
        self.assertIn(f"progon.owner={OWNER}", filters["label"])


class CreateNotFoundTest(PolicyCase):
    """The Docker CLI pulls again on any 404 from create; only a missing image may answer 404."""

    DIGEST_REF = "dxflrs/garage@sha256:" + "6" * 64

    def setUp(self):
        super().setUp()
        self.docker.add_image(self.DIGEST_REF, "6")
        preparation.pull(self.root, write_grant(self.root), self.DIGEST_REF, native=self.native)

    def test_a_pulled_digest_reference_is_created_without_a_new_pull(self):
        self.assertEqual(self.create({"Image": self.DIGEST_REF}, name="garage").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], image_id("6"))  # the image checked, by its id

    def test_a_missing_network_is_400_not_the_404_that_makes_the_cli_pull_again(self):
        error = self.refused("POST", "/containers/create?name=garage",
                             {"Image": self.DIGEST_REF, "HostConfig": {"NetworkMode": "nosuchnet"}})
        self.assertEqual((error.code, error.http_status), ("not_found", 400))
        self.assertIn("No such network", error.message)

    def test_a_missing_volume_or_container_is_400_too(self):
        for host in ({"NetworkMode": "container:nosuch"}, {"VolumesFrom": ["nosuch"]}):
            with self.subTest(host=host):
                try:
                    self.handle("POST", "/containers/create?name=garage", {"Image": self.DIGEST_REF, "HostConfig": host})
                except BrokerError as error:
                    self.assertNotEqual(error.http_status, 404, error)

    def test_a_missing_image_stays_404(self):
        error = self.refused("POST", "/containers/create?name=x", {"Image": "dxflrs/garage@sha256:" + "7" * 64})
        self.assertEqual((error.code, error.http_status), ("not_found", 404))


class LeakFixTest(PolicyCase):
    def test_images_json_lists_only_images_of_the_grant(self):
        self.docker.add_image("foreign/secret:1", "9")
        self.docker.add_image("used/by-own:1", "8")
        self.docker.add_image("pulled/by-grant:1", "7")
        self.docker.add_container(PREFIX + "svc", own_labels(), image="used/by-own:1")
        preparation.pull(self.root, write_grant(self.root), "pulled/by-grant:1", native=self.native)
        reply = self.handle("GET", "/v1.43/images/json")
        self.assertEqual(sorted(item["Id"] for item in reply.body), sorted([image_id("a"), image_id("8"), image_id("7")]))
        error = self.refused("GET", "/images/foreign/secret:1/json")
        self.assertEqual((error.code, error.http_status), ("not_found", 404))

    def test_image_save_exports_only_images_the_grant_can_see(self):
        self.docker.add_image("foreign/secret:1", "9")
        self.docker.add_image("pulled/by-grant:1", "7")
        preparation.pull(self.root, write_grant(self.root), "pulled/by-grant:1", native=self.native)
        for target in ("/v1.43/images/get?names=pulled/by-grant:1", "/v1.43/images/pulled/by-grant:1/get"):
            with self.subTest(target):
                start = len(self.docker.requests)
                members = self.saved(target)
                self.assertEqual(self.save_requests(start), ["/v1.43/images/get?names=pulled%2Fby-grant%3A1"])
                self.assertEqual([entry["RepoTags"] for entry in json.loads(members["manifest.json"])],
                                 [["pulled/by-grant:1"]])
        for target in ("/images/get?names=foreign/secret:1", "/images/foreign/secret:1/get",
                       "/images/get?names=pulled/by-grant:1&names=foreign/secret:1"):
            with self.subTest(target):
                start = len(self.docker.requests)
                error = self.refused("GET", target)
                self.assertEqual((error.code, error.http_status), ("not_found", 404))
                self.assertEqual(self.save_requests(start), [])
        for target in ("/images/get", "/images/get?names=pulled/by-grant:1&compress=1",
                       "/images/pulled/by-grant:1/get?compress=1"):
            with self.subTest(target):
                start = len(self.docker.requests)
                self.assertIn(self.refused("GET", target).code, ("invalid_image", "unsupported_save_option"))
                self.assertEqual(self.save_requests(start), [])

    def test_image_save_for_the_platform_of_the_vm_reaches_the_daemon_at_v1_48(self):
        # `docker image save --platform linux/amd64` sends the platform as a JSON-encoded OCI platform (API v1.48).
        self.docker.add_image("pulled/by-grant:1", "7")
        preparation.pull(self.root, write_grant(self.root), "pulled/by-grant:1", native=self.native)
        self.docker.api_version = "1.51"
        platform = urllib.parse.quote('{"architecture":"amd64","os":"linux"}')
        expected = "/images/get?names=pulled%2Fby-grant%3A1&platform=" + platform
        # Sent as the canonical JSON of what was checked, whatever the caller's text (spaces, empty fields).
        loose = urllib.parse.quote('{"os": "linux", "architecture": "amd64", "variant": ""}')
        start = len(self.docker.requests)
        self.saved("/v1.51/images/get?names=pulled/by-grant:1&platform=" + loose)
        self.assertEqual(self.save_requests(start),
                         ["/v1.51/images/get?names=pulled%2Fby-grant%3A1&platform=" + platform])
        for target, version in (("/v1.47/images/get?names=pulled/by-grant:1&platform=" + platform, "/v1.48"),
                                ("/v1.47/images/pulled/by-grant:1/get?platform=" + platform, "/v1.48"),
                                ("/v1.51/images/get?names=pulled/by-grant:1&platform=" + platform, "/v1.51")):
            with self.subTest(target):
                start = len(self.docker.requests)
                members = self.saved(target)
                self.assertEqual(self.save_requests(start), [version + expected])
                self.assertEqual([entry["RepoTags"] for entry in json.loads(members["manifest.json"])],
                                 [["pulled/by-grant:1"]])

    def test_image_save_refuses_another_platform_and_a_daemon_without_the_option(self):
        self.docker.add_image("pulled/by-grant:1", "7")
        preparation.pull(self.root, write_grant(self.root), "pulled/by-grant:1", native=self.native)
        self.docker.api_version = "1.51"
        target = "/images/get?names=pulled/by-grant:1&platform="
        start = len(self.docker.requests)
        for platform, code in (('{"architecture":"arm64","os":"linux"}', "unsupported_image_platform"),
                               ('{"architecture":"amd64","os":"linux","variant":"v8"}', "unsupported_image_platform"),
                               ("linux/amd64", "invalid_platform"),
                               ('{"architecture":"amd64","os":"linux","cpu":"x"}', "invalid_platform"),
                               ('{"architecture":"amd64","os":"linux","variant":[]}', "invalid_platform"),
                               ('{"architecture":"amd64","os":"linux","os":"windows"}', "invalid_platform")):
            with self.subTest(platform):
                self.assertEqual(self.refused("GET", target + urllib.parse.quote(platform)).code, code)
        amd64 = urllib.parse.quote('{"architecture":"amd64","os":"linux"}')
        self.assertEqual(self.refused("GET", target + amd64 + "&platform=" + amd64).code, "unsupported_image_platform")
        self.docker.api_version = "1.47"
        error = self.refused("GET", target + amd64)
        self.assertEqual((error.code, error.http_status, error.details),
                         ("docker_engine_too_old", 503, {"api_version": "1.47", "required": "1.48"}))
        self.assertEqual(self.save_requests(start), [])  # a refused save never reaches the daemon

    def test_info_hides_host_details(self):
        self.docker.add_container(PREFIX + "svc", own_labels())
        info = self.handle("GET", "/info").body
        for field in ("ID", "DockerRootDir", "RegistryConfig", "HttpProxy"):
            self.assertNotIn(field, info)
        self.assertEqual(info["Labels"], [])
        self.assertNotEqual(info["Name"], "vm1.internal")
        self.assertEqual((info["NCPU"], info["MemTotal"]), (2, 2048 * MIB))
        self.assertEqual((info["Containers"], info["ContainersRunning"]), (1, 1))
        self.assertEqual(info["ServerVersion"], "27.1.1")

    def test_info_names_the_image_store_kind_only(self):
        # buildx exports an OCI image index for --load (attestations kept) only to a containerd image store.
        self.docker.info["DriverStatus"] = [["driver-type", "io.containerd.snapshotter.v1"],
                                            ["Backing Filesystem", "/var/lib/docker on ext4"]]
        self.assertEqual(self.handle("GET", "/info").body["DriverStatus"],
                         [["driver-type", "io.containerd.snapshotter.v1"]])


KEY = "5e" * 32  # the key of the grant's own project image
OTHER_KEY = "7f" * 32  # a key of another project on the same daemon
MANIFEST = "sha256:" + "e" * 64  # the digest of the run image's manifest, as the containerd store reports it
# The labels of the run image's config: progon's own one, one of the base image and one of the project's LABEL
RUN_LABELS = {"progon.image.format": "1", "org.opencontainers.image.version": "24.04", "maintainer": "demo team"}


class KeyImageVisibilityTest(PolicyCase):
    """A key image (`progon-image:<key>`) that the grant's image stage made its run image, given to the broker by its
    id (protocol §6 "Project images"): the grant's image by that id, never anything under the reserved name, in any
    spelling Docker reads as it, on any channel; another project's key image not at all."""

    def setUp(self):
        super().setUp()
        config = {"User": "", "ExposedPorts": {}, "Volumes": None, "Labels": dict(RUN_LABELS)}
        self.run_image = self.docker.add_config_image("progon-image:" + KEY, config)
        self.run_id = self.run_image["Id"]
        # The daemon finds the image under every spelling of its name and its manifest digest (a registry host with
        # capitals too, as a daemon that folded the host would).
        for spelling in ("library/", "docker.io/library/", "index.docker.io/library/", "DOCKER.IO/library/",
                         "INDEX.DOCKER.IO/library/"):
            self.docker.images[spelling + "progon-image:" + KEY] = self.run_image
        self.run_image["RepoDigests"] = ["progon-image@" + MANIFEST, "docker.io/library/progon-image@" + MANIFEST]
        self.broker.features["runner_image"] = self.run_id  # the stage's image, by its id
        self.foreign = self.docker.add_config_image(
            "progon-image:" + OTHER_KEY, dict(config, Labels={"progon.image.format": "1", "maintainer": "other"}))
        self.cid = self.docker.add_container(PREFIX + "svc", own_labels())

    @staticmethod
    def forms(key):
        """The reserved name of the key image `key` in each spelling Docker reads as the same repository."""
        return ["progon-image:" + key, "library/progon-image:" + key, "docker.io/library/progon-image:" + key,
                "index.docker.io/library/progon-image:" + key, "DOCKER.IO/library/progon-image:" + key,
                "INDEX.DOCKER.IO/library/progon-image:" + key, "Docker.Io/progon-image:" + key,
                "DOCKER.IO/library/progon-image@" + MANIFEST, "progon-image@" + MANIFEST,
                "docker.io/library/progon-image@" + MANIFEST, f"progon-image:{key}@{MANIFEST}", "progon-image"]

    def test_a_read_under_the_reserved_name_finds_no_image_in_any_spelling(self):
        for form in self.forms(KEY):
            for channel, method, target, body in (
                    ("inspect", "GET", f"/v1.43/images/{form}/json", None),
                    ("history", "GET", f"/v1.43/images/{form}/history", None),
                    # `docker run` and `docker create` both ask create; a 404 makes the CLI pull, refused below
                    ("run/create", "POST", "/v1.43/containers/create?name=web", {"Image": form}),
                    ("save", "GET", "/v1.43/images/get?names=" + urllib.parse.quote(form, safe=""), None),
                    ("save one", "GET", f"/v1.43/images/{form}/get", None)):
                with self.subTest(channel=channel, form=form):
                    start = len(self.docker.requests)
                    error = self.refused(method, target, body)
                    self.assertEqual((error.code, error.http_status), ("not_found", 404))
                    self.assertEqual(self.save_requests(start), [])
                    self.assertIsNone(self.docker.last_create())

    def test_a_change_under_the_reserved_name_is_refused_in_any_spelling(self):
        context = tar_bytes([("Dockerfile", "file", b"FROM scratch\n")])
        names = dict(self.docker.images)
        for form in self.forms(KEY):
            quoted = urllib.parse.quote(form, safe="")
            for channel, method, target, body in (
                    ("tag", "POST", f"/v1.43/images/{form}/tag?repo=mine&tag=1", None),
                    ("tag as", "POST", f"/v1.43/images/{RUNNER_IMAGE}/tag?repo={quoted}", None),
                    ("push", "POST", f"/v1.43/images/{form}/push", None),
                    ("rmi", "DELETE", f"/v1.43/images/{form}", None),
                    ("pull", "POST", "/v1.43/images/create?fromImage=" + quoted, None),
                    ("build", "POST", "/v1.43/build?t=" + quoted, context),
                    ("load", "POST", "/v1.43/images/load?quiet=1", oci_archive([form])),
                    ("commit", "POST", f"/v1.43/commit?container=svc&repo={quoted}", None)):
                with self.subTest(channel=channel, form=form):
                    start = len(self.docker.requests)
                    error = self.refused(method, target, body)
                    self.assertEqual((error.code, error.http_status), ("reserved_name", 403))
                    self.assertEqual([m for m, _, _ in self.docker.requests[start:] if m in ("POST", "DELETE")], [])
        self.assertEqual((self.native.pulls, self.native.builds, self.native.loads), ([], [], []))
        self.assertEqual(preparation.image_aliases(self.root, GID), {})
        # Every name on the daemon names what it named before (a commit or a tag would have added or moved one).
        self.assertEqual({name: image["Id"] for name, image in self.docker.images.items()},
                         {name: image["Id"] for name, image in names.items()})

    def test_the_run_image_is_the_grants_by_its_id_and_shows_no_reserved_name(self):
        inspected = self.handle("GET", f"/v1.43/images/{self.run_id}/json").body
        listed = {item["Id"]: item for item in self.handle("GET", "/v1.43/images/json").body}
        for channel, shown in (("inspect", inspected), ("list", listed[self.run_id])):
            with self.subTest(channel):
                self.assertEqual(shown["Id"], self.run_id)
                self.assertEqual((shown["RepoTags"], shown["RepoDigests"]), ([], []))
                self.assertEqual(shown["Config"]["Labels"], RUN_LABELS)
        self.assertEqual(self.create({"Image": self.run_id}, name="web").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], self.run_id)

    def test_the_saved_archive_of_the_run_image_names_nothing_reserved_and_keeps_its_id(self):
        start = len(self.docker.requests)
        members = self.saved("/v1.43/images/get?names=" + self.run_id)
        self.assertEqual(self.save_requests(start), ["/v1.43/images/get?names=" + urllib.parse.quote(self.run_id)])
        manifest = json.loads(members["manifest.json"])
        self.assertEqual([entry["RepoTags"] for entry in manifest], [None])
        index = json.loads(members["index.json"])
        self.assertTrue(index["manifests"])
        self.assertEqual([entry.get("annotations") for entry in index["manifests"]], [None] * len(index["manifests"]))
        self.assertNotIn("repositories", members)
        for name, data in members.items():
            with self.subTest(name):
                self.assertNotIn(b"progon-image", data or b"")
                self.assertNotIn(KEY.encode(), data or b"")
        # The config is the daemon's own: its digest is still the image's id, its labels the run image's.
        config = members[manifest[0]["Config"]]
        self.assertEqual("sha256:" + hashlib.sha256(config).hexdigest(), self.run_id)
        self.assertEqual(json.loads(config)["config"]["Labels"], RUN_LABELS)

    def test_an_ordinary_name_of_the_same_image_goes_the_ordinary_way_without_the_key(self):
        self.docker.images["app/base:1"] = self.run_image  # another name of the very image
        inspected = self.handle("GET", "/v1.43/images/app/base:1/json").body
        self.assertEqual((inspected["Id"], inspected["RepoTags"]), (self.run_id, ["app/base:1"]))
        self.assertEqual(inspected["RepoDigests"], ["app/base@" + self.run_id])
        members = self.saved("/v1.43/images/get?names=app/base:1")
        self.assertEqual([entry["RepoTags"] for entry in json.loads(members["manifest.json"])], [["app/base:1"]])
        self.assertEqual([entry["annotations"]["io.containerd.image.name"]
                          for entry in json.loads(members["index.json"])["manifests"]], ["docker.io/app/base:1"])
        self.assertEqual(self.create({"Image": "app/base:1"}, name="web").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], self.run_id)

    def listed(self, filters):
        """The list under `filters`, and the filters of the list request that reached the daemon (None: none)."""
        start = len(self.docker.requests)
        body = self.handle("GET", "/v1.43/images/json?filters=" + urllib.parse.quote(json.dumps(filters))).body
        sent = [urllib.parse.parse_qs(urllib.parse.urlsplit(path).query) for method, path, _ in
                self.docker.requests[start:] if method == "GET" and urllib.parse.urlsplit(path).path.endswith(
                    "/images/json")]
        self.assertEqual(len(sent), 1)
        return body, json.loads(sent[0]["filters"][0]) if "filters" in sent[0] else None

    def name_the_run_image(self, name):
        """The run gives the run image a name of its own: a load of it, as `docker save` of it and `docker load`
        give (the loaded image has the run image's id), under the grant's tag the broker loads it as."""
        self.handle("POST", "/v1.51/images/load?quiet=0", oci_archive(["docker.io/library/" + name])).produce(
            lambda chunk: None)
        tag = next(tag for tag in self.docker.images if tag.startswith("pg-0123456789ab/load:"))
        self.docker.images[tag] = self.run_image

    def test_a_reference_filter_never_matches_the_reserved_name_and_never_reaches_the_daemon(self):
        hidden = ["progon-image", "progon-image*", "progon-image:" + KEY, "progon-image:" + KEY[:8] + "*",
                  "progon-image:*", "library/progon-image:" + KEY, "docker.io/library/progon-image:" + KEY,
                  "docker.io/library/progon-image*", "*/*/progon-image:*", "progon-image@" + MANIFEST,
                  "progon-image@sha256:*", "*"]
        for named in (False, True):
            if named:
                self.name_the_run_image("own:1")  # a visible image the filter must not pick by its hidden name
            for pattern in hidden[:-1] if named else hidden:
                for form in ({"reference": [pattern]}, {"reference": {pattern: True}}):
                    with self.subTest(named=named, filters=form):
                        body, sent = self.listed(form)
                        self.assertNotIn(self.run_id, [item["Id"] for item in body])
                        self.assertIsNone(sent)
        # Another filter still goes to the daemon, without the reference one.
        self.assertEqual(self.listed({"reference": ["progon-image*"], "dangling": ["false"]})[1],
                         {"dangling": ["false"]})

    def test_a_reference_filter_finds_the_run_image_by_the_name_the_run_gave_it(self):
        self.name_the_run_image("own:1")
        for patterns, tags, digests in (
                (["own"], ["own:1"], ["own@" + self.run_id]), (["own:1"], ["own:1"], []),
                (["own:*"], ["own:1"], []), (["o?n:[0-9]"], ["own:1"], []),
                (["docker.io/library/own:1"], ["own:1"], []), (["docker.io/library/own"], ["own:1"], ["own@" + self.run_id]),
                (["progon-image*", "own:1"], ["own:1"], [])):
            with self.subTest(patterns=patterns):
                body, sent = self.listed({"reference": patterns})
                self.assertEqual([(item["Id"], item["RepoTags"], item["RepoDigests"]) for item in body],
                                 [(self.run_id, tags, digests)])
                self.assertIsNone(sent)

    def test_a_malformed_reference_pattern_is_refused_before_the_daemon(self):
        for pattern in ("[", "own\\", "[]a]", "[a-]"):
            with self.subTest(pattern):
                start = len(self.docker.requests)
                error = self.refused("GET", "/v1.43/images/json?filters="
                                     + urllib.parse.quote(json.dumps({"reference": [pattern]})))
                self.assertEqual((error.code, error.http_status), ("invalid_filters", 400))
                self.assertEqual([path for _, path, _ in self.docker.requests[start:] if "/images/json" in path], [])

    def test_another_projects_key_image_is_neither_seen_nor_run(self):
        listed = [item["Id"] for item in self.handle("GET", "/v1.43/images/json").body]
        self.assertNotIn(self.foreign["Id"], listed)
        for ref in [self.foreign["Id"], self.foreign["Id"][7:19]] + self.forms(OTHER_KEY):
            for channel, method, target, body in (
                    ("inspect", "GET", f"/v1.43/images/{ref}/json", None),
                    ("run/create", "POST", "/v1.43/containers/create?name=web", {"Image": ref}),
                    ("save", "GET", f"/v1.43/images/{ref}/get", None)):
                with self.subTest(channel=channel, ref=ref):
                    error = self.refused(method, target, body)
                    self.assertEqual((error.code, error.http_status), ("not_found", 404))
        self.assertIsNone(self.docker.last_create())
        self.assertEqual(self.save_requests(), [])


class RefusalStatusTest(PolicyCase):
    """Quota and ownership are 403, conflicts are 409."""

    def test_conflicts_are_409_and_ownership_is_403(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        write_grant(self.root, containers=[cid], run_container=cid)
        own = os.getpid()
        directory = self.root / "state" / "preparations"
        directory.mkdir(parents=True)

        def port_in_use():
            self.broker.port_listening = lambda port, proto: True
            self.create({"HostConfig": {"PortBindings": {"80/tcp": [{"HostPort": "8080"}]}}}, name="p")

        def preparation_pending():
            (directory / ("b" * 24 + ".json")).write_text(json.dumps({
                "job_id": "b" * 24, "grant_id": "e" * 32, "kind": "pull", "state": "running", "pid": own,
                "pid_start_ticks": process_start_ticks(own), "started_at": "2026-11-16T00:00:00+00:00"}))
            self.handle("POST", "/commit?container=web&repo=snap&tag=1")

        cases = [
            ("port in use", port_in_use, "port_in_use", 409),
            ("preparation pending", preparation_pending, "preparation_pending", 409),
            ("run container is not the caller's", lambda: self.handle("POST", f"/containers/{cid}/stop"),
             "runner_protected", 403),
        ]
        for label, action, code, status in cases:
            with self.subTest(label):
                with self.assertRaises(BrokerError) as caught:
                    action()
                self.assertEqual((caught.exception.code, caught.exception.http_status), (code, status))

    def test_daemon_name_conflict_reaches_the_caller_as_409(self):
        self.docker.add_container(PREFIX + "db", own_labels())
        self.assertEqual(self.create({}, name="db").status, 409)


class NetworkPolicyTest(PolicyCase):
    def test_network_create_is_owned_and_named(self):
        reply = self.handle("POST", "/networks/create", {"Name": "proj_default", "Labels": {"com.docker.compose.project": "proj"}})
        self.assertEqual(reply.status, 201)
        created = self.docker._network(PREFIX + "proj_default")
        self.assertEqual(created["Labels"]["progon.grant"], GID)
        self.assertEqual(self.handle("GET", "/networks/proj_default").body["Name"], "proj_default")

    def test_unsafe_networks_are_refused(self):
        for label, body in (("macvlan", {"Name": "n", "Driver": "macvlan"}),
                            ("internal as text", {"Name": "n", "Internal": "yes"}),
                            ("foreign subnet", {"Name": "n", "IPAM": {"Config": [{"Subnet": "192.168.1.0/24"}]}})):
            with self.subTest(label):
                self.assertEqual(self.refused("POST", "/networks/create", body).code, "unsafe_network")

    def test_an_internal_network_is_created_internal_and_only_that(self):
        reply = self.handle("POST", "/networks/create", {"Name": "closed", "Internal": True})
        self.assertEqual(reply.status, 201)
        self.assertTrue(self.docker._network(PREFIX + "closed")["Internal"])
        self.handle("POST", "/networks/create", {"Name": "open", "Internal": False})
        self.assertNotIn("Internal", self.docker._network(PREFIX + "open"))
        self.assertEqual(self.refused("POST", "/networks/create", {"Name": "x", "Internal": True, "Driver": "macvlan"}).code,
                         "unsafe_network")

    def connects(self):
        return [body for method, path, body in self.docker.requests if method == "POST" and path.endswith("/connect")]

    def test_connect_of_a_container_already_on_the_network_succeeds_without_the_daemon(self):
        # The broker put the container on the grant network at create; Docker would answer "endpoint with name
        # ... already exists in network ...".
        endpoint = {"NetworkID": self.network_id, "Aliases": ["db"], "DNSNames": [PREFIX + "web", "4b3c2a1d0e9f", "db"]}
        self.docker.add_container(PREFIX + "web", own_labels(), networks={PREFIX + "net": endpoint})
        for label, ref, body in (("by name", "net", {"Container": "web"}),
                                 ("by id, an alias it has", self.network_id,
                                  {"Container": "web", "EndpointConfig": {"Aliases": ["db"]}}),
                                 ("as bridge", "bridge", {"Container": "web"})):
            with self.subTest(label):
                reply = self.handle("POST", f"/v1.43/networks/{ref}/connect", body)
                self.assertEqual((reply.status, reply.body), (200, None))
        self.assertEqual(self.connects(), [])

    def test_connect_with_an_alias_the_endpoint_lacks_is_refused_naming_it(self):
        endpoint = {"NetworkID": self.network_id, "Aliases": ["db"]}
        self.docker.add_container(PREFIX + "web", own_labels(), networks={PREFIX + "net": endpoint})
        error = self.refused("POST", "/networks/net/connect", {"Container": "web", "EndpointConfig": {"Aliases": ["db", "cache"]}})
        self.assertEqual((error.code, error.http_status, error.details), ("already_connected", 409,
                                                                          {"network": "net", "aliases": ["cache"]}))
        self.assertEqual(self.connects(), [])

    def test_connect_to_another_network_reaches_the_daemon(self):
        self.docker.add_network(PREFIX + "stand", own_labels(), subnet="10.212.0.0/24")
        cid = self.docker.add_container(PREFIX + "web", own_labels(),
                                        networks={PREFIX + "net": {"NetworkID": self.network_id}})
        reply = self.handle("POST", "/networks/stand/connect", {"Container": "web", "EndpointConfig": {"Aliases": ["s3"]}})
        self.assertEqual(reply.status, 200)
        self.assertEqual(self.connects(), [{"Container": cid, "EndpointConfig": {"Aliases": ["s3", "web"]}}])

    def test_grant_network_cannot_be_removed(self):
        self.assertEqual(self.refused("DELETE", "/networks/net").code, "network_protected")


class ContainerNameAliasTest(PolicyCase):
    """Docker resolves a container's name in every user-defined network it is on (`docker run --name core
    --network n` answers as `core` there), not in the default bridge; the daemon knows it as PREFIX + "core"."""
    cpu = 8.0  # room for one 1-CPU container per subtest
    memory_mib = 8192

    def connects(self):
        return [body for method, path, body in self.docker.requests if method == "POST" and path.endswith("/connect")]

    def created_endpoints(self):
        return (self.docker.last_create().get("NetworkingConfig") or {}).get("EndpointsConfig")

    def test_create_gives_the_container_name_as_an_alias_in_user_defined_networks(self):
        self.docker.add_network(PREFIX + "proj", own_labels(), subnet="10.212.0.0/24")
        self.docker.add_network(PREFIX + "back", own_labels(), subnet="10.213.0.0/24")
        for label, name, body, expected in (
                ("--network proj", "core", {"HostConfig": {"NetworkMode": "proj"}}, {PREFIX + "proj": ["core"]}),
                ("the CLI's endpoint of the mode network, with aliases", "api",
                 {"HostConfig": {"NetworkMode": "proj"},
                  "NetworkingConfig": {"EndpointsConfig": {"proj": {"Aliases": ["svc", "api", "svc"]}}}},
                 {PREFIX + "proj": ["svc", "api"]}),
                ("two networks", "cache", {"HostConfig": {"NetworkMode": "proj"},
                                           "NetworkingConfig": {"EndpointsConfig": {"proj": {}, "back": {"Aliases": ["kv"]}}}},
                 {PREFIX + "proj": ["cache"], PREFIX + "back": ["kv", "cache"]}),
                ("the grant network by its name", "worker", {"HostConfig": {"NetworkMode": "net"}},
                 {PREFIX + "net": ["worker"]})):
            with self.subTest(label):
                self.assertEqual(self.create(body, name=name).status, 201)
                self.assertEqual({net: endpoint["Aliases"] for net, endpoint in self.created_endpoints().items()},
                                 expected)

    def test_create_adds_no_alias_where_docker_resolves_no_container_name(self):
        self.docker.add_network(PREFIX + "proj", own_labels(), subnet="10.212.0.0/24")
        self.docker.add_container(PREFIX + "app", own_labels())
        for label, name, body, expected in (
                ("default bridge", "a", {}, None),
                ("--network bridge", "b", {"HostConfig": {"NetworkMode": "bridge"},
                                           "NetworkingConfig": {"EndpointsConfig": {"bridge": {}}}},
                 {PREFIX + "net": {"Aliases": []}}),
                ("--network none", "c", {"HostConfig": {"NetworkMode": "none"}}, None),
                ("--network container:app", "d", {"HostConfig": {"NetworkMode": "container:app"}}, None),
                ("no name", None, {"HostConfig": {"NetworkMode": "proj"}}, None)):
            with self.subTest(label):
                target = "/v1.43/containers/create" + (f"?name={name}" if name else "")
                self.assertEqual(self.handle("POST", target, dict({"Image": RUNNER_IMAGE}, **body)).status, 201)
                self.assertEqual(self.created_endpoints(), expected)

    def test_connect_gives_the_container_name_as_an_alias_except_on_bridge(self):
        self.docker.add_network(PREFIX + "stand", own_labels(), subnet="10.212.0.0/24")
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        self.assertEqual(self.handle("POST", "/networks/stand/connect", {"Container": "web"}).status, 200)
        self.assertEqual(self.handle("POST", "/networks/bridge/connect", {"Container": "web"}).status, 200)
        self.assertEqual(self.connects(), [{"Container": cid, "EndpointConfig": {"Aliases": ["web"]}},
                                           {"Container": cid, "EndpointConfig": {"Aliases": []}}])

    def test_the_container_name_counts_as_a_known_alias_of_an_existing_endpoint(self):
        # Created on the default network (no alias), then `docker network connect --alias web net web`.
        endpoint = {"NetworkID": self.network_id, "Aliases": None, "DNSNames": [PREFIX + "web", "4b3c2a1d0e9f"]}
        self.docker.add_container(PREFIX + "web", own_labels(), networks={PREFIX + "net": endpoint})
        reply = self.handle("POST", "/networks/net/connect", {"Container": "web", "EndpointConfig": {"Aliases": ["web"]}})
        self.assertEqual((reply.status, reply.body), (200, None))
        self.assertEqual(self.connects(), [])

    def test_inspect_and_list_show_dns_names_without_the_daemon_name(self):
        endpoint = {"NetworkID": self.network_id, "Aliases": ["db"],
                    "DNSNames": [PREFIX + "web", "web", "4b3c2a1d0e9f", "db"]}
        self.docker.add_container(PREFIX + "web", own_labels(), networks={PREFIX + "net": endpoint})
        for view, shown in (("inspect", self.handle("GET", "/containers/web/json").body),
                            ("list", self.handle("GET", "/containers/json").body[0])):
            with self.subTest(view):
                net = shown["NetworkSettings"]["Networks"]["net"]
                self.assertEqual((net["Aliases"], net["DNSNames"]), (["db"], ["web", "4b3c2a1d0e9f", "db"]))


class ImageEndpointsTest(PolicyCase):
    def test_a_config_digest_reaches_the_image_the_daemon_knows_by_another_id(self):
        from unittest import mock
        digest = "sha256:" + "4" * 64
        self.docker.add_image("minio:1", "6")
        with mock.patch("progon_server.imageid.resolve", return_value=image_id("6")):
            stream = self.handle("POST", "/images/create?fromImage=" + digest)
            chunks = []
            stream.produce(chunks.append)
            self.assertNotIn("error", json.loads(chunks[-1]))
            self.assertEqual(self.create({"Image": digest}, name="minio").status, 201)
            self.assertEqual(self.handle("GET", "/images/%s/json" % digest).body["Id"], image_id("6"))

    def test_pull_streams_progress_and_makes_the_image_visible(self):
        self.docker.add_image("redis:7", "6")
        stream = self.handle("POST", "/images/create?fromImage=redis&tag=7")
        chunks = []
        stream.produce(chunks.append)
        lines = [json.loads(chunk) for chunk in chunks]
        self.assertNotIn("error", lines[-1])
        self.assertIn(image_id("6"), {item["Id"] for item in self.handle("GET", "/images/json").body})

    def stream(self, path):
        stream = self.handle("POST", path)
        chunks = []
        stream.produce(chunks.append)
        return [json.loads(chunk) for chunk in chunks]

    def test_a_broker_pull_checks_a_stale_tag_and_says_what_it_found(self):
        # server.toml's interval (the test root's: 3600) applies to the broker's pull as to `image`
        self.docker.add_image("redis:7", "6")["RepoDigests"] = ["redis@sha256:" + "6" * 64]
        self.native.registry["redis:7"] = ("8", "9")  # the registry has a newer redis:7
        lines = self.stream("/images/create?fromImage=redis&tag=7")
        statuses = [line.get("status") for line in lines]
        self.assertIn("Digest: sha256:" + "9" * 64, statuses)  # the registry digest, not the image id
        self.assertTrue(any(s and s.startswith("Status: Downloaded newer image for redis:7") for s in statuses))
        self.assertIn(image_id("8"), {item["Id"] for item in self.handle("GET", "/images/json").body})
        # checked: a pull at once again is not asked of the registry
        pulls = len(self.native.pulls)
        self.stream("/images/create?fromImage=redis&tag=7")
        self.assertEqual(len(self.native.pulls), pulls)

    def test_a_broker_pull_the_registry_refuses_keeps_the_vms_image_and_says_so(self):
        self.docker.add_image("redis:7", "6")["RepoDigests"] = ["redis@sha256:" + "6" * 64]
        self.native.pull_exit, self.native.pull_stderr = 1, b"toomanyrequests: You have reached your pull rate limit"
        lines = self.stream("/images/create?fromImage=redis&tag=7")
        self.assertNotIn("error", lines[-1])
        status = lines[-1]["status"]
        self.assertIn("check_failed: registry_rate_limited", status)
        self.assertNotIn("up to date", status)
        self.assertIn(image_id("6"), {item["Id"] for item in self.handle("GET", "/images/json").body})
        events = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())["events"]
        self.assertEqual((events[-1]["kind"], events[-1]["code"]), ("image_check_failed", "registry_rate_limited"))

    def test_a_container_gets_the_image_the_grants_pull_answered_though_another_grant_moved_the_tag(self):
        self.docker.add_image("redis:7", "6")["RepoDigests"] = ["redis@sha256:" + "6" * 64]
        self.native.registry["redis:7"] = ("6", "6")
        self.stream("/images/create?fromImage=redis&tag=7")  # this grant's pull: redis:7 is image 6
        # another grant's check moves redis:7 to image 8 before this grant creates its container
        self.docker.images["<untagged>"] = self.docker.images["redis:7"]
        self.docker.add_image("redis:7", "8")
        self.assertEqual(self.create({"Image": "redis:7"}, name="cache").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], image_id("6"))
        # a pull that fell back to the image the VM had: the same
        self.native.pull_exit, self.native.pull_stderr = 1, b"dial tcp: i/o timeout"
        self.stream("/images/create?fromImage=redis&tag=7")
        self.docker.images["<untagged-8>"] = self.docker.images["redis:7"]
        self.docker.add_image("redis:7", "9")
        self.assertEqual(self.create({"Image": "redis:7"}, name="cache2").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], image_id("8"))

    def test_a_container_gets_the_image_the_broker_checked_though_its_tag_moves(self):
        self.docker.add_image("redis:7", "6")
        self.stream("/images/create?fromImage=redis&tag=7")
        from unittest import mock
        from progon_server.broker import policy
        resolve = policy._Session.resolve_image

        def moved(session, ref, **kwargs):  # another grant's check moves the tag right after this one looked at it
            found = resolve(session, ref, **kwargs)
            self.docker.images["<untagged>"] = self.docker.images["redis:7"]  # Docker keeps the image by its id
            self.docker.add_image("redis:7", "8")
            return found
        with mock.patch.object(policy._Session, "resolve_image", moved):
            self.assertEqual(self.create({"Image": "redis:7"}, name="cache").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], image_id("6"))

    def test_a_failed_pull_names_its_reason_and_cause_to_the_docker_cli_and_in_the_diagnostics(self):
        self.native.pull_exit = 1
        self.native.pull_stderr = b"Error response from daemon: error from registry: access forbidden\n"
        stream = self.handle("POST", "/v1.43/images/create?fromImage=registry.example/team/x&tag=1")
        chunks = []
        stream.produce(chunks.append)
        expected = "image_pull_failed: docker pull failed (registry_auth_denied): error from registry: access forbidden"
        last = json.loads(chunks[-1])
        self.assertEqual((last["error"], last["errorDetail"]["message"]), (expected, expected))
        events = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())["events"]
        refusal = events[-1]
        self.assertEqual((refusal["kind"], refusal["code"], refusal["http_status"]),
                         ("broker_refusal", "image_pull_failed", 503))
        self.assertEqual(refusal["message"], "POST /images/create: docker pull failed (registry_auth_denied): "
                                             "error from registry: access forbidden")
        self.assertEqual(refusal["details"], {"reason": "registry_auth_denied", "exit_code": 1,
                                              "cause": "error from registry: access forbidden"})

    def test_a_missing_image_id_in_docker_cli_form_does_not_reach_the_registry(self):
        digest_hex = "4" * 64
        self.native.pull_exit = 1
        self.native.pull_stderr = b"pull access denied for sha256, repository does not exist"
        with mock.patch("socket.gethostname", return_value="test-vm"):
            lines = self.stream("/images/create?fromImage=docker.io%2Flibrary%2Fsha256&tag=" + digest_hex)

        self.assertIn(f"image sha256:{digest_hex} is not present on test-vm", lines[-1]["error"])
        events = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())["events"]
        refusal = events[-1]
        self.assertEqual((refusal["kind"], refusal["code"], refusal["http_status"]),
                         ("broker_refusal", "image_pull_failed", 503))
        self.assertEqual(refusal["details"]["reason"], "local_image_missing")
        self.assertEqual(self.native.pulls, [])

    def test_a_failed_build_streams_the_daemon_error_and_is_recorded_in_the_diagnostics_without_secrets(self):
        # The classic builder's stream of a failing RUN step (Docker 29), a secret in the command.
        self.native.build_error = ("The command '/bin/sh -c curl -H \"Authorization: Bearer abcdef123456\" "
                                   "https://r.example/x?token=t0k && exit 3' returned a non-zero code: 3")
        context = tar_bytes([("Dockerfile", "file", b"FROM scratch\nRUN exit 3\n")])
        stream = self.handle("POST", "/v1.43/build?t=app%3A1&dockerfile=Dockerfile&version=1", context)
        chunks = []
        stream.produce(chunks.append)
        lines = [json.loads(chunk) for chunk in chunks]
        self.assertIn(self.native.build_error, [line.get("error") for line in lines])
        cause = ("The command '/bin/sh -c curl -H \"Authorization: Bearer ***\" https://r.example/x?*** && exit 3' "
                 "returned a non-zero code: 3")
        events = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())["events"]
        refusal = events[-1]
        self.assertEqual((refusal["kind"], refusal["code"], refusal["http_status"]),
                         ("broker_refusal", "image_build_failed", 503))
        self.assertEqual(refusal["message"], "POST /build: Image build failed: " + cause)
        self.assertEqual(refusal["details"], {"cause": cause})

    def quiet_build(self):
        stream = self.handle("POST", "/v1.43/build?t=app%3A1&dockerfile=Dockerfile&version=1&q=1",
                             tar_bytes([("Dockerfile", "file", b"FROM scratch\nRUN make\n")]))
        chunks = []
        stream.produce(chunks.append)
        return [json.loads(chunk) for chunk in chunks]

    def test_a_quiet_build_answers_the_id_alone_though_the_daemon_reports_its_steps(self):
        self.native.build_output = ["compiling\n"]
        self.assertEqual(self.quiet_build(), [{"stream": image_id("d") + "\n"}, {"aux": {"ID": image_id("d")}}])
        self.assertIsNone(self.native.builds[0].get("q"))

    def test_a_quiet_build_that_fails_answers_the_end_of_its_output_and_the_error(self):
        self.native.build_output, self.native.build_error = ["x" * 600, "y" * 600, "cc: error\n"], "RUN failed"
        with mock.patch.object(policy, "QUIET_OUTPUT", 1000, create=True):
            answer = self.quiet_build()
        self.assertEqual([line.get("stream") for line in answer[:2]], ["y" * 600, "cc: error\n"])
        self.assertEqual([line["error"] for line in answer[2:]],
                         ["RUN failed", "image_build_failed: Image build failed: RUN failed"])

    def test_pull_with_client_credentials_is_refused(self):
        import base64
        auth = base64.urlsafe_b64encode(json.dumps({"username": "u", "password": "p"}).encode()).decode()
        error = self.refused_with_headers("POST", "/images/create?fromImage=redis&tag=7", {"x-registry-auth": auth})
        self.assertEqual(error.code, "registry_auth_refused")

    def refused_with_headers(self, method, target, headers):
        with self.assertRaises(BrokerError) as caught:
            self.handle(method, target, headers=headers)
        return caught.exception

    def test_shared_images_cannot_be_removed(self):
        self.assertEqual(self.refused("DELETE", f"/images/{RUNNER_IMAGE}").code, "shared_image")


class ContainerImageTest(PolicyCase):
    """A container's image in list and inspect is what its create named, as a real Docker 29.9.1 daemon shows it:
    `Image` of `GET /containers/json` and `Config.Image` of inspect; the id is `ImageID` and inspect's `Image`."""

    def test_list_and_inspect_show_the_image_as_the_create_named_it(self):
        runner, digest = image_id("a"), "sha256:" + "a" * 64
        self.docker.images[RUNNER_IMAGE]["RepoDigests"] = ["python@" + digest]
        stream = self.handle("POST", "/v1.43/build?t=own%3A1&dockerfile=Dockerfile",
                             tar_bytes([("Dockerfile", "file", b"FROM scratch\n")]))
        stream.produce(lambda chunk: None)
        cases = [("tag", RUNNER_IMAGE, runner),
                 ("tag@digest", f"{RUNNER_IMAGE}@{digest}", runner),
                 ("digest", f"python@{digest}", runner),
                 ("id", runner, runner),
                 ("short id", runner[7:19], runner),
                 ("the name the run gave its build", "own:1", image_id("d"))]
        shown_labels = {"app": "x", "progon.grant": GID, "progon.owner": OWNER}
        for number, (label, reference, iid) in enumerate(cases):
            with self.subTest(label):
                body = {"Image": reference, "Labels": {"app": "x"},
                        "HostConfig": {"NanoCpus": 100_000_000, "Memory": 64 * MIB}}
                cid = self.create(body, name=f"c{number}").body["Id"]
                self.assertEqual(self.docker.last_create()["Image"], iid)  # it runs the image checked, by its id
                inspected = self.handle("GET", f"/containers/{cid}/json").body
                self.assertEqual((inspected["Config"]["Image"], inspected["Image"]), (reference, iid))
                listed = next(item for item in self.handle("GET", "/containers/json?all=1").body if item["Id"] == cid)
                self.assertEqual((listed["Image"], listed["ImageID"]), (reference, iid))
                self.assertEqual((inspected["Config"]["Labels"], listed["Labels"]), (shown_labels, shown_labels))

    def test_the_reference_is_no_label_the_run_could_find_the_container_by(self):
        cid = self.create({"Image": RUNNER_IMAGE, "HostConfig": {"NanoCpus": 100_000_000, "Memory": 64 * MIB}},
                          name="app").body["Id"]
        # Docker carries a container's labels into its events and its commits, and filters by them.
        self.assertEqual(self.docker.containers[cid]["Config"]["Labels"], own_labels())
        filters = urllib.parse.quote(json.dumps({"label": ["progon.image"]}))
        self.assertEqual(self.handle("GET", f"/containers/json?all=1&filters={filters}").body, [])

    def test_a_container_without_a_reference_of_the_server_shows_the_daemons_image(self):
        cases = {"none": own_labels(),
                 # a label of that name the image carried (Docker gives a container its image's labels)
                 "inherited progon.image label": dict(own_labels(), **{"progon.image": "evil:1"})}
        for number, (label, labels) in enumerate(cases.items()):
            with self.subTest(label):
                cid = self.docker.add_container(PREFIX + f"old{number}", labels, state="exited")
                self.docker.containers[cid]["Config"]["Image"] = image_id("a")  # an older server created it by the id
                inspected = self.handle("GET", f"/containers/{cid}/json").body
                listed = next(item for item in self.handle("GET", "/containers/json?all=1").body if item["Id"] == cid)
                self.assertEqual((inspected["Config"]["Image"], listed["Image"]), (image_id("a"), image_id("a")))


class ImageRemoveByIdTest(PolicyCase):
    """`docker rmi <id>` (protocol §6 "Removing images"). The answers expected are a real Docker 29.9.1 daemon's
    (containerd image store) to the same removals, unforced."""

    def build(self, *tags):
        query = "".join(f"t={urllib.parse.quote(tag, safe='')}&" for tag in tags)
        stream = self.handle("POST", f"/v1.43/build?{query}dockerfile=Dockerfile",
                             tar_bytes([("Dockerfile", "file", b"FROM scratch\n")]))
        stream.produce(lambda chunk: None)
        return image_id("d")  # what the fake daemon's builds make

    def commit(self):
        if self.docker._container(PREFIX + "app") is None:
            self.create({}, name="app")
        self.assertEqual(self.handle("POST", "/commit?container=app&repo=own&tag=1").status, 201)
        return image_id("e")

    def load(self):
        stream = self.handle("POST", "/v1.51/images/load?quiet=0", oci_archive(["docker.io/library/own:1"]))
        stream.produce(lambda chunk: None)
        return self.handle("GET", "/images/own:1/json").body["Id"]

    def local(self, iid):
        """The daemon's tag of the grant for the image `iid` (the run knows it by its alias)."""
        return next(tag for tag, image in self.docker.images.items()
                    if image["Id"] == iid and tag.startswith("pg-0123456789ab/"))

    def deletes_since(self, start):
        return [path for method, path, _ in self.docker.requests[start:] if method == "DELETE"]

    def test_the_grants_own_image_goes_by_its_id_with_its_name_as_docker_removes_it(self):
        makers = {"build": lambda: self.build("own:1"), "commit": self.commit, "load": self.load}
        for kind, make in makers.items():
            for form in ("full", "hex", "short"):
                with self.subTest(kind=kind, form=form):
                    iid = make()
                    local = self.local(iid)
                    ref = {"full": iid, "hex": iid[7:], "short": iid[7:19]}[form]
                    start = len(self.docker.requests)
                    reply = self.handle("DELETE", f"/images/{ref}")
                    self.assertEqual((reply.status, reply.body), (200, [{"Untagged": "own:1"}, {"Deleted": iid}]))
                    # The daemon removed the grant's tag, never pruning: an untagged parent may be another's.
                    self.assertEqual(self.deletes_since(start),
                                     ["/images/" + urllib.parse.quote(local, safe="") + "?noprune=1"])
                    self.assertEqual(self.refused("GET", "/images/own:1/json").code, "not_found")
                    self.assertIsNone(self.docker._image(iid))

    def test_an_image_the_run_sees_under_two_names_is_dockers_conflict_and_stays(self):
        def cached_too():
            iid = self.build("own:1")
            self.docker.images["cache:1"] = dict(self.docker.images[self.local(iid)])  # a pull of the same image
            return ["own:1", "cache:1"]

        cases = {"two names the run gave": lambda: (self.build("own:1", "other:1"), ["own:1", "other:1"])[1],
                 "a name of the run and one of the VM's cache": cached_too}
        for label, make in cases.items():
            with self.subTest(label):
                names = make()
                iid = image_id("d")
                start = len(self.docker.requests)
                reply = self.handle("DELETE", f"/images/{iid[7:19]}")
                self.assertEqual((reply.status, reply.body), (409, {"message": (
                    f"conflict: unable to delete {iid[7:19]} (must be forced) - image is referenced in multiple "
                    "repositories")}))
                self.assertEqual(self.deletes_since(start), [])
                for name in names:
                    self.assertEqual(self.handle("GET", f"/images/{name}/json").body["Id"], iid)

    def test_a_hidden_key_tag_does_not_count_as_another_repository(self):
        iid = self.build("own:1")
        local = self.local(iid)
        reserved = "docker.io/library/progon-image:" + "f" * 64
        self.docker.images[reserved] = dict(self.docker.images[local])
        start = len(self.docker.requests)
        reply = self.handle("DELETE", f"/images/{iid}")
        self.assertEqual((reply.status, reply.body), (200, [{"Untagged": "own:1"}]))
        self.assertEqual(self.deletes_since(start), ["/images/" + urllib.parse.quote(local, safe="") + "?noprune=1"])
        self.assertEqual(self.docker._image(reserved)["Id"], iid)
        self.assertEqual(self.refused("GET", "/images/own:1/json").code, "not_found")

    def test_an_image_a_container_uses_is_dockers_conflict_and_keeps_its_name(self):
        iid = self.build("own:1")
        cid = self.create({"Image": "own:1"}, name="app").body["Id"]
        for state, message in (("stopped", f"conflict: unable to delete {iid[7:19]} (must be forced) - image is being "
                                           f"used by stopped container {cid[:12]}"),
                               ("running", f"conflict: unable to delete {iid[7:19]} (cannot be forced) - image is "
                                           f"being used by running container {cid[:12]}")):
            with self.subTest(state):
                if state == "running":
                    self.assertEqual(self.handle("POST", "/containers/app/start").status, 204)
                start = len(self.docker.requests)
                reply = self.handle("DELETE", f"/images/{iid}")
                self.assertEqual((reply.status, reply.body), (409, {"message": message}))
                self.assertEqual(self.deletes_since(start), [])
                self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], iid)

    def test_a_name_the_daemon_refuses_to_untag_stays_and_the_refusal_is_dockers(self):
        iid = self.build("own:1")
        cid = self.create({"Image": "own:1"}, name="app").body["Id"]
        reply = self.handle("DELETE", "/images/own:1")
        self.assertEqual((reply.status, reply.body), (409, {"message": (
            f"conflict: unable to delete own:1 (must be forced) - container {cid[:12]} is using its referenced image "
            f"{iid[7:19]}")}))
        self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], iid)
        self.handle("DELETE", "/containers/app")
        self.assertEqual(self.handle("DELETE", "/images/own:1").body, [{"Untagged": "own:1"}, {"Deleted": iid}])
        self.assertEqual(self.refused("GET", "/images/own:1/json").code, "not_found")

    def test_deleted_says_what_the_daemon_has_after_the_removal_whatever_its_answer_said(self):
        for untag_only in (False, True):
            for how in ("by id", "by name"):
                with self.subTest(daemon_answers_only_untagged=untag_only, how=how):
                    self.docker.untag_answers_only = untag_only
                    iid = self.build("own:1")
                    reply = self.handle("DELETE", "/images/" + (iid if how == "by id" else "own:1"))
                    self.assertEqual((reply.status, reply.body), (200, [{"Untagged": "own:1"}, {"Deleted": iid}]))
                    self.assertIsNone(self.docker._image(iid))

    def test_a_name_given_again_while_its_old_image_is_removed_stays_on_the_new_one(self):
        for how in ("by name", "by id"):
            with self.subTest(how):
                old = self.build("own:1")
                old_tag = self.local(old)
                built = []

                def build_again():
                    self.docker.before_image_delete = None
                    built.append(self.build("own:1"))  # the run's build of the same name, at the same moment

                self.docker.before_image_delete = build_again
                reply = self.handle("DELETE", "/images/" + ("own:1" if how == "by name" else old))
                self.assertEqual(reply.status, 200)
                self.assertNotIn(old_tag, self.docker.images)
                new_tag = next(tag for tag in self.docker.images if tag.startswith("pg-0123456789ab/"))
                self.assertEqual(preparation.image_aliases(self.root, GID), {"own:1": new_tag})
                self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], built[0])
                self.handle("DELETE", "/images/own:1")

    def test_a_removed_name_does_not_come_back_on_the_image_it_named_before(self):
        self.build("own:1")
        self.build("own:1")  # the name moves to the second build, as a Docker tag does
        self.assertEqual(self.handle("DELETE", "/images/own:1").status, 200)
        self.assertEqual(self.refused("GET", "/images/own:1/json").code, "not_found")
        self.assertEqual(preparation.image_aliases(self.root, GID), {})

    def test_an_image_of_the_grant_without_a_name_goes_by_its_id(self):
        iid = self.build()
        reply = self.handle("DELETE", f"/images/{iid}")
        self.assertEqual((reply.status, reply.body), (200, [{"Deleted": iid}]))
        self.assertIsNone(self.docker._image(iid))

    def test_an_image_without_a_tag_of_the_grant_is_never_removed_by_its_id(self):
        def made_then_untagged():
            iid = self.build("own:1")
            self.docker.images[f"<untagged>@{iid}"] = self.docker.images.pop(self.local(iid))  # the tag went, not it
            return iid

        def pulled_then_untagged():
            stream = self.handle("POST", "/images/create?fromImage=alpine&tag=3")
            stream.produce(lambda chunk: None)
            iid = self.docker._image("alpine:3")["Id"]
            self.docker.images[f"<untagged>@{iid}"] = self.docker.images.pop("alpine:3")  # a dangling image of the VM
            return iid

        cases = [("the grant's own", made_then_untagged, 409, None),
                 ("the VM's cache, seen by the grant's pull", pulled_then_untagged, None, "shared_image")]
        for label, make, status, code in cases:
            with self.subTest(label):
                iid = make()
                start = len(self.docker.requests)
                if code:
                    self.assertEqual(self.refused("DELETE", f"/images/{iid}").code, code)
                else:
                    reply = self.handle("DELETE", f"/images/{iid}")
                    self.assertEqual((reply.status, reply.body), (status, {"message": (
                        f"conflict: unable to delete {iid[7:19]} (must be forced) - image has no name of this run's "
                        "to remove")}))
                self.assertEqual(self.deletes_since(start), [])
                self.assertEqual(self.docker._image(iid)["Id"], iid)

    def test_another_grants_tag_of_the_same_image_stays(self):
        iid = self.build("own:1")
        self.docker.images["pg-ffffffffffff/build:x"] = dict(self.docker.images[self.local(iid)])  # its own build
        reply = self.handle("DELETE", f"/images/{iid}")
        self.assertEqual((reply.status, reply.body), (200, [{"Untagged": "own:1"}]))
        self.assertEqual(self.docker._image("pg-ffffffffffff/build:x")["Id"], iid)
        self.assertEqual(self.refused("GET", "/images/own:1/json").code, "not_found")

    def test_the_image_shows_the_names_of_the_run_and_of_the_cache_never_another_grants(self):
        iid = self.build("own:1")
        same = self.docker.images[self.local(iid)]
        self.docker.images["pg-ffffffffffff/build:x"] = dict(same)  # another grant built the same image
        self.docker.images["cache:1"] = dict(same)  # and the VM's cache has it under a shared tag
        inspected = self.handle("GET", "/images/own:1/json").body
        listed = next(item for item in self.handle("GET", "/images/json").body if item["Id"] == iid)
        for shown in (inspected, listed):
            self.assertEqual(sorted(shown["RepoTags"]), ["cache:1", "own:1"])
            # As the containerd store reports a local image, a digest reference per repository of its tags.
            self.assertEqual(sorted(shown["RepoDigests"]), [f"cache@{iid}", f"own@{iid}"])

    def test_another_grants_name_of_the_same_image_is_not_the_runs(self):
        iid = self.build("own:1")
        self.docker.images["pg-ffffffffffff/build:x"] = dict(self.docker.images[self.local(iid)])
        for ref in ("pg-ffffffffffff/build:x", "docker.io/pg-ffffffffffff/build:x", f"pg-ffffffffffff/build@{iid}"):
            with self.subTest(ref):
                self.assertEqual(self.refused("GET", f"/images/{ref}/json").code, "not_found")
                start = len(self.docker.requests)
                self.assertEqual(self.refused("DELETE", f"/images/{ref}").code, "not_found")
                self.assertEqual(self.deletes_since(start), [])
        self.assertEqual(self.docker._image("pg-ffffffffffff/build:x")["Id"], iid)

    def test_a_container_of_another_grant_on_the_image_is_a_conflict_that_names_nothing_of_it(self):
        iid = self.build("own:1")
        local = self.local(iid)
        cid = self.docker.add_container("pg-ffffffffffff-app", foreign_labels(), state="exited", image=local)
        for ref, subject in (("own:1", "own:1"), (iid, iid[7:19])):
            with self.subTest(ref):
                reply = self.handle("DELETE", f"/images/{ref}")
                self.assertEqual((reply.status, reply.body), (409, {"message": (
                    f"conflict: unable to delete {subject} (must be forced) - image is being used by a container")}))
                self.assertNotIn(cid[:12], reply.body["message"])
                self.assertNotIn("pg-", reply.body["message"])
                self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], iid)

    def test_a_reference_that_is_no_id_of_the_grants_image_removes_nothing(self):
        own = self.build("own:1")
        self.docker.add_image("other:1", "d")["Id"] = "sha256:" + "d" * 8 + "e" * 56  # sharing a prefix with own's
        self.docker.images["dddd:latest"] = dict(self.docker.images[self.local(own)])  # a shared name, hex as an id is
        self.docker.images[RUNNER_IMAGE]["RepoDigests"] = ["python@sha256:" + "a" * 64]
        cases = [("a prefix two ids share", "/images/ddddd", "not_found"),
                 ("a prefix shorter than 4: a name to Docker", "/images/ddd", "not_found"),
                 ("a hex name of the image: a name before an id", "/images/dddd", "shared_image"),
                 ("a digest reference of a shared image", "/images/python@sha256:" + "a" * 64, "shared_image")]
        for label, target, code in cases:
            with self.subTest(label):
                start = len(self.docker.requests)
                self.assertEqual(self.refused("DELETE", target).code, code)
                self.assertEqual(self.deletes_since(start), [])
        self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], own)

    def test_what_is_not_the_grants_stays_refused_and_force_stays_refused(self):
        foreign = self.docker.add_image("pg-ffffffffffff/build:x", "f")["Id"]
        own = self.build("own:1")
        cases = [("the runner image by id", f"/images/{image_id('a')}", "shared_image"),
                 ("the runner image by short id", f"/images/{image_id('a')[7:19]}", "shared_image"),
                 ("another grant's image by id", f"/images/{foreign}", "not_found"),
                 ("the grant's own, forced", f"/images/{own}?force=1", "unsafe_image_delete")]
        for label, target, code in cases:
            with self.subTest(label):
                start = len(self.docker.requests)
                self.assertEqual(self.refused("DELETE", target).code, code)
                self.assertEqual(self.deletes_since(start), [])
        self.assertEqual(self.handle("GET", "/images/own:1/json").body["Id"], own)


class ImageLoadTest(PolicyCase):
    """`docker load` / `buildx --load` (protocol §6 "Loading images"): the archive's images become the grant's."""

    def load(self, data, target="/v1.51/images/load?quiet=0"):
        stream = self.handle("POST", target, data)
        chunks = []
        stream.produce(chunks.append)
        return [json.loads(chunk) for chunk in chunks]

    def test_loaded_images_answer_like_the_daemon_and_are_the_grants_under_the_archives_names(self):
        lines = self.load(oci_archive(["docker.io/library/own:1", None]))
        loaded = self.native.loads[0]
        tags = sorted(tag for tag in self.docker.images if tag.startswith("pg-0123456789ab/load:"))
        self.assertEqual(len(tags), 2)
        unnamed = self.docker.images[tags[1]]["Id"]
        self.assertEqual(lines, [{"stream": "Loaded image: own:1\n"}, {"stream": f"Loaded image ID: {unnamed}\n"}])
        self.assertNotIn(b"docker.io/library/own:1", loaded)
        self.assertEqual(self.handle("GET", "/v1.51/images/own:1/json").body["RepoTags"], ["own:1"])
        self.assertEqual(self.handle("GET", f"/images/{unnamed}/json").body["Id"], unnamed)
        self.assertEqual(self.create({"Image": "own:1"}, name="app").status, 201)
        self.assertEqual(self.docker.last_create()["Image"], self.docker.images[tags[0]]["Id"])
        listed = {item["Id"]: item["RepoTags"] for item in self.handle("GET", "/images/json").body}
        self.assertEqual(listed[self.docker.images[tags[0]]["Id"]], ["own:1"])
        start = len(self.docker.requests)
        self.saved("/v1.51/images/get?names=own:1")
        self.assertEqual(self.save_requests(start), ["/v1.51/images/get?names=" + urllib.parse.quote(tags[0], safe="")])
        self.handle("DELETE", "/containers/app")  # Docker refuses to untag the last name of an image a container uses
        named = self.docker.images[tags[0]]["Id"]
        self.assertEqual(self.handle("DELETE", "/images/own:1?noprune=0").body, [{"Untagged": "own:1"}, {"Deleted": named}])
        self.assertNotIn(tags[0], self.docker.images)
        # The daemon is asked not to remove untagged parents, which may be another owner's, whatever the run asked.
        deletes = [path for method, path, _ in self.docker.requests if method == "DELETE" and path.startswith("/images/")]
        self.assertEqual(deletes, ["/images/" + urllib.parse.quote(tags[0], safe="") + "?noprune=1"])

    def test_an_archive_saved_by_the_grant_loads_under_the_names_the_run_gave(self):
        self.load(oci_archive(["docker.io/library/own:1"]))
        own_tag = next(tag for tag in self.docker.images if tag.startswith("pg-0123456789ab/load:"))
        self.handle("DELETE", "/images/own:1")
        # `docker save own:1` names the image by the daemon's tag, the grant's own; the run may have untagged it since.
        lines = self.load(oci_archive(["docker.io/" + own_tag, "docker.io/pg-ffffffffffff/load:x-0"]))
        self.assertEqual(lines[0], {"stream": "Loaded image: own:1\n"})
        self.assertTrue(lines[1]["stream"].startswith("Loaded image: pg-ffffffffffff/load:x-0"))
        listed = [item["RepoTags"] for item in self.handle("GET", "/images/json").body if item["Id"] != image_id("a")]
        self.assertIn(["own:1"], [sorted(set(tags)) for tags in listed])

    def test_other_grants_cannot_see_the_loaded_image(self):
        self.load(oci_archive(["docker.io/library/own:1"]))
        loaded = next(image["Id"] for tag, image in self.docker.images.items() if tag.startswith("pg-0123456789ab/"))
        other = "fedcba9876543210fedcba9876543210"
        record = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())
        record["grant_id"] = other
        (self.root / "state" / "grants" / f"{other}.json").write_text(json.dumps(record))
        (self.root / "proxies" / other).mkdir()
        broker = Broker(self.root, other, self.docker, native=self.native, port_listening=lambda p, q: False,
                        host_routes=lambda: [])
        for ref in ("own:1", loaded):
            with self.subTest(ref), self.assertRaises(BrokerError) as caught:
                broker.handle(Request("GET", f"/images/{ref}/json", {}, b""))
            self.assertEqual((caught.exception.code, caught.exception.http_status), ("not_found", 404))
        self.assertNotIn(loaded, {item["Id"] for item in broker.handle(Request("GET", "/images/json", {}, b"")).body})

    def test_an_unsafe_archive_is_an_http_refusal_and_reaches_no_daemon(self):
        error = self.refused("POST", "/images/load", tar_bytes(oci_members(["own:1"]) + [("evil", "symlink", b"/")]))
        self.assertEqual((error.code, error.http_status), ("unsafe_load_archive", 400))
        self.assertEqual(self.native.loads, [])

    def test_a_daemon_refusal_is_the_streams_error_and_a_diagnostics_event(self):
        self.native.load_error = "invalid tar header"
        lines = self.load(oci_archive(["own:1"]))
        message = "image_load_failed: Docker refused the image archive: invalid tar header"
        self.assertEqual((lines[-1]["error"], lines[-1]["errorDetail"]["message"]), (message, message))
        events = json.loads((self.root / "state" / "grants" / f"{GID}.json").read_text())["events"]
        self.assertEqual((events[-1]["code"], events[-1]["http_status"]), ("image_load_failed", 503))
        self.assertEqual(events[-1]["details"], {"error": "invalid tar header"})
        self.assertEqual(preparation.image_aliases(self.root, GID), {})

    def test_load_options_other_than_quiet_are_refused(self):
        error = self.refused("POST", "/images/load?platform=linux/arm64", oci_archive(["own:1"]))
        self.assertEqual((error.code, error.details), ("unsupported_load_option", {"option": "platform"}))


class CountedBody:
    """A request body read by the spool: counts the bytes read, hands out at most `block` bytes a read, and runs
    `before_first` once, just before the first byte is read."""

    def __init__(self, data, block=None, before_first=None, at_eof=None):
        self.data, self.block, self.before_first = data, block, before_first
        self.at_eof = at_eof
        self.read_bytes = 0
        self.reads = 0

    def read(self, size):
        if self.reads == 0 and self.before_first is not None:
            self.before_first()
        self.reads += 1
        size = min(size, self.block) if self.block else size
        chunk = self.data[self.read_bytes:self.read_bytes + size]
        self.read_bytes += len(chunk)
        if not chunk and self.at_eof is not None:
            self.at_eof()
        return chunk


class LoadDiskTest(PolicyCase):
    """The broker's load keeps the ordinary disk threshold (the floor plus the grant's budget on the root's
    filesystem, protocol §6 "Loading images"): admitted before the body is read, evicting first when short; watched
    while the body is spooled; the archive still bounded by the grant's budget."""

    def setUp(self):
        super().setUp()
        from progon_server import config, imagestore
        from tests.support import FakeClock
        from tests.support import FakeDocker as StoreDocker
        directory = Path(config.load(self.root).image_store)
        directory.mkdir(mode=0o700)
        (directory / "format").write_text("%d\n" % imagestore.FORMAT)
        self.daemon = StoreDocker(FakeClock())  # the daemon as the image store's eviction asks it
        self.daemon.info["DockerRootDir"] = str(self.root)  # its data on the root's filesystem
        (directory / "anchor.json").write_text(json.dumps({"daemon_id": self.daemon.info["ID"],
                                                           "path": str(directory)}))
        self.bound = imagestore.Store(directory, self.daemon.info["ID"])
        self.native.eviction_docker = self.daemon
        untag = self.daemon.untag_image

        def freeing(tag, stop=None):  # the root's filesystem gets the image's bytes back
            size = (self.daemon.images.get(tag) or {}).get("Size", 0)
            done = untag(tag)
            if done:
                self.native.free_bytes += size
            return done
        self.daemon.untag_image = freeing
        self.required = preparation.DISK_FLOOR_BYTES + 1024 * MIB  # the floor plus the grant's 1024 MiB budget

    def key(self, n, size):
        from progon_server import imagestore
        key = ("%x" % n) * 64
        self.daemon.images[imagestore.image_reference(key)] = {"Id": image_id("%x" % (n + 1)), "Size": size,
                                                               "Config": {"Labels": {}}}
        self.bound.write_record(key, {"key": key, "image_id": image_id("%x" % (n + 1)),
                                      "used_at": "2026-01-0%dT00:00:00Z" % n, "projects": [["demo", "app"]]})
        return key

    def keys(self):
        return sorted(tag for tag in self.daemon.images if tag.startswith("progon-image:"))

    def load(self, body, target="/v1.51/images/load?quiet=0"):
        stream = self.broker.handle(Request("POST", target, {}, b"", stream=body))
        chunks = []
        stream.produce(chunks.append)
        return [json.loads(chunk) for chunk in chunks]

    def refused_load(self, body):
        with self.assertRaises(BrokerError) as caught:
            self.load(body)
        return caught.exception

    def spooled(self):
        directory = self.root / "proxies" / GID / "load"
        return sorted(p.name for p in directory.iterdir() if p.name != ".lock") if directory.is_dir() else []

    def test_below_the_threshold_with_nothing_to_evict_nothing_is_read_or_spooled(self):
        self.native.free_bytes = self.required - 1
        body = CountedBody(oci_archive(["docker.io/library/progon-image:reserved"]))
        error = self.refused_load(body)
        self.assertEqual((error.code, error.details["available_bytes"], error.details["required_bytes"],
                          error.details["evictable_bytes"]), ("insufficient_disk", self.required - 1, self.required, 0))
        self.assertEqual((body.read_bytes, self.spooled(), self.native.loads), (0, [], []))

    def test_a_reserved_load_can_evict_at_admission_but_never_loads_the_archive(self):
        key = self.key(1, 64 * MIB)
        self.native.free_bytes = self.required - 32 * MIB
        read_after_eviction = []
        archive = oci_archive(["docker.io/library/progon-image:reserved"])
        body = CountedBody(archive, before_first=lambda: read_after_eviction.append(self.keys()))
        error = self.refused_load(body)
        self.assertEqual(error.code, "reserved_name")
        self.assertEqual(read_after_eviction, [[]])
        self.assertEqual((body.read_bytes, self.spooled(), self.native.loads), (len(archive), [], []))
        [eviction] = [event for event in store.read_grant(self.root, GID)["events"] if event["kind"] == "image_evicted"]
        self.assertEqual(eviction["details"]["keys"], [key])

    def test_below_the_threshold_eviction_finishes_before_the_body_and_both_loads_go_on_in_the_same_call(self):
        from progon_server import diskledger
        file = self.root / "server.toml"
        file.write_text('docker_image_dir = %s\n%s' % (json.dumps(str(self.root)), file.read_text()))
        self.daemon.info["DockerRootDir"] = "/proc"  # the configured image directory is on the root's filesystem
        fs = os.stat(self.root).st_dev
        store.open_path(self.root, GID).touch(exist_ok=True)
        diskledger.ensure_directories(self.bound.path)
        claim = diskledger.claim_path(self.bound.path, self.root, GID)
        for label, target in (("docker load", "/v1.51/images/load?quiet=0"), ("buildx --load", "/v1.51/images/load")):
            with self.subTest(label):
                key = self.key(1, 64 * MIB)
                diskledger.claim(self.bound.path, self.root, GID, fs, 32 * MIB)
                self.native.free_bytes = self.required - 32 * MIB
                seen = []
                body = CountedBody(oci_archive(["docker.io/library/own:1"]),
                                   before_first=lambda: seen.append((self.keys(), self.native.free_bytes)))
                loads = len(self.native.loads)
                lines = self.load(body, target)
                self.assertEqual(seen, [([], self.required + 32 * MIB)])  # evicted, then the body read
                self.assertNotIn("progon-image:" + key, self.keys())
                self.assertEqual(lines, [{"stream": "Loaded image: own:1\n"}])
                self.assertEqual(len(self.native.loads), loads + 1)
                self.assertEqual(self.spooled(), [])
                self.assertFalse(claim.exists())

    def test_with_room_enough_nothing_is_evicted(self):
        key = self.key(1, 64 * MIB)
        self.native.free_bytes = self.required
        self.assertEqual(self.load(CountedBody(oci_archive(["docker.io/library/own:1"]))),
                         [{"stream": "Loaded image: own:1\n"}])
        self.assertEqual(self.keys(), ["progon-image:" + key])
        self.assertEqual(len(self.native.loads), 1)

    def test_load_does_not_evict_from_a_foreign_daemons_store(self):
        key = self.key(1, 64 * MIB)
        self.daemon.info["ID"] = "other-daemon"
        self.native.free_bytes = self.required - 32 * MIB
        body = CountedBody(oci_archive(["docker.io/library/own:1"]))
        self.assertEqual(self.refused_load(body).code, "insufficient_disk")
        self.assertEqual((self.keys(), body.read_bytes, self.native.loads), (["progon-image:" + key], 0, []))

    def test_an_archive_beyond_the_grants_budget_is_still_load_too_large(self):
        write_grant(self.root, cpu=self.cpu, memory_mib=self.memory_mib, disk_mib=1)
        blob = ("blobs/sha256/" + "2" * 64, "file", b"\0" * (2 * MIB))
        error = self.refused_load(CountedBody(tar_bytes(oci_members(["docker.io/library/own:1"]) + [blob])))
        self.assertEqual((error.code, error.http_status), ("load_too_large", 413))
        self.assertEqual((self.spooled(), self.native.loads), ([], []))

    def test_a_spool_that_takes_the_disk_below_the_threshold_stops_and_leaves_nothing(self):
        data = oci_archive(["docker.io/library/own:1"])
        block = 512
        self.assertGreater(len(data), 8 * block)
        measures = []

        def disk_free(path):  # the filesystem falls below the threshold after the fourth block
            measures.append(path)
            return self.required if len(measures) <= 4 else self.required // 2
        self.native.disk_free = disk_free
        body = CountedBody(data, block=block)
        error = self.refused_load(body)
        self.assertEqual((error.code, error.details["available_bytes"], error.details["required_bytes"]),
                         ("insufficient_disk", self.required // 2, self.required))
        self.assertLess(body.read_bytes, len(data))  # stopped while the body arrived
        self.assertEqual((self.spooled(), self.native.loads), ([], []))

    def test_a_spool_below_the_threshold_gets_the_build_cache_back_and_goes_on(self):
        from progon_server import buildcache
        from tests.support import FakeClock, FakeDocker
        docker = FakeDocker(FakeClock())
        docker.info["DockerRootDir"] = str(self.root)
        docker.images["sha256:" + "6" * 64] = {"Id": "sha256:" + "6" * 64, "Config": {}}
        buildcache.write(self.root, {"sha256:" + "6" * 64: {"parent": None, "created_at": 1.0, "used_at": 1.0}})
        self.native.eviction_docker = docker
        measures = []

        def disk_free(path):  # below the threshold after the fourth block, until the cache gave its image back
            measures.append(path)
            gone = "sha256:" + "6" * 64 not in docker.images
            return self.required if len(measures) <= 4 or gone else self.required // 2
        self.native.disk_free = disk_free
        data = oci_archive(["docker.io/library/own:1"])
        self.assertEqual(self.load(CountedBody(data, block=512)), [{"stream": "Loaded image: own:1\n"}])
        self.assertEqual(buildcache.read(self.root), {})

    def test_a_spool_whose_disk_stays_at_the_threshold_loads(self):
        data = oci_archive(["docker.io/library/own:1"])
        self.native.disk_free = lambda path: self.required - self.spool_blocks()
        body = CountedBody(data, block=512)
        self.assertEqual(self.load(body), [{"stream": "Loaded image: own:1\n"}])
        self.assertEqual((body.read_bytes, len(self.native.loads), self.spooled()), (len(data), 1, []))

    def spool_blocks(self):
        directory = self.root / "proxies" / GID / "load"
        return sum(path.stat().st_blocks * 512 for path in directory.glob("*.tar"))

    def test_a_small_unrelated_space_loss_is_detected_before_writing_and_at_eof(self):
        data = oci_archive(["docker.io/library/own:1"])
        for when in ("before the first chunk", "at EOF"):
            with self.subTest(when=when):
                loss = 0

                def lose_space():
                    nonlocal loss
                    loss = 1

                self.native.disk_free = lambda path: self.required - self.spool_blocks() - loss
                body = CountedBody(data, before_first=lose_space if when == "before the first chunk" else None,
                                   at_eof=lose_space if when == "at EOF" else None)
                self.assertEqual(self.refused_load(body).code, "insufficient_disk")
                self.assertEqual((self.spooled(), self.native.loads), ([], []))


if __name__ == "__main__":
    unittest.main()
