"""Per-grant Docker broker: start, cleanup and the run-container wiring.

`start` launches `python3 <root>/bin/progon-server.pyz broker-serve --root <root> --grant <gid>`
in its own session; the process serves `<root>/proxies/<gid>/docker.sock` (serve.py). The
mapped-port relay and the symbolic host gateway run inside that process when the runner
spec asks for them, so stopping the broker stops them too.

The core mounts the socket at /var/run/docker.sock and the tools directory (a `docker` shim,
the real CLI, the compose plugin and the build transport) first on the run container's PATH.
"""

import os
import pkgutil
import shutil
import signal
import stat
import sys
import time
from pathlib import Path

from progon_server import store
from progon_server.broker.context import (
    Grant,
    atomic_write_json,
    check_grant_id,
    features_file,
    process_file,
    process_start_ticks,
    proxy_dir,
    socket_path,
    tools_dir,
)
from progon_server.broker.errors import EXIT_INFRASTRUCTURE, EXIT_OWNERSHIP, EXIT_USAGE, BrokerError

READY_SECONDS = 10
STOP_SECONDS = 5
COMPOSE_PLUGIN_DIRS = (
    "~/.docker/cli-plugins",
    "/usr/local/lib/docker/cli-plugins",
    "/usr/local/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",
    "/usr/libexec/docker/cli-plugins",
)
# The core puts the tools directory first on the run container's PATH. Builds go through the
# broker as classic API builds: with the image's python3 the transport tars the context and POSTs
# /build; without it the real CLI does the same with the classic builder (DOCKER_BUILDKIT=0).
# `docker compose` runs the copied plugin standalone, the rest is the real CLI. The real CLI is the
# host's, installed as `docker-cli/docker`: a program is named after its file (comm, the first word of
# its cmdline), so the CLI's processes are named `docker` like the CLI the user called. When it cannot
# run in the image (a glibc build in a musl image), the image's own `docker` further on PATH is used,
# and without one the shim says why.
# With the grant's BuildKit daemon (runner spec `buildkit`), `docker buildx ...` runs the host's buildx plugin
# standalone (`docker-buildx`, a static build) against it: PROGON_BUILDKIT_HOST is its address, BUILDX_BUILDER and
# BUILDX_CONFIG name the remote-driver builder, created on first use. A buildx that cannot run in the image gives
# way to the image's own `docker buildx`. `docker build` stays a classic build either way. `--resource` (per-step
# limits, buildx 0.38) is refused: the rootless daemon has no cgroup per RUN step and would silently not apply it.
SHIM = """#!/bin/sh
tools=$(dirname "$0")
if [ "${1:-}" = buildx ] && [ -n "${PROGON_BUILDKIT_HOST:-}" ] && [ -f "$tools/docker-buildx" ]; then
  shift
  for arg in "$@"; do
    case "$arg" in
      --resource|--resource=*)
        echo "docker buildx: --resource is refused: the rootless BuildKit daemon of the request has no cgroup per RUN" \
          "step, so it would not apply it; every RUN step runs within the daemon's buildkit_cpu / buildkit_memory_mib" >&2
        exit 2 ;;
    esac
  done
  bx=
  if "$tools/docker-buildx" version >/dev/null 2>&1; then
    bx="$tools/docker-buildx"
  else
    saved_ifs=$IFS
    IFS=:
    for dir in $PATH; do
      if [ "$dir" != "$tools" ] && [ -n "$dir" ] && [ -x "$dir/docker" ] && [ ! -d "$dir/docker" ] \\
          && "$dir/docker" buildx version >/dev/null 2>&1; then
        bx="$dir/docker buildx"
        break
      fi
    done
    IFS=$saved_ifs
    if [ -z "$bx" ]; then
      echo "docker buildx: the VM's buildx cannot run in this image and the image has no docker buildx of its own" >&2
      exit 127
    fi
  fi
  if ! $bx inspect "$BUILDX_BUILDER" >/dev/null 2>&1; then
    $bx create --name "$BUILDX_BUILDER" --driver remote "$PROGON_BUILDKIT_HOST" >/dev/null 2>&1 || \\
      $bx inspect "$BUILDX_BUILDER" >/dev/null 2>&1 || {
        echo "docker buildx: the builder $BUILDX_BUILDER for $PROGON_BUILDKIT_HOST cannot be created" >&2
        exit 1
      }
  fi
  exec $bx "$@"
fi
case "$1" in
  build|buildx)
    if [ "$1" = build ] || [ "${2:-}" = build ]; then
      if command -v python3 >/dev/null 2>&1; then exec python3 "$tools/docker-transport.py" "$@"; fi
      if [ "$1" = buildx ]; then shift; fi
      export DOCKER_BUILDKIT=0
    fi ;;
  compose) shift; DOCKER_BUILDKIT="${DOCKER_BUILDKIT:-0}" exec "$tools/docker-compose" "$@" ;;
esac
real="$tools/docker-cli/docker"
if ! "$real" --version >/dev/null 2>&1; then
  real=
  saved_ifs=$IFS
  IFS=:
  for dir in $PATH; do
    if [ "$dir" != "$tools" ] && [ -n "$dir" ] && [ -x "$dir/docker" ] && [ ! -d "$dir/docker" ]; then
      real="$dir/docker"
      break
    fi
  done
  IFS=$saved_ifs
  if [ -z "$real" ]; then
    echo "docker: the VM's Docker CLI cannot run in this image (it is built for another C library, e.g. glibc on" \\
      "Alpine) and the image has no docker CLI of its own; use a glibc-based image or one with a docker CLI" >&2
    exit 127
  fi
fi
exec "$real" "$@"
"""

# The end-of-run fence calls (close, wait, verified, status) need the image's python3, like the build transport.
QUIESCE_SHIM = """#!/bin/sh
tools=$(dirname "$0")
if ! command -v python3 >/dev/null 2>&1; then
  echo "progon-quiesce: python3 is required in the run image" >&2
  exit 1
fi
exec python3 "$tools/docker-transport.py" quiesce "$@"
"""

__all__ = ["BrokerError", "start", "cleanup", "is_running"]


def _features(spec):
    if not isinstance(spec, dict):
        raise BrokerError("invalid_spec", "Runner spec must be an object", EXIT_USAGE)
    values = {}
    for key in ("broker", "gateway", "relay"):
        value = spec.get(key, False)
        if not isinstance(value, bool):
            raise BrokerError("invalid_spec", f"{key} must be true or false", EXIT_USAGE, details={"field": key})
        values[key] = value
    if not values["broker"]:
        raise BrokerError("invalid_spec", "The broker starts only for a spec with broker: true", EXIT_USAGE,
                          details={"field": "broker"})
    if (values["gateway"] or values["relay"]) and spec.get("network") != "grant":
        raise BrokerError("invalid_spec", "gateway and relay need network: grant", EXIT_USAGE,
                          details={"field": "network"})
    image = spec.get("image")
    return {"gateway": values["gateway"], "relay": values["relay"], "buildkit": bool(spec.get("buildkit")),
            "runner_image": image if isinstance(image, str) else None}


def _own_directory(path, mode, required):
    """Create a broker directory or check an existing one without changing its permissions."""
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        made = False
    else:
        made = True
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise BrokerError("unsafe_path", f"{path.name} is not a directory owned by the server", EXIT_OWNERSHIP)
    if made:
        store.set_new_directory_mode(path, mode)
    elif info.st_mode & required != required or info.st_mode & 0o022:
        raise BrokerError("unsafe_path", f"{path.name} has unsuitable permissions for the broker", EXIT_OWNERSHIP)
    return path


def _grant_directory(path, mode, required):
    """Under the grant lock, publish only a directory whose mode has been set. A stopped start may leave
    the staging directory behind. Its next start can finish setting its mode and publish it."""
    try:
        path.lstat()
    except FileNotFoundError:
        staging = _own_directory(path.with_name("." + path.name + ".mkdir"), 0o700, required=0)
        store.set_new_directory_mode(staging, mode)
        staging.rename(path)
        return path
    return _own_directory(path, mode, required)


def _install(source_bytes_or_path, target):
    temporary = target.with_name("." + target.name + ".install")
    if isinstance(source_bytes_or_path, bytes):
        temporary.write_bytes(source_bytes_or_path)
    else:
        with open(source_bytes_or_path, "rb") as source, open(temporary, "wb") as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
    os.chmod(temporary, 0o755)
    os.replace(temporary, target)


def _find_plugin(name):
    for directory in COMPOSE_PLUGIN_DIRS:
        candidate = Path(directory).expanduser() / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


# The build transport's source, read with this module (cli.preload imports it at start): a pyz renamed over the
# running one later must not be read at the old offsets.
TRANSPORT = pkgutil.get_data(__name__, "transport.py")


def _install_tools(tools, host_tools, buildkit=False):
    if host_tools is None:
        docker_cli, compose, buildx = shutil.which("docker"), _find_plugin("docker-compose"), _find_plugin("docker-buildx")
    else:
        docker_cli, compose, buildx = host_tools.get("docker"), host_tools.get("compose"), host_tools.get("buildx")
    if not docker_cli or not compose:
        raise BrokerError("broker_unavailable", "The host Docker CLI and compose plugin are required",
                          EXIT_INFRASTRUCTURE, details={"docker_cli": bool(docker_cli), "compose": bool(compose)})
    if buildkit and not buildx:
        raise BrokerError("broker_unavailable", "The host buildx plugin is required for buildkit", EXIT_INFRASTRUCTURE,
                          details={"buildx": False})
    cli_dir = _grant_directory(tools / "docker-cli", 0o755, required=0o711)
    copies = [(docker_cli, cli_dir / "docker"), (compose, tools / "docker-compose")]
    if buildkit:
        copies.append((buildx, tools / "docker-buildx"))
    elif (tools / "docker-buildx").exists():
        (tools / "docker-buildx").unlink()
    for source, target in copies:
        resolved = Path(source).resolve()
        if not resolved.is_file():
            raise BrokerError("broker_unavailable", f"{target.name} source is not a regular file",
                              EXIT_INFRASTRUCTURE)
        _install(str(resolved), target)
    if TRANSPORT is None:
        raise BrokerError("broker_unavailable", "The build transport is missing from the server", EXIT_INFRASTRUCTURE)
    _install(TRANSPORT, tools / "docker-transport.py")
    _install(SHIM.encode(), tools / "docker")
    _install(QUIESCE_SHIM.encode(), tools / "progon-quiesce")


def _read_process(root, gid):
    import json

    try:
        value = json.loads(process_file(root, gid).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _live(record, root, gid):
    """Same process as recorded: pid alive, same /proc start ticks, and a broker-serve cmdline for this grant."""
    pid = record.get("pid") if record else None
    ticks = process_start_ticks(pid)
    if ticks is None or ticks != record.get("start_ticks"):
        return False
    try:
        arguments = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    return b"broker-serve" in arguments and gid.encode() in arguments and str(root).encode() in arguments


def is_running(root, gid):
    root = Path(root).resolve()
    return _live(_read_process(root, check_grant_id(gid)), root, gid)


def start(root, grant, spec, *, entry=None, docker_socket=None, host_tools=None, ready_seconds=READY_SECONDS):
    """Start the grant's broker (idempotent). Returns {"socket", "tools_dir"} as host paths.

    `entry` replaces `[python3, <root>/bin/progon-server.pyz]` (tests); `docker_socket` and
    `host_tools` ({"docker", "compose", "buildx"} paths) replace host defaults (tests).
    """
    root = Path(root).resolve()
    grant = Grant.from_record(grant)
    with store.grant_lock(root, grant.gid):
        return _start(root, grant, spec, entry, docker_socket, host_tools, ready_seconds)


def _start(root, grant, spec, entry, docker_socket, host_tools, ready_seconds):
    gid = grant.gid
    features = _features(spec)
    result = {"socket": str(socket_path(root, gid)), "tools_dir": str(tools_dir(root, gid))}
    _own_directory(root / "proxies", 0o711, required=0o700)
    directory = _grant_directory(proxy_dir(root, gid), 0o711, required=0o700)
    tools = _grant_directory(tools_dir(root, gid), 0o755, required=0o711)
    record = _read_process(root, gid)
    if record and _live(record, root, gid) and socket_path(root, gid).is_socket():
        return result
    if record and _live(record, root, gid):
        _stop(record, root, gid)  # alive but without its socket: replace it
    _install_tools(tools, host_tools, features["buildkit"])
    atomic_write_json(features_file(root, gid), features, mode=0o644)
    sock = socket_path(root, gid)
    if sock.is_socket():
        sock.unlink()
    command = list(entry or [sys.executable, str(root / "bin" / "progon-server.pyz")])
    command += ["broker-serve", "--root", str(root), "--grant", gid]
    if docker_socket:
        command += ["--docker-socket", str(docker_socket)]
    pid = _spawn_detached(command, directory)
    atomic_write_json(process_file(root, gid), {"pid": pid, "start_ticks": process_start_ticks(pid),
                                                "command": command})
    deadline = time.monotonic() + ready_seconds
    while time.monotonic() < deadline:
        if sock.is_socket():
            return result
        exit_code = _exit_code(pid)
        if exit_code is not None:
            raise BrokerError("broker_unavailable", "The broker exited during start-up", EXIT_INFRASTRUCTURE,
                              details={"exit_code": exit_code})
        time.sleep(0.05)
    _signal_group(pid, signal.SIGKILL)
    raise BrokerError("broker_unavailable", "The broker did not open its socket in time", EXIT_INFRASTRUCTURE,
                      details={"waited_seconds": ready_seconds})


def _spawn_detached(command, directory):
    """Start the broker in a new session with stdio on /dev/null; the caller does not keep a handle on it."""
    executable = shutil.which(command[0]) or command[0]
    actions = [(os.POSIX_SPAWN_OPEN, fd, os.devnull, os.O_RDWR, 0) for fd in (0, 1, 2)]
    previous = os.getcwd()
    os.chdir(directory)  # posix_spawn has no cwd argument before Python 3.13
    try:
        return os.posix_spawn(executable, command, os.environ, file_actions=actions, setsid=True)
    finally:
        os.chdir(previous)


def _is_child(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]) == os.getpid()
    except (OSError, IndexError, ValueError):
        return False


def _exit_code(pid):
    """The exit code of our own child once it has exited, else None (reaps it)."""
    try:
        waited, status = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        return -1
    if waited == 0:
        return None
    return os.waitstatus_to_exitcode(status)


def _signal_group(pid, signum):
    """The broker leads its own session; its pull children share its process group."""
    try:
        if os.getpgid(pid) == pid:
            os.killpg(pid, signum)
        else:
            os.kill(pid, signum)
    except ProcessLookupError:
        pass


def _stop(record, root, gid):
    if not _live(record, root, gid):
        return
    for signum in (signal.SIGTERM, signal.SIGKILL):
        _signal_group(record["pid"], signum)
        deadline = time.monotonic() + STOP_SECONDS
        while time.monotonic() < deadline and _live(record, root, gid):
            if _is_child(record["pid"]):
                _exit_code(record["pid"])  # reap our own child, so it does not linger as a zombie
            time.sleep(0.05)
        if not _live(record, root, gid):
            return
    if _live(record, root, gid):
        raise BrokerError("broker_stop_failed", "The broker process did not stop", EXIT_INFRASTRUCTURE,
                          details={"pid": record["pid"]})


def cleanup(root, grant):
    """Stop the broker (and with it the relay and gateway) and remove the grant's proxy directory. Idempotent."""
    root = Path(root).resolve()
    gid = check_grant_id(grant["grant_id"] if isinstance(grant, dict) else grant.gid)
    _stop(_read_process(root, gid), root, gid)
    directory = proxy_dir(root, gid)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        directory.unlink()
        return
    if info.st_uid != os.getuid():
        raise BrokerError("unsafe_path", "Proxy directory is not owned by the server", EXIT_OWNERSHIP)
    shutil.rmtree(directory)
