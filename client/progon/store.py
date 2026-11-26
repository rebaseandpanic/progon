"""Local run directories.

Each run lives in `<home>/runs/<run-id>/`:
  plan.json      what the supervisor executes (no secrets)
  state.json     prepared / starting / running / finished, pid, exit code, timestamps
  state.lock     serializes the writers of state.json (the starting client and the supervisor)
  progress.log   progress lines of a background run
  summary.txt    the printed summary
  report.json    the normalized model (progon.model)
  server/        calls.log (one line per progon-server call), live-errors.txt, diagnostics.json
  results/       the run's results/ as downloaded from the server (raw reports and logs, runner.log)
  src/           the source snapshot; removed when the run ends

A split run (progon.group) is a group in `<home>/groups/<group-id>/group.json`
whose parts are runs named `<group-id>-p<n>`.
"""

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from .errors import UsageError


def new_run_id(project, kind):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return "%s-%s-%s-%s" % (project, kind, stamp, secrets.token_hex(2))


def create_run_dir(runs_dir, run_id):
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


# The order a run's status moves in; a status never goes back.
STATUSES = ("prepared", "starting", "running", "finished")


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
    path = Path(run_dir) / "state.json"
    return read_json(path) if path.is_file() else {}


def resolve_run(runs_dir, ref):
    """`last`, a full run id, or a unique prefix of one."""
    runs_dir = Path(runs_dir)
    if not runs_dir.is_dir():
        raise UsageError("no runs yet in %s" % runs_dir)
    runs = sorted((p for p in runs_dir.iterdir() if (p / "plan.json").is_file()),
                  key=lambda p: (p / "plan.json").stat().st_mtime)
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
    """The newest finished run older than `run_dir` whose plan satisfies `predicate(plan)`, or None."""
    runs_dir = Path(runs_dir)
    current = (Path(run_dir) / "plan.json").stat().st_mtime
    candidates = []
    for path in runs_dir.iterdir():
        plan_path = path / "plan.json"
        if path == Path(run_dir) or not plan_path.is_file() or not (path / "report.json").is_file():
            continue
        if plan_path.stat().st_mtime >= current:
            continue
        if predicate(read_json(plan_path)):
            candidates.append((plan_path.stat().st_mtime, path))
    return max(candidates)[1] if candidates else None


def resolve(runs_dir, groups_dir, ref):
    """("run", directory) or ("group", directory) for `last` (the last run), an id, or a unique prefix.

    A prefix that matches a group also matches its parts; it names the group.
    """
    if ref == "last":
        return "run", resolve_run(runs_dir, ref)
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


def process_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
