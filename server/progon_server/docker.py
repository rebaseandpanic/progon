"""Thin wrapper around the docker CLI: every call has a timeout and a stable error code.

Docker stderr is reported only for commands that carry no caller-supplied data
(`create` arguments hold the runner's environment, which may contain secrets).

The run container is created through the Engine API on the daemon's socket instead
(`create_run_container`): its environment, which may hold secrets, is then in no
process's command line (`docker create --env K=V` is readable by every user of the
host in /proc). The same `docker create` arguments describe it, translated to the
request the docker CLI makes of them (`create_body`). The run container is stopped through
the Engine API too (`stop`): its answer tells a container this stop ended from one that had
already stopped, which `docker stop` reports alike.
"""

import collections
import fractions
import io
import json
import os
import selectors
import signal
import subprocess
import tarfile
import time
import urllib.parse

from . import imagestore
from .broker.docker_api import DOCKER_SOCKET, DaemonTransportError, DockerClient, DockerError, SocketWatch
from .errors import ProgonError

DEFAULT_TIMEOUT = 30
STDERR_LIMIT = 400
QUIET_STDERR = {"create", "run"}
FILE_LIMIT = 4 * 1024 * 1024  # bytes read_file takes of a file: /etc/passwd and /etc/group
TAR_SLACK = 64 * 1024  # bytes of a copy's tar stream besides the file's own: its headers, a pax record
AccountFile = collections.namedtuple("AccountFile", "data mode uid gid")  # a file read_file read


class Docker:
    def __init__(self, binary="docker"):
        self.binary = binary

    # ---- primitive ----------------------------------------------------------

    def run(self, args, timeout=DEFAULT_TIMEOUT, check=True, input_bytes=None, stop=None):
        argv = [self.binary, *args]
        try:
            if stop is None:
                completed = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
            else:
                completed = _cancellable_run(argv, input_bytes, timeout, stop)
        except subprocess.TimeoutExpired:
            raise ProgonError("docker_unavailable", "docker %s timed out after %s s" % (args[0], timeout),
                              {"command": args[0], "timeout_seconds": timeout})
        except OSError as exc:
            raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                              {"command": args[0]})
        if check and completed.returncode != 0:
            details = {"command": args[0], "returncode": completed.returncode}
            if args[0] not in QUIET_STDERR:
                details["stderr"] = completed.stderr.decode(errors="replace")[-STDERR_LIMIT:]
            raise ProgonError("docker_error", "docker %s failed" % args[0], details)
        return completed

    def _inspect(self, args, timeout=DEFAULT_TIMEOUT, stop=None):
        completed = self.run(args, timeout=timeout, check=False, stop=stop)
        if completed.returncode != 0:
            stderr = completed.stderr.decode(errors="replace")
            # The daemon words an absent object differently per kind: "No such container", "network X not found",
            # "get X: no such volume" (lower case).
            lowered = stderr.lower()
            if "no such" in lowered or "not found" in lowered:
                return None
            raise ProgonError("docker_error", "docker %s failed" % " ".join(args[:2]),
                              {"command": args[0], "returncode": completed.returncode,
                               "stderr": stderr[-STDERR_LIMIT:]})
        documents = json.loads(completed.stdout or b"[]")
        return documents[0] if documents else None

    def _ids(self, args):
        return [line for line in self.run(args).stdout.decode().split() if line]

    # ---- the daemon -----------------------------------------------------------

    def daemon_info(self, stop=None):
        """The daemon's `GET /info` document (`docker info`): its `ID`, `DockerRootDir` and the rest."""
        completed = self.run(["info", "--format", "{{json .}}"], stop=stop)
        try:
            document = json.loads(completed.stdout)
        except ValueError:
            document = None
        if not isinstance(document, dict):
            raise ProgonError("docker_error", "docker info gave no document", {"command": "info"})
        return document

    # ---- images -------------------------------------------------------------

    def image_inspect(self, ref, stop=None):
        return self._inspect(["image", "inspect", ref], stop=stop)

    def list_images(self, label):
        return self._ids(["image", "ls", "-q", "--no-trunc", "--filter", "label=" + label])

    def image_ids(self, stop=None):
        """List all image IDs without requesting disk or shared-layer accounting."""
        args = ["image", "ls", "--all", "--quiet", "--no-trunc"]
        return set(self.run(args, timeout=3, stop=stop).stdout.decode().split())

    def list_image_tags(self, reference):
        """Tags (`repository:tag`) matching a `reference` filter, e.g. `pg-0123456789ab/*`."""
        output = self.run(["image", "ls", "--filter", "reference=" + reference, "--format",
                           "{{.Repository}}:{{.Tag}}"]).stdout.decode()
        return sorted({line.strip() for line in output.splitlines() if line.strip() and "<none>" not in line})

    def untag_image(self, tag, stop=None):
        """Remove one tag (never forced, never pruning untagged parents, which may be another's): the image goes only
        with its last tag and when nothing uses it."""
        return self.run(["image", "rm", "--no-prune", tag], timeout=120, check=False, stop=stop).returncode == 0

    def pull(self, ref, platform, timeout):
        """`docker pull` with the host's registry credentials; docker_error (with stderr) or docker_unavailable."""
        return self.run(["pull", "--platform", platform, ref], timeout=timeout).stdout

    def build_image(self, tag, dockerfile, labels, timeout, stop=None):
        """`docker build` of a Dockerfile without a context (stdin), no network, the base image as on the host."""
        args = ["build", "--network", "none", "--tag", tag]
        for key, value in sorted(labels.items()):
            args += ["--label", "%s=%s" % (key, value)]
        self.run([*args, "-"], timeout=timeout, input_bytes=dockerfile.encode(), stop=stop)

    def list_dangling_images(self, labels):
        """Ids of the images without a tag that carry every label in `labels`."""
        args = ["image", "ls", "-q", "--no-trunc", "--filter", "dangling=true"]
        for label in labels:
            args += ["--filter", "label=" + label]
        return sorted(set(self._ids(args)))

    def dangling_image_summaries(self, label):
        """One daemon inventory for detached GC, outside the preparation and builder locks."""
        filters = {"dangling": ["true"], "label": [label]}
        return self._image_query("/images/json?" + urllib.parse.urlencode({"filters": json.dumps(filters)}))

    def labelled_image_summaries(self, label, stop):
        filters = {"label": [label]}
        query = urllib.parse.urlencode({"all": "1", "filters": json.dumps(filters)})
        return self._image_query("/images/json?" + query, stop=stop)

    def image_creation_command(self, image_id):
        layers = self._image_query("/images/" + urllib.parse.quote(image_id, safe="") + "/history", missing_ok=True)
        return layers[0].get("CreatedBy") if layers and isinstance(layers[0], dict) else None

    def _image_query(self, path, *, missing_ok=False, stop=None):
        try:
            if stop is None:
                result = DockerClient().json("GET", path)
            else:
                imagestore.check_stop(stop)
                with SocketWatch(stop) as watch:
                    try:
                        result = DockerClient().json("GET", path, opened=watch.attach)
                    finally:
                        if watch.reason:
                            raise imagestore.Stopped(watch.reason)
                        imagestore.check_stop(stop)
        except OSError as exc:
            raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc) from None
        except DockerError as exc:
            if missing_ok and exc.status == 404:
                return []
            raise ProgonError("docker_error", "the daemon refused the image query") from exc
        if not isinstance(result, list):
            raise ProgonError("docker_error", "the daemon returned no image list")
        return result

    def image_disk_usage(self, stop=None):
        """{tag: (image id, unique bytes)} from one disk-usage request. API v1.48 still returns Images with RepoTags,
        Size and SharedSize. An unknown SharedSize counts as none shared. An inventory deadline can interrupt a
        read, but a complete response survives that local deadline. An external stop still takes precedence."""
        path = "/v1.48/system/df"
        try:
            client = DockerClient()
            if stop is None:
                usage = client.json("GET", path)
            else:
                imagestore.check_stop(stop)
                watch = SocketWatch(stop)
                complete = False
                try:
                    with watch:
                        usage = client.json("GET", path, opened=watch.attach)
                        complete = isinstance(usage, dict)
                finally:
                    reason = watch.reason
                    if reason in (None, "inventory_timeout"):
                        reason = stop() or reason
                    if reason and (not complete or reason != "inventory_timeout"):
                        raise imagestore.Stopped(reason)
        except OSError as exc:  # the connection failed or timed out
            raise ProgonError("docker_unavailable", "the daemon cannot be reached: %s" % exc,
                              {"command": "system/df"}) from None
        except DockerError as exc:
            raise ProgonError("docker_error", "the daemon refused its disk usage: %s" % exc,
                              {"command": "system/df"}) from None
        if not isinstance(usage, dict):
            raise ProgonError("docker_error", "the daemon returned no disk usage document", {"command": "system/df"})
        found = {}
        for image in usage.get("Images") or []:
            if isinstance(image, dict) and isinstance(image.get("Id"), str):
                size, shared = image.get("Size") or 0, image.get("SharedSize") or 0
                entry = image["Id"], max(0, int(size) - max(0, int(shared)))
                found.update((tag, entry) for tag in image.get("RepoTags") or [] if isinstance(tag, str))
        return found

    def remove_image(self, image_id, stop=None):
        """`docker image rm --no-prune <id>`, never forced: the daemon refuses while a container uses the image or
        several references name it, and leaves its untagged parents (they may be another's). False when it refuses."""
        return self.run(["image", "rm", "--no-prune", image_id], timeout=120, check=False, stop=stop).returncode == 0

    # ---- containers ---------------------------------------------------------

    def inspect_container(self, ref, timeout=DEFAULT_TIMEOUT):
        return self._inspect(["container", "inspect", ref], timeout=timeout)

    def list_containers(self, label):
        return self._ids(["ps", "-aq", "--no-trunc", "--filter", "label=" + label])

    def container_image_ids(self, stop=None):
        """The image IDs of all containers, including stopped containers."""
        rows = self._image_query("/containers/json?all=1", stop=stop)
        if any(not isinstance(row, dict) or not isinstance(row.get("ImageID"), str) for row in rows):
            raise ProgonError("docker_error", "the daemon's container list has no image IDs")
        return {row["ImageID"] for row in rows}

    def create_container(self, args):
        output = self.run(["create", *args], timeout=60).stdout.decode().strip()
        return output.splitlines()[-1] if output else ""

    def create_run_container(self, args, socket_path=DOCKER_SOCKET, timeout=60):
        """Create the container `args` (`docker create` arguments) describe through the Engine API: POST
        /containers/create on the daemon's socket, at the daemon's own API version as the docker CLI negotiates it.
        The daemon's answer to a refusal is not passed on: it may quote the run's environment."""
        name, body = create_body(args)
        path = "/containers/create?" + urllib.parse.urlencode({"name": name})
        try:
            status, value = DockerClient(socket_path, timeout).call("POST", path, body)
        except DaemonTransportError as exc:
            raise ProgonError("docker_unavailable", "the Docker Engine API at %s cannot be reached: %s"
                              % (socket_path, type(exc.error).__name__),
                              {"command": "create", "socket": str(socket_path)}) from None
        except OSError as exc:  # a timeout
            raise ProgonError("docker_unavailable", "the Docker Engine API did not answer create: %s"
                              % type(exc).__name__, {"command": "create", "timeout_seconds": timeout}) from None
        if status != 201 or not isinstance(value, dict) or not isinstance(value.get("Id"), str) or not value["Id"]:
            raise ProgonError("docker_error", "docker create failed", {"command": "create", "status": status})
        return value["Id"]

    def read_file(self, cid, path, limit=FILE_LIMIT, timeout=60):
        """The regular file `path` of the container `cid` (created or running), through `docker cp`, as an AccountFile
        (its bytes, mode, uid, gid); None when there is no such file, it is not a regular one (a link, a directory),
        or the copy's stream passes `limit` bytes (read no further: the copy is killed) or `timeout` seconds."""
        code, stream = self._bounded_output(["cp", "%s:%s" % (cid, path), "-"], limit + TAR_SLACK, timeout)
        if code != 0 or stream is None:
            return None
        try:
            with tarfile.open(fileobj=io.BytesIO(stream), mode="r:") as archive:
                member = archive.next()
                if member is None or not member.isfile() or member.size > limit:
                    return None
                handle = archive.extractfile(member)
                if handle is None:
                    return None
                return AccountFile(handle.read(), member.mode, member.uid, member.gid)
        except (tarfile.TarError, OSError):
            return None

    def _bounded_output(self, args, limit, timeout):
        """(exit code, stdout) of `docker ARGS`, read as it comes; (None, None) once it passes `limit` bytes or
        `timeout` seconds, the command then killed and reaped. Its stderr is not kept."""
        try:
            process = subprocess.Popen([self.binary, *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                              {"command": args[0]})
        deadline = time.monotonic() + timeout
        chunks, size = [], 0
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        return None, None
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        return None, None
                    chunks.append(chunk)
            try:
                return process.wait(timeout=max(0.1, deadline - time.monotonic())), b"".join(chunks)
            except subprocess.TimeoutExpired:
                return None, None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()

    def write_files(self, cid, directory, files, timeout=60):
        """Write `files` ({name: AccountFile}) into `directory` of the container `cid` (created or running), each a
        regular file with its own mode and owner, through `docker cp` into the container's own layer, its image
        unchanged. Without --archive: docker keeps the tar's owner and mode then, while --archive (docker 29) makes
        every file the container's user's, the runner's, who could then rewrite its own account entries."""
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:") as archive:
            for name, found in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.uid, info.gid = len(found.data), found.mode, found.uid, found.gid
                archive.addfile(info, io.BytesIO(found.data))
        self.run(["cp", "-", "%s:%s" % (cid, directory)], timeout=timeout, input_bytes=buffer.getvalue())

    def start(self, cid):
        self.run(["start", cid], timeout=60)

    def stop(self, cid, seconds=10, socket_path=DOCKER_SOCKET):
        """Stop the container `cid` through the Engine API (POST /containers/{id}/stop): True when this request stopped
        it, False when the daemon found it already stopped (304: it ended before the daemon handled the stop, which
        `docker stop` reports as a success all the same)."""
        path = "/containers/%s/stop?%s" % (urllib.parse.quote(cid, safe=""), urllib.parse.urlencode({"t": seconds}))
        try:
            status, _ = DockerClient(socket_path, seconds + 30).call("POST", path)
        except DaemonTransportError as exc:
            raise ProgonError("docker_unavailable", "the Docker Engine API at %s cannot be reached: %s"
                              % (socket_path, type(exc.error).__name__),
                              {"command": "stop", "socket": str(socket_path)}) from None
        except OSError as exc:  # a timeout
            raise ProgonError("docker_unavailable", "the Docker Engine API did not answer stop: %s"
                              % type(exc).__name__, {"command": "stop", "timeout_seconds": seconds + 30}) from None
        if status == 304:
            return False
        if status != 204:
            raise ProgonError("docker_error", "docker stop failed", {"command": "stop", "status": status})
        return True

    def exec_stream(self, cid, user, command, output, stopped, poll_seconds=0.2):
        """Run `command` in the running container `cid` as `user` (`uid:gid`); its stdout and stderr, merged, go to
        `output(bytes)` as they come. The exit code, or None once `stopped()` says so: `docker exec` is then killed,
        and what it started in the container goes when the container is removed."""
        argv = [self.binary, "exec", "--user", user, cid, *command]
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                              {"command": "exec"})
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    if stopped():
                        return None
                    if not selector.select(poll_seconds):
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output(chunk)
            while True:
                try:
                    return process.wait(timeout=poll_seconds)
                except subprocess.TimeoutExpired:
                    if stopped():
                        return None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()

    def remove_container(self, cid):
        completed = self.run(["rm", "-f", "-v", cid], timeout=60, check=False)
        if completed.returncode != 0 and self.inspect_container(cid) is not None:
            raise ProgonError("docker_error", "docker rm failed",
                              {"command": "rm", "stderr": completed.stderr.decode(errors="replace")[-STDERR_LIMIT:]})

    def wait(self, cid, seconds):
        """Exit code once the container stops, or None if it still runs after `seconds`."""
        if seconds > 0:
            argv = [self.binary, "wait", cid]
            try:
                completed = subprocess.run(argv, capture_output=True, timeout=seconds)
            except subprocess.TimeoutExpired:
                return None
            except OSError as exc:
                raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                                  {"command": "wait"})
            if completed.returncode == 0:
                text = completed.stdout.decode().strip()
                if text.lstrip("-").isdigit():
                    return int(text)
        info = self.inspect_container(cid)
        if info is None:
            raise ProgonError("not_started", "the run container no longer exists", {"container_id": cid})
        state = info.get("State") or {}
        if state.get("Running") or state.get("Status") in ("created", "running", "paused", "restarting"):
            return None
        return state.get("ExitCode")

    def logs(self, cid, max_bytes, tail_lines=None, timeout=120):
        """Merged stdout+stderr of a container: (last `max_bytes` bytes, total bytes seen)."""
        argv = [self.binary, "logs"]
        if tail_lines is not None:
            argv += ["--tail", str(tail_lines)]
        argv.append(cid)
        try:
            process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except OSError as exc:
            raise ProgonError("docker_unavailable", "docker cannot be executed: %s" % exc.strerror,
                              {"command": "logs"})
        chunks = collections.deque()
        kept = 0
        total = 0
        deadline = time.monotonic() + timeout
        try:
            while True:
                if time.monotonic() > deadline:
                    raise ProgonError("docker_unavailable", "docker logs timed out", {"command": "logs"})
                chunk = process.stdout.read1(65536)
                if not chunk:
                    break
                total += len(chunk)
                chunks.append(chunk)
                kept += len(chunk)
                while chunks and kept - len(chunks[0]) >= max_bytes:
                    kept -= len(chunks.popleft())
        finally:
            process.stdout.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        data = b"".join(chunks)
        return data[-max_bytes:] if max_bytes > 0 else b"", total

    def labelled_grants(self, key):
        """Grant ids (values of label `key`) that some container, network or volume carries."""
        found = set()
        for args in (["ps", "-a", "--filter", "label=" + key, "--format", '{{.Label "%s"}}' % key],
                     ["network", "ls", "--filter", "label=" + key, "--format", '{{.Label "%s"}}' % key],
                     ["volume", "ls", "--filter", "label=" + key, "--format", '{{.Label "%s"}}' % key]):
            found.update(line.strip() for line in self.run(args).stdout.decode().splitlines() if line.strip())
        return found

    # ---- networks and volumes -------------------------------------------------

    def list_networks(self, label):
        return self._ids(["network", "ls", "-q", "--no-trunc", "--filter", "label=" + label])

    def inspect_network(self, ref):
        return self._inspect(["network", "inspect", ref])

    def create_network(self, name, labels, ipv6=False):
        args = ["network", "create", *(["--ipv6"] if ipv6 else [])]
        for key, value in labels.items():
            args += ["--label", "%s=%s" % (key, value)]
        args.append(name)
        return self.run(args).stdout.decode().strip()

    def remove_network(self, ref):
        completed = self.run(["network", "rm", ref], check=False)
        if completed.returncode != 0 and self.inspect_network(ref) is not None:
            raise ProgonError("docker_error", "docker network rm failed",
                              {"command": "network", "stderr": completed.stderr.decode(errors="replace")[-STDERR_LIMIT:]})

    def list_volumes(self, label):
        return self._ids(["volume", "ls", "-q", "--filter", "label=" + label])

    def inspect_volume(self, ref):
        return self._inspect(["volume", "inspect", ref])

    def create_volume(self, name, labels):
        args = ["volume", "create"]
        for key, value in labels.items():
            args += ["--label", "%s=%s" % (key, value)]
        args.append(name)
        return self.run(args).stdout.decode().strip()

    def remove_volume(self, ref):
        completed = self.run(["volume", "rm", "-f", ref], check=False)
        if completed.returncode != 0 and self.inspect_volume(ref) is not None:
            raise ProgonError("docker_error", "docker volume rm failed",
                              {"command": "volume", "stderr": completed.stderr.decode(errors="replace")[-STDERR_LIMIT:]})


# ---- the Engine API request of `docker create` arguments ---------------------------------------------------------

def _cancellable_run(argv, input_bytes, timeout, stop):
    imagestore.check_stop(stop)
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL if input_bytes is None else subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            while True:
                imagestore.check_stop(stop)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    output, error = process.communicate(input=input_bytes, timeout=min(0.2, left))
                    return subprocess.CompletedProcess(argv, process.returncode, output, error)
                except subprocess.TimeoutExpired:
                    input_bytes = None  # communicate resumes the same input after a timeout
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def _mount(value):
    """`type=bind|volume,src=S,dst=D[,readonly]` → an API mount (a volume's `src` is its name)."""
    fields = {}
    readonly = False
    for part in value.split(","):
        key, has_value, item = part.partition("=")
        if key == "readonly" and not has_value:
            readonly = True
        elif key in ("type", "src", "dst") and has_value:
            fields[key] = item
        else:
            raise ProgonError("internal_error", "unsupported mount option %r" % key)
    if fields.get("type") not in ("bind", "volume") or not fields.get("src") or not fields.get("dst"):
        raise ProgonError("internal_error", "a mount needs type=bind or type=volume, src and dst")
    return {"Type": fields["type"], "Source": fields["src"], "Target": fields["dst"], "ReadOnly": readonly}


def _nano_cpus(value):
    """`--cpus` as the docker CLI reads it (opts.ParseCPUs): an exact rational number of CPUs whose nanoCPUs are a
    whole number; a value more precise than that is refused, not rounded."""
    try:
        nano = fractions.Fraction(value) * 1_000_000_000
    except (ValueError, ZeroDivisionError):
        raise ProgonError("internal_error", "--cpus %r is not a number" % value) from None
    if nano.denominator != 1:
        raise ProgonError("internal_error", "--cpus %r is too precise" % value)
    return int(nano)


def _ulimit(value):
    """`name=soft:hard` → an API ulimit."""
    name, _, limits = value.partition("=")
    soft, _, hard = limits.partition(":")
    return {"Name": name, "Soft": int(soft), "Hard": int(hard or soft)}


VALUELESS_OPTIONS = ("--no-healthcheck",)  # `docker create` options without a value: the image's HEALTHCHECK off
CLI_EMPTY_LISTS = ("BlkioDeviceReadBps", "BlkioDeviceReadIOps", "BlkioDeviceWriteBps", "BlkioDeviceWriteIOps",
                   "BlkioWeightDevice", "Devices", "DnsOptions", "DnsSearch")


def create_body(args):
    """(name, body) of POST /containers/create for `docker create` arguments, as the docker CLI sends them: the
    options the server uses (anything else is refused, never dropped), then the image, then the command."""
    # what `docker create` sends without options of its own: attached output (the daemon's log of the container does
    # not depend on it), and empty lists the daemon would otherwise keep as null
    config = {"Labels": {}, "Env": [], "AttachStdout": True, "AttachStderr": True}
    host = {key: [] for key in CLI_EMPTY_LISTS}
    name = None
    alias = []
    index = 0
    while index < len(args) and args[index].startswith("--"):
        if args[index] in VALUELESS_OPTIONS:
            if args[index] == "--no-healthcheck":
                config["Healthcheck"] = {"Test": ["NONE"]}
            index += 1
            continue
        if index + 1 >= len(args):
            raise ProgonError("internal_error", "create option %s has no value" % args[index])
        flag, value = args[index], args[index + 1]
        index += 2
        if flag == "--name":
            name = value
        elif flag == "--label":
            key, _, label = value.partition("=")
            config["Labels"][key] = label
        elif flag == "--env":
            config["Env"].append(value)
        elif flag == "--user":
            config["User"] = value
        elif flag == "--workdir":
            config["WorkingDir"] = value
        elif flag == "--cpus":
            host["NanoCpus"] = _nano_cpus(value)
        elif flag == "--memory":
            host["Memory"] = int(value)
        elif flag == "--memory-swap":
            host["MemorySwap"] = int(value)
        elif flag == "--pids-limit":
            host["PidsLimit"] = int(value)
        elif flag == "--ulimit":
            host.setdefault("Ulimits", []).append(_ulimit(value))
        elif flag == "--cap-drop":
            host.setdefault("CapDrop", []).append(value)
        elif flag == "--security-opt":
            host.setdefault("SecurityOpt", []).append(value)
        elif flag == "--group-add":
            host.setdefault("GroupAdd", []).append(value)
        elif flag == "--network":
            host["NetworkMode"] = value
        elif flag == "--network-alias":
            alias.append(value)
        elif flag == "--restart":
            if value != "no":
                raise ProgonError("internal_error", "unsupported restart policy %r" % value)
            host["RestartPolicy"] = {"Name": "no", "MaximumRetryCount": 0}
        elif flag == "--mount":
            host.setdefault("Mounts", []).append(_mount(value))
        elif flag == "--stop-signal":
            config["StopSignal"] = value
        elif flag == "--entrypoint":
            if value != "":
                raise ProgonError("internal_error", "only an empty entrypoint is supported")
            config["Entrypoint"] = []  # the image's ENTRYPOINT is not run (an empty list, not null: null keeps it)
        else:
            raise ProgonError("internal_error", "unsupported create option %s" % flag)
    if name is None or index >= len(args):
        raise ProgonError("internal_error", "create needs --name and an image")
    config.update(Image=args[index], Cmd=list(args[index + 1:]))
    body = dict(config, HostConfig=host)
    if alias:
        body["NetworkingConfig"] = {"EndpointsConfig": {host.get("NetworkMode", "default"): {"Aliases": alias}}}
    return name, body
