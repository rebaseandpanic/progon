"""Image preparation: pull, build, commit and load under the VM-wide preparation flock.

Contract (protocol §5):

- A job is published only as its complete intent record (kind, caps, reservation).
  Nothing about a job is written before that.
- Pull, build and commit hold `<root>/state/preparation.lock` from before the intent
  is written until the terminal record is stored. A pull with `record_cache_hit`
  false (the `image` command without setup) answers an image already in the daemon
  without the flock and without a job: nothing native runs and nothing is recorded.
- Recovery runs only in the holder of that flock and touches only `running` jobs.
  A build or commit runs inside the request that holds the flock and records
  `holder: "inprocess"` (plus a request token) instead of a pid: whoever else holds
  the flock is by definition not that request, so such a `running` job is abandoned
  and becomes `failed`. A pull records the pid and start ticks of its `docker pull`
  child: no pid, a dead pid or a pid whose start ticks differ becomes `failed`; a
  live pid whose ticks were never stored is left alone. No process is killed and no
  lock is removed.
- `unknown` (the native outcome was not observed, e.g. a pull past its deadline) blocks
  preparation on the VM while the daemon operation may still run. Recovery ends it as
  `failed` with reason `unknown_expired` (an event in the grant's log) once its process is
  gone and `UNKNOWN_SETTLE_SECONDS` have passed since it became unknown, so untrusted test
  code cannot hold preparation on the whole VM until an operator acts; an operator can end
  it earlier with `preparation-clear --job ID` (reason `operator_cleared`).
- Release and expiry of a grant do not take the flock, so an unrelated preparation
  never delays them. They first close the grant to preparation (`closing` in the grant
  record), then `cleanup_fence` runs recovery if the flock is free and refuses while
  the grant still has a pending job. A preparation checks that its grant is open after
  it has published its intent: either the release sees the job, or the preparation
  sees the closed grant and ends its job as `failed` before any native work.

Job records live in `<root>/state/preparations/<job_id>.json` (one file per job, atomic
writes). A job keeps its grant's id; records of grants whose grant file is gone are
pruned by the flock holder. A job's `seq` orders the jobs of the VM: one above every
record's, given under the flock, where one preparation at a time runs, so a later job of a
grant has a higher one whatever its times say (they have whole seconds: two pulls of a tag
within a second are told apart only by it).
"""

import contextlib
import fcntl
import io
import json
import os
import posixpath
import re
import secrets
import socket
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from progon_server.broker.context import (
    ACTIVE_STATES,
    Grant,
    atomic_write_json,
    grant_file,
    image_namespace,
    process_start_ticks,
    record_event,
    utc_now,
)
from progon_server import buildcache, diskrefusal, dockerfile, imageid, imageownership, imagestore, store
from progon_server.broker.docker_api import DOCKER_SOCKET, DockerClient, DockerError, error_message, quote, with_query
from progon_server.broker.errors import (
    EXIT_CAPACITY,
    EXIT_INFRASTRUCTURE,
    EXIT_STATE,
    EXIT_USAGE,
    BrokerError,
)

PLATFORM = "linux/amd64"
WAIT_SECONDS = 45
# A pull, build or commit asked for by a run waits for the VM-wide lock this long: a parallel `compose build`
# of several images makes all but one wait for the others' builds. The wait ends earlier when the grant closes.
REQUEST_WAIT_SECONDS = 900
GRANT_CHECK_SECONDS = 2
PULL_SECONDS = 900
PULL_REAP_SECONDS = 0.5  # after SIGKILL, within the image stage's stop window
# An `unknown` job (a pull stopped past its deadline) blocks preparation on the VM for at least this long after it
# became unknown, and while its process lives; then recovery ends it as failed (`unknown_expired`).
UNKNOWN_SETTLE_SECONDS = PULL_SECONDS
BUILD_SECONDS = 900
COMMIT_SECONDS = 180
LOAD_SECONDS = 900
DISK_FLOOR_BYTES = 5 * 1024**3
STDERR_TAIL_BYTES = 64 * 1024

MAX_BUILD_BODY = 128 * 1024**2
MAX_BUILD_UNPACKED = 512 * 1024**2
MAX_BUILD_MEMBERS = 10000
MAX_BUILD_TAGS = 8
MAX_BUILD_ARGS = 64
MAX_BUILD_LABELS = 64
MIN_BUILD_MEMORY = 6 * 1024**2
# An ordinary create with default limits must still fit while a build runs.
CREATE_HEADROOM_CPU = 1.0
CREATE_HEADROOM_MEMORY = 512 * 1024**2
PROTECTED_CONTEXT_NAMES = (".git", ".netrc", ".owner", ".mcp.json")

PENDING_STATES = ("running", "unknown")
HOLDER_INPROCESS = "inprocess"
_JOB_ID = re.compile(r"[0-9a-f]{24}")
FAILURE_CODES = {"pull": "image_pull_failed", "build": "image_build_failed", "commit": "image_commit_failed",
                 "load": "image_load_failed"}


class PreparationError(BrokerError):
    pass


# ---------------------------------------------------------------- job store


def _state_dir(root):
    return Path(root) / "state"


def _jobs_dir(root):
    return _state_dir(root) / "preparations"


def lock_path(root):
    return _state_dir(root) / "preparation.lock"


def _job_path(root, job_id):
    return _jobs_dir(root) / f"{job_id}.json"


def _write_job(root, job):
    store.make_private_dirs(_jobs_dir(root))
    atomic_write_json(_job_path(root, job["job_id"]), job)


def list_jobs(root, *, strict=False, checkpoint=None):
    directory = _jobs_dir(root)
    jobs = []
    if checkpoint is not None:
        checkpoint()
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        if strict:
            raise
        return []
    for path in paths:
        if not path.name.endswith(".json"):
            continue
        if checkpoint is not None:
            checkpoint()
        try:
            job = json.loads(path.read_text())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            if strict:
                raise
            continue
        if isinstance(job, dict) and isinstance(job.get("job_id"), str) \
                and (not strict or isinstance(job.get("started_at") or "", str)):
            jobs.append(job)
        elif strict:
            raise ValueError("invalid preparation record")
    jobs.sort(key=lambda job: (job.get("started_at") or "", job["job_id"]))
    return jobs


def pending(root):
    """Jobs on this VM that are `running` or `unknown`, oldest first. Read-only."""
    return [job for job in list_jobs(root) if job.get("state") in PENDING_STATES]


def grant_jobs(root, gid):
    return [job for job in list_jobs(root) if job.get("grant_id") == gid]


class JobIndex:
    """Lazily group a pass's view of preparation jobs by grant."""

    def __init__(self, root):
        self.root = root
        self.jobs = None

    def get(self, gid, default):
        if self.jobs is None:
            self.jobs = {}
            for job in list_jobs(self.root):
                grant_id = job.get("grant_id")
                if isinstance(grant_id, str):
                    self.jobs.setdefault(grant_id, []).append(job)
        return self.jobs.get(gid, default)


def _job_tags(job):
    """(requested name, grant-local tag) pairs of a succeeded build, commit or load."""
    if job.get("state") != "succeeded":
        return []
    if job.get("kind") in ("build", "commit"):
        return [(requested, job["image_tag"]) for requested in job.get("requested_tags") or ()]
    if job.get("kind") == "load":
        return [(requested, image["tag"]) for image in job.get("images") or () for requested in image["requested"]]
    return []


def job_order(job):
    """The sort key of a grant's jobs, earlier first: `seq`; a record without one (written by a server before it)
    comes before every record with one, by its finish time."""
    seq = job.get("seq")
    if isinstance(seq, int) and not isinstance(seq, bool):
        return (1, seq, "", "")
    return (0, 0, job.get("finished_at") or "", job["job_id"])


def _next_seq(root):
    """One above the highest `seq` of the job records; only under the flock. Pruning removes records of gone grants
    only, so a grant's own records stay and its next job's number is above all of them."""
    return 1 + max((job_order(job)[1] for job in list_jobs(root)), default=0)


def image_bindings(root, gid):
    """Caller tag -> {job_id, tag}: the binding of each name the run gave, from the grant's succeeded builds, commits
    and loads. As a Docker tag moves to the image last given it, a name is the latest job's that gave it; when that
    binding was removed the name is gone, and an earlier job's binding of it does not come back."""
    latest = {}
    for job in sorted(grant_jobs(root, gid), key=job_order):
        removed = set(job.get("removed_tags") or ())
        for requested, tag in _job_tags(job):
            latest[requested] = None if requested in removed else {"job_id": job["job_id"], "tag": tag}
    return {name: binding for name, binding in latest.items() if binding is not None}


def image_aliases(root, gid):
    """Caller tag -> grant-local image tag (`image_bindings`)."""
    return {name: binding["tag"] for name, binding in image_bindings(root, gid).items()}


def pulled_images(root, gid):
    """The image each reference the grant pulled answered (its canonical name -> image id), the last pull of it
    winning: the broker creates a container of the image its pull said, though another grant's check moved the tag."""
    pulled = {}
    for job in sorted(grant_jobs(root, gid), key=job_order):
        if job.get("kind") == "pull" and job.get("state") == "succeeded" and job.get("image_id") and job.get(
                "reference"):
            pulled[canonical_reference(job["reference"])] = job["image_id"]
    return pulled


def tag_names(root, gid):
    """Grant-local tag -> every name the run gave it (untagged ones too), from the grant's succeeded jobs."""
    names = {}
    for job in sorted(grant_jobs(root, gid), key=job_order):
        for requested, tag in _job_tags(job):
            if requested not in names.setdefault(tag, []):
                names[tag].append(requested)
    return names


def grant_image_ids(root, gid):
    """Image ids pulled, built, committed or loaded by the grant."""
    ids = set()
    for job in grant_jobs(root, gid):
        if job.get("state") != "succeeded":
            continue
        ids.update(image.get("id") for image in job.get("images") or () if isinstance(image.get("id"), str))
        if isinstance(job.get("image_id"), str):
            ids.add(job["image_id"])
    return ids


def made_image_ids(root, gid):
    """Image ids the grant built, committed or loaded: its own images (a pull's is the VM's cache)."""
    ids = set()
    for job in grant_jobs(root, gid):
        if job.get("state") != "succeeded" or job.get("kind") not in ("build", "commit", "load"):
            continue
        ids.update(image.get("id") for image in job.get("images") or () if isinstance(image.get("id"), str))
        if isinstance(job.get("image_id"), str):
            ids.add(job["image_id"])
    return ids


def held_reservation(root, gid):
    """CPU and memory still held by the grant's builds that have not reached a terminal state."""
    cpu, memory = 0.0, 0
    for job in grant_jobs(root, gid):
        reservation = job.get("reservation")
        if job.get("state") in PENDING_STATES and isinstance(reservation, dict):
            cpu += float(reservation.get("cpu") or 0)
            memory += int(reservation.get("memory_bytes") or 0)
    return cpu, memory


def remove_alias(root, gid, requested, job_id):
    """Drop the binding of the caller tag `requested` that job `job_id` made (not whatever the name means by now: a
    later job may have given it again). Returns whether that job's record had it and now has it removed. A terminal
    record is only ever rewritten here, by its own grant's broker, which serializes its removals: no flock needed."""
    for job in grant_jobs(root, gid):
        if job.get("job_id") != job_id:
            continue
        removed = list(job.get("removed_tags") or ())
        if requested in removed or requested not in (name for name, _ in _job_tags(job)):
            return False
        job["removed_tags"] = removed + [requested]
        _write_job(root, job)
        return True
    return False


# ---------------------------------------------------------------- flock and recovery


def _grant_record(root, gid):
    try:
        record = json.loads(grant_file(root, gid).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _require_active(root, grant):
    record = _grant_record(root, grant.gid) or {}
    state = record.get("state", grant.state)
    if state not in ACTIVE_STATES:
        raise PreparationError("grant_closed", f"Grant is {state}; image preparation refused", EXIT_STATE)
    # A cleanup removes the open marker first (no room needed), so the fence holds when `closing` was not written.
    if record.get("closing") or (record.get("open_file") and not os.path.lexists(
            grant_file(root, grant.gid).with_name(f"{grant.gid}.open"))):
        raise PreparationError("grant_closed", "Grant is being released; image preparation refused", EXIT_STATE)


def _publish(root, grant, job):
    """Write the job's intent, then check that the grant is still open (the release fence, protocol §5).

    A release closes the grant before it looks for pending jobs; this check comes after the intent is
    written. So either the release sees this job, or this check sees the closed grant: the job then ends
    `failed` with `grant_closed` before any native work.
    """
    _write_job(root, job)
    try:
        _require_active(root, grant)
    except PreparationError as error:
        job.update(state="failed", error_code=error.code, finished_at=utc_now())
        if job.get("kind") == "build":
            job["grant_steps"] = []  # nothing was built: the release has no step of it to find
        _write_job(root, job)
        raise


@contextlib.contextmanager
def preparation_lock(root, grant, wait_seconds=WAIT_SECONDS, stop=lambda: None, *, native=None,
                     monotonic=time.monotonic, sleep=time.sleep, on_wait=None):
    """Hold the VM-wide preparation flock. Waits a bounded time, no longer than until `stop()` gives a reason;
    re-checks the grant (if any) while waiting."""
    store.make_private_dirs(_state_dir(root))
    fd = os.open(lock_path(root), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        deadline = monotonic() + wait_seconds
        next_check = 0.0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                now = monotonic()
                if now >= deadline or stop():
                    raise PreparationError("preparation_busy", "Another image preparation holds the VM lock; retry later",
                                           EXIT_CAPACITY, details={"waited_seconds": wait_seconds}) from None
                if grant is not None and now >= next_check:
                    _require_active(root, grant)
                    next_check = now + GRANT_CHECK_SECONDS
                if on_wait is not None:
                    on_wait()
                sleep(min(0.1, max(0.0, deadline - now)))
        yield
    finally:
        os.close(fd)  # closing the only descriptor releases the flock
        if grant is not None:
            _refresh_reserve(root, grant, native)


def _refresh_reserve(root, grant, native):
    """After a step of the grant: what it uses of its disk budget now, in its reserve (protocol §4)."""
    from progon_server import config, diskledger, tree
    from progon_server.broker.context import workdir
    from progon_server.errors import ProgonError
    gid = getattr(grant, "gid", None) or (grant.get("grant_id") if isinstance(grant, dict) else None)
    if gid is None:
        return
    try:
        used = tree.directory_bytes(workdir(root, gid))
        path, _ = diskledger.verified_store(config.load(root), None if native is None else native.store_docker())
        diskledger.refresh(path, root, gid, used)
    except (OSError, ValueError, ProgonError):
        pass  # the reserve keeps what it said: it holds more, never less


def _abandoned(job, ticks_of):
    """True for a `running` job whose writer is gone. Only meaningful under the flock."""
    if job.get("holder") == HOLDER_INPROCESS:
        return True  # its request held the flock until its terminal write; the flock is ours now
    pid = job.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return True
    ticks = ticks_of(pid)
    if ticks is None:
        return True
    recorded = job.get("pid_start_ticks")
    return recorded is not None and ticks != recorded


def _unknown_since(root, job):
    """Epoch seconds since which `job` is unknown: its `unknown_epoch`, or for a record of an older server the time its
    record was last written; None when neither can be read."""
    epoch = job.get("unknown_epoch")
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        return epoch
    try:
        return _job_path(root, job["job_id"]).stat().st_mtime
    except OSError:
        return None


def _expire_unknown(root, job, ticks_of, now, unwritten):
    """End an `unknown` job whose process is gone and that has been unknown for UNKNOWN_SETTLE_SECONDS: `failed`, reason
    `unknown_expired`, an event in its grant's log. True when it ended."""
    since = _unknown_since(root, job)
    if since is None or not 0 <= now - since or now - since < UNKNOWN_SETTLE_SECONDS or not _abandoned(job, ticks_of):
        return False  # a clock set back keeps it too
    job.update(state="failed", reason="unknown_expired", finished_at=utc_now())
    try:
        _write_job(root, job)
    except OSError:
        if unwritten is None:
            raise
        unwritten.append(job["job_id"])
        return False
    try:
        record_event(root, job["grant_id"], "preparation_unknown_expired", job.get("error_code") or "unknown_expired",
                     None, f"{job.get('kind')} job {job['job_id']} unknown for over {UNKNOWN_SETTLE_SECONDS} s with "
                     "its process gone; marked failed")
    except OSError:
        pass  # the job record says it; the grant's event log is diagnostics only
    return True


def _recover_locked(root, ticks_of, unwritten=None, now=None):
    """Fail every abandoned `running` job, and every `unknown` job past its settle time (`_expire_unknown`). With
    `unwritten` (a list), a job whose `failed` record cannot be written (a full disk) is still known to be over: its
    id goes there instead of an error, for a cleanup to pass it."""
    recovered = []
    now = time.time() if now is None else now
    for job in list_jobs(root):
        if job.get("state") == "unknown":
            if _expire_unknown(root, job, ticks_of, now, unwritten):
                recovered.append(job)
        elif job.get("state") == "running":
            if not _abandoned(job, ticks_of):
                continue
            code = FAILURE_CODES.get(job.get("kind"), "image_preparation_failed")
            job.update(state="failed", error_code=code, recovered=True, finished_at=utc_now())
            try:
                _write_job(root, job)
            except OSError:
                if unwritten is None:
                    raise
                unwritten.append(job["job_id"])
                continue
            recovered.append(job)
            try:
                record_event(root, job["grant_id"], "preparation_recovered", code, None,
                             f"{job.get('kind')} job {job['job_id']} abandoned by its process; marked failed")
            except OSError:
                pass  # the job record says it; the grant's event log is diagnostics only
        elif job.get("state") not in PENDING_STATES and not grant_file(root, job.get("grant_id", "")).exists():
            try:
                _job_path(root, job["job_id"]).unlink()
            except FileNotFoundError:
                pass
    return recovered


def recover(root, *, ticks_of=process_start_ticks, unwritten=None, now=None):
    """Run recovery if the preparation flock is free right now; None when another process holds it."""
    store.make_private_dirs(_state_dir(root))
    fd = os.open(lock_path(root), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return _recover_locked(root, ticks_of, unwritten, now)
    finally:
        os.close(fd)


def _holder_details(job, gid=None):
    details = {"job_id": job["job_id"], "kind": job.get("kind"),
               "image": job.get("reference") or job.get("image_tag") or (job.get("images") or [{}])[0].get("tag"),
               "grant_id": job.get("grant_id"),
               "state": job.get("state"), "started_at": job.get("started_at")}
    if gid is not None:
        details["same_grant"] = job.get("grant_id") == gid
    return details


def _pending_error(job, message, gid=None):
    return PreparationError("preparation_pending", message, EXIT_CAPACITY, details=_holder_details(job, gid))


def _admit(root, grant, native, ticks_of=process_start_ticks, *, spool_bytes=0):
    """Under the flock: recovery, then one in-flight preparation per VM, then the disk floor."""
    _require_active(root, grant)
    _recover_locked(root, ticks_of)
    holders = pending(root)
    if holders:
        raise _pending_error(holders[0], "An earlier image preparation on this VM has not finished", grant.gid)
    admit_disk(root, grant, native, locked=True, spool_bytes=spool_bytes)


def disk_required(grant):
    """The ordinary steps' threshold: the preparation floor plus the grant's disk budget, on the root's filesystem."""
    return DISK_FLOOR_BYTES + grant.disk_bytes


def short_of_disk(available, required, evictable=None):
    """The ordinary steps' refusal `insufficient_disk` with its numbers."""
    details = {"available_bytes": available, "required_bytes": required}
    if evictable is not None:
        details["evictable_bytes"] = evictable
    return PreparationError("insufficient_disk", "Free disk is below the preparation floor plus the grant disk budget",
                            EXIT_CAPACITY, details=details)


def admit_disk(root, grant, native, locked=False, *, spool_bytes=0):
    """The ordinary steps' disk admission: on the daemon's own filesystem, if it has one, the root's build cache
    there goes until the threshold is free there too (never a refusal); the threshold as it was; short of it, the
    root's build cache, then what
    the source store and the image store keep on the root's filesystem may go first; still short,
    `insufficient_disk` with the numbers, noted for the VM's operator. `locked`: the caller holds the preparation
    flock (else the build cache is reclaimed only when the flock is free within RECLAIM_WAIT_SECONDS).
    A load on the root credits the blocks of its completed spool against the grant's budget."""
    required = disk_required(grant)
    target = required - min(spool_bytes, grant.disk_bytes)
    _reclaim_on_docker_filesystem(root, grant.gid, native, required, locked)
    if native.disk_free(root) < target:
        evictable = _evict_for(root, grant, native, target, locked)
        free = native.disk_free(root)
        if free < target:
            raise refused_for_disk(root, grant.gid, native, short_of_disk(free, required, evictable))


def _reclaim_on_docker_filesystem(root, gid, native, required, locked):
    """When the daemon keeps its images on a filesystem of its own (imagestore.image_dir), where a pull or a build
    writes, the root's build cache there goes, least recently used first, until `required` bytes are free there or
    nothing more can go. Never a refusal: short of it there the step goes on as before, and the daemon's own error
    is the answer when it runs out."""
    from progon_server import imagestore
    from progon_server.errors import ProgonError
    docker = native.store_docker()
    if docker is None:
        return
    try:
        info = docker.daemon_info()
        image_directory = configured_image_directory(root)
        directory, fs = imagestore.image_dir(info, image_directory), buildcache.device(info, image_directory)
        if fs is None or fs == os.stat(root).st_dev:
            return
    except (DockerError, ProgonError, OSError):  # a daemon that does not answer: the step decides, as before
        return
    reclaim_build_cache(root, gid, docker, fs, lambda: native.disk_free(directory), required, locked=locked,
                        wait_seconds=RECLAIM_WAIT_SECONDS, image_directory=image_directory)


def refused_for_disk(root, gid, native, error):
    """`error` (insufficient_disk) once noted for the VM's operator (diskrefusal): the caller raises it."""
    diskrefusal.note(root, error.code, error.details, gid, now=native.now())
    return error


def _evict_for(root, grant, native, required, locked=False):
    """Evict on the filesystem of the root until `required` bytes are free: the root's build cache first, least
    recently used first (buildcache), when the daemon keeps its images there; then the source store's contents no
    pin holds, when the source store is there (sourceroom), whatever the image store; then the image store's data
    (imagedisk.evict), naming what went in a grant event. Returns what could still be evicted there. Nothing of the
    image store or the build cache goes without a daemon to ask (`native.store_docker()` None), nor of the image
    store without a bound image store."""
    from progon_server import config as config_module, diskledger, imagedisk, imagestore, sourceroom, store as core
    from progon_server.errors import ProgonError
    image_directory = configured_image_directory(root)
    def grant_stop():
        try:
            _require_active(root, grant)
        except PreparationError as exc:
            return exc.code
        return None

    reclaim_build_cache(root, grant.gid, native.store_docker(), os.stat(root).st_dev, lambda: native.disk_free(root),
                        required, locked=locked, wait_seconds=RECLAIM_WAIT_SECONDS, image_directory=image_directory,
                        stop=grant_stop)
    if native.disk_free(root) >= required:
        return 0
    until = time.monotonic() + imagedisk.EVICTION_SECONDS

    def stop():
        return grant_stop() or (imagedisk.EVICTION_TIMEOUT if time.monotonic() >= until else None)

    source = 0
    try:
        source = sourceroom.free_for_preparation(root, grant.gid, native, required, stop=stop)
    except imagestore.Stopped:
        _require_active(root, grant)
        return source
    if native.disk_free(root) >= required:
        return source
    docker = native.store_docker()
    if docker is None:
        return source
    try:
        _, bound = diskledger.verified_store(config_module.load(root), docker, stop=stop)
        if bound is None:
            return source
        fs = imagedisk.device(root)
        project = (core.read_grant(root, grant.gid) or {}).get("project")
        report = imagedisk.empty_report()
        try:
            imagedisk.evict(bound, docker, imagedisk.device, fs, lambda: native.disk_free(root), required,
                            project, stop=grant_stop, image_directory=image_directory, gid=grant.gid, report=report,
                            monotonic=time.monotonic)
        finally:
            if report["count"]:
                record_event(root, grant.gid, "image_evicted", None, None,
                             "evicted %d of the image store's entries for the preparation" % report["count"],
                             details=imagedisk.event(report))
        if native.disk_free(root) >= required:
            return source
        until = time.monotonic() + imagedisk.EVICTION_SECONDS
        return source + imagedisk.evictable(bound, docker, imagedisk.device, fs, stop=stop,
                                           image_directory=image_directory)
    except imagestore.Stopped:
        _require_active(root, grant)
        return source
    except (imagestore.Unusable, OSError, ValueError, ProgonError):
        return source


# A step short of disk waits for the preparation flock a little longer than a regular cache collection turn.
# Scheduled legacy recovery can hold this flock while it waits for an active classic build to finish.
RECLAIM_WAIT_SECONDS = 5
RECORD_ROOM_SECONDS = 10  # no removal that makes room in the cache's record starts later than this


def configured_image_directory(root):
    """The operator's Docker image directory for preparation paths that have no command context."""
    from progon_server import config
    from progon_server.errors import ProgonError
    try:
        return config.load(root).docker_image_dir
    except ProgonError:
        return None


def reclaim_build_cache(root, gid, docker, fs, free, required, *, locked=False, evicting=contextlib.nullcontext,
                        seconds=None, monotonic=time.monotonic, wait_seconds=0, short=lambda: False,
                        stop=lambda: None, image_directory=None):
    """Remove the root's build cache, least recently used first, until `free()` (the bytes free on the filesystem
    `fs`) reaches `required` and `short()` (another shortage there, of inodes) is over, or nothing more can go, when the daemon keeps its images on `fs`, under `evicting()`; a
    grant event `build_cache_evicted` names what went (`details{removed, kept, freed_bytes}`, freed as measured; none
    without a grant record yet, `gid` None).
    Under the preparation flock: the caller's (`locked`), else taken within `wait_seconds` and skipped while another
    holds it (the wait is short and ends by itself, so it cannot deadlock with a lock the caller holds); skipped too
    while a build of another root on the daemon runs, which may be about to reuse a step (no_build_reuses_steps). With
    `seconds`, no removal starts that much later than the call (by `monotonic`). Once `stop()` gives a reason (a
    cancelled step) the wait ends and Docker is asked nothing more: at most the call under way is waited for. A daemon
    that does not answer leaves the cache as it is. Returns what kept it from freeing enough (imagedisk.LIMIT_*), None
    when there is enough or `stop()` ended it."""
    from progon_server import imagedisk
    from progon_server.errors import ProgonError
    def fits():
        return free() >= required and not short()
    if fits() or stop():
        return None
    if docker is None:
        return imagedisk.LIMIT_UNAVAILABLE
    until = None if seconds is None else monotonic() + seconds

    def enough():
        return bool(stop()) or fits() or (until is not None and monotonic() >= until)
    try:
        if buildcache.device(docker.daemon_info(), image_directory) != fs:
            return imagedisk.LIMIT_NO_CANDIDATES
        before = free()
        with contextlib.nullcontext() if locked else preparation_lock(root, None, wait_seconds, stop):
            if not buildcache.read(root):
                return imagedisk.LIMIT_NO_CANDIDATES
            with no_build_reuses_steps(root, docker) as free_of_builds, evicting():
                if not free_of_builds:
                    return imagedisk.LIMIT_BUSY
                report = buildcache.reclaim(root, docker, enough=enough)
    except PreparationError as exc:
        return imagedisk.LIMIT_BUSY if exc.code == "preparation_busy" else imagedisk.LIMIT_UNAVAILABLE
    except (ProgonError, DockerError, OSError, ValueError):
        return imagedisk.LIMIT_UNAVAILABLE
    if report["removed"] and gid is not None:
        record_event(root, gid, "build_cache_evicted", None, None,
                     "removed %d images of the build cache" % report["removed"],
                     details=dict(report, freed_bytes=max(0, free() - before)))
    if fits() or stop():
        return None
    return imagedisk.LIMIT_TIMEOUT if until is not None and monotonic() >= until else imagedisk.LIMIT_NO_CANDIDATES


def _make_record_room(root, native):
    """Under the preparation flock, before a build: when the record of the build cache is nearly as long as it may be,
    the least recently used of the cache goes, a bounded number, so the steps of this build can be recorded."""
    from progon_server.errors import ProgonError
    docker = native.store_docker()
    if docker is None or not buildcache.nearly_full(root):
        return
    until = time.monotonic() + RECORD_ROOM_SECONDS
    with contextlib.suppress(ProgonError, DockerError, OSError, ValueError), \
            no_build_reuses_steps(root, docker) as free_of_builds:
        if free_of_builds:
            buildcache.reclaim(root, docker, enough=lambda: time.monotonic() >= until)


def _builds_lock_path(root, docker):
    """The classic builder's best-effort shared lock, including when Docker cannot verify the binding."""
    from progon_server import config, diskledger
    from progon_server.errors import ProgonError
    try:
        conf = config.load(root)
    except ProgonError:
        return None
    try:
        try:
            path, _ = diskledger.verified_store(conf, docker)
        except ProgonError:
            path = diskledger.store_path(conf)  # take the shared lock without consulting or changing the ledger
    except (OSError, ValueError):
        return None
    return None if path is None else path / "builds.lock"


BUILD_ADMISSION_LOCK = "builds-admission.lock"


@contextlib.contextmanager
def _reusing_steps(root, grant, docker, deadline, write, *, monotonic, sleep):
    """Held by a classic build while it runs: a step it finds in the daemon's layer cache may be another root's, whose
    build cache is not removed meanwhile. A scheduled collector can briefly close admission to drain existing
    readers. Take preparation, admission and build locks in that order. Keep the build lock through the terminal
    record. A lock file that cannot be made does not stop a build."""
    from progon_server import imagestore
    report_wait = imagestore.wait_status(monotonic, lambda: write(b'{"status":"Waiting for image collection"}\n'))

    def check_wait():
        _require_active(root, grant)
        if monotonic() >= deadline:
            raise PreparationError("preparation_busy", "Timed out waiting for image collection", EXIT_CAPACITY)
        report_wait()

    def pause(seconds):
        sleep(min(seconds, max(0.0, deadline - monotonic())))

    with contextlib.ExitStack() as stack:
        path = _builds_lock_path(root, docker)
        if path is not None:
            with contextlib.ExitStack() as admission:
                # If admission cannot be opened, still use the original build fence.
                with contextlib.suppress(OSError):
                    admission.enter_context(imagestore.hold(path.with_name(BUILD_ADMISSION_LOCK), shared=True,
                                                            stop=check_wait, sleep=pause))
                with contextlib.suppress(OSError):
                    stack.enter_context(imagestore.hold(path, shared=True, stop=check_wait, sleep=pause))
        yield


@contextlib.contextmanager
def no_build_reuses_steps(root, docker=None):
    """Yield whether classic build steps can be reclaimed under the shared store's build lock."""
    with build_lock_blocker(root, docker) as blocker:
        yield blocker is None


@contextlib.contextmanager
def build_lock_blocker(root, docker=None):
    """Yield the reason cleanup must defer, or None while holding the exclusive build lock.

    Try once without waiting. A root without a store and a daemon without a binding have no lock to take.
    """
    from progon_server import config, imagestore
    from progon_server.errors import ProgonError
    with contextlib.ExitStack() as stack:
        try:
            conf = config.load(root)
            try:
                path = (imagestore.check_files(conf) if docker is None else imagestore.check_binding(conf, docker)[0])
            except imagestore.Unusable as exc:
                no_store = (exc.details.get("cause") == "no_home"
                            and docker is not None and docker.inspect_volume(imagestore.VOLUME) is None)
                blocker = None if no_store else "build_lock_unavailable"
            else:
                held = stack.enter_context(imagestore.attempt(path / "builds.lock", shared=False))
                blocker = None if held else "builds_running"
        except (ProgonError, OSError, ValueError):
            blocker = "build_lock_unavailable"
        yield blocker


def cleanup_fence(root, gid, *, ticks_of=process_start_ticks):
    """Refuse a grant's release or expiry cleanup while a preparation of the grant is pending.

    The caller has already closed the grant to preparation (`closing` in the grant record), so a job
    published from now on ends at `_publish` without native work. The VM-wide flock is not waited for:
    a preparation of another grant may hold it for its whole pull or build. Recovery runs only when the
    flock is free right now and its records can be written; an abandoned job of this grant is otherwise failed by
    the next flock holder. A pending job of this grant refuses the cleanup with `preparation_pending`.
    """
    over = []  # abandoned jobs, found under the flock, whose `failed` record a full disk kept from being written
    try:
        recover(root, ticks_of=ticks_of, unwritten=over)
    except OSError:
        pass  # the flock file cannot be made (a full disk, no job ever ran); the pending jobs are still read below
    held = [job for job in pending(root) if job.get("grant_id") == gid and job["job_id"] not in over]
    if held:
        raise _pending_error(held[0], "An image preparation of this grant has not finished")


def clear(root, job_id, *, wait_seconds=WAIT_SECONDS):
    """Operator action: an `unknown` job becomes `failed` (reason `operator_cleared`) under the flock."""
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise PreparationError("invalid_arguments", "A job id is 24 lowercase hex characters", EXIT_USAGE,
                               details={"field": "job"})
    with preparation_lock(root, None, wait_seconds):
        try:
            job = json.loads(_job_path(root, job_id).read_text())
        except FileNotFoundError:
            raise PreparationError("unknown_job", "No such preparation job", EXIT_USAGE,
                                   details={"job_id": job_id}) from None
        except (OSError, ValueError):
            raise PreparationError("unknown_job", "The preparation job record is unreadable", EXIT_USAGE,
                                   details={"job_id": job_id}) from None
        if job.get("state") != "unknown":
            raise PreparationError("job_not_unknown", "Only a job in state unknown can be cleared", EXIT_STATE,
                                   details=_holder_details(job))
        job.update(state="failed", reason="operator_cleared", finished_at=utc_now())
        if not job.get("error_code"):
            job["error_code"] = FAILURE_CODES.get(job.get("kind"), "image_preparation_failed")
        _write_job(root, job)
        record_event(root, job["grant_id"], "preparation_cleared", job["error_code"], None,
                     f"{job.get('kind')} job {job_id} in state unknown cleared by the operator")
        return {**_holder_details(job), "reason": "operator_cleared"}


def _new_job(root, grant, kind, **fields):
    """A job record of the grant; only under the flock (its `seq`)."""
    job = {
        "job_id": secrets.token_hex(12), "seq": _next_seq(root), "grant_id": grant.gid, "owner": grant.owner,
        "kind": kind,
        "state": "running", "started_at": utc_now(), "finished_at": None, "pid": None, "pid_start_ticks": None,
        "error_code": None, "image_id": None,
    }
    job.update(fields)
    return job


def _in_process():
    """Marker of a job run inside the request that holds the flock (no child process to watch)."""
    return {"holder": HOLDER_INPROCESS, "request_token": secrets.token_hex(8)}


def _as_grant(grant):
    return grant if isinstance(grant, Grant) else Grant.from_record(grant)


# ---------------------------------------------------------------- native operations


_SHA256_ID = re.compile(r"sha256:[0-9a-f]{64}")


class Native:
    """The Docker side of preparation: the daemon API, plus the CLI for pulls (host registry credentials)."""

    def __init__(self, docker=None, cli=("docker", "--host", "unix://" + DOCKER_SOCKET)):
        self.docker = docker or DockerClient()
        self.cli = tuple(cli)

    def image_inspect(self, reference):
        return self.docker.get_or_none(f"/images/{quote(reference)}/json")

    def spawn_pull(self, reference, platform):
        environment = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}
        return subprocess.Popen([*self.cli, "pull", "--platform", platform, reference], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)

    def build(self, query, context, on_output, timeout):
        """POST /build; streams the daemon's JSON lines to on_output. Returns the image id the daemon reports."""
        connection, response = self.docker.open_stream("POST", with_query("/build", query), context,
                                                       "application/x-tar", timeout)
        try:
            if response.status >= 400:
                raw = response.read(65536)
                try:
                    value = json.loads(raw)
                except ValueError:
                    value = raw.decode("utf-8", errors="replace")
                raise DockerError(response.status, error_message(value, response.status))
            deadline = time.monotonic() + timeout
            image_id, failure = None, None
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("build deadline")
                line = response.readline(1024 * 1024)
                if not line:
                    break
                on_output(line if line.endswith(b"\n") else line + b"\n")
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    if message.get("error"):
                        failure = str(message["error"])
                    aux = message.get("aux")
                    if isinstance(aux, dict) and isinstance(aux.get("ID"), str):
                        image_id = aux["ID"]
            if failure is not None:
                raise BuildFailed(failure)
            return image_id
        finally:
            connection.close()

    def commit(self, container_id, repo, tag, pause, comment, author):
        query = {"container": container_id, "repo": repo, "tag": tag, "pause": "1" if pause else "0",
                 "comment": comment or None, "author": author or None}
        return self.docker.json("POST", with_query("/commit", query), timeout=COMMIT_SECONDS)["Id"]

    def load(self, body, timeout):
        """POST /images/load of `body` (an iterable of bytes, sent chunked). LoadFailed with the daemon's error."""
        connection, response = self.docker.open_stream("POST", "/images/load?quiet=1", body, "application/x-tar",
                                                       timeout)
        try:
            if response.status >= 400:
                raw = response.read(65536)
                try:
                    value = json.loads(raw)
                except ValueError:
                    value = raw.decode("utf-8", errors="replace")
                raise LoadFailed(error_message(value, response.status))
            for _ in range(10000):
                line = response.readline(1024 * 1024)
                if not line:
                    return
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("error"):
                    raise LoadFailed(str(message["error"]))
        finally:
            connection.close()

    def store_docker(self):
        """The daemon as the image store's eviction asks it (progon_server.docker.Docker)."""
        from progon_server.docker import Docker
        return Docker()

    def disk_free(self, path):
        stat = os.statvfs(path)
        return stat.f_bavail * stat.f_frsize

    def inodes_free(self, path):
        """The inodes an unprivileged writer may still make on the filesystem of `path`."""
        return os.statvfs(path).f_favail

    def now(self):
        """The wall clock of the step (the source store's times)."""
        return time.time()


class BuildFailed(Exception):
    pass


class LoadFailed(Exception):
    pass


def _checked_identity(image):
    identity = image.get("Id") if isinstance(image, dict) else None
    if not isinstance(identity, str) or not _SHA256_ID.fullmatch(identity):
        raise PreparationError("image_identity_missing", "Docker reported no immutable image id", EXIT_INFRASTRUCTURE)
    if image.get("Os") != "linux" or image.get("Architecture") != "amd64":
        raise PreparationError("unsupported_image_platform", "Only linux/amd64 images are supported", EXIT_USAGE,
                               details={"os": image.get("Os"), "architecture": image.get("Architecture")})
    return identity


_NO_SPACE = ("no space left on device", "disk quota exceeded")
_PULL_REASONS = (
    ("registry_auth_denied", ("unauthorized", "authentication required", "pull access denied", "denied", "forbidden")),
    ("registry_rate_limited", ("toomanyrequests", "too many requests", "rate limit")),
    ("reference_not_found", ("manifest unknown", "not found", "repository does not exist")),
    ("local_disk_failure", _NO_SPACE),
    ("image_platform", ("no matching manifest",)),
    ("registry_unreachable", ("connection refused", "network is unreachable", "no such host", "i/o timeout",
                              "tls handshake", "x509:")),
)


def _note_native_failure(root, grant, native, code, text):
    """Note for the VM's operator (diskrefusal) a native step that ended with `code` because the daemon had no space
    left, by its error `text`; it names neither the filesystem nor any number."""
    if any(needle in text.lower() for needle in _NO_SPACE):
        diskrefusal.note(root, code, {"fs": None}, grant.gid, now=native.now())


def pull_reason(stderr):
    text = stderr.decode("utf-8", errors="replace").lower()
    for reason, needles in _PULL_REASONS:
        if any(needle in text for needle in needles):
            return reason
    return "unclassified"


CAUSE_CHARS = 300
_DAEMON_PREFIX = "Error response from daemon: "
_SECRETS = (
    (re.compile(r"(://)[^/\s@]+@"), r"\1***@"),  # credentials in a URL
    # query strings (token endpoints carry scope, account, tokens); trailing punctuation stays
    (re.compile(r"(\?)[^\s\"']*[^\s\"':,;.]"), r"\1***"),
    # an HTTP credential, not the prose of "no basic auth credentials"
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    # `name=value` only: "anonymous token: unexpected status" is prose, not a secret
    (re.compile(r"\b((?:access_|refresh_|id_)?token|password|passwd|secret|api_?key)=[^\s\"',&]+", re.IGNORECASE),
     r"\1=***"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"), "***"),  # JWTs
    (re.compile(r"\b(?:glpat|gh[pousr])[-_][\w-]+"), "***"),  # known personal token prefixes
)


def failure_cause(text):
    """A native failure message as one line: control characters and line breaks as spaces, without the
    `Error response from daemon: ` prefix, credentials and tokens replaced by `***`, at most CAUSE_CHARS
    characters; "" when it is empty."""
    cause = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if cause.startswith(_DAEMON_PREFIX) and len(cause) > len(_DAEMON_PREFIX):
        cause = cause[len(_DAEMON_PREFIX):]
    for pattern, replacement in _SECRETS:
        cause = pattern.sub(replacement, cause)
    return cause if len(cause) <= CAUSE_CHARS else cause[:CAUSE_CHARS - 3] + "..."


def pull_cause(stderr):
    """The failure_cause of the last non-empty line of a failed `docker pull`'s stderr."""
    causes = [failure_cause(line) for line in stderr.decode("utf-8", errors="replace").splitlines()]
    causes = [cause for cause in causes if cause]
    return causes[-1] if causes else ""


def _wait_process(process, timeout):
    """Wait with a deadline. Returns (exit code or None on timeout, bounded stderr tail)."""
    try:
        _, stderr = process.communicate(timeout=timeout)
        return process.returncode, (stderr or b"")[-STDERR_TAIL_BYTES:]
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            _, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            _, stderr = process.communicate()
        return None, (stderr or b"")[-STDERR_TAIL_BYTES:]


# ---------------------------------------------------------------- pull


_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def normalize_reference(image):
    if (not isinstance(image, str) or not image or len(image) > 512 or not _REFERENCE.fullmatch(image)
            or ".." in image.split("/") or "//" in image):
        raise PreparationError("invalid_image", "Image reference is not a plain registry reference", EXIT_USAGE)
    if "@" in image and not re.fullmatch(r"[^@]+@sha256:[a-f0-9]{64}", image):
        raise PreparationError("invalid_image", "Digest references must be NAME@sha256:<64 hex>", EXIT_USAGE)
    return image


def reference_from_query(query):
    """The reference of a Docker API `POST /images/create` (fromImage, tag, platform)."""
    if set(query) - {"fromImage", "tag", "platform"}:
        raise PreparationError("invalid_pull", "Only fromImage, tag and platform are supported; import is refused",
                               EXIT_USAGE)

    def one(name, default=""):
        values = query.get(name, [default])
        if len(values) != 1:
            raise PreparationError("invalid_pull", f"Pass {name} once", EXIT_USAGE)
        return values[0]

    image, tag, platform = one("fromImage"), one("tag"), one("platform", PLATFORM)
    if platform not in ("", PLATFORM):
        raise PreparationError("unsupported_image_platform", "Only linux/amd64 images are supported", EXIT_USAGE)
    if not tag:
        return normalize_reference(image)
    if _DIGEST.fullmatch(tag):
        return normalize_reference(image + "@" + tag)
    if not _TAG.fullmatch(tag) or "@" in image or ":" in image.rsplit("/", 1)[-1]:
        raise PreparationError("invalid_image", "Pass either a tag or a reference that already carries one",
                               EXIT_USAGE)
    return normalize_reference(image + ":" + tag)


# ---------------------------------------------------------------- floating tags
#
# A reference without a digest (`rust:latest`, `python:3.12`) names whatever its registry has under that tag now: an
# image in the daemon may be older. Such a reference is checked with its registry at most every `image_check_seconds`
# (server.toml, protocol §2): a `docker pull` under the flock, which compares the manifest digest with the registry's
# and downloads only what changed. A reference pinned by digest (`name@sha256:...`, a config digest `sha256:...`) is
# never checked. The last check of each reference is `<root>/state/image-checks/<sha256 of the reference>.json`:
# {reference, image_id, checked_at, checked_epoch, repo_digest, failed_at, failed_epoch, failure}: the last successful
# check is bound to the image it found (image_id): the record answers only for that image, so a tag another name of it
# moved (`docker.io/library/rust:latest` for `rust:latest`) is checked again. A failed check keeps the last good one
# and makes the record stale: the next preparation of the reference asks the registry again.

DEFAULT_CHECK_SECONDS = 3600


_HUB_PREFIXES = ("docker.io/", "index.docker.io/", "registry-1.docker.io/")


def canonical_reference(reference):
    """The name Docker gives a reference (distribution's normalize): Docker Hub's prefixes and `library/` of an
    official image off, `:latest` for a bare name. `rust`, `rust:latest`, `docker.io/library/rust:latest` are one."""
    name, digest = (reference.split("@", 1) + [""])[:2]
    for prefix in _HUB_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    if name.startswith("library/") and name.count("/") == 1:
        name = name[len("library/"):]
    if not digest and ":" not in name.rsplit("/", 1)[-1]:
        name += ":latest"
    return name + ("@" + digest if digest else "")


def _check_path(root, reference):
    import hashlib
    key = canonical_reference(reference)
    return Path(root) / "state" / "image-checks" / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _read_check(root, reference):
    """The last check of `reference`, or {} (none, or a record that cannot be read: as if never checked)."""
    try:
        record = json.loads(_check_path(root, reference).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict) or canonical_reference(str(record.get("reference"))) != canonical_reference(
            reference):
        return {}
    return record


def _write_check(root, record):
    path = _check_path(root, record["reference"])
    store.make_private_dirs(path.parent)
    atomic_write_json(path, record)


def _check_is_fresh(record, check_seconds, now, image_id):
    """Whether the reference was checked with its registry, successfully, within the interval, found the image the
    daemon has under it now, and no check failed since."""
    last = record.get("checked_epoch")
    if check_seconds <= 0 or isinstance(last, bool) or not isinstance(last, (int, float)):
        return False
    if image_id is None or record.get("image_id") != image_id:
        return False
    if _failed(record):
        return False  # a check failed since the last success (a success writes the record anew, without it)
    return 0 <= now - last < check_seconds  # a clock set back makes it stale too


def _repository(reference):
    name = reference.split("@", 1)[0]
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    return name


def _same_repository(a, b):
    def canonical(name):
        for prefix in _HUB_PREFIXES:
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        if name.startswith("library/") and name.count("/") == 1:
            name = name[len("library/"):]
        return name
    return canonical(a) == canonical(b)


def repo_digest(image_object, reference, manifest=None):
    """The registry digest (`name@sha256:...`) of the image the reference names: `manifest` (the digest the pull
    reported) when the image holds it for the reference's repository; else the image's one digest of that
    repository (a pull of an index reports the index, the image may hold the platform's manifest). None when it has none (built or loaded here), several (the daemon cannot say which manifest), or only
    another repository's."""
    name = _repository(reference)
    digests = [d for d in (image_object or {}).get("RepoDigests") or [] if isinstance(d, str) and "@" in d
               and _same_repository(d.split("@", 1)[0], name)]
    if manifest:
        found = [d for d in digests if d.split("@", 1)[1] == manifest]
        if found:
            return found[0]
    return digests[0] if len(digests) == 1 else None


def _pull_manifest(stdout):
    """The manifest digest `docker pull` reported (`Digest: sha256:...`), or None."""
    found = None
    for line in (stdout or b"").decode("utf-8", errors="replace").splitlines():
        match = re.match(r"^Digest: (sha256:[0-9a-f]{64})\s*$", line.strip())
        if match:
            found = match.group(1)
    return found


def _failed(record):
    """The failure of the reference's last check: a success writes the record anew, without one, so its presence
    is the last attempt's outcome whatever the clocks said."""
    if record.get("failure") is None and record.get("failed_epoch") is None:
        return None
    return record.get("failure") or "unclassified"


def _check_seconds(root, check_seconds):
    if check_seconds is not None:
        return check_seconds
    from progon_server import config
    return config.load(root).image_check_seconds


def _cached(root, grant, native, reference):
    """{"image_id", "pulled": False} when `reference` is in the daemon now, else None. No flock, no job record.

    A failed lookup counts as absent: the pull under the flock then looks again and records the outcome.
    """
    _require_active(root, grant)
    try:
        image_object = native.image_inspect(reference)
    except Exception:
        return None
    if not isinstance(image_object, dict):
        return None
    # its id as the daemon says; the platform is checked once the image is known to be the run's (a stale image of
    # another platform is pulled again for linux/amd64 first)
    return {"image_id": image_object.get("Id"), "pulled": False, "object": image_object}


def _kill_pull(process):
    """Stop and reap the Docker CLI without waiting for other writers to close its output pipes."""
    process.kill()
    try:
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=PULL_REAP_SECONDS)
    finally:
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def _wait_pull(process, timeout, stop=None):
    """`_wait_process` for a pull: (exit code or None, stderr tail, stdout tail), stdout for the digest it reports."""
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = max(0, deadline - time.monotonic())
            if stop is not None:
                imagestore.check_stop(stop)
            try:
                stdout, stderr = process.communicate(timeout=remaining if stop is None else min(0.2, remaining))
            except subprocess.TimeoutExpired:
                if stop is None or time.monotonic() >= deadline:
                    raise
                continue
            if stop is not None:
                imagestore.check_stop(stop)
            return process.returncode, (stderr or b"")[-STDERR_TAIL_BYTES:], (stdout or b"")[-STDERR_TAIL_BYTES:]
    except imagestore.Stopped:
        _kill_pull(process)
        raise
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired as exc:
            _kill_pull(process)
            stdout, stderr = exc.stdout, exc.stderr
        return None, (stderr or b"")[-STDERR_TAIL_BYTES:], (stdout or b"")[-STDERR_TAIL_BYTES:]


def pull(root, grant, image, *, native=None, wait_seconds=REQUEST_WAIT_SECONDS, record_cache_hit=True,
         check_seconds=None, now=None, stop=None, sleep=time.sleep, monotonic=time.monotonic):
    """Make `image` present in the daemon cache, and, for a floating tag, as new as its registry's (checked at most
    every `check_seconds`, else server.toml's `image_check_seconds`). Returns {"image_id", "pulled", "refreshed",
    "repo_digest", "checked_at"} and `check_failed` (the reason) when the registry could not be asked: the image in
    the daemon is then used as it is.

    With `record_cache_hit` false an image already in the daemon and checked within the interval (or pinned) is
    answered at once: no flock (another grant's pull or build may hold it for minutes), no admission and no job
    record. Only a pull job record makes an image one of the grant's (`grant_image_ids`, which the broker shows the
    run), so a caller that needs that, a broker pull, keeps the default. A run's runner image is shown to the broker
    by the run spec and the run container, and the release never removes a pulled image, so the `image` command
    passes false (protocol §5).
    """
    root = Path(root)
    grant = _as_grant(grant)
    reference = normalize_reference(image)
    local_id = imageid.is_digest_ref(reference)
    pinned = local_id or "@sha256:" in reference
    native = native or Native()
    clock = now if now is not None else time.time

    def check_active():
        if stop is not None:
            imagestore.check_stop(stop)

    check_active()
    if local_id and getattr(native, "docker", None) is not None:
        # An image given by its config digest: the daemon may call it by another id (containerd image store).
        # Looked up before the flock: reading images for it can take a while, and others wait on the flock.
        reference = imageid.resolve(root, native.docker, reference) or reference
    interval = 0 if pinned else _check_seconds(root, check_seconds)
    cache = imageownership.cache_path(root)
    if not record_cache_hit:
        cached = _cached(root, grant, native, reference)
        record = {} if pinned else _read_check(root, reference)
        if cached is not None and (pinned or _check_is_fresh(record, interval, clock(), cached["image_id"])):
            check_active()
            imageownership.note_use(cache, cached["object"], clock())
            return _reply(_checked_identity(cached["object"]), False, False,
                          _digest_of(cached["object"], reference, pinned, record),
                          None if pinned else record.get("checked_at"))
    with preparation_lock(root, grant, wait_seconds, stop=check_active, native=native, sleep=sleep,
                          monotonic=monotonic):
        check_active()
        _admit(root, grant, native)
        job = _new_job(root, grant, "pull", reference=reference, cache_hit=False)
        _publish(root, grant, job)  # the intent; the flock stays held until the terminal record
        try:
            image_object = native.image_inspect(reference)
            previous = image_object.get("Id") if isinstance(image_object, dict) else None
            before_object = image_object
            record = {} if pinned else _read_check(root, reference)
            # another grant may have checked it while this one waited for the flock
            check_active()
            if image_object is not None and (pinned or _check_is_fresh(record, interval, clock(), previous)):
                job["cache_hit"] = True
                image_id = _checked_identity(image_object)
                job.update(state="succeeded", image_id=image_id)
                imageownership.note_use(cache, image_object, clock())
                return _reply(image_id, False, False, _digest_of(image_object, reference, pinned, record),
                              None if pinned else record.get("checked_at"))
            if local_id:
                reason = "local_image_missing"
                bare_id = image.rsplit("/", 1)[-1]
                job.update(state="failed", error_code="image_pull_failed", reason=reason)
                raise PreparationError("image_pull_failed",
                                       f"image {bare_id} is not present on {socket.gethostname()}; "
                                       "a bare image ID cannot be pulled — "
                                       "refer to it as name@sha256:<manifest digest> or name:tag",
                                       EXIT_INFRASTRUCTURE, details={"reason": reason})
            previous_ids = imageownership.before_pull(native.store_docker(), cache, stop)
            process = native.spawn_pull(reference, PLATFORM)
            job.update(pid=process.pid, pid_start_ticks=process_start_ticks(process.pid))
            _write_job(root, job)
            exit_code, stderr, stdout = _wait_pull(process, PULL_SECONDS, stop)
            if exit_code is not None and exit_code == 0:
                image_object = native.image_inspect(reference)
                check_active()
                if image_object is None:
                    job.update(state="failed", error_code="image_pull_failed", reason="absent_after_pull")
                    raise PreparationError("image_pull_failed", "Image is absent after a successful pull",
                                           EXIT_INFRASTRUCTURE, details={"reason": "absent_after_pull"})
                image_id = _checked_identity(image_object)
                manifest_ref = None
                if pinned:
                    digest = _digest_of(image_object, reference, True, {})
                    refreshed = False
                else:
                    manifest = _pull_manifest(stdout)
                    digest = repo_digest(image_object, reference, manifest)
                    if manifest and digest and digest.rsplit("@", 1)[1] == manifest:
                        manifest_ref = digest
                    # newer: another image, or another manifest of the same one
                    before = _digest_of(before_object, reference, False, record) if before_object else None
                    refreshed = previous is not None and (previous != image_id or bool(
                        before and digest and before != digest))
                    record = {"reference": reference, "image_id": image_id, "checked_at": utc_now(),
                              "checked_epoch": clock(), "repo_digest": digest}
                    _write_check(root, record)
                if b"Status: Downloaded newer image for " in stdout:
                    imageownership.note_pull(cache, root, image_object, reference, digest, previous_ids, clock())
                imageownership.note_use(cache, image_object, clock(), previous=before_object,
                                        before=previous_ids, manifest_ref=manifest_ref)
                job.update(state="succeeded", image_id=image_id, refreshed=refreshed)
                return _reply(image_id, previous is None or refreshed, refreshed, digest,
                              None if pinned else record["checked_at"])
            # The pull failed, or did not end by its deadline. The image the daemon had before it, by its id, is the
            # run's when it is still there (the tag may have moved): the registry could not be asked, and the reply
            # says so. Else the preparation fails; a pull past its deadline that may have changed the daemon (the tag
            # moved or is gone) stays unknown.
            kept = native.image_inspect(previous) if previous else None
            if exit_code is None:
                now_object = native.image_inspect(reference)
                if kept is None or not isinstance(now_object, dict) or now_object.get("Id") != previous:
                    job.update(state="unknown", error_code="image_pull_timeout", unknown_epoch=clock())
                    raise PreparationError("image_pull_timeout", "docker pull exceeded its deadline and was stopped",
                                           EXIT_INFRASTRUCTURE)
                reason = "pull_timeout"
            else:
                reason = pull_reason(stderr)
                _note_native_failure(root, grant, native, "image_pull_failed", stderr.decode("utf-8", "replace"))
            if kept is None:
                cause = pull_cause(stderr)
                job.update(state="failed", error_code="image_pull_failed", reason=reason, native_exit=exit_code)
                raise PreparationError("image_pull_failed",
                                       f"docker pull failed ({reason})" + (f": {cause}" if cause else ""),
                                       EXIT_INFRASTRUCTURE,
                                       details={"reason": reason, "exit_code": exit_code, "cause": cause})
            image_id = _checked_identity(kept)
            imageownership.note_use(cache, kept, clock())
            if not pinned:
                _write_check(root, dict(record, reference=reference, failed_at=utc_now(), failed_epoch=clock(),
                                        failure=reason))
            job.update(state="succeeded", image_id=image_id, cache_hit=True, check_failed=reason,
                       native_exit=exit_code)
            reply = _reply(image_id, False, False, _digest_of(kept, reference, pinned, record),
                           None if pinned or record.get("image_id") != image_id else record.get("checked_at"))
            reply["check_failed"] = reason
            return reply
        except imagestore.Stopped:
            job.update(state="failed", error_code="image_pull_stopped")
            raise
        except PreparationError as error:
            if job["state"] == "running":
                job.update(state="failed", error_code=error.code)
            raise
        except Exception as error:
            job.update(state="failed", error_code="image_pull_failed")
            raise PreparationError("image_pull_failed", f"Image pull failed: {type(error).__name__}",
                                   EXIT_INFRASTRUCTURE) from error
        finally:
            if job["state"] == "running":
                job.update(state="failed", error_code="image_pull_failed")
            job["finished_at"] = utc_now()
            _write_job(root, job)


def _digest_of(image_object, reference, pinned, record):
    """The registry digest of the image the reply names: the pinned reference's own; the check's when the check found
    this very image; else the one the image holds for the repository (None when it cannot say)."""
    if pinned and "@" in reference:
        return reference
    identity = image_object.get("Id") if isinstance(image_object, dict) else None
    stored = record.get("repo_digest") if not pinned and record.get("image_id") == identity else None
    held = [d for d in (image_object or {}).get("RepoDigests") or [] if isinstance(d, str) and "@" in d
            and _same_repository(d.split("@", 1)[0], _repository(reference))]
    if stored and any(d.split("@", 1)[1] == stored.split("@", 1)[-1] for d in held):
        return stored  # the check's manifest, while the image still holds it
    return repo_digest(image_object, reference)


def _reply(image_id, pulled, refreshed, digest, checked_at):
    return {"image_id": image_id, "pulled": pulled, "refreshed": refreshed, "repo_digest": digest,
            "checked_at": checked_at}


# ---------------------------------------------------------------- build


@dataclass
class BuildOptions:
    dockerfile: str = "Dockerfile"
    tags: list = field(default_factory=list)
    buildargs: dict = field(default_factory=dict)
    labels: dict = field(default_factory=dict)
    target: str = ""
    nocache: bool = False
    network_none: bool = False
    quiet: bool = False


_ZERO_QUERY_KEYS = ("cpuperiod", "cpuquota", "cpushares", "memory", "memswap", "shmsize")
_EMPTY_QUERY_KEYS = ("cgroupparent", "cpusetcpus", "cpusetmems", "extrahosts")
_EMPTY_JSON_KEYS = ("cachefrom", "ulimits")
_BUILD_QUERY_KEYS = {"dockerfile", "t", "rm", "forcerm", "nocache", "pull", "buildargs", "labels", "target",
                     "platform", "version", "networkmode", "q", "session"}
_TRUE = ("1", "true", "True")
RESERVED_LABELS = "progon."  # the namespace of the server's own labels
MAX_DOCKERFILE = 4 * 1024 * 1024  # bytes; it is read whole for its labels


def _build_refusal(code, message, field_name=None):
    details = {"field": field_name} if field_name else {}
    return PreparationError(code, message, EXIT_USAGE, details=details)


def parse_build_query(query):
    """Validate the query of a Docker API `POST /build`. Resources come from the grant, never from the caller."""
    query = {k: list(v) for k, v in query.items()}
    for key in _ZERO_QUERY_KEYS:
        values = query.pop(key, [""])
        if values not in ([""], ["0"], ["0.0"]):
            raise _build_refusal("build_limits_from_grant", "Build CPU/memory limits come from the grant; remove them", key)
    for key in _EMPTY_QUERY_KEYS:
        if query.pop(key, [""]) not in ([""], ["[]"], ["null"]):
            raise _build_refusal("unsupported_build_option", "Host, cgroup and cpuset build options are refused", key)
    for key in _EMPTY_JSON_KEYS:
        values = query.pop(key, ["null"])
        try:
            empty = len(values) == 1 and json.loads(values[0] or "null") in (None, [], {})
        except ValueError:
            empty = False
        if not empty:
            raise _build_refusal("unsupported_build_option", "Cache and ulimit overrides are refused", key)
    unknown = sorted(set(query) - _BUILD_QUERY_KEYS)
    if unknown:
        raise _build_refusal("unsupported_build_option", "Unsupported build option", unknown[0][:64])
    if any(len(values) != 1 for key, values in query.items() if key != "t"):
        raise _build_refusal("invalid_build", "Pass each build option once; only tags repeat")

    def value(key, default=""):
        return query.get(key, [default])[0]

    if value("version", "1") not in ("", "1"):
        raise _build_refusal("buildkit_unsupported", "BuildKit sessions are not supported; use DOCKER_BUILDKIT=0", "version")
    if value("session"):
        raise _build_refusal("buildkit_unsupported", "BuildKit sessions are not supported; use DOCKER_BUILDKIT=0", "session")
    if value("pull", "0") in _TRUE:
        raise _build_refusal("unsupported_build_option", "--pull is refused; cached base images are reused", "pull")
    if value("platform") not in ("", PLATFORM):
        raise _build_refusal("unsupported_image_platform", "Only linux/amd64 builds are supported", "platform")
    network = value("networkmode", "default")
    if network not in ("", "default", "bridge", "none"):
        raise _build_refusal("unsafe_build_network", "Build network must be default or none", "networkmode")
    dockerfile = value("dockerfile", "Dockerfile") or "Dockerfile"
    if dockerfile.startswith("/") or ".." in dockerfile.split("/") or "\x00" in dockerfile:
        raise _build_refusal("invalid_build", "Dockerfile must be a relative path inside the context", "dockerfile")
    tags = query.get("t", [])
    if len(tags) > MAX_BUILD_TAGS or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}", t) for t in tags):
        raise _build_refusal("invalid_build", "Use at most eight valid tags", "t")
    try:
        buildargs = json.loads(value("buildargs") or "{}") or {}
        labels = json.loads(value("labels") or "{}") or {}
    except ValueError:
        raise _build_refusal("invalid_build", "buildargs and labels must be JSON objects") from None
    if (not isinstance(buildargs, dict) or not isinstance(labels, dict) or len(buildargs) > MAX_BUILD_ARGS
            or len(labels) > MAX_BUILD_LABELS
            or any(not isinstance(v, (str, type(None))) for v in buildargs.values())
            or any(not isinstance(v, str) for v in labels.values())):
        raise _build_refusal("invalid_build", "buildargs and labels must be small string maps")
    if any(key.startswith(RESERVED_LABELS) for key in labels):
        raise _build_refusal("invalid_build", "Labels in the progon. namespace are reserved", "labels")
    return BuildOptions(dockerfile=posixpath.normpath(dockerfile), tags=tags, buildargs=buildargs, labels=labels,
                        target=value("target"), nocache=value("nocache", "0") in _TRUE,
                        network_none=network == "none", quiet=value("q", "0") in _TRUE)


def validate_context(raw, limit_bytes):
    """Check the received tar (any compression Docker accepts). Returns the set of regular file names."""
    if len(raw) > MAX_BUILD_BODY:
        raise _context_refusal("transfer_limit")
    files, names, total = set(), set(), 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
            for member in archive:
                original = member.name
                name = posixpath.normpath(original)
                if name == "." and member.isdir():
                    continue
                if original.startswith("/"):
                    raise _context_refusal("absolute_path", original)
                if ".." in original.split("/") or name.startswith("../") or name in ("", "..", "."):
                    raise _context_refusal("parent_traversal", original)
                if "\x00" in original:
                    raise _context_refusal("nul_in_path", original)
                if any(part in PROTECTED_CONTEXT_NAMES for part in name.split("/")):
                    raise _context_refusal("protected_name", original)
                if not (member.isfile() or member.isdir()):
                    raise _context_refusal("unsupported_member_type", original)
                if member.sparse is not None or any(k.startswith("GNU.sparse") for k in member.pax_headers):
                    raise _context_refusal("sparse_member", original)
                if member.mode & 0o6000:
                    raise _context_refusal("setuid_setgid_mode", original)
                if name in names:
                    raise _context_refusal("duplicate_member", original)
                names.add(name)
                if len(names) > MAX_BUILD_MEMBERS:
                    raise _context_refusal("member_count_limit")
                total += member.size
                if total > limit_bytes:
                    raise _context_refusal("unpacked_limit")
                if member.isfile():
                    files.add(name)
    except PreparationError:
        raise
    except (tarfile.TarError, OSError, ValueError, EOFError):
        raise _context_refusal("malformed_archive") from None
    if not names:
        raise _context_refusal("empty_context")
    return files


def refuse_reserved_labels(raw, dockerfile_name):
    """Refuse a Dockerfile of the validated context `raw` that writes a label of the `progon.` namespace, as the same
    label in the query is refused: the server knows a grant's images by them. A key written through a variable is not
    seen here; the step it makes is recorded as what it is, a step of this root's build (buildcache.steps)."""
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
            member = next((m for m in archive if m.isfile() and posixpath.normpath(m.name) == dockerfile_name), None)
            data = archive.extractfile(member).read(MAX_DOCKERFILE + 1) if member is not None else b""
    except (tarfile.TarError, OSError, ValueError, EOFError):
        raise _context_refusal("malformed_archive") from None
    if len(data) > MAX_DOCKERFILE:
        raise _build_refusal("invalid_build", "The Dockerfile is longer than %d bytes" % MAX_DOCKERFILE, "dockerfile")
    for key in dockerfile.label_keys(data.decode("utf-8", errors="replace")):
        if key.startswith(RESERVED_LABELS):
            raise _build_refusal("invalid_build", f"Labels in the progon. namespace are reserved: LABEL {key[:64]}",
                                 "labels")


def _context_refusal(rule, member=None):
    details = {"rule": rule}
    if member is not None:
        details["member"] = json.dumps(member)[1:-1][:240]
    return PreparationError("invalid_build_context", f"Build context refused: {rule}", EXIT_USAGE, details=details)


def build_caps(limit_cpu, limit_memory, used_cpu, used_memory):
    """Build step caps: the grant remainder minus the headroom of one default create, when that still builds."""
    remainder_cpu = limit_cpu - used_cpu
    remainder_memory = limit_memory - used_memory
    if remainder_cpu <= 1e-9 or remainder_memory < MIN_BUILD_MEMORY:
        raise PreparationError("build_budget_exceeded", "No CPU or memory left in the grant for a build", EXIT_CAPACITY,
                               details={"remainder_cpu": round(remainder_cpu, 3),
                                        "remainder_memory_bytes": int(remainder_memory)})
    cpu = remainder_cpu - CREATE_HEADROOM_CPU
    memory = remainder_memory - CREATE_HEADROOM_MEMORY
    if cpu > 0 and memory >= MIN_BUILD_MEMORY:
        return cpu, int(memory)
    return remainder_cpu, int(remainder_memory)


def _swallowing_output(on_output):
    """Build output goes to the caller; a caller that went away does not stop the build."""
    broken = []

    def write(chunk):
        if broken:
            return
        try:
            on_output(chunk)
        except OSError:
            broken.append(True)

    return write


def build(root, grant, context, options, *, native, caps, network, on_output, wait_seconds=REQUEST_WAIT_SECONDS,
          budget=None, monotonic=time.monotonic, sleep=time.sleep):
    """Build an image for the grant. `caps()` returns (cpu, memory_bytes) and is called under the flock and under
    `budget` (the broker's budget lock, a context manager): the caps and the published reservation of the build are
    one step against the broker's creates and starts, which check the budget under the same lock."""
    root = Path(root)
    grant = _as_grant(grant)
    files = validate_context(context, min(MAX_BUILD_UNPACKED, grant.disk_bytes))
    if options.dockerfile not in files:
        raise _context_refusal("dockerfile_missing", options.dockerfile)
    refuse_reserved_labels(context, options.dockerfile)
    output = _swallowing_output(on_output)
    write = buildcache.StepTap(output)
    deadline = monotonic() + wait_seconds
    report_wait = imagestore.wait_status(monotonic, lambda: output(b'{"status":"Waiting for image preparation"}\n'))
    with preparation_lock(root, grant, wait_seconds, stop=lambda: monotonic() >= deadline,
                          native=native, monotonic=monotonic, sleep=sleep, on_wait=report_wait), \
            contextlib.ExitStack() as stack:
        _admit(root, grant, native)
        _make_record_room(root, native)
        stack.enter_context(_reusing_steps(root, grant, native.store_docker(), deadline, output,
                                           monotonic=monotonic, sleep=sleep))
        with budget if budget is not None else contextlib.nullcontext():
            cpu, memory = caps()
            job_id = secrets.token_hex(12)
            tag = f"{image_namespace(grant.gid)}/build:{job_id}"
            job = _new_job(root, grant, "build", image_tag=tag, requested_tags=list(options.tags),
                           reservation={"cpu": cpu, "memory_bytes": memory}, **_in_process())
            job["job_id"] = job_id
            _publish(root, grant, job)  # the intent, complete with caps and reservation
        try:
            query = {
                "t": tag, "dockerfile": options.dockerfile, "buildargs": json.dumps(options.buildargs),
                "labels": json.dumps({**options.labels, **grant.labels, **imageownership.build_labels(root, grant.gid)}),
                "target": options.target or None,
                "nocache": "1" if options.nocache else None, "rm": "1", "forcerm": "1", "version": "1",
                # never `q`: the record needs the steps the output reports; the broker makes the quiet answer
                "networkmode": "none" if options.network_none else network,
                "cpuperiod": "100000", "cpuquota": str(int(cpu * 100000)), "memory": str(memory),
                "memswap": str(memory),
            }
            started = native.now()
            ended = False  # the daemon gave its verdict: the output reported every step it made
            try:
                native.build(query, context, write, BUILD_SECONDS)
                ended = True
            except (BuildFailed, DockerError):
                ended = True
                raise
            finally:
                # the steps it made are the root's build cache, a failed build's too (under its last step); the
                # steps with the grant's label are the grant's, which its release removes by these ids
                grant_steps = _record_cache(root, grant, native, tag, write, started)
                if grant_steps is not None:
                    job["grant_steps"] = grant_steps
                    if not ended or write.truncated:
                        # an output cut short (the daemon may build on) and a capped one may miss the stages beside
                        # the result: the release looks for them too (§6)
                        job["grant_steps_complete"] = False
            image_object = native.image_inspect(tag)
            if image_object is None:
                raise BuildFailed("built image is absent")
            image_id = _checked_identity(image_object)
            job.update(state="succeeded", image_id=image_id)
            return {"image_id": image_id, "image_tag": tag, "job_id": job_id}
        except PreparationError as error:
            job.update(state="failed", error_code=error.code)
            raise
        except BuildFailed as error:
            job.update(state="failed", error_code="image_build_failed")
            cause = failure_cause(str(error))
            _note_native_failure(root, grant, native, "image_build_failed", str(error))
            raise PreparationError("image_build_failed", "Image build failed" + (f": {cause}" if cause else ""),
                                   EXIT_INFRASTRUCTURE, details={"cause": cause}) from None
        except DockerError as error:
            job.update(state="failed", error_code="image_build_failed")
            cause = failure_cause(error.message)
            _note_native_failure(root, grant, native, "image_build_failed", error.message)
            raise PreparationError("image_build_failed", "Docker refused the build" + (f": {cause}" if cause else ""),
                                   EXIT_INFRASTRUCTURE, details={"http_status": error.status, "cause": cause}) from None
        except Exception as error:
            job.update(state="failed", error_code="image_build_failed")
            raise PreparationError("image_build_failed", f"Image build failed: {type(error).__name__}",
                                   EXIT_INFRASTRUCTURE) from error
        finally:
            if job["state"] == "running":
                job.update(state="failed", error_code="image_build_failed")
            job["finished_at"] = utc_now()
            _write_job(root, job)


def _record_cache(root, grant, native, tag, tap, started):
    """Under the flock, after a build: the untagged steps it made are entries of the root's build cache, the entries
    it reused marked used (buildcache). The walk starts at its result `tag` and at the end of every stage the daemon
    named (`tap`, a buildcache.StepTap: the stages a multi-stage build left beside the result), of a failed build also at
    the last step of the stage it stopped in; of a build whose daemon named no stage, at every step its output reported;
    a step the output reported as a cache hit is reused, never made. Nothing of it fails the build: a step left
    unrecorded (the daemon not answering, a full disk) is one the root does not know as its own, and stays.

    Returns the ids of the images the walks met that carry `progon.grant` of `grant` (the grant's: its result and the steps from
    `LABEL progon.grant` up, and every step of a build on one of the grant's own images), from the top down and newest
    start first; None when the walks did not end (the daemon not answering): the grant's images are then not known."""
    labelled = []
    try:
        known = {}

        def inspect(reference):
            if reference not in known:
                known[reference] = native.image_inspect(reference)
            return known[reference]

        seen, made, reused = set(), [], []
        if inspect(tag) is None:
            top = tap.unfinished(inspect)
            starts = ([(top, False)] if top is not None else []) + [(stage, False) for stage in reversed(tap.stages)]
        else:
            starts = [(tag, True)] + [(step, False) for step in reversed(tap.stages or tap.reported)]
        for start, named in starts:
            more, again = buildcache.steps(inspect, start, started, grant_id=grant.gid, named_start=named,
                                           seen=seen, labelled=labelled, tap=tap)
            made.extend(more)
            reused.extend(again)
    except Exception:  # noqa: BLE001 - the build's own outcome stands, whatever the record does
        return None
    try:
        hits = [step for step in made if buildcache.short_id(step[0]) in tap.cached]
        made = [step for step in made if buildcache.short_id(step[0]) not in tap.cached]
        reused.extend(step[0] for step in hits)
        if tap.truncated:
            made = []  # which of them were cache hits, maybe on another root's steps, is not known
        buildcache.record(root, made, reused, native.now(), _docker_device(root, native))
    except Exception:  # noqa: BLE001 - the build's own outcome stands, whatever the record does
        pass
    return [image_id for image_id in labelled if isinstance(image_id, str) and _SHA256_ID.fullmatch(image_id)]


def _docker_device(root, native):
    """The filesystem the daemon keeps its images on (`st_dev`), or None when the daemon does not say."""
    from progon_server.errors import ProgonError
    try:
        docker = native.store_docker()
        return buildcache.device(docker.daemon_info(), configured_image_directory(root)) if docker is not None else None
    except (DockerError, ProgonError, OSError):
        return None


# ---------------------------------------------------------------- derived runner image

MAX_SETUP_COMMANDS = 32
MAX_SETUP_BYTES = 64 * 1024


def setup_dockerfile(reference, commands):
    """The Dockerfile of a runner image: `reference` plus `commands`, each run by sh as root.

    The commands go in JSON exec form, which keeps a newline or a quote of one command inside it.
    """
    if (not isinstance(commands, list) or not commands or len(commands) > MAX_SETUP_COMMANDS
            or not all(isinstance(c, str) and c.strip() and "\0" not in c for c in commands)
            or sum(len(c) for c in commands) > MAX_SETUP_BYTES):
        raise PreparationError("invalid_setup", "setup must be 1..%d shell commands, %d bytes at most"
                               % (MAX_SETUP_COMMANDS, MAX_SETUP_BYTES), EXIT_USAGE, details={"field": "setup"})
    lines = [f"FROM {reference}", "USER root"]
    lines += ["RUN " + json.dumps(["/bin/sh", "-c", command]) for command in commands]
    return "\n".join(lines) + "\n"


def derive(root, grant, reference, commands, network, *, native=None, on_output=None):
    """Build the runner image of a grant: the pulled `reference` plus the setup `commands`, run as root.

    Before the runner starts, the whole grant is free, so the build gets its CPU and memory. `network` is `grant`
    (the builder can reach the network, to install packages) or `none`. The image is the grant's own, tagged
    `pg-<grant>/build:<job>`, removed with the grant; the daemon's layer cache keeps the next run fast.
    Returns {"image_id", "image_tag", "job_id"}.
    """
    grant = _as_grant(grant)
    reference = normalize_reference(reference)
    dockerfile = setup_dockerfile(reference, commands).encode()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        member = tarfile.TarInfo("Dockerfile")
        member.size = len(dockerfile)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(dockerfile))
    options = BuildOptions(dockerfile="Dockerfile", network_none=network != "grant")
    return build(root, grant, stream.getvalue(), options, native=native or Native(),
                 caps=lambda: build_caps(grant.cpu, grant.memory_bytes, 0, 0),
                 network="default", on_output=on_output or (lambda chunk: None))


# ---------------------------------------------------------------- commit


def commit(root, grant, container_id, *, requested, pause, comment, author, native, wait_seconds=REQUEST_WAIT_SECONDS):
    """Commit one of the grant's containers to a grant-local image; `requested` becomes its alias."""
    root = Path(root)
    grant = _as_grant(grant)
    with preparation_lock(root, grant, wait_seconds, native=native):
        _admit(root, grant, native)
        job_id = secrets.token_hex(12)
        repo = f"{image_namespace(grant.gid)}/commit"
        job = _new_job(root, grant, "commit", image_tag=f"{repo}:{job_id}", container_id=container_id,
                       requested_tags=[requested] if requested else [], **_in_process())
        job["job_id"] = job_id
        _publish(root, grant, job)
        try:
            made = native.commit(container_id, repo, job_id, pause, comment, author)
            if isinstance(made, str) and _SHA256_ID.fullmatch(made):
                job["image_id"] = made  # whatever the inspect below says: the release removes the image by it
            image_object = native.image_inspect(job["image_tag"])
            if image_object is None:
                raise PreparationError("image_commit_failed", "Committed image is absent", EXIT_INFRASTRUCTURE)
            image_id = _checked_identity(image_object)
            job.update(state="succeeded", image_id=image_id)
            return {"image_id": image_id, "image_tag": job["image_tag"], "job_id": job_id}
        except PreparationError as error:
            job.update(state="failed", error_code=error.code)
            raise
        except DockerError as error:
            job.update(state="failed", error_code="image_commit_failed")
            _note_native_failure(root, grant, native, "image_commit_failed", error.message)
            raise PreparationError("image_commit_failed", "Docker refused the commit", EXIT_INFRASTRUCTURE,
                                   details={"http_status": error.status}) from None
        except Exception as error:
            job.update(state="failed", error_code="image_commit_failed")
            raise PreparationError("image_commit_failed", f"Commit failed: {type(error).__name__}",
                                   EXIT_INFRASTRUCTURE) from error
        finally:
            if job["state"] == "running":
                job.update(state="failed", error_code="image_commit_failed")
            job["finished_at"] = utc_now()
            _write_job(root, job)


# ---------------------------------------------------------------- load


def load(root, grant, archive, *, native, wait_seconds=REQUEST_WAIT_SECONDS):
    """Load a checked archive (imageload.Archive) under the grant's names. Returns {"job_id", "images"}.

    Every image of the archive is named `pg-<grant>/load:<job>-<n>` in the daemon; the names the archive gave are
    the grant's aliases of it (`requested`). `images`: [{"tag", "id", "requested"}] in the archive's order.
    """
    root = Path(root)
    grant = _as_grant(grant)
    with preparation_lock(root, grant, wait_seconds, native=native):
        _admit(root, grant, native, spool_bytes=archive.allocated_on(root))
        job_id = secrets.token_hex(12)
        archive.name(image_namespace(grant.gid), job_id)
        images = [{"tag": image.tag, "id": None, "requested": list(image.requested)} for image in archive.images]
        job = _new_job(root, grant, "load", images=images, bytes=archive.size, **_in_process())
        job["job_id"] = job_id
        _publish(root, grant, job)
        try:
            native.load(archive.rewritten(), LOAD_SECONDS)
            for image in images:
                image_object = native.image_inspect(image["tag"])
                if image_object is None:
                    raise LoadFailed("loaded image %s is absent" % image["tag"])
                image["id"] = _checked_identity(image_object)
            job.update(state="succeeded", image_id=images[0]["id"])
            return {"job_id": job_id, "images": [dict(image) for image in images]}
        except PreparationError as error:
            job.update(state="failed", error_code=error.code)
            raise
        except LoadFailed as error:
            job.update(state="failed", error_code="image_load_failed")
            _note_native_failure(root, grant, native, "image_load_failed", str(error))
            raise PreparationError("image_load_failed", "Docker refused the image archive: %s" % str(error)[:300],
                                   EXIT_INFRASTRUCTURE, details={"error": str(error)[:500]}) from None
        except Exception as error:
            job.update(state="failed", error_code="image_load_failed")
            raise PreparationError("image_load_failed", f"Image load failed: {type(error).__name__}",
                                   EXIT_INFRASTRUCTURE) from error
        finally:
            if job["state"] == "running":
                job.update(state="failed", error_code="image_load_failed")
            job["finished_at"] = utc_now()
            _write_job(root, job)
