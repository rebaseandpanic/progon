"""Release, expiry cleanup and garbage collection.

Cleanup order: broker components of the grant (broker, gateway, relay) first, then
containers, networks and volumes found by label, NuGet publish, the root reclaim
helper for directories left by other uids, and finally the workdir. A cleanup that
cannot finish leaves `cleanup_pending` set; `release` and `gc` retry it.

Release and expiry close the grant to image preparation (`closing`) before the
broker cleanup and do not take the VM-wide preparation flock (protocol §5): an image
preparation of another grant never delays them. A pending image preparation of the
grant refuses release with `preparation_pending` and leaves an expiring grant
`expired`; both keep `cleanup_pending`, so gc finishes the cleanup. One cleanup of a
grant runs at a time (`store.cleanup_lock`).
"""

import json
import os
import shutil
import stat

from . import grants, hostimage, nuget, preparation, store
from .broker.context import image_namespace
from .errors import ProgonError, from_component

LABEL_RECLAIM = "progon.reclaim"
RECLAIM_TIMEOUT_SECONDS = 120
# A missing reclaim image is pulled within this bound; the release holds the grant lock meanwhile.
RECLAIM_PULL_SECONDS = 300
SECONDS_PER_DAY = 86400
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# Runs as root (CHOWN and DAC_READ_SEARCH only) inside the reclaim helper container.
# It gives every directory below the workdir back to the server uid; the server can
# then delete any file in them. Files are not touched, symlinks are never followed,
# and the walk stays on one device.
RECLAIM_SCRIPT = r"""
import os, stat, sys

DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

def fail(reason):
    sys.stdout.write(reason)
    sys.stdout.flush()
    raise SystemExit(3)

def visit(dir_fd, device, uid, gid):
    for name in os.listdir(dir_fd):
        try:
            info = os.lstat(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        if info.st_dev != device:
            fail("device")
        child = os.open(name, DIRECTORY, dir_fd=dir_fd)
        try:
            opened = os.fstat(child)
            if opened.st_ino != info.st_ino or opened.st_dev != device:
                fail("changed")
            if opened.st_uid != uid:
                os.fchown(child, uid, gid)
            visit(child, device, uid, gid)
        finally:
            os.close(child)

top = os.open(sys.argv[1], DIRECTORY)
uid, gid = int(sys.argv[2]), int(sys.argv[3])
top_info = os.fstat(top)
if top_info.st_uid != uid:
    os.fchown(top, uid, gid)
visit(top, top_info.st_dev, uid, gid)
sys.stdout.write("ok")
"""


# ---- release ----------------------------------------------------------------

def release(ctx, gid, token):
    with store.grant_lock(ctx.root, gid):
        grant = grants.authenticate(ctx, gid, token)
        grants.reconcile(ctx, grant)
        store.write_grant(ctx.root, grant)
    if grants.is_terminal(grant) and not grant.get("cleanup_pending") and not os.path.lexists(grant["workdir"]):
        return {"state": grant["state"]}
    state = cleanup(ctx, gid, "released")
    return {"state": state}


def cleanup(ctx, gid, final_state):
    """Remove everything the grant holds; returns the grant's final state.

    The grant is closed to image preparation (`closing`) before anything is removed, and
    `preparation.cleanup_fence` then refuses while a preparation of the grant is pending:
    no pull, build or commit of the grant can run during the Docker cleanup. The VM-wide
    preparation flock is not taken. NuGet publish and workdir removal follow.
    """
    with store.cleanup_lock(ctx.root, gid):
        with store.grant_lock(ctx.root, gid):
            snapshot = store.read_grant(ctx.root, gid)
            if snapshot is None:
                raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
            if not grants.is_terminal(snapshot) and not snapshot.get("closing"):
                snapshot["closing"] = final_state
                store.write_grant(ctx.root, snapshot)
        try:
            preparation.cleanup_fence(ctx.root, gid)
        except preparation.PreparationError as exc:
            refusal = from_component(exc)
            with store.grant_lock(ctx.root, gid):
                pending = _cleanup_failed(ctx, store.read_grant(ctx.root, gid), final_state, refusal)
            # An expiring grant is closed now (no new preparation is admitted); gc retries the cleanup.
            raise pending if final_state == "expired" else refusal
        broker_error = None
        try:
            ctx.broker.cleanup(ctx.root, snapshot)
        except Exception as exc:  # any failure of the component leaves the cleanup pending
            broker_error = exc
        with store.grant_lock(ctx.root, gid):
            grant = store.read_grant(ctx.root, gid)
            try:
                if broker_error is not None:
                    known = from_component(broker_error)
                    raise ProgonError(known.code if known else "broker_failed", "broker cleanup failed: %s: %s"
                                      % (type(broker_error).__name__, broker_error))
                grants.reconcile(ctx, grant)
                _remove_docker_objects(ctx, grant)
            except ProgonError as exc:
                raise _cleanup_failed(ctx, grant, final_state, exc)
            store.write_grant(ctx.root, grant)
        with store.grant_lock(ctx.root, gid):
            grant = store.read_grant(ctx.root, gid)
            try:
                _remove_files(ctx, grant)
            except ProgonError as exc:
                raise _cleanup_failed(ctx, grant, final_state, exc)
            grant["cleanup_pending"] = False
            if not grants.is_terminal(grant):
                _finish(ctx, grant, final_state)
            grants.record(ctx, grant, "cleaned")
            store.write_grant(ctx.root, grant)
            return grant["state"]


def _cleanup_failed(ctx, grant, final_state, exc):
    """Store the grant as cleanup_pending (expired when it was expiring); returns the cleanup_pending error."""
    grant["cleanup_pending"] = True
    if final_state == "expired" and not grants.is_terminal(grant):
        _finish(ctx, grant, "expired")
    grants.record(ctx, grant, "cleanup_failed", exc.message, exc.code)
    store.write_grant(ctx.root, grant)
    return ProgonError("cleanup_pending", "cleanup is not complete: %s" % exc.message,
                       {"grant_id": grant["grant_id"], "cause": exc.code, **exc.details})


def _finish(ctx, grant, state):
    grant["state"] = state
    grant["released_at"] = store.iso(ctx.now())
    grants.record(ctx, grant, state)


def _remove_files(ctx, grant):
    workdir = grants.workdir_of(ctx, grant["grant_id"])
    if (grant.get("spec") or {}).get("nuget_cache") and _is_real_directory(workdir / "nuget"):
        try:
            published = nuget.publish(ctx.root, workdir)
            grants.record(ctx, grant, "nuget_published", "%d packages" % published)
        except (OSError, ProgonError, ValueError) as exc:
            grants.record(ctx, grant, "nuget_publish_failed", str(exc), "nuget_publish_failed")
    _remove_workdir(ctx, grant, workdir)
    uploads = store.uploads_dir(ctx.root, grant["grant_id"])  # what an interrupted upload left (server's own)
    if uploads.is_symlink():
        uploads.unlink()
    elif uploads.exists():
        shutil.rmtree(uploads)


def _remove_docker_objects(ctx, grant):
    gid = grant["grant_id"]
    label = "%s=%s" % (grants.LABEL_GRANT, gid)
    docker = ctx.docker
    for cid in sorted(set(grant["containers"]) | set(docker.list_containers(label))):
        info = docker.inspect_container(cid)
        if info is not None and _ours(grant, (info.get("Config") or {}).get("Labels")):
            store.keep_container_state(grant, store.container_state(info, gid, ctx.now()))
            docker.remove_container(info["Id"])
    for ref in sorted(set(grant["networks"]) | set(docker.list_networks(label))):
        info = docker.inspect_network(ref)
        if info is not None and _ours(grant, info.get("Labels")):
            docker.remove_network(info.get("Id") or ref)
    for ref in sorted(set(grant["volumes"]) | set(docker.list_volumes(label))):
        info = docker.inspect_volume(ref)
        if info is not None and _ours(grant, info.get("Labels")):
            docker.remove_volume(info.get("Name") or ref)
    remaining = docker.list_containers(label) + docker.list_networks(label) + docker.list_volumes(label)
    if remaining:
        raise ProgonError("cleanup_pending", "docker objects of the grant remain", {"remaining": len(remaining)})
    _remove_images(ctx, grant, label)


def _remove_images(ctx, grant, label):
    """Images the grant built or committed through the broker carry its label; shared pulls do not. Every tag in the
    grant's namespace `pg-<12>/` (its builds, commits and loaded archives) is removed too, by tag and unforced: a
    loaded image carries the labels its archive gave it, and its content may be another image's as well."""
    for image_id in ctx.docker.list_images(label):
        info = ctx.docker.image_inspect(image_id)
        found = ((info or {}).get("Config") or {}).get("Labels") or {}
        if found.get(grants.LABEL_GRANT) != grant["grant_id"]:
            continue
        if found.get(grants.LABEL_OWNER, grant["owner"]) != grant["owner"]:
            continue
        if not ctx.docker.remove_image(image_id):
            grants.record(ctx, grant, "image_remove_failed", image_id[:19], "image_remove_failed")
    for tag in ctx.docker.list_image_tags(image_namespace(grant["grant_id"]) + "/*"):
        if not ctx.docker.untag_image(tag):
            grants.record(ctx, grant, "image_remove_failed", tag[:80], "image_remove_failed")


def _ours(grant, found):
    found = found or {}
    return found.get(grants.LABEL_GRANT) == grant["grant_id"] and found.get(grants.LABEL_OWNER) == grant["owner"]


def _is_real_directory(path):
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


# ---- workdir removal ------------------------------------------------------------

def _remove_workdir(ctx, grant, workdir):
    gid = grant["grant_id"]
    if str(workdir) != grant["workdir"]:
        raise ProgonError("unsafe_path", "workdir path does not match the grant", {"grant_id": gid})
    try:
        info = workdir.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProgonError("unsafe_path", "workdir is not an owned directory", {"grant_id": gid})
    if not grant.get("removal_started"):
        _check_marker(grant, workdir)
        grant["removal_started"] = True
        store.write_grant(ctx.root, grant)
    if _prepare_removal(workdir):
        _run_reclaim_helper(ctx, grant, workdir)
        if _prepare_removal(workdir):
            raise ProgonError("reclaim_failed", "directories of other users remain after the reclaim helper",
                              {"grant_id": gid})
    shutil.rmtree(workdir)


def _check_marker(grant, workdir):
    try:
        fd = os.open(workdir / ".owner", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd) as handle:
            marker = json.load(handle)
    except (OSError, ValueError):
        raise ProgonError("ownership_mismatch", "workdir marker is missing or unreadable",
                          {"grant_id": grant["grant_id"]})
    if marker != {"grant_id": grant["grant_id"], "owner": grant["owner"]}:
        raise ProgonError("ownership_mismatch", "workdir marker does not match the grant",
                          {"grant_id": grant["grant_id"]})


def _prepare_removal(workdir):
    """Make owned directories writable; True when a directory of another uid exists."""
    uid = os.getuid()
    foreign = False

    def visit(dir_fd):
        nonlocal foreign
        for name in os.listdir(dir_fd):
            try:
                info = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            if info.st_uid != uid:
                foreign = True
                continue
            if info.st_mode & 0o700 != 0o700:
                os.chmod(name, stat.S_IMODE(info.st_mode) | 0o700, dir_fd=dir_fd)
            child = os.open(name, O_DIR, dir_fd=dir_fd)
            try:
                visit(child)
            finally:
                os.close(child)

    os.chmod(workdir, 0o700)
    top = os.open(workdir, O_DIR)
    try:
        visit(top)
    finally:
        os.close(top)
    return foreign


def _run_reclaim_helper(ctx, grant, workdir):
    gid = grant["grant_id"]
    docker = ctx.docker
    name = store.name_prefix(gid) + "reclaim"
    if any(c in str(workdir) for c in ",\n\r\t"):
        raise ProgonError("unsafe_path", "workdir path cannot be mounted", {"grant_id": gid})
    _drop_reclaim_helper(ctx, gid, name)
    image = _reclaim_image(ctx, grant)
    arguments = [
        "--name", name,
        "--label", "%s=%s" % (LABEL_RECLAIM, gid),
        "--network", "none",
        "--user", "0:0",
        "--cap-drop", "ALL",
        "--cap-add", "CHOWN",
        "--cap-add", "DAC_READ_SEARCH",
        "--security-opt", "no-new-privileges",
        "--pids-limit", "64",
        "--memory", "128m",
        "--memory-swap", "128m",
        "--cpus", "0.5",
        "--read-only",
        "--restart", "no",
        "--mount", "type=bind,src=%s,dst=/workspace" % workdir,
        image["Id"],
        "python3", "-B", "-c", RECLAIM_SCRIPT, "/workspace", str(os.getuid()), str(os.getgid()),
    ]
    cid = docker.create_container(arguments)
    try:
        docker.start(cid)
        exit_code = docker.wait(cid, RECLAIM_TIMEOUT_SECONDS)
        if exit_code is None:
            raise ProgonError("reclaim_failed", "reclaim helper did not finish in time", {"grant_id": gid})
        output, _ = docker.logs(cid, 256)
        if exit_code != 0 or output.strip() != b"ok":
            raise ProgonError("reclaim_failed", "reclaim helper failed",
                              {"grant_id": gid, "exit_code": exit_code, "reason": output.decode(errors="replace")[:64]})
        grants.record(ctx, grant, "reclaimed")
    finally:
        docker.remove_container(cid)


def _reclaim_image(ctx, grant):
    """The configured reclaim image, pulled when it is not on the host (someone else may have removed it)."""
    return hostimage.ensure(ctx, grant, ctx.config.reclaim_image, "reclaim_failed", "reclaim image",
                            "reclaim_image_pulled", RECLAIM_PULL_SECONDS)


def _drop_reclaim_helper(ctx, gid, name):
    info = ctx.docker.inspect_container(name)
    if info is None:
        return
    found = (info.get("Config") or {}).get("Labels") or {}
    if found.get(LABEL_RECLAIM) != gid:
        raise ProgonError("reclaim_failed", "reclaim helper name is taken by a foreign container", {"name": name})
    ctx.docker.remove_container(info["Id"])


# ---- gc ---------------------------------------------------------------------

def gc(ctx):
    """Expire grants past their deadlines, retry pending cleanups, drop old grant files."""
    removed = []
    pending = []
    now = ctx.now()
    retention = ctx.config.retention_days * SECONDS_PER_DAY
    for gid in store.list_grant_ids(ctx.root):
        grant = store.read_grant(ctx.root, gid)
        if grant is None:
            continue
        try:
            if (grant.get("cleanup_pending") or grant.get("closing")) and not grants.is_terminal(grant):
                # A release that could not finish (its caller is gone): the run is over, so finish it as released
                # instead of waiting for the grant's deadline (progon-13). A cleanup still running is refused by its
                # cleanup lock and retried by the next gc.
                cleanup(ctx, gid, grant.get("closing") or "released")
                removed.append({"grant_id": gid, "action": "cleaned"})
            elif not grants.is_terminal(grant):
                reason = grants.deadline_passed(ctx, grant)
                if reason is None or not _mark_expiring(ctx, gid, reason):
                    continue
                cleanup(ctx, gid, "expired")
                removed.append({"grant_id": gid, "action": "expired", "reason": reason})
            elif grant.get("cleanup_pending"):
                cleanup(ctx, gid, grant["state"])
                removed.append({"grant_id": gid, "action": "cleaned"})
            else:
                ended = store.epoch(grant.get("released_at") or grant["created_at"])
                if now - ended > retention:
                    with store.grant_lock(ctx.root, gid):
                        store.delete_grant(ctx.root, gid)
                    removed.append({"grant_id": gid, "action": "deleted"})
        except ProgonError as exc:
            pending.append({"grant_id": gid, "code": exc.code})
    return {"removed": removed, "pending": pending}


def _mark_expiring(ctx, gid, reason):
    """Re-check the deadline under the grant lock; True when the grant must expire."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        if grant is None or grants.is_terminal(grant) or grants.deadline_passed(ctx, grant) != reason:
            return False
        grants.record(ctx, grant, "expiring", "%s deadline passed" % reason, "grant_expired")
        store.write_grant(ctx.root, grant)
        return True
