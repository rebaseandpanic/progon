"""Test doubles for the boundaries the unit tests do not have: Docker, broker, image preparation, host sampling.

`Site` builds a temporary root with `server.toml` and calls the real command line
(`progon_server.cli.main`) with these doubles injected.
"""

import contextlib
import errno
import fcntl
import io
import json
import os
import secrets
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path
from unittest import mock

from progon_server import cli, history, store
from progon_server.admission import HostSample
from progon_server.context import Context
from progon_server.docker import AccountFile
from progon_server.errors import ProgonError

START = 1_800_000_000.0
IMAGE = "python:3.12.16-bookworm"
IMAGE_PATH = "/usr/local/bin:/usr/bin:/bin"

SERVER_TOML = """\
activation_seconds = 900
lease_grace_seconds = 600
retention_days = 7
reclaim_image = "reclaim:1"
runner_uid = 4321
runner_gid = 4322
logs_max_bytes = 4096

[reserve]
cpu = 2
memory_mib = 4096
disk_mib = 5120
"""


class FakeClock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _labels_match(labels, selector):
    key, _, value = selector.partition("=")
    return (labels or {}).get(key) == value


class FakeDocker:
    """In-memory Docker with the method surface of `progon_server.docker.Docker`."""

    def __init__(self, clock):
        self.clock = clock
        self.images = {IMAGE: {"Id": "sha256:" + "a" * 64, "Config": {"Env": ["PATH=" + IMAGE_PATH]}},
                       "reclaim:1": {"Id": "sha256:" + "b" * 64, "Config": {"Env": []}}}
        self.containers = {}
        self.networks = {}
        self.volumes = {}
        self.created = []  # argument lists of every `docker create`
        self.created_through_api = []  # those of the run container, created through the Engine API
        self.logs_data = {}
        self.exit_codes = {}  # container id -> exit code it reaches when waited on
        self.registry = {}  # tag -> image info a `docker pull` of that tag brings
        self.pull_stderr = None  # stderr of a failing `docker pull`; None: pulls succeed
        self.pulls = []  # (reference, platform) of every `docker pull`
        self.reclaims = []  # container ids of reclaim helpers that ran
        self.buildkit_exit_code = None  # set: a buildkitd container exits with it at start
        self.image_builder_exit_code = None  # set: an image build's container exits with it at start
        self.run_start_stderr = None  # set: `docker start` of a run container fails with it (the daemon's words)
        self.execs = []  # (container id, user, command) of every `docker exec`
        # `docker exec`: handler(cid, command, output, stopped) -> exit code or None (stopped); None: exit 0
        self.exec_handler = None
        self.builds = []  # (tag, dockerfile, labels) of every `docker build`
        self.build_stderr = None  # stderr of a failing `docker build`; None: builds succeed
        self.removed_by_id = []  # ids of every `docker image rm <id>`
        # the files of the image every container is created with (path -> bytes; absent: not a file there)
        self.image_files = {"/etc/passwd": b"root:x:0:0:root:/root:/bin/sh\nnode:x:1000:1000::/home/node:/bin/sh\n",
                            "/etc/group": b"root:x:0:\nnode:x:1000:\n"}
        self.files = {}  # container id -> {path: bytes}, as `docker cp` reads and writes them
        self.file_modes = {}  # path -> (mode, uid, gid) of an image file read_file reads; default 0644 root's
        # copy failures: each `docker cp` into a container takes the next item (None: it succeeds); an item that is
        # a dict is written first, then the copy fails (a copy that changed some files before its error)
        self.copy_errors = []
        self.copies = []  # (cid, directory, {name: AccountFile}) of every `docker cp` into a container
        self.copy_timeouts = []  # ("read" or "write", path, timeout) of every `docker cp`
        self.copy_seconds = 0  # what each `docker cp` takes of the clock
        # `GET /info` of the daemon: a containerd image store, which project image builds need
        self.info = {"ID": "daemon-" + "f" * 12, "DockerRootDir": "/var/lib/docker",
                     "DriverStatus": [["driver-type", "io.containerd.snapshotter.v1"]]}

    def daemon_info(self):
        return json.loads(json.dumps(self.info))

    # images
    def image_inspect(self, ref):
        """The image by tag or id, with `RepoTags` as the daemon reports them: every key naming it but its id."""
        info = self.images.get(ref)
        if info is None:
            info = next((found for found in self.images.values() if found["Id"] == ref), None)
        if info is None:
            return None
        references = self._tags_of(info["Id"])
        return dict(info, RepoTags=[ref for ref in references if "@" not in ref],
                    RepoDigests=[ref for ref in references if "@" in ref])

    def _tags_of(self, image_id):
        """Every reference of the image: tags and digest references (`repo@sha256:...`), the keys but its id."""
        return sorted(tag for tag, info in self.images.items() if info["Id"] == image_id and tag != image_id)

    def list_images(self, label):
        return sorted({info["Id"] for info in self.images.values()
                       if _labels_match((info.get("Config") or {}).get("Labels"), label)})

    def pull(self, ref, platform, timeout):
        self.pulls.append((ref, platform))
        if self.pull_stderr is not None:
            raise ProgonError("docker_error", "docker pull failed",
                              {"command": "pull", "returncode": 1, "stderr": self.pull_stderr})
        if ref in self.registry:
            self.images[ref] = self.registry[ref]

    def build_image(self, tag, dockerfile, labels, timeout):
        import hashlib
        self.builds.append((tag, dockerfile, dict(labels)))
        if self.build_stderr is not None:
            raise ProgonError("docker_error", "docker build failed",
                              {"command": "build", "returncode": 1, "stderr": self.build_stderr})
        self.images[tag] = {"Id": "sha256:" + hashlib.sha256(dockerfile.encode()).hexdigest(),
                            "Config": {"Env": [], "Labels": dict(labels)}}

    def list_image_tags(self, reference):
        import fnmatch
        return sorted(tag for tag in self.images if ":" in tag and fnmatch.fnmatchcase(tag, reference + "*"))

    def unique_sizes(self):
        """`GET /system/df` as {id: Size − SharedSize}: an image's `Size` and `SharedSize` as a test gives them."""
        return {info["Id"]: max(0, info.get("Size", 0) - info.get("SharedSize", 0)) for info in self.images.values()}

    def untag_image(self, tag):
        return self.images.pop(tag, None) is not None

    def list_dangling_images(self, labels):
        """`docker image ls --filter dangling=true --filter label=...`: images without a tag (a digest reference does
        not keep an image from dangling)."""
        ids = {info["Id"] for info in self.images.values()
               if all(_labels_match((info.get("Config") or {}).get("Labels"), label) for label in labels)}
        found = sorted(image_id for image_id in ids if not [r for r in self._tags_of(image_id) if "@" not in r])
        self.after_dangling_list()
        return found

    def after_dangling_list(self):
        """A hook for tests: runs right after a dangling list, before anything is removed."""

    def remove_image(self, image_id):
        """`docker image rm <id>`, unforced, as the daemon does it: refused while several references name the image,
        and a single reference goes with the image."""
        self.removed_by_id.append(image_id)
        if len(self._tags_of(image_id)) > 1:
            return False
        for key in [key for key, info in self.images.items() if info["Id"] == image_id]:
            del self.images[key]
        return True

    # containers
    def _find(self, ref):
        if ref in self.containers:
            return self.containers[ref]
        for info in self.containers.values():
            if info["Name"] == "/" + ref:
                return info
        return None

    def inspect_container(self, ref, timeout=None):
        info = self._find(ref)
        return json.loads(json.dumps(info)) if info else None

    def list_containers(self, label):
        return [cid for cid, info in self.containers.items() if _labels_match(info["Config"]["Labels"], label)]

    def add_container(self, name, labels, cpu=1.0, memory_mib=256, status="running"):
        cid = secrets.token_hex(32)
        self.containers[cid] = {
            "Id": cid, "Name": "/" + name,
            "Config": {"Labels": dict(labels), "Image": IMAGE},
            "State": {"Status": status, "Running": status == "running", "ExitCode": 0, "OOMKilled": False,
                      "Pid": 0, "StartedAt": store.iso(self.clock()), "FinishedAt": "0001-01-01T00:00:00Z"},
            "HostConfig": {"NanoCpus": int(cpu * 1e9), "Memory": memory_mib * 1024 * 1024},
        }
        return cid

    def read_file(self, cid, path, timeout=60):
        self.copy_timeouts.append(("read", path, timeout))
        self.clock.advance(self.copy_seconds)
        data = self.files.get(cid, {}).get(path)
        if data is None:
            return None
        mode, uid, gid = self.file_modes.get(path, (0o644, 0, 0))
        return AccountFile(data, mode, uid, gid)

    def write_files(self, cid, directory, files, timeout=60):
        self.copy_timeouts.append(("write", directory, timeout))
        self.clock.advance(self.copy_seconds)
        self.copies.append((cid, directory, dict(files)))
        failure = self.copy_errors.pop(0) if self.copy_errors else None
        if isinstance(failure, dict):
            for name, data in failure.items():
                self.files.setdefault(cid, {})["%s/%s" % (directory, name)] = data
        if failure is not None:
            raise ProgonError("docker_error", "docker cp failed", {"command": "cp"})
        for name, found in files.items():
            self.files.setdefault(cid, {})["%s/%s" % (directory, name)] = found.data

    def create_container(self, args):
        self.created.append(list(args))
        options = {}
        labels = {}
        env = []
        index = 0
        while index < len(args) and args[index].startswith("--"):
            if args[index] == "--no-healthcheck":  # the one option without a value
                options[args[index]] = True
                index += 1
                continue
            flag, value = args[index], args[index + 1]
            if flag == "--label":
                key, _, label_value = value.partition("=")
                labels[key] = label_value
            elif flag == "--env":
                env.append(value)
            else:
                options[flag] = value
            index += 2
        if self._find(options["--name"]) is not None:
            raise ProgonError("docker_error", "docker create failed", {"command": "create"})
        memory = options.get("--memory", "0")
        memory_mib = int(memory[:-1]) if memory.endswith("m") else int(memory) // (1024 * 1024)
        cid = self.add_container(options["--name"], labels, float(options.get("--cpus", "1")), memory_mib,
                                 status="created")
        self.containers[cid]["Config"]["Env"] = env
        self.files[cid] = dict(self.image_files)
        if options.get("--network", "none") != "none":
            self.containers[cid]["NetworkSettings"] = {
                "Networks": {options["--network"]: {"IPAddress": "10.211.0.%d" % (len(self.containers) + 1)}}}
        return cid

    def create_run_container(self, args):
        """The run container, created through the Engine API: its arguments must translate to the request."""
        from progon_server import docker
        docker.create_body(args)
        self.created_through_api.append(list(args))
        return self.create_container(args)

    def start(self, cid):
        if self.run_start_stderr is not None and self.containers[cid]["Config"]["Labels"].get("progon.role") == "run":
            raise ProgonError("docker_error", "docker start failed",
                              {"command": "start", "returncode": 1, "stderr": self.run_start_stderr})
        state = self.containers[cid]["State"]
        state.update(Status="running", Running=True, StartedAt=store.iso(self.clock()))
        labels = self.containers[cid]["Config"]["Labels"]
        if "progon.reclaim" in labels:
            self.reclaims.append(cid)
            self.finish(cid, 0)
            self.logs_data[cid] = b"ok"
        if labels.get("progon.role") == "image-build":
            if self.image_builder_exit_code is not None:
                self.finish(cid, self.image_builder_exit_code)
                self.logs_data[cid] = b"rootlesskit: permission denied"
            else:
                self.logs_data[cid] = b'level=info msg="running server on 127.0.0.1:1234"\n'
        if labels.get("progon.role") == "buildkit":
            if self.buildkit_exit_code is not None:
                self.finish(cid, self.buildkit_exit_code)
                self.logs_data[cid] = b"rootlesskit: permission denied"
            else:
                self.logs_data[cid] = b'level=info msg="running server on [::]:1234"\n'

    def finish(self, cid, exit_code, oom_killed=False):
        self.containers[cid]["State"].update(Status="exited", Running=False, ExitCode=exit_code,
                                             OOMKilled=oom_killed, FinishedAt=store.iso(self.clock()))

    def stop(self, cid, seconds=10):
        """True when it stopped a running container; False for one already stopped, as the daemon's 304 says."""
        if not self.containers[cid]["State"]["Running"]:
            return False
        self.finish(cid, 137)
        return True

    def exec_stream(self, cid, user, command, output, stopped, poll_seconds=0.2):
        if not self.containers.get(cid, {}).get("State", {}).get("Running"):
            raise ProgonError("docker_error", "docker exec failed", {"command": "exec"})
        self.execs.append((cid, user, list(command)))
        if self.exec_handler is None:
            return 0
        return self.exec_handler(cid, command, output, stopped)

    def mounts(self, cid):
        """{target: (source, read-only)} of the `--mount` arguments a container was created with."""
        name = self.containers[cid]["Name"].lstrip("/")
        arguments = next(args for args in reversed(self.created) if args[args.index("--name") + 1] == name)
        found = {}
        for flag, value in zip(arguments, arguments[1:]):
            if flag == "--mount":
                fields = dict(item.partition("=")[::2] for item in value.split(","))
                found[fields["dst"]] = (fields["src"], "readonly" in fields)
        return found

    def remove_container(self, cid):
        self.containers.pop(cid, None)

    def wait(self, cid, seconds):
        if cid not in self.containers:
            raise ProgonError("not_started", "the run container no longer exists", {"container_id": cid})
        if cid in self.exit_codes:
            self.finish(cid, self.exit_codes.pop(cid))
        state = self.containers[cid]["State"]
        return None if state["Running"] or state["Status"] == "created" else state["ExitCode"]

    def logs(self, cid, max_bytes, tail_lines=None, timeout=120):
        data = self.logs_data.get(cid, b"")
        return data[-max_bytes:] if max_bytes else b"", len(data)

    def labelled_grants(self, key):
        found = set()
        for collection, labels_of in ((self.containers, lambda info: info["Config"]["Labels"]),
                                      (self.networks, lambda info: info["Labels"]),
                                      (self.volumes, lambda info: info["Labels"])):
            found.update((labels_of(info) or {})[key] for info in collection.values() if key in (labels_of(info) or {}))
        return found

    # networks
    def list_networks(self, label):
        return [nid for nid, info in self.networks.items() if _labels_match(info["Labels"], label)]

    def inspect_network(self, ref):
        for nid, info in self.networks.items():
            if ref in (nid, info["Name"]):
                return dict(info)
        return None

    def create_network(self, name, labels, ipv6=False):
        nid = secrets.token_hex(32)
        self.networks[nid] = {"Id": nid, "Name": name, "Labels": dict(labels), "EnableIPv6": ipv6}
        return nid

    def remove_network(self, ref):
        info = self.inspect_network(ref)
        if info:
            del self.networks[info["Id"]]

    # volumes
    def list_volumes(self, label):
        return [name for name, info in self.volumes.items() if _labels_match(info["Labels"], label)]

    def inspect_volume(self, ref):
        info = self.volumes.get(ref)
        return dict(info) if info else None

    def add_volume(self, name, labels):
        self.volumes[name] = {"Name": name, "Labels": dict(labels)}

    def create_volume(self, name, labels):
        self.add_volume(name, labels)
        return name

    def remove_volume(self, ref):
        self.volumes.pop(ref, None)


class FakeBroker:
    def __init__(self, root):
        self.root = Path(root)
        self.started = []
        self.cleaned = []

    def start(self, root, grant, spec):
        self.started.append((grant["grant_id"], dict(spec)))
        base = self.root / "proxies" / grant["grant_id"]
        return {"socket": str(base / "docker.sock"), "tools_dir": str(base / "tools")}

    def cleanup(self, root, grant):
        self.cleaned.append(grant["grant_id"])


class FakePreparation:
    def __init__(self, docker):
        self.docker = docker
        self.jobs = []
        self.pulls = []

    def pull(self, root, grant, image, record_cache_hit=True, check_seconds=None):
        self.pulls.append((grant["grant_id"], image))
        pulled = image not in self.docker.images
        self.docker.images.setdefault(image, {"Id": "sha256:" + "c" * 64, "Config": {"Env": []}})
        return {"image_id": self.docker.images[image]["Id"], "pulled": pulled}

    def derive(self, root, grant, image, commands, network):
        self.derived = getattr(self, "derived", [])
        self.derived.append((grant["grant_id"], image, list(commands), network))
        tag = "pg-%s/build:%s" % (grant["grant_id"][:12], "d" * 24)
        self.docker.images[tag] = {"Id": "sha256:" + "e" * 64, "Config": {"Env": []}}
        return {"image_id": self.docker.images[tag]["Id"], "image_tag": tag, "job_id": "d" * 24}

    def pending(self, root):
        return list(self.jobs)


def host_sample(cpu_total=16.0, cpu_busy=0.0, memory_total_mib=65536.0, memory_available_mib=60000.0,
                disk_total_mib=500000.0, disk_free_mib=400000.0, inodes_free=1_000_000):
    return HostSample(cpu_total=cpu_total, cpu_busy=cpu_busy, memory_total_mib=memory_total_mib,
                      memory_available_mib=memory_available_mib, disk_total_mib=disk_total_mib,
                      disk_free_mib=disk_free_mib, inodes_free=inodes_free)


def make_tar(entries):
    """tar.gz bytes from (name, kind, payload) with kind file|dir|symlink|hardlink|fifo."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(payload)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(payload))
                continue
            if kind == "exec":
                info.size = len(payload)
                info.mode = 0o755
                archive.addfile(info, io.BytesIO(payload))
                continue
            info.type = {"dir": tarfile.DIRTYPE, "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE,
                         "fifo": tarfile.FIFOTYPE}[kind]
            info.mode = 0o755
            if kind in ("symlink", "hardlink"):
                info.linkname = payload
            archive.addfile(info)
    return buffer.getvalue()


@contextlib.contextmanager
def foreign_directory(docker, path):
    """The host reports directory `path` as owned by another uid until a reclaim helper has run.

    The tests run unprivileged and cannot chown; this stands in for the directory a run container
    of another uid leaves behind, which the reclaim helper gives back to the server uid.
    """
    real_lstat = os.lstat
    target = real_lstat(path)

    def lstat(name, *args, **kwargs):
        info = real_lstat(name, *args, **kwargs)
        if docker.reclaims or (info.st_dev, info.st_ino) != (target.st_dev, target.st_ino):
            return info
        fields = list(info[:10])
        fields[4] = info.st_uid + 1  # st_uid
        return os.stat_result(fields)

    with mock.patch("os.lstat", lstat):
        yield


def fd_path(fd):
    """The path of an open descriptor of this process (Linux: /proc/self/fd)."""
    try:
        return os.readlink("/proc/self/fd/%d" % fd)
    except OSError:
        return None


class HistoryLockGuard:
    """The `fcntl.flock` of the history lock (`state/history/lock`) watched at the OS boundary: a take without LOCK_NB,
    or a second take since the last `reset`, is a violation (recorded, and the call fails with AssertionError). Every
    other flock, and every release, goes to the real one."""

    def __init__(self, root):
        self.target = str(history.lock_path(root))
        self.attempts = 0
        self.violations = []
        self._real = fcntl.flock

    def reset(self):
        self.attempts = 0

    def flock(self, fd, operation):
        if not operation & fcntl.LOCK_UN and fd_path(fd) == self.target:
            self.attempts += 1
            if not operation & fcntl.LOCK_NB:
                self.violations.append("a take without LOCK_NB")
                raise AssertionError("the history lock is taken waiting")
            if self.attempts > 1:
                self.violations.append("a second take")
                raise AssertionError("the history lock is taken a second time")
        return self._real(fd, operation)

    @contextlib.contextmanager
    def watching(self):
        with mock.patch("fcntl.flock", self.flock):
            yield self


@contextlib.contextmanager
def held_history_lock(root):
    """Hold the history lock of the root from outside (another holder): `state/history/` is made when absent."""
    history.history_dir(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(history.lock_path(root), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def failing_open(predicate, error=errno.ENOSPC):
    """`os.open` fails with `error` for every path `predicate` accepts (a full disk at the OS boundary)."""
    real = os.open

    def fake(path, flags, *args, **kwargs):
        if predicate(os.fspath(path)):
            raise OSError(error, os.strerror(error), os.fspath(path))
        return real(path, flags, *args, **kwargs)

    with mock.patch("os.open", fake):
        yield


def force_remove(path):
    """Remove a test root even when it holds read-only directories."""
    if not os.path.lexists(path):
        return
    for base, dirs, _ in os.walk(path):
        for name in dirs:
            full = os.path.join(base, name)
            if not os.path.islink(full):
                os.chmod(full, stat.S_IRWXU)
    shutil.rmtree(path, ignore_errors=True)


class Site:
    def __init__(self, testcase, toml=SERVER_TOML):
        self.root = Path(tempfile.mkdtemp(prefix="progon-server-test-")).resolve()
        testcase.addCleanup(force_remove, self.root)
        # the image store of the daemon, outside the root as on a VM; a test of two roots gives both the same one
        self.image_store = Path(tempfile.mkdtemp(prefix="progon-image-store-test-")).resolve()
        testcase.addCleanup(force_remove, self.image_store)
        if "image_store" not in toml:
            toml = "image_store = %s\n%s" % (json.dumps(str(self.image_store)), toml)
        (self.root / "server.toml").write_text(toml)
        self.clock = FakeClock()
        self.elapsed = self.clock  # Context.monotonic; a test may give it a clock of its own
        self.docker = FakeDocker(self.clock)
        self.broker = FakeBroker(self.root)
        self.preparation = FakePreparation(self.docker)
        self.sample = host_sample()
        # acquire's detached gc pass: run in place by default, so a test sees its effect at once; a test of the
        # detachment sets `spawned` to a list and the pass is only recorded there
        self.spawned = None
        self.ipv6_route = True  # whether the host has an IPv6 default route (`run_network_ipv6`)

    def spawn_gc(self, ctx):
        if self.spawned is not None:
            self.spawned.append(ctx.root)
            return None
        from progon_server import release
        release.gc_detached(ctx)
        return None

    def context(self, root, site_config):
        return Context(root=root, config=site_config, docker=self.docker, clock=self.clock, monotonic=lambda: self.elapsed(),
                       sampler=lambda ctx, grants: self.sample, broker=self.broker, preparation=self.preparation,
                       spawn_gc=self.spawn_gc, ipv6_route=lambda: self.ipv6_route)

    def call(self, command, *arguments, stdin=b"", protocol="1"):
        """(exit code, parsed JSON document or None, raw stdout bytes)."""
        out = io.BytesIO()
        err = io.BytesIO()
        argv = [command, "--protocol", protocol, "--root", str(self.root), *arguments]
        code = cli.main(argv, stdin=io.BytesIO(stdin), stdout=out, stderr=err, make_context=self.context)
        raw = out.getvalue()
        text = err.getvalue() if command in ("upload", "results") else raw
        document = None
        if text.strip():
            try:
                document = json.loads(text.decode().strip().splitlines()[-1])
            except ValueError:
                document = None
        if command == "upload" and code == 0:
            document = json.loads(raw)
        return code, document, raw

    def acquire(self, key="request-1", owner="alice", cpu="2", memory="2048", disk="1024", task="unit"):
        code, document, _ = self.call("acquire", "--owner", owner, "--request-key", key, "--project", "demo",
                                      "--task", task, "--cpu", cpu, "--memory-mib", memory, "--disk-mib", disk)
        return code, document

    def grant(self, **kwargs):
        code, document = self.acquire(**kwargs)
        if code != 0:
            raise AssertionError("acquire failed: %s" % document)
        return document

    @staticmethod
    def cred(grant):
        return ["--grant", grant["grant_id"], "--token", grant["token"]]

    def stored(self, grant):
        return store.read_grant(self.root, grant["grant_id"])

    @staticmethod
    def ok(result):
        """The document of a call that must succeed; the server's error otherwise."""
        code, document, _ = result
        if code != 0:
            raise AssertionError("expected success, got exit %d: %s" % (code, document))
        return document

    def start(self, grant, **overrides):
        spec = {"image": IMAGE, "command": ["sh", "/work/repo/.progon-run.sh"], "timeout_seconds": 100}
        spec.update(overrides)
        return self.call("start", *self.cred(grant), stdin=json.dumps(spec).encode())


def option_values(arguments, flag):
    """The values that follow each `flag` in a command line's `arguments`."""
    return [arguments[i + 1] for i, value in enumerate(arguments[:-1]) if value == flag]
