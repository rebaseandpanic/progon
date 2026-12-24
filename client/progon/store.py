"""Local run directories.

Each run lives in `<home>/runs/<run-id>/`:
  plan.json      what the supervisor executes (no secrets); a mutation run's `context` (client/docs/model.md)
  snapshot-files.json  a mutation run's snapshot: which source put each entry there (client/docs/model.md)
  state.json     prepared / starting / running / finished, pid and its start time, exit code, timestamps
  state.lock     serializes the writers of state.json (the starting client and the supervisor)
  progress.log   progress lines of a background run
  summary.txt    the printed summary
  report.json    the normalized model (progon.model)
  server/        calls.log (one line per progon-server call), live-errors.txt, diagnostics.json
  results/       the run's results/ as downloaded from the server (raw reports and logs, runner.log)
  src/           the source snapshot; removed when the run ends

A split run (progon.group) is a group in `<home>/groups/<group-id>/group.json`
whose parts are runs named `<group-id>-p<n>`.

progon.retention removes the raw files of old runs, and old runs and groups whole.
"""

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .errors import UsageError


# How many fresh ids a new run or group directory may draw while each one drawn is taken. Ids of one second differ
# only by a 16-bit token, so a taken one is rare and a second draw is almost always free.
NEW_ID_ATTEMPTS = 32


def new_run_id(project, kind):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return "%s-%s-%s-%s" % (project, kind, stamp, secrets.token_hex(2))


def create_new_dir(parent, other, project, kind):
    """Create a directory under `parent` named by a fresh run id that names nothing under `other` either: (id, path).

    Runs (runs/) and split groups (groups/) share one space of ids (`store.resolve` takes an id for either), so each
    claims its id in its own directory and gives it up when the other directory has it: `parent` is runs/ and `other`
    groups/ for a run, the reverse for a group. The directory's creation claims the id; the other directory is looked
    at after it, so of two that drew the same id at once at least one sees the other's and draws again (each looks
    only once its own exists). An id taken either way is replaced by another drawn; FileExistsError only once
    NEW_ID_ATTEMPTS ids in a row were all taken.
    """
    parent, other = Path(parent), Path(other)
    parent.mkdir(parents=True, exist_ok=True)
    taken = []
    for _ in range(NEW_ID_ATTEMPTS):
        run_id = new_run_id(project, kind)
        path = parent / run_id
        try:
            path.mkdir()
        except FileExistsError:
            taken.append(run_id)
            continue
        if os.path.lexists(other / run_id):
            path.rmdir()  # still empty: nothing but this call knows it
            taken.append(run_id)
            continue
        return run_id, path
    raise FileExistsError("no free run id under %s and %s: %d drawn in a row were taken, the last %s"
                          % (parent, other, len(taken), taken[-1]))


def create_new_run_dir(runs_dir, groups_dir, project, kind):
    """A new run's directory under a fresh id (create_new_dir), private to its owner: (id, path)."""
    run_id, path = create_new_dir(runs_dir, groups_dir, project, kind)
    os.chmod(path, 0o700)
    return run_id, path


def create_run_dir(runs_dir, run_id):
    """The directory of a run whose id is given (a part of a split run); an existing one is an error."""
    path = Path(runs_dir) / run_id
    path.mkdir(parents=True, exist_ok=False)
    os.chmod(path, 0o700)
    return path


@contextlib.contextmanager
def atomic_file(path):
    """A temporary file next to `path`, unique to this writer, that replaces `path` when the block succeeds.

    Several processes may replace the same file at once: each writes its own temporary file, so one writer
    never moves or truncates another's. The temporary file is removed when the block fails.
    """
    path = Path(path)
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
    os.close(handle)
    try:
        yield Path(tmp)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json(path, data):
    with atomic_file(path) as tmp:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=1, sort_keys=True)
            handle.write("\n")


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def read_live(path):
    """A run's live state at `path` for a reader: {} when there is none, or it cannot be read just now (removed as
    the run ends, or written in place over itself on a full disk)."""
    try:
        state = read_json(path)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


# The order a run's status moves in; a status never goes back.
STATUSES = ("prepared", "starting", "running", "finished")
# Older plans have no launcher identity. Allow time for their supervisor to publish its state.
START_GRACE_SECONDS = 60


@contextlib.contextmanager
def _state_lock(run_dir):
    """Holds the run's state lock: the client that starts a background run and its supervisor both write state."""
    handle = os.open(Path(run_dir) / "state.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def update_state(run_dir, **fields):
    """Merge `fields` into state.json; concurrent updates of one run are applied one after another."""
    with _state_lock(run_dir):
        state = read_state(run_dir)
        state.update(fields)
        write_json(Path(run_dir) / "state.json", state)
        return state


def advance_state(run_dir, status, **fields):
    """Set `status` and `fields` only if the run's status is earlier than `status` (STATUSES); returns whether it did.

    The client marks a background run `starting` after the supervisor is spawned, and the supervisor may have
    written `running` or even `finished` by then: those must stay.
    """
    with _state_lock(run_dir):
        state = read_state(run_dir)
        current = state.get("status")
        if current in STATUSES and STATUSES.index(current) >= STATUSES.index(status):
            return False
        state.update(fields, status=status)
        write_json(Path(run_dir) / "state.json", state)
        return True


def read_state(run_dir):
    """The run's state, {} when it has none (yet, or no longer: the run cache's cleanup may remove the run meanwhile)."""
    try:
        return read_json(Path(run_dir) / "state.json")
    except (FileNotFoundError, NotADirectoryError):
        return {}


def fail_launch(run_dir, reason):
    """Record why a supervisor was never spawned. On a full disk readers can infer this from the plan."""
    with contextlib.suppress(OSError):
        update_state(run_dir, launch_failure=reason)


def abandoned_start(run_dir, state):
    """The reason a published run that never started has ended, or None while it can still start."""
    if state.get("status") not in (None, "prepared"):
        return None
    if state.get("launch_failure"):
        return state["launch_failure"]
    path = Path(run_dir) / "plan.json"
    try:
        if time.time() - path.stat().st_mtime < START_GRACE_SECONDS:
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    launcher = read_live(path).get("launcher")
    if isinstance(launcher, dict) and launcher.get("identity") \
            and process_alive(launcher.get("pid"), launcher["identity"]):
        return None
    if read_state(run_dir) == state:  # starting/running may have been published while the plan was read
        return "the supervisor never started"
    return None


def resolve_run(runs_dir, ref):
    """`last`, a full run id, or a unique prefix of one."""
    runs_dir = Path(runs_dir)
    if not runs_dir.is_dir():
        raise UsageError("no runs yet in %s" % runs_dir)
    dated = []
    for path in runs_dir.iterdir():
        try:
            dated.append(((path / "plan.json").stat().st_mtime, path))
        except (FileNotFoundError, NotADirectoryError):
            continue  # not a run, or one the run cache's cleanup removed meanwhile
    runs = [path for _, path in sorted(dated)]
    if ref == "last":
        if not runs:
            raise UsageError("no runs yet in %s" % runs_dir)
        return runs[-1]
    exact = runs_dir / ref
    if exact in runs:
        return exact
    matches = [p for p in runs if p.name.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise UsageError("no run matches %r" % ref)
    raise UsageError("%r matches %d runs; give more of the id" % (ref, len(matches)))


def previous_run(runs_dir, run_dir, predicate):
    """The newest finished run older than `run_dir` whose plan satisfies `predicate(plan)`, or None. A candidate
    whose plan cannot be read (gone, not JSON, not an object) is not one: the others keep their order."""
    runs_dir = Path(runs_dir)
    current = (Path(run_dir) / "plan.json").stat().st_mtime
    candidates = []
    for path in runs_dir.iterdir():
        plan_path = path / "plan.json"
        if path == Path(run_dir) or not (path / "report.json").is_file():
            continue
        try:
            when = plan_path.stat().st_mtime
            plan = read_json(plan_path) if when < current else None
        except (OSError, ValueError):
            continue
        if isinstance(plan, dict) and predicate(plan):
            candidates.append((when, path))
    return max(candidates)[1] if candidates else None


def resolve(runs_dir, groups_dir, ref):
    """("run", directory) or ("group", directory) for `last` (the last run), an id, or a unique prefix.

    A prefix that matches a group also matches its parts; it names the group. `last` that is a part of a group still
    there names its group: the run that was started is the group, whichever part was made last.
    """
    if ref == "last":
        run_dir = resolve_run(runs_dir, ref)
        try:
            plan = read_json(run_dir / "plan.json")
        except (OSError, ValueError):
            plan = None
        info = plan.get("group") if isinstance(plan, dict) else None
        if isinstance(info, dict) and isinstance(info.get("id"), str) and info["id"] and "/" not in info["id"]:
            directory = Path(groups_dir) / info["id"]
            if (directory / "group.json").is_file():
                return "group", directory
        return "run", run_dir
    runs_dir, groups_dir = Path(runs_dir), Path(groups_dir)
    runs = [p for p in runs_dir.iterdir() if (p / "plan.json").is_file()] if runs_dir.is_dir() else []
    groups = [p for p in groups_dir.iterdir() if (p / "group.json").is_file()] if groups_dir.is_dir() else []
    if not runs and not groups:
        raise UsageError("no runs yet in %s" % runs_dir)
    if runs_dir / ref in runs:
        return "run", runs_dir / ref
    if groups_dir / ref in groups:
        return "group", groups_dir / ref
    matched_groups = [g for g in groups if g.name.startswith(ref)]
    matched_runs = [r for r in runs if r.name.startswith(ref)
                    and not any(r.name.startswith(g.name + "-p") for g in matched_groups)]
    matches = [("group", g) for g in matched_groups] + [("run", r) for r in matched_runs]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise UsageError("no run or group matches %r" % ref)
    raise UsageError("%r matches %d runs or groups; give more of the id" % (ref, len(matches)))


def remove_tree(path):
    if Path(path).exists():
        shutil.rmtree(path, ignore_errors=True)


# A pid names the run's own process only while the process with that pid is the one that started then: once the
# supervisor is gone its pid can be reused by any process. Its identity is its start, read exactly: the boot's id and
# the start in clock ticks after it from /proc (Linux), else the start time `ps -o lstart=` prints (to the second).
PS_TIMEOUT = 10


def process_identity(pid):
    """The identity of the running process `pid` (`proc:<boot id>:<ticks>` or `ps:<start>`), or None when it is gone, a
    zombie, or this system tells neither."""
    identity = _proc_identity(pid)
    return identity if identity is not None else _ps_identity(pid)


def _proc_identity(pid):
    try:
        with open("/proc/%d/stat" % int(pid), encoding="ascii", errors="replace") as handle:
            fields = handle.read().rpartition(")")[2].split()
    except (OSError, ValueError, TypeError):
        return None
    # After the command name in parentheses: the state (field 3 of proc(5)), ..., the start (field 22) is the 20th.
    if len(fields) < 20 or fields[0] in ("Z", "X") or not fields[19].isdigit():
        return None
    # The start counts from the boot: with the boot's id, a state kept over a reboot names no process of this one.
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii", errors="replace") as handle:
            boot = handle.read().strip()
    except OSError:
        boot = ""
    return "proc:%s:%s" % (boot, fields[19])


def _ps_identity(pid):
    if os.path.isdir("/proc/self"):
        return None  # /proc answers for every process here: a pid it does not show is gone
    try:
        result = subprocess.run(["ps", "-o", "stat=", "-o", "lstart=", "-p", str(int(pid))], capture_output=True,
                                stdin=subprocess.DEVNULL, timeout=PS_TIMEOUT, check=False)
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        return None
    state, _, start = result.stdout.decode(errors="replace").strip().partition(" ")
    if result.returncode != 0 or not start.strip() or state.startswith("Z"):
        return None
    return "ps:" + " ".join(start.split())


def process_alive(pid, identity=None):
    """Whether the process `pid` runs and, with `identity` (its `process_identity` when it was recorded), is that
    same process. Without a recorded identity (a state written by an older progon) a running pid counts as alive."""
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (OverflowError, ProcessLookupError):
        return False
    except PermissionError:
        pass  # a process of another user: never the run's own supervisor when an identity was recorded
    if identity is None:
        return True
    return process_identity(pid) == identity


def run_alive(state):
    """Whether the supervisor a run's state records is still that run's process. Without an identity (an older
    progon wrote the state, or this system told no process start) the process that has its pid now is not proven
    to be it: not alive (`unidentified` tells that from gone)."""
    if state.get("pid_identity") is None:
        return False
    return process_alive(state.get("pid"), state["pid_identity"])


def settled_state(run_dir):
    """The run's state, read again when it says running but its supervisor is not (proven) alive: the supervisor
    writes `finished` and exits, and a state read before that must not make a finished run look lost."""
    state = read_state(run_dir)
    if state.get("status") in ("running", "starting") and not run_alive(state):
        state = read_state(run_dir)
    return state


def unidentified(state):
    """Whether a run's pid runs a process that cannot be proven to be, or not to be, its supervisor."""
    pid = state.get("pid")
    if not pid or not process_alive(pid):
        return False
    return "pid_identity" not in state or state["pid_identity"] is None or process_identity(pid) is None


def signal_run(state, signum):
    """Send `signum` to the run's supervisor only when it is provably that process: "sent", "gone" (no such process
    any more), or "unknown" (its identity was not recorded or cannot be read: nothing is sent). On Linux the signal
    goes through a pidfd opened before the identity is checked, so a pid reused meanwhile is never hit."""
    pid, identity = state.get("pid"), state.get("pid_identity")
    if not pid or not process_alive(pid):
        return "gone"
    if identity is None:
        return "unknown"
    pidfd_open = getattr(os, "pidfd_open", None)
    if pidfd_open is not None:
        try:
            fd = pidfd_open(pid)
        except ProcessLookupError:
            return "gone"
        except OSError:
            fd = None  # no pidfd on this kernel
        if fd is not None:
            try:
                current = process_identity(pid)
                if current != identity:
                    return "gone" if current is not None or not process_alive(pid) else "unknown"
                import signal as signals
                signals.pidfd_send_signal(fd, signum)
                return "sent"
            except ProcessLookupError:
                return "gone"
            finally:
                os.close(fd)
    current = process_identity(pid)
    if current is None:
        return "gone" if not process_alive(pid) else "unknown"
    if current != identity:
        return "gone"
    os.kill(pid, signum)
    return "sent"
