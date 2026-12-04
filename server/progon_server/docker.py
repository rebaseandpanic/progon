"""Thin wrapper around the docker CLI: every call has a timeout and a stable error code.

Docker stderr is reported only for commands that carry no caller-supplied data
(`create` arguments hold the runner's environment, which may contain secrets).
"""

import collections
import json
import subprocess
import time

from .errors import ProgonError

DEFAULT_TIMEOUT = 30
STDERR_LIMIT = 400
QUIET_STDERR = {"create", "run"}


class Docker:
    def __init__(self, binary="docker"):
        self.binary = binary

    # ---- primitive ----------------------------------------------------------

    def run(self, args, timeout=DEFAULT_TIMEOUT, check=True, input_bytes=None):
        argv = [self.binary, *args]
        try:
            completed = subprocess.run(argv, input=input_bytes, capture_output=True, timeout=timeout)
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

    def _inspect(self, args, timeout=DEFAULT_TIMEOUT):
        completed = self.run(args, timeout=timeout, check=False)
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

    # ---- images -------------------------------------------------------------

    def image_inspect(self, ref):
        return self._inspect(["image", "inspect", ref])

    def list_images(self, label):
        return self._ids(["image", "ls", "-q", "--no-trunc", "--filter", "label=" + label])

    def list_image_tags(self, reference):
        """Tags (`repository:tag`) matching a `reference` filter, e.g. `pg-0123456789ab/*`."""
        output = self.run(["image", "ls", "--filter", "reference=" + reference, "--format",
                           "{{.Repository}}:{{.Tag}}"]).stdout.decode()
        return sorted({line.strip() for line in output.splitlines() if line.strip() and "<none>" not in line})

    def untag_image(self, tag):
        """Remove one tag (never forced, never pruning untagged parents, which may be another's): the image goes only
        with its last tag and when nothing uses it."""
        return self.run(["image", "rm", "--no-prune", tag], timeout=120, check=False).returncode == 0

    def pull(self, ref, platform, timeout):
        """`docker pull` with the host's registry credentials; docker_error (with stderr) or docker_unavailable."""
        self.run(["pull", "--platform", platform, ref], timeout=timeout)

    def build_image(self, tag, dockerfile, labels, timeout):
        """`docker build` of a Dockerfile without a context (stdin), no network, the base image as on the host."""
        args = ["build", "--network", "none", "--tag", tag]
        for key, value in sorted(labels.items()):
            args += ["--label", "%s=%s" % (key, value)]
        self.run([*args, "-"], timeout=timeout, input_bytes=dockerfile.encode())

    def list_dangling_images(self, labels):
        """Ids of the images without a tag that carry every label in `labels`."""
        args = ["image", "ls", "-q", "--no-trunc", "--filter", "dangling=true"]
        for label in labels:
            args += ["--filter", "label=" + label]
        return sorted(set(self._ids(args)))

    def remove_image(self, image_id):
        """`docker image rm --no-prune <id>`, never forced: the daemon refuses while a container uses the image or
        several references name it, and leaves its untagged parents (they may be another's). False when it refuses."""
        return self.run(["image", "rm", "--no-prune", image_id], timeout=120, check=False).returncode == 0

    # ---- containers ---------------------------------------------------------

    def inspect_container(self, ref, timeout=DEFAULT_TIMEOUT):
        return self._inspect(["container", "inspect", ref], timeout=timeout)

    def list_containers(self, label):
        return self._ids(["ps", "-aq", "--no-trunc", "--filter", "label=" + label])

    def create_container(self, args):
        output = self.run(["create", *args], timeout=60).stdout.decode().strip()
        return output.splitlines()[-1] if output else ""

    def start(self, cid):
        self.run(["start", cid], timeout=60)

    def stop(self, cid, seconds=10):
        self.run(["stop", "--time", str(seconds), cid], timeout=seconds + 30)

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

    def create_network(self, name, labels):
        args = ["network", "create"]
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
