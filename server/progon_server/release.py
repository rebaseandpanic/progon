"""Release, expiry cleanup and garbage collection.

Cleanup order: the executor of the grant's image stage ended (and kept from running until the
cleanup is done), broker components of the grant (broker, gateway, relay), then containers,
networks and volumes found by label (the stage's builder container and network among them), the
root reclaim helper for directories left by other uids, and finally the workdir, the stage's
records and the grant's lines of the disk ledger. Key images are never the grant's: they stay. A cleanup that
cannot finish leaves `cleanup_pending` set; `release` and `gc` retry it.

Release and expiry close the grant to image preparation (`closing`) before the
broker cleanup. Image removal tries the preparation and shared builder fences without
waiting (protocol §6); if busy, GC handles the images later. A pending image preparation of the
grant refuses release with `preparation_pending` and leaves an expiring grant
`expired`; both keep `cleanup_pending`, so gc finishes the cleanup. One cleanup of a
grant runs at a time (`store.cleanup_lock`).

A grant record that cannot be written (a full disk) does not stop a cleanup: the
grant's own objects are removed all the same, and the record left as it was makes the
next release, gc or command retry the cleanup, which then finds less to remove. Tree
walks keep one directory open at a time and no recursion, so no depth of a tree the run
made stops them.
"""

import bisect
import contextlib
import json
import os
import re
import stat
import sys
from pathlib import Path

from . import (buildcache, diskledger, grants, history, hostimage, imagestage, imagestore, preparation, sourceops,
               sourceroom, sourcestore, stats, store, tree, waits)
from .broker.context import image_namespace
from .errors import ProgonError, from_component

LABEL_RECLAIM = "progon.reclaim"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")  # an image id of a preparation record, passed to `docker image rm`
RECLAIM_TIMEOUT_SECONDS = 120
# A missing reclaim image is pulled within this bound; the release holds the grant lock meanwhile.
RECLAIM_PULL_SECONDS = 300
SECONDS_PER_DAY = 86400
O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
MARKER = ".owner"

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

def subdirectories(fd, device):
    found = []
    for name in os.listdir(fd):
        try:
            info = os.lstat(name, dir_fd=fd)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        if info.st_dev != device:
            fail("device")
        found.append((name, info.st_ino))
    return found

uid, gid = int(sys.argv[2]), int(sys.argv[3])
fd = os.open(sys.argv[1], DIRECTORY)
top = os.fstat(fd)
device = top.st_dev
if top.st_uid != uid:
    os.fchown(fd, uid, gid)
# One directory open at a time, no recursion: (inode, subdirectories not visited yet) from the top down.
stack = [(top.st_ino, subdirectories(fd, device))]
while stack:
    inode, pending = stack[-1]
    if pending:
        name, child_inode = pending.pop()
        child = os.open(name, DIRECTORY, dir_fd=fd)
        opened = os.fstat(child)
        if opened.st_ino != child_inode or opened.st_dev != device:
            fail("changed")
        if opened.st_uid != uid:
            os.fchown(child, uid, gid)
        os.close(fd)
        fd = child
        stack.append((child_inode, subdirectories(fd, device)))
        continue
    stack.pop()
    if stack:
        parent = os.open("..", DIRECTORY, dir_fd=fd)
        os.close(fd)
        fd = parent
        opened = os.fstat(fd)
        if opened.st_ino != stack[-1][0] or opened.st_dev != device:
            fail("changed")
os.close(fd)
sys.stdout.write("ok")
"""


# ---- release ----------------------------------------------------------------

REASON_LIMIT = 200


def release(ctx, gid, token):
    grant = grants.authenticate(ctx, gid, token)
    cleanup_owned = not grants.is_terminal(grant)
    with store.cleanup_lock(ctx.root, gid) if cleanup_owned else contextlib.nullcontext():
        if cleanup_owned and grant.get("open_file"):
            # A transfer holding the grant lock sees the signal first. GC sees it too, so own cleanup already.
            store.close_grant(ctx.root, gid)
        with store.grant_lock(ctx.root, gid):
            grant = grants.authenticate(ctx, gid, token)
            grants.reconcile(ctx, grant)
            _write(ctx, grant)
        return _released(ctx, gid, grant, cleanup_owned=cleanup_owned)


def operator_release(ctx, gid, reason):
    """The operator's release of a grant by its id, without its token (`release --grant ID --force --reason TEXT`):
    for a grant its client can no longer release (it lost its token or the VM). ssh access to the server's user is
    the trust boundary, as for `drain` and `gc`. The grant's event log keeps who asked why (`operator_release`);
    then the release is the client's own, idempotent too."""
    grants.validate_text("reason", reason, REASON_LIMIT)
    if not store.valid_grant_id(gid):
        raise ProgonError("invalid_arguments", "malformed grant id", {"grant_id": gid})
    grant = store.read_grant(ctx.root, gid)
    if grant is None:
        raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
    with contextlib.ExitStack() as locks:
        cleanup_owned = False
        if not grants.is_terminal(grant):
            try:
                locks.enter_context(store.cleanup_lock(ctx.root, gid))
            except ProgonError:
                pass  # still record the operator's request even when cleanup cannot start yet
            else:
                cleanup_owned = True
                if grant.get("open_file"):
                    store.close_grant(ctx.root, gid)
        with store.grant_lock(ctx.root, gid):
            grant = store.read_grant(ctx.root, gid)
            if grant is None:
                raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
            # the request is on record before anything of Docker is asked (a reconcile that fails leaves it there)
            store.add_event(grant, store.make_event(ctx.now(), "operator_release", None, None, reason))
            recorded = _write(ctx, grant)
            try:
                grants.reconcile(ctx, grant)
            finally:
                recorded = _write(ctx, grant) or recorded  # the event is on record when either write took it
        audit = "recorded" if recorded else "not_recorded"
        try:
            return dict(_released(ctx, gid, grant, cleanup_owned=cleanup_owned), audit=audit)
        except ProgonError as exc:
            exc.details = dict(exc.details or {}, audit=audit)  # a cleanup left pending: the request is on record or not
            raise


def _released(ctx, gid, grant, *, cleanup_owned=False):
    if grants.is_terminal(grant) and not grant.get("cleanup_pending") and not os.path.lexists(grant["workdir"]):
        return {"state": grant["state"]}
    clean = _cleanup_locked if cleanup_owned else cleanup
    state = clean(ctx, gid, "released")
    return {"state": state}


def cleanup(ctx, gid, final_state):
    """Remove everything the grant holds; returns the grant's final state.

    Close the grant, wait for its image-stage executor and hold the executor fence through cleanup.
    A stage that does not stop in time leaves cleanup pending with cause `image_stage_running`.
    Then refuse while any ordinary preparation of the grant is pending, without waiting for the
    preparation flock. Docker and workdir cleanup follow.
    """
    with store.cleanup_lock(ctx.root, gid):
        return _cleanup_locked(ctx, gid, final_state)


def _cleanup_locked(ctx, gid, final_state):
    with store.grant_lock(ctx.root, gid):
        snapshot = store.read_grant(ctx.root, gid)
        if snapshot is None:
            raise ProgonError("unknown_grant", "no such grant", {"grant_id": gid})
        store.close_grant(ctx.root, gid)  # the fence that holds when the record below cannot be written
        if not grants.is_terminal(snapshot) and not snapshot.get("closing"):
            snapshot["closing"] = final_state
            _write(ctx, snapshot)
    with contextlib.ExitStack() as stage:
        try:
            # the image stage's executor ended, and none of the grant runs until the cleanup is done
            stage.enter_context(imagestage.executor_stopped(ctx, gid))
        except Exception as exc:
            with store.grant_lock(ctx.root, gid):
                raise _cleanup_failed(ctx, store.read_grant(ctx.root, gid), final_state, _as_error(exc))
        try:
            preparation.cleanup_fence(ctx.root, gid)
        except preparation.PreparationError as exc:
            refusal = from_component(exc)
            with store.grant_lock(ctx.root, gid):
                pending = _cleanup_failed(ctx, store.read_grant(ctx.root, gid), final_state, refusal)
            # An expiring grant is closed now; gc retries the cleanup.
            raise pending if final_state == "expired" else refusal
        return _clean(ctx, gid, final_state, snapshot)


def _clean(ctx, gid, final_state, snapshot):
    """The cleanup once the grant is closed and nothing of its own runs: the broker, its Docker objects (by label: the
    image stage's builder container and network too), its files, its image stage's records and its disk ledger lines;
    the key images it built or used stay (imagestore)."""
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
        except Exception as exc:
            raise _cleanup_failed(ctx, grant, final_state, _as_error(exc))
        images_left = grant.get("images_left")  # of this cleanup
        _write(ctx, grant)
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        # the write above may have failed on a disk the files' removal now frees
        grant.pop("images_left", None)
        if images_left:
            grant["images_left"] = images_left
        try:
            _remove_files(ctx, grant)
        except Exception as exc:
            raise _cleanup_failed(ctx, grant, final_state, _as_error(exc))
        grant["cleanup_pending"] = False
        if not grants.is_terminal(grant):
            _finish(ctx, grant, final_state)
        grants.record(ctx, grant, "cleaned")
        if not _write(ctx, grant):
            # Everything is removed, but the record still says otherwise: the next cleanup finds nothing left
            # and writes it.
            raise ProgonError("cleanup_pending", "cleanup is not complete: the grant record cannot be written",
                              {"grant_id": gid, "cause": "state_write_failed"})
        history.sync_quietly(ctx, gid)  # the terminal state is on record: its lines follow, never ahead of it
        return grant["state"]


def _write(ctx, grant):
    """Store the grant; False when the record cannot be written (a full disk). The cleanup goes on without it:
    the record left as it was makes the next release or gc retry."""
    try:
        store.write_grant(ctx.root, grant)
    except OSError:
        return False
    return True


def _as_error(exc):
    """A failure of a cleanup step as a ProgonError: an OSError names the path, anything else is internal_error."""
    if isinstance(exc, ProgonError):
        return exc
    if isinstance(exc, OSError):
        return ProgonError("remove_failed", "%s: %s" % (exc.strerror or type(exc).__name__, exc.filename or ""),
                           {"errno": exc.errno})
    return ProgonError("internal_error", "%s: %s" % (type(exc).__name__, exc))


def _cleanup_failed(ctx, grant, final_state, exc):
    """Store the grant as cleanup_pending (expired when it was expiring); returns the cleanup_pending error."""
    grant["cleanup_pending"] = True
    if final_state == "expired" and not grants.is_terminal(grant):
        _finish(ctx, grant, "expired")
    grants.record(ctx, grant, "cleanup_failed", exc.message, exc.code)
    if _write(ctx, grant) and grants.is_terminal(grant):
        history.sync_quietly(ctx, grant["grant_id"])
    return ProgonError("cleanup_pending", "cleanup is not complete: %s" % exc.message,
                       {"grant_id": grant["grant_id"], "cause": exc.code, **exc.details})


def _finish(ctx, grant, state):
    if state == "expired":
        # why, from the state it ends in: a grant that never started outlived its activation window, one that did
        # its lease (protocol §2, `end`)
        grant["expired_reason"] = "activation" if grant["state"] in grants.WAITING_STATES else "lease"
    grant["state"] = state
    grant["released_at"] = store.iso(ctx.now())
    grants.record(ctx, grant, state)


def _remove_files(ctx, grant):
    # its operations of the source store: writer stopped, pins and files removed, the fills of its uploads fenced
    sourceops.finish_op(ctx, grant, fills=True)
    workdir = grants.workdir_of(ctx, grant["grant_id"])
    _remove_workdir(ctx, grant, workdir)
    imagestage.forget(ctx, grant["grant_id"])  # its images' protection in the image store, its stage's record
    path = None
    with contextlib.suppress(OSError, ProgonError):
        path, _ = diskledger.verified_store(ctx.config, ctx.docker)
    diskledger.withdraw(path, ctx.root, grant["grant_id"])  # its disk reserve and claim (protocol §4)
    uploads = store.uploads_dir(ctx.root, grant["grant_id"])  # what an interrupted upload left (server's own)
    if uploads.is_symlink():
        uploads.unlink()
    elif uploads.exists():
        tree.remove(uploads)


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
    """Only references of the grant are removed: every tag in the grant's namespace `pg-<12>/` (its builds, commits
    and loaded archives), by tag and unforced, so an image goes with its last tag and stays while anything else names
    it (a tag or a digest reference); children first, and not what an image that stays was built on (_untag_plan). Then
    each untagged image of the grant that carries its label
    `progon.grant=<id>` is removed by id, unforced, when an inspect right before shows no tag and no digest reference
    and no other owner: the classic builder gives each build label a step of its own, in the order of their keys, so
    the steps of a build from `LABEL progon.grant` up are the grant's alone, and the first of them carries no
    `progon.owner` yet; the steps under `LABEL progon.grant` are the daemon's layer cache, never removed here.

    The grant's images are known by id from its preparation records (`_own_images`), so the untagged ones are found
    without a listing filtered by label, which a daemon answers by reading every image it holds (one with thousands
    of images takes longer than the command's time). A build that left no complete record of its steps (a server
    before it, a quiet build, a walk the daemon did not answer) is walked down from its result before the untag, and
    the dangling heads with the grant's label are listed as well. Peer-owned images and their ancestors are held
    back during removal. A failed listing records `image_list_failed` and leaves discovery in `images_left` for GC,
    while the grant itself can finish.

    Children go before their parents: an image is removed only once no other image of the grant still has it as its
    `Parent`, and the ancestors of an image of the grant that stays (named meanwhile, or another owner's) stay with
    it. Removing one makes the step under it free, so a pass goes on with that step, and a pass is repeated while it
    removes something: an image the daemon refused is tried again then. Unforced, the daemon refuses while something
    uses the image or several references name it, but takes a single reference along, so one added since the inspect
    must stop the removal. A tag or an image still refused at the end is recorded as a diagnostics event and does not
    fail the cleanup; the grant's record keeps it (`images_left` {tags, images {id: parent}}) for gc (_take_left)."""
    tags = ctx.docker.list_image_tags(image_namespace(grant["grant_id"]) + "/*")
    left = grant.get("images_left") or {}
    if left.get("peer_wait"):
        # A previous image pass already recorded descendants that no longer have a local tag.
        # Keep their ancestry and let the deferred pass recheck names before touching the family.
        pending = _merged(left.get("tags", ()), tags)
        if pending != left.get("tags", []):
            left["tags"] = pending
            left.pop("retry", None)
        return
    own, known = _own_images(ctx, grant)
    if not known:
        # the namespace's images too: a build whose record lost its result (its process ended first) is found by them
        roots = own + [info["Id"] for info in map(ctx.docker.image_inspect, tags)
                       if info is not None and isinstance(info.get("Id"), str)]
        own = _merged(own, roots, _walk_down(ctx, grant, roots))
    # a step the root's build cache holds is another build's, whatever its Dockerfile named it, also when a build of
    # this grant reused it
    cached = buildcache.read(ctx.root) if own or not known else {}
    own = [image_id for image_id in own if image_id not in cached]
    if not (tags or own or not known):
        grant.pop("images_left", None)
        return
    deferred = {"tags": tags, "images": {}, "incomplete": not known,
                "discovery": {"candidates": own, "listed": known}}
    with contextlib.ExitStack() as locks:
        try:
            locks.enter_context(preparation.preparation_lock(ctx.root, None, 0))
        except (preparation.PreparationError, OSError):
            can_remove = False
        else:
            can_remove = locks.enter_context(preparation.no_build_reuses_steps(ctx.root, ctx.docker))
        if can_remove:
            with contextlib.suppress(_ImageRetryBudget):
                if _cleanup_images_now(ctx, grant, label, tags, own, known, cached, deferred):
                    return
    # No Docker calls under a partial fence or after the budget. The candidates still need checking;
    # this list can include a tag or image that the immediate pass already removed.
    grant["images_left"] = deferred


def _cleanup_images_now(ctx, grant, label, tags, own, known, cached, deferred):
    until = ctx.monotonic() + buildcache.GC_SECONDS
    enough = lambda: ctx.monotonic() >= until

    def check():
        if enough():
            raise _ImageRetryBudget

    try:
        protected = (_peer_images(ctx, check, inspect=lambda ref: _retry_inspect(ctx, ref, enough))
                     if not known else set())
    except (OSError, ValueError, ProgonError) as exc:
        grants.record(ctx, grant, "image_list_failed", str(exc)[:80], "image_list_failed")
        return False
    _remove_image_refs(ctx, grant, label, tags, own, known, cached, protected, check, deferred)
    return True


def _legacy_steps(ctx, grant, label, own, protected):
    try:
        listed = ctx.docker.list_dangling_images([label])
        excluded = set(own).union(protected)
        heads = [image_id for image_id in listed if image_id not in excluded]
        return own + heads, set(heads)
    except (OSError, ValueError, ProgonError) as exc:
        grants.record(ctx, grant, "image_list_failed", str(exc)[:80], "image_list_failed")
        return None


def _deferred_image(ctx, grant, image_id, *, inspect):
    """The candidate's parent, grant labels and evidence that it carried a local name."""
    state, info = _grant_image(ctx, grant, image_id, inspect=inspect)
    if state == "gone":
        return None
    names = (info.get("RepoTags") or []) + (info.get("RepoDigests") or [])
    prefix = image_namespace(grant["grant_id"]) + "/"
    labelled = _grant_image_labels(grant, info)
    return [info.get("Parent") or None, labelled, labelled and any(name.startswith(prefix) for name in names)]


def _deferred_images(inventory, protected, cached):
    candidates = {image_id: entry for image_id, entry in inventory.items() if entry is not None}
    parents = {image_id: entry[0] for image_id, entry in candidates.items()}
    kept = cached | {image_id for image_id, entry in candidates.items() if not entry[1] and image_id not in protected}
    held = _with_ancestors(kept, parents)
    return parents, {image_id: parent for image_id, parent in parents.items()
                     if image_id not in held and candidates[image_id][1]}


def _remove_image_refs(ctx, grant, label, tags, own, known, cached, protected, check, deferred):
    def inspect(reference):
        check()
        return ctx.docker.image_inspect(reference)

    tags_left, waiting_for, peer_wait = [], set(), {}
    order, _, peer_ancestors = _untag_plan(ctx, grant, tags, own, inspect=inspect, protected=protected)
    tagged = {image_id for _, image_id, _ in order}
    for tag, image_id, under in order:
        peer_image = inspect(tag) if image_id in protected and image_id not in peer_ancestors else None
        if image_id in peer_ancestors or (
                image_id in protected and not _other_reference(peer_image, tag, image_id)):
            tags_left.append(tag)
            waiting_for.update(under)
            continue
        check()
        if image_id not in waiting_for:
            if peer_image is not None and image_id not in peer_wait and _grant_image_labels(grant, peer_image):
                # Save the local ownership evidence before the untag can outlive this process.
                peer_wait[image_id] = peer_image.get("Parent") or None
                deferred["peer_wait"] = peer_wait
                deferred["tag_plan"] = order
                grant["images_left"] = deferred
                if not _write(ctx, grant):
                    return  # let workdir cleanup free space; GC can retry the tag
                if not _other_reference(inspect(tag), tag, image_id):
                    return  # the tag or its other references changed during the write
                check()
            if ctx.docker.untag_image(tag):
                continue
        tags_left.append(tag)
        waiting_for.update(under)  # what a refused image was built on waits with it
        grants.record(ctx, grant, "image_remove_failed", tag[:80], "image_remove_failed")
    discovery_pending, legacy = False, set()
    if not known:
        check()
        listed = _legacy_steps(ctx, grant, label, own, cached.keys())
        if listed is None:
            discovery_pending = True
        else:
            own, legacy = listed
    done, kept, refused, parents = set(), set(), {}, {}
    owned, permanent = set(), set()
    live, waiting = {}, set()  # `waiting`: the grant's own images that only a tag of its own, refused above, names
    while True:
        removed = False
        live = {}
        for image_id in own:
            if image_id in done or image_id in kept:
                continue
            state, info = _grant_image(ctx, grant, image_id, inspect=inspect)
            if state == "gone":
                done.add(image_id)
                continue
            parents[image_id] = info.get("Parent") or None
            same_grant = state == "live" or _named_by_the_grant_alone(grant, info)
            if image_id in protected and (image_id in tagged or image_id in peer_ancestors) \
                    and _grant_image_labels(grant, info):
                peer_wait[image_id] = parents[image_id]
            if same_grant:
                owned.add(image_id)
            elif image_id not in protected:
                permanent.add(image_id)
            if image_id in protected or state == "kept":
                kept.add(image_id)
                if image_id not in protected and tags_left and same_grant:
                    waiting.add(image_id)
            else:
                live[image_id] = parents[image_id]
        peer_ancestors.update(_ancestors_of(protected, parents))
        _keep_ancestors(live, kept, parents)
        for image_id in peer_ancestors:
            live.pop(image_id, None)
        children = {}
        for image_id, parent in live.items():
            if parent in live:
                children[parent] = children.get(parent, 0) + 1
        ready = [image_id for image_id in own if image_id in live and not children.get(image_id)]
        while ready:
            image_id = ready.pop(0)
            state, _ = _grant_image(ctx, grant, image_id, inspect=inspect)  # a tag added meanwhile keeps it
            if state == "kept":
                kept.add(image_id)
                permanent.add(image_id)
                continue
            if state == "live":
                check()
                if not ctx.docker.remove_image(image_id):
                    refused[image_id] = True
                    continue
                removed = True
            done.add(image_id)  # removed, or gone meanwhile: either way the step under it is free
            refused.pop(image_id, None)
            parent = live.get(image_id)
            if parent in live:
                children[parent] -= 1
                if not children[parent]:
                    ready.append(parent)
        if not removed:
            break
    for image_id in refused:
        if image_id not in done:
            grants.record(ctx, grant, "image_remove_failed", image_id[:19], "image_remove_failed")
    # the refused ones and what waits for them: the steps under a refused image, and under one of `waiting`
    # ... but never what an image that stays for another's sake was built on
    below = _with_ancestors(waiting, parents)
    held = _with_ancestors(kept - below, parents)
    retryable = (owned & peer_ancestors) - _with_ancestors(permanent, parents)
    pending = retryable | ((live.keys() | below) - held)
    images_left = [i for i in own if i in pending and i not in done and i not in peer_wait]
    legacy_heads = {i: parents[i] for i in legacy if parents.get(i) and (i in done or i in pending)}
    if tags_left or images_left or peer_wait or discovery_pending or legacy_heads:
        grant["images_left"] = {"tags": tags_left, "images": {i: parents.get(i) for i in images_left},
                                "incomplete": not known}
        if discovery_pending:
            grant["images_left"]["discovery"] = {"candidates": images_left, "listed": False}
        if peer_ancestors:
            grant["images_left"]["parents"] = parents
        if peer_wait:
            grant["images_left"]["peer_wait"] = peer_wait
        if legacy_heads:
            grant["images_left"]["legacy_heads"] = legacy_heads
        if tags_left:
            grant["images_left"]["tag_plan"] = [item for item in order if item[0] in tags_left]
    else:
        grant.pop("images_left", None)  # not before: a cleanup that fails above keeps what the last one left


def _untag_plan(ctx, grant, tags, own, *, inspect=None, prior=(), protected=()):
    """The namespace's `tags` to remove [(tag, image id, ancestor ids)] in children-first order, plus the ids
    held for external names and the ancestors held by peer ownership. An image goes with
    its last tag, and a daemon of the containerd image store takes one that others are built on as well. Left out are
    the tags of the images under one of the grant's (`tags`, `own`) that something outside the namespace names: that
    one stays, and what it was built on with it. A loaded base and the steps above it can have no grant label, so
    ordering walks the parent links independently of which images are eligible for removal by id.
    A retry can reuse a tag's ancestry when the tag still refers to the same image."""
    inspect = ctx.docker.image_inspect if inspect is None else inspect
    inspected = {}
    previous = {tag: (image_id, ancestors) for tag, image_id, ancestors in prior}

    def look(image_id):
        if image_id not in inspected:
            inspected[image_id] = inspect(image_id)
        return inspected[image_id]

    def under(image_id):
        found, info = set(), look(image_id)
        for _ in range(buildcache.MAX_DEPTH):
            parent = (info or {}).get("Parent") or None
            if not isinstance(parent, str) or parent == image_id or parent in found:
                break
            found.add(parent)
            info = look(parent)
        return found
    targets, chains = [], {}
    for tag in tags:
        info = inspect(tag)
        if info is not None and isinstance(info.get("Id"), str):
            image_id = info["Id"]
            inspected[image_id] = info
            targets.append((tag, image_id))
        else:
            targets.append((tag, None))  # gone, or not told: its untag says what it is
    for tag, image_id in targets:
        if image_id is not None and image_id not in chains:
            old_id, ancestors = previous.get(tag, (None, ()))
            chains[image_id] = ancestors if old_id == image_id else sorted(under(image_id))
    prefix, held, peer_ancestors = image_namespace(grant["grant_id"]) + "/", set(), set()
    for image_id in _merged(chains, own):
        if image_id in protected:
            peer_ancestors.update(chains.get(image_id) or under(image_id))
        elif chains:
            info = look(image_id) or {}
            if any(not name.startswith(prefix) for name in (info.get("RepoTags") or []) + (info.get("RepoDigests") or [])):
                held.update(chains.get(image_id) or under(image_id))
    ordered = [[tag, image_id, chains.get(image_id, [])] for tag, image_id in targets
               if image_id not in held]
    return sorted(ordered, key=lambda item: -len(item[2])), held, peer_ancestors


def _named_by_the_grant_alone(grant, info):
    """Whether an image with the grant's labels has no reference but those in the grant's namespace."""
    names = (info.get("RepoTags") or []) + (info.get("RepoDigests") or [])
    return bool(names) and all(name.startswith(image_namespace(grant["grant_id"]) + "/") for name in names) \
        and _grant_image_labels(grant, info)


def _grant_image_labels(grant, info):
    labels = (info.get("Config") or {}).get("Labels") or {}
    return labels.get(grants.LABEL_GRANT) == grant["grant_id"] and labels.get(grants.LABEL_OWNER) in (None, grant["owner"])


def _has_names(info):
    return bool(info and ((info.get("RepoTags") or []) + (info.get("RepoDigests") or [])))


def _other_reference(info, tag, image_id):
    """Whether removing this tag leaves the peer's image named. Docker can also drop the repository's digests
    with its last tag, so only digests in another repository count here."""
    if info is None or info.get("Id") != image_id:
        return False
    repository = tag.rsplit(":", 1)[0]
    return any(name != tag for name in info.get("RepoTags") or ()) or any(
        name.partition("@")[0] != repository for name in info.get("RepoDigests") or ())


def _with_ancestors(images, parents):
    """`images` and every image under them, by `parents` ({id: parent} of the images inspected)."""
    found = set()
    for image_id in images:
        while image_id is not None and image_id not in found:
            found.add(image_id)
            image_id = parents.get(image_id)
    return found


def _ancestors_of(images, parents):
    return _with_ancestors((parents.get(image_id) for image_id in images), parents)


class _ImageRetryBudget(Exception):
    """The cleanup pass has no time to start another Docker call."""


class _ImageInspectBudget(_ImageRetryBudget):
    """An inspect used up the time left in this turn."""

    def __init__(self, ancestor=None):
        self.ancestor = ancestor


class _PeerTagChanged(Exception):
    """A fresh inspection found a pending peer tag on a different image."""


def _retry_inspect(ctx, ref, enough, *, accept_late=False):
    if enough():
        raise _ImageRetryBudget
    try:
        info = ctx.docker.image_inspect(ref, stop=lambda: "image_cleanup_budget" if enough() else None)
    except imagestore.Stopped as exc:
        if exc.reason == "image_cleanup_budget":
            raise _ImageInspectBudget from exc
        raise
    if not accept_late and enough():
        raise _ImageInspectBudget
    return info


def _take_left(ctx, gid, enough):
    """Under the preparation flock: what the release of a finished grant could not remove (`images_left`). Its tags are
    untagged now, unless a build of another root runs (a last tag takes its image along) and until `enough()`; once
    none is left, its untagged images become entries of the root's build cache, unused since ever, so this pass and the
    later ones remove them as they remove the others, by id, unforced, children first, however long something uses them
    (the grant's record may be deleted from then on, not before: _delete_after_history). While a tag is still refused,
    the record keeps it and the images for the next pass: an image it names would be dropped from the cache as
    someone's. What someone named since the release stays, with what it was built on, as at the release."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        left = (grant or {}).get("images_left")
        if not isinstance(left, dict) or not grants.is_terminal(grant):
            return
        with preparation.no_build_reuses_steps(ctx.root, ctx.docker) as free_of_builds:
            if not free_of_builds:
                return
            # A build may have recorded the image since release or since the last GC turn. Old records
            # do not say how ownership was established, so check them as well.
            updated, finished = dict(left), False
            checked = dict(left.get("peer_scan") or {})
            peer_tags = {}

            def checkpoint():
                if enough():
                    raise _ImageRetryBudget

            def inspect_peer_tag(tag):
                if tag not in checked:
                    info = _retry_inspect(ctx, tag, enough, accept_late=True)
                    image_id = info.get("Id") if info is not None else None
                    if info is not None and (not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id)):
                        raise ValueError("invalid pending grant image ID")
                    checked[tag] = image_id
                    if enough():
                        raise _ImageInspectBudget
                image_id = peer_tags[tag] = checked[tag]
                return {"Id": image_id} if image_id is not None else None

            try:
                try:
                    protected = (_peer_images(ctx, checkpoint, inspect=inspect_peer_tag)
                                 if left.get("incomplete", True) else set())
                    checkpoint()
                except (OSError, ValueError, ProgonError):
                    if checked:
                        updated["peer_scan"] = checked
                    return

                updated.pop("peer_scan", None)
                finished = _retry_images(ctx, grant, updated, enough, protected, peer_tags)
            except _PeerTagChanged:
                updated.pop("retry", None)
            except _ImageRetryBudget as exc:
                # Even a complete scan must survive a turn that runs out of time during cleanup.
                if checked:
                    updated["peer_scan"] = checked
                if isinstance(exc, _ImageInspectBudget):
                    raise
            finally:
                if finished:
                    del grant["images_left"]
                    store.write_grant(ctx.root, grant)
                elif updated != left:
                    grant["images_left"] = updated
                    store.write_grant(ctx.root, grant)


def _retry_images(ctx, grant, left, enough, protected, peer_tags):
    """Resume the recorded topology scan while checking names only within the current turn."""
    durable = grant["images_left"]
    ancestry = ("tag_plan", "parents", "images", "peer_wait")
    if "discovery" in left:
        _discover_deferred_images(ctx, grant, left, enough, protected)
    retry = left["retry"] = dict(left.get("retry") or {})
    images = left.get("images") or {}
    peer_wait = left.get("peer_wait") or {}
    parents = {**peer_wait, **left.get("parents", images)}
    tag_plan = left.get("tag_plan") or []
    tagged = {image_id for _, image_id, _ in tag_plan}
    peer_holds = sorted(protected & (parents.keys() | tagged))
    if retry.get("peer_holds", []) != peer_holds:
        retry.clear()  # a peer may have left an external name after giving up ownership
    retry["peer_holds"] = peer_holds
    checks = retry["checked"] = dict(retry.get("checked") or {})
    recent = {}

    def inspect_live(ref):
        if ref not in recent:
            info = _retry_inspect(ctx, ref, enough)
            if info is not None and any(tag in peer_tags and peer_tags[tag] != info.get("Id")
                                        for tag in info.get("RepoTags") or ()):
                raise _PeerTagChanged
            recent[ref] = info
        return recent[ref]

    def inspect_topology(ref):
        if ref not in checks:
            info = _retry_inspect(ctx, ref, enough, accept_late=True)
            checks[ref] = {"Id": info.get("Id"), "Parent": info.get("Parent")} if info is not None else None
            if enough():
                raise _ImageInspectBudget
        info = checks[ref]
        return {"Id": info.get("Id"), "Parent": info.get("Parent")} if info is not None else None

    peer_ancestors = _ancestors_of(protected, parents)
    for _, image_id, ancestors in tag_plan:
        if image_id in protected:
            peer_ancestors.update(ancestors)
    shared_ancestors = peer_ancestors | _ancestors_of(peer_wait, parents)
    if shared := protected.intersection(images, shared_ancestors):
        peer_wait = left["peer_wait"] = {**peer_wait, **{i: images[i] for i in shared}}
        images = left["images"] = {i: parent for i, parent in images.items() if i not in shared}
    if tags := left.get("tags"):
        order = retry.get("order")
        if order is None:
            order, _, shared = _untag_plan(ctx, grant, tags, parents, inspect=inspect_topology,
                                          prior=tag_plan, protected=protected)
            current = {(tag, image_id) for tag, image_id, _ in order}
            previous = [item for item in tag_plan if (item[0], item[1]) not in current]
            left["tag_plan"] = previous + order
            retry["order"] = order
            retry["peer_ancestors"] = sorted(shared)
            retry["peer_holds"] = sorted(protected & (parents.keys() | tagged | {image for _, image, _ in order}))
            checks.clear()
        descendants = _retry_descendants(parents, left.get("tag_plan") or order)
        prefix = image_namespace(grant["grant_id"]) + "/"
        peer_ancestors.update(retry.get("peer_ancestors", ()))
        for _, image_id, ancestors in order:
            if image_id in protected:
                peer_ancestors.update(ancestors)
        waiting_for = set(retry.get("blocked") or ())
        for index in range(retry.get("next_tag", 0), len(order)):
            tag, image_id, ancestors = order[index]
            if image_id not in peer_ancestors and image_id not in waiting_for:
                children = descendants.get(image_id, ())
                named_elsewhere = lambda child: _outside_namespace(child, prefix)
                try:
                    if image_id in protected:
                        recent.clear()  # a shared tag may go only after current name checks
                    info = inspect_live(tag)
                    if info is not None and info.get("Id") != image_id:
                        retry.clear()  # a tag moved; make a plan for its current image first
                        return False
                    named_above = info is not None and _named_descendant(image_id, children, inspect_live,
                                                                        named_elsewhere)
                    if not named_above and image_id in protected and _other_reference(info, tag, image_id):
                        if enough():
                            raise _ImageRetryBudget
                        # The tag can be the last evidence that this grant owned the shared descendant.
                        if _grant_image_labels(grant, info):
                            parent = info.get("Parent") or None
                            peer_wait = left["peer_wait"] = {**peer_wait, image_id: parent}
                            parents[image_id] = parent
                            images = left["images"] = {i: p for i, p in images.items() if i != image_id}
                        left["parents"] = parents
                        if any(left.get(field) != durable.get(field) for field in ancestry):
                            if not _write(ctx, {**grant, "images_left": left}):
                                # Leave the affected family pending and continue with unrelated tags.
                                waiting_for.update([image_id, *ancestors])
                                retry["blocked"] = sorted(waiting_for)
                                retry["next_tag"] = index + 1
                                continue
                            durable = {**left, "parents": dict(parents)}
                            recent.clear()
                            info = inspect_live(tag)
                            if not _other_reference(info, tag, image_id):
                                retry.clear()
                                return False
                            named_above = _named_descendant(image_id, children, inspect_live, named_elsewhere)
                except _ImageInspectBudget:
                    blocked = waiting_for.union(ancestors)
                    later = order[index + 1:]
                    if any(i != image_id and i not in blocked and i not in peer_ancestors for _, i, _ in later):
                        retry["blocked"] = sorted(blocked)
                        retry["next_tag"] = index + 1
                    raise
                if info is None or named_above:
                    tags = left["tags"] = [remaining for remaining in tags if remaining != tag]
                elif image_id not in protected or _other_reference(info, tag, image_id):
                    if enough():
                        raise _ImageRetryBudget
                    if ctx.docker.untag_image(tag):
                        tags = left["tags"] = [remaining for remaining in tags if remaining != tag]
                        recent.pop(image_id, None)  # losing a tag can also remove its digest or image
                    else:
                        waiting_for.update(ancestors)
                        retry["blocked"] = sorted(waiting_for)
            retry["next_tag"] = index + 1
        retry.clear()
        if tags:
            return False  # refresh names on the next attempt after a refusal
    left["parents"] = parents
    descendants = _retry_descendants(parents, left.get("tag_plan") or ())
    _adopt_deferred_images(ctx, left, retry, images, peer_wait, descendants, protected, peer_ancestors, inspect_live)
    return not any(left.get(key) for key in ("images", "peer_wait", "discovery", "legacy_heads"))


def _outside_namespace(info, prefix):
    if info is None:
        return False
    return any(not name.startswith(prefix) for name in (info.get("RepoTags") or []) + (info.get("RepoDigests") or []))


def _retry_descendants(parents, tag_plan):
    """Images that may still hold each recorded ancestor, including images whose own tag is gone."""
    descendants = {}
    for image_id, ancestors in [(i, _ancestors_of((i,), parents)) for i in parents] + [
            (image_id, ancestors) for _, image_id, ancestors in tag_plan if image_id is not None]:
        for ancestor in ancestors:
            if image_id != ancestor:
                descendants.setdefault(ancestor, set()).add(image_id)
    return {image_id: sorted(children) for image_id, children in descendants.items()}


def _named_descendant(image_id, children, inspect, named):
    try:
        return any(named(inspect(child)) for child in children)
    except _ImageInspectBudget as exc:
        raise _ImageInspectBudget(ancestor=image_id) from exc


def _adopt_deferred_images(ctx, left, retry, images, peer_wait, descendants, protected, peer_ancestors, inspect_live):
    """Commit the independently checked work even when a later family spends the budget."""
    ready, completed = {}, protected.intersection(images)
    held = protected | peer_ancestors
    pending = images | peer_wait
    order = sorted(pending, key=lambda i: len(descendants.get(i, ())))
    after = retry.get("adopt_after")
    if after in pending:
        family = {after, *descendants.get(after, ())}
        family.update(image_id for image_id, children in descendants.items() if after in children)
        order.sort(key=lambda i: i in family)
    try:
        for image_id in order:
            if image_id in completed:
                continue
            children = descendants.get(image_id, ())
            if any(child in pending and child not in completed and child not in ready for child in children):
                continue  # never hand off a parent before its unprocessed children
            if ((image_id not in held and _has_names(inspect_live(image_id))) or
                    _named_descendant(image_id, (child for child in children if child not in held),
                                      inspect_live, _has_names)):
                completed.add(image_id)
            elif image_id not in held:
                ready[image_id] = pending[image_id]
        retry.pop("adopt_after", None)
    except _ImageInspectBudget:
        retry["adopt_after"] = image_id
        raise
    finally:
        if ready and buildcache.adopt(ctx.root, ready, ctx.now()):
            completed.update(ready)
        left["images"] = {image_id: parent for image_id, parent in images.items() if image_id not in completed}
        still_held = {image_id: parent for image_id, parent in peer_wait.items() if image_id not in completed}
        if still_held:
            left["peer_wait"] = still_held
        else:
            left.pop("peer_wait", None)
        if "discovery" in left:
            left["discovery"]["candidates"] = list(left["images"])
            left["discovery"].pop("checked", None)


def _discover_deferred_images(ctx, grant, left, enough, protected):
    """Check known candidates while the retry of an incomplete listing is pending."""
    discovery = left["discovery"] = dict(left["discovery"])
    inventory = discovery["checked"] = dict(discovery.get("checked") or {})
    holds = protected.intersection(discovery["candidates"])
    previous_holds = discovery.get("peer_holds")
    if previous_holds is None:
        inventory.clear()  # older records did not say whose names were present
    else:
        for image_id in holds.symmetric_difference(previous_holds):
            inventory.pop(image_id, None)
    discovery["peer_holds"] = sorted(holds)
    for image_id in discovery["candidates"]:
        if image_id not in inventory or (inventory[image_id] is not None and len(inventory[image_id]) == 2):
            inventory[image_id] = _deferred_image(
                ctx, grant, image_id, inspect=lambda ref: _retry_inspect(ctx, ref, enough, accept_late=True))
            if enough():
                raise _ImageInspectBudget
    parents, left["images"] = _deferred_images(inventory, protected, buildcache.read(ctx.root).keys())
    # Keep links from peer-held children already examined in a previous pass.
    left["parents"] = {**(left.get("parents") or {}), **parents}
    shared_ancestors = _ancestors_of(holds | (left.get("peer_wait") or {}).keys(), left["parents"])
    peer_wait = {image_id: inventory[image_id][0] for image_id in holds
                 if inventory[image_id] is not None and inventory[image_id][1]
                 and (inventory[image_id][2] or image_id in shared_ancestors)}
    if peer_wait:
        left["peer_wait"] = {**(left.get("peer_wait") or {}), **peer_wait}
    for image_id in left.get("peer_wait") or {}:
        left["images"].pop(image_id, None)
    legacy_heads = {image_id: parents[image_id] for image_id in discovery.get("legacy", ())
                    if image_id in left["images"] and image_id not in protected and parents.get(image_id)}
    if legacy_heads:
        left["legacy_heads"] = {**(left.get("legacy_heads") or {}), **legacy_heads}
    if discovery.get("listed"):
        del left["discovery"]


def _merged(*lists):
    """The ids of `lists` in order, each once."""
    return list(dict.fromkeys(image_id for found in lists for image_id in found))


def _grant_image(ctx, grant, image_id, *, inspect=None):
    """(state, inspect) of an image of the grant: "gone", "kept" when it is not the grant's to remove (named by a tag
    or a digest reference, or without the grant's label, or another owner's), else "live"."""
    info = (ctx.docker.image_inspect if inspect is None else inspect)(image_id)
    if info is None:
        return "gone", None
    if _has_names(info) or not _grant_image_labels(grant, info):
        return "kept", info
    return "live", info


def _keep_ancestors(live, kept, parents):
    """Move to `kept` every image of `live` ({id: parent}) under an image that stays (`parents`: {id: parent} of the
    images inspected): a daemon that keeps images as layers on their parents refuses such a removal, and one that
    does not must not take what a kept image was built on either."""
    for image_id in list(kept):
        parent = parents.get(image_id)
        while parent in live:
            del live[parent]
            kept.add(parent)
            parent = parents.get(parent)


def _walk_down(ctx, grant, ids):
    """The images with the grant's label under the grant's own `ids` (each build's result), from the top down: the
    steps of builds that left no record of them. The walk ends at the first image without the label (the daemon's
    layer cache under `LABEL progon.grant`) or with a tag, so its length is the grant's own steps."""
    found, seen = [], set(ids)
    for image_id in ids:
        info = ctx.docker.image_inspect(image_id)
        for _ in range(buildcache.MAX_DEPTH):
            parent = (info or {}).get("Parent") or None
            if not parent or parent in seen:
                break
            seen.add(parent)
            info = ctx.docker.image_inspect(parent)
            labels = ((info or {}).get("Config") or {}).get("Labels") or {}
            if info is None or info.get("RepoTags") or info.get("RepoDigests") \
                    or labels.get(grants.LABEL_GRANT) != grant["grant_id"]:
                break
            found.append(parent)
    return found


def _own_images(ctx, grant):
    """(ids, known): the ids of the grant's images from its preparation records (protocol §5), newest job first and
    each build's from the top down, so a step comes before the one under it: the images with its label that each
    build's walk met (`grant_steps`), the result of a build or a commit, the images of a load. `known` is False when
    a build of the grant has no `grant_steps` list or one marked incomplete (`grant_steps_complete`): its steps are
    not all known. A commit's and a load's images carry
    only the grant's namespace tags, so its untag removes them whatever their record says."""
    ids, known = [], True
    for job in sorted(preparation.grant_jobs(ctx.root, grant["grant_id"]), key=preparation.job_order, reverse=True):
        ids.extend(_job_images(job))
        if job.get("kind") == "build" and (
                not isinstance(job.get("grant_steps"), list) or job.get("grant_steps_complete") is False):
            known = False
    return list(dict.fromkeys(ids)), known


def _job_images(job, *, strict=False):
    kind = job.get("kind")
    if strict and (not isinstance(kind, str) or kind not in preparation.FAILURE_CODES):
        raise ValueError("invalid preparation kind")
    found = [job.get("image_id")] if kind in ("build", "commit") else []
    if kind == "build":
        steps = job.get("grant_steps")
        if isinstance(steps, list):
            found.extend(steps)
        elif strict and steps is not None:
            raise ValueError("invalid build image steps")
    if kind == "load":
        images = job.get("images")
        if strict and images is not None and not (
                isinstance(images, list) and all(isinstance(image, dict) and "id" in image for image in images)):
            raise ValueError("invalid loaded images")
        found.extend(image.get("id") for image in images or () if isinstance(image, dict))
    for image in found:
        if isinstance(image, str) and IMAGE_ID.fullmatch(image):
            yield image
        elif strict and image is not None:
            raise ValueError("invalid preparation image ID")


def _peer_images(ctx, checkpoint=None, *, recovery_store=None, inspect=None):
    path, bound = diskledger.verified_store(ctx.config, ctx.docker)
    if recovery_store is not None and (bound is None or recovery_store.daemon_id != bound.daemon_id
                                       or recovery_store.path != bound.path):
        raise ProgonError("docker_unavailable", "the image recovery inventory belongs to another image store")
    images = set()
    inspect = ctx.docker.image_inspect if inspect is None else inspect
    if path is not None:
        own_root = Path(ctx.root).resolve()
        if checkpoint is not None:
            checkpoint()
        roots = imagestore.registered_roots(path)
        if recovery_store is not None and own_root not in roots:
            raise ProgonError("docker_unavailable", "the root is not registered for image recovery")
        for root in roots:
            if recovery_store is not None or root != own_root:
                if checkpoint is not None:
                    checkpoint()
                images.update(buildcache.read(root, strict=True))
                pending_images = {}
                for job in preparation.list_jobs(root, strict=True, checkpoint=checkpoint):
                    found = set(_job_images(job, strict=True))
                    if not found or found <= images:
                        continue
                    gid = job.get("grant_id")
                    if store.valid_grant_id(gid):
                        if gid not in pending_images:
                            if checkpoint is not None:
                                checkpoint()
                            grant = store.read_grant(root, gid)
                            pending_images[gid] = (
                                _pending_peer_images(grant, checkpoint, inspect)
                                if grant is not None and grants.is_terminal(grant) and not grant.get("cleanup_pending")
                                else None
                            )
                        if pending_images[gid] is not None:
                            found.intersection_update(pending_images[gid])
                    images.update(found)
    return images


def _pending_peer_images(grant, checkpoint, inspect):
    """The images a finished peer still has work for, independent of its preparation history."""
    left = grant.get("images_left")
    if left is None:
        return set()
    if not isinstance(left, dict):
        raise ValueError("invalid pending grant images")
    images, tags, discovery = left.get("images", {}), left.get("tags", []), left.get("discovery", {})
    if not isinstance(images, dict) or not isinstance(tags, list) or not isinstance(discovery, dict):
        raise ValueError("invalid pending grant images")
    candidates = discovery.get("candidates", [])
    if not isinstance(candidates, list) or not all(isinstance(image_id, str) for image_id in candidates):
        raise ValueError("invalid pending grant image candidates")
    peer_wait = left.get("peer_wait", {})
    if not isinstance(peer_wait, dict):
        raise ValueError("invalid waiting peer images")
    pending = set(images).union(candidates).difference(peer_wait)
    for tag in tags:
        if not isinstance(tag, str):
            raise ValueError("invalid pending grant image tag")
        if checkpoint is not None:
            checkpoint()
        info = inspect(tag)
        if info is not None:
            image_id = info.get("Id")
            if not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id):
                raise ValueError("invalid pending grant image ID")
            pending.add(image_id)
    return pending


def _ours(grant, found):
    found = found or {}
    return found.get(grants.LABEL_GRANT) == grant["grant_id"] and found.get(grants.LABEL_OWNER) == grant["owner"]


# ---- workdir removal ------------------------------------------------------------

def _remove_workdir(ctx, grant, workdir):
    """Remove the workdir after its marker matched the grant. The marker goes last: a removal stopped half way (by
    a failure or a record that could not be written) finds it again and goes on."""
    gid = grant["grant_id"]
    if str(workdir) != grant["workdir"]:
        raise ProgonError("unsafe_path", "workdir path does not match the grant", {"grant_id": gid})
    try:
        info = workdir.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProgonError("unsafe_path", "workdir is not an owned directory", {"grant_id": gid})
    # The run may have taken the server's own access away (a runner with the server's uid owns /work).
    os.chmod(workdir, stat.S_IMODE(info.st_mode) | 0o700)
    if not grant.get("removal_started"):
        if not os.listdir(workdir):
            # Emptied by a cleanup that stopped between the marker and the rmdir, unrecorded: nothing is left to
            # check, and an empty directory of the server loses nothing.
            os.rmdir(workdir)
            return
        _check_marker(grant, workdir)
        grant["removal_started"] = True
        _write(ctx, grant)
    if tree.clear(workdir, keep=MARKER):
        _run_reclaim_helper(ctx, grant, workdir)
        if tree.clear(workdir, keep=MARKER):
            raise ProgonError("reclaim_failed", "directories of other users remain after the reclaim helper",
                              {"grant_id": gid})
    with contextlib.suppress(FileNotFoundError):
        os.unlink(workdir / MARKER)
    os.rmdir(workdir)


def _check_marker(grant, workdir):
    marker = store.read_marker(workdir / MARKER)
    if marker is None:
        raise ProgonError("ownership_mismatch", "workdir marker is missing or unreadable",
                          {"grant_id": grant["grant_id"]})
    if marker != {"grant_id": grant["grant_id"], "owner": grant["owner"]}:
        raise ProgonError("ownership_mismatch", "workdir marker does not match the grant",
                          {"grant_id": grant["grant_id"]})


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

# The descriptor of the gc lock a detached pass gets from the acquire that started it.
GC_LOCK_FD = 3
SCHEDULED_GC_WAIT_SECONDS = 120


def gc_detached(ctx, lock_fd=None, *, scheduled=False):
    """Run GC under the root's lock. Only the scheduled pass waits for a preceding pass to finish.
    `lock_fd`: the lock file the starting acquire opened and locked (spawn_gc), checked to be the root's own."""
    if lock_fd is not None:
        _check_lock_fd(ctx, lock_fd)
    try:
        fd = lock_fd if lock_fd is not None else store.open_gc_lock(ctx.root)
    except OSError as exc:
        raise ProgonError("internal_error", "the gc lock cannot be opened: %s" % (exc.strerror or exc),
                          {"path": str(store.gc_lock_path(ctx.root))}) from None
    wait_seconds = SCHEDULED_GC_WAIT_SECONDS if scheduled else 0
    with store.gc_lock(ctx.root, fd, wait_seconds=wait_seconds, monotonic=ctx.monotonic, sleep=ctx.sleep) as held:
        if not held:
            return {"removed": [], "pending": [], "skipped": "gc_running", "holder_root": str(ctx.root)}
        return gc(ctx, scheduled=scheduled)


def _check_lock_fd(ctx, fd):
    try:
        given = os.fstat(fd)
        own = os.stat(store.gc_lock_path(ctx.root), follow_symlinks=False)
    except OSError:
        given = own = None
    if given is None or not stat.S_ISREG(given.st_mode) or (given.st_dev, given.st_ino) != (own.st_dev, own.st_ino):
        raise ProgonError("invalid_arguments", "--lock-fd is not the root's gc lock", {"field": "lock_fd"})


def spawn_gc(ctx):
    """Start `progon-server gc --detached` in a session of its own, stdio on /dev/null, and return at once: `acquire`
    leaves the cleanups of other grants (broker stops, `docker rm`, the reclaim helper and its image) to it instead of
    waiting for them. One at a time: the lock is taken here and handed to the pass (`--lock-fd`), which holds it to
    its end, so no second process is started meanwhile. Nothing is started while a pass holds it; a lock file that
    cannot be opened (a full disk, a link in its place) or a pass that cannot be started is a skipped pass, left to
    the next `acquire` or an explicit `gc`: admission goes on. So is any other error of the handing over (a flock the
    kernel refuses, no descriptor left for the copy, EMFILE): the lock goes with the descriptors closed here."""
    try:
        fd = store.open_gc_lock(ctx.root)
    except OSError:
        return None
    try:
        return _spawn_holding(ctx, fd)
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)  # the pass keeps the lock through its own descriptor of the same open file


def _spawn_holding(ctx, fd):
    """spawn_gc with the lock file open on `fd`: take its flock and start the pass on it, or None."""
    if not store.try_flock(fd):
        return None
    source = fd if fd != GC_LOCK_FD else os.dup(fd)  # dup2 onto itself would keep close-on-exec
    try:
        command = [sys.executable, str(Path(ctx.root) / "bin" / "progon-server.pyz"), "gc", "--protocol", "1",
                   "--root", str(ctx.root), "--detached", "--lock-fd", str(GC_LOCK_FD)]
        actions = [(os.POSIX_SPAWN_OPEN, n, os.devnull, os.O_RDWR, 0) for n in (0, 1, 2)]
        actions.append((os.POSIX_SPAWN_DUP2, source, GC_LOCK_FD))
        return os.posix_spawn(command[0], command, os.environ, file_actions=actions, setsid=True)
    finally:
        if source != fd:
            os.close(source)


def gc(ctx, *, scheduled=False):
    """Expire grants past their deadlines, retry pending cleanups, drop old grant files.

    Each grant is on its own: whatever fails for one (an unreadable record, a full disk, a tree that cannot be
    removed) is reported in `pending` and the pass goes on, so no grant stops admission on the VM (`acquire` starts
    it detached, spawn_gc, and does not wait for it).
    """
    removed = []
    pending = []
    errors = {}  # grant id -> the code of the history write that failed for it this pass
    now = ctx.now()
    retention = ctx.config.retention_days * SECONDS_PER_DAY
    durability = history.DurabilityCheck(ctx.root, now, ctx.config.history_months)
    history_jobs = _FinalizedJobIndex(ctx.root)
    left = []  # finished grants whose release left images it could not remove
    leftovers = None  # grant ids that Docker objects carry, read once when a finished grant is there to check
    for gid in store.list_grant_ids(ctx.root):
        try:
            grant = store.read_grant(ctx.root, gid)
            if grant is None:
                continue
            if grant.get("images_left"):
                left.append(gid)
            if not (grant.get("open_file") or grant.get("closing") or grant.get("cleanup_pending")
                    or grants.is_terminal(grant)):
                _adopt_open_marker(ctx, gid)
            if (grant.get("cleanup_pending") or grant.get("closing")) and not grants.is_terminal(grant):
                # A release that could not finish (its caller is gone): the run is over, so finish it as released
                # instead of waiting for the grant's deadline. A cleanup still running is refused by its
                # cleanup lock and retried by the next gc.
                cleanup(ctx, gid, grant.get("closing") or "released")
                removed.append({"grant_id": gid, "action": "cleaned"})
            elif not grants.is_terminal(grant):
                reason = grants.deadline_passed(ctx, grant)
                if reason is not None and _mark_expiring(ctx, gid, reason):
                    cleanup(ctx, gid, "expired")
                    removed.append({"grant_id": gid, "action": "expired", "reason": reason})
                elif store.closing_unrecorded(ctx.root, grant):
                    # A release began (its open marker is gone) but a full disk kept it from being recorded.
                    cleanup(ctx, gid, "released")
                    removed.append({"grant_id": gid, "action": "cleaned"})
            elif grant.get("cleanup_pending"):
                cleanup(ctx, gid, grant["state"])
                removed.append({"grant_id": gid, "action": "cleaned"})
            else:
                # the history first: its lines are written before Docker is asked anything
                _sync_history(ctx, gid, errors, history_jobs)
                if leftovers is None:
                    leftovers = _labelled(ctx)
                if isinstance(leftovers, ProgonError):
                    # Docker did not answer the inventory: whether it still holds something of the grant is not
                    # known, so nothing is decided (the record stays, past its retention too) and the pass says so.
                    pending.append({"grant_id": gid, "code": leftovers.code})
                    continue
                if gid in leftovers:
                    # Finished, yet Docker still holds something of it (a start that raced its release): clean again.
                    cleanup(ctx, gid, grant["state"])
                    removed.append({"grant_id": gid, "action": "cleaned"})
                    continue
                ended = store.epoch(grant.get("released_at") or grant["created_at"])
                if now - ended > retention and _delete_after_history(ctx, gid, now, retention, errors, durability,
                                                                     history_jobs):
                    removed.append({"grant_id": gid, "action": "deleted"})
                continue
            # a grant this pass ended or cleaned: its lines, should the cleanup not have written them
            _sync_history(ctx, gid, errors, history_jobs)
        except Exception as exc:
            pending.append({"grant_id": gid, "code": _as_error(exc).code})
    _sweep_stages(ctx)
    try:
        waits.sweep(ctx, now)  # the expired wait announcements (protocol §2 `state/waits/`)
    except Exception:  # left to the next pass: the pass's answer does not change
        pass
    removed_months = []
    try:
        history.require_enabled(ctx.root)
        history.prepare_month(ctx.root, now)
        removed_months = history.prune(ctx.root, now, ctx.config.history_months)
    except history.HistoryUnavailable as exc:
        # a disabled history is told by the grants it keeps; a busy one is the next pass's
        if exc.code not in ("history_disabled", history.BUSY):
            errors.setdefault(None, exc.code)
    except Exception as exc:  # the months wait for the next pass; the grants' results stand
        errors.setdefault(None, _as_error(exc).code)
    legacy_recovery = _gc_legacy_images(ctx, now, scheduled)
    image_store = _gc_image_store(ctx, now)
    from . import imagegc

    owned_images = imagegc.collect(ctx)
    source_store = _gc_source_store(ctx)
    if left:
        with contextlib.suppress(OSError, ValueError, ProgonError):
            _refresh_legacy_image_lists(ctx, now, left)
    cache = _gc_build_cache(ctx, now, left)
    return {"removed": removed, "pending": pending,
            "history": {"errors": [{"grant_id": gid, "code": code} for gid, code in errors.items()],
                        "removed_months": removed_months},
            "image_store": image_store, "source_store": source_store, "build_cache": cache,
            "owned_images": owned_images, "legacy_recovery": legacy_recovery}


def gc_dry_run(ctx):
    """Report visible owned-image candidates without performing grant cleanup or writing GC state."""
    from . import imagegc

    result = {"owned_images": imagegc.collect(ctx, dry_run=True)}
    last_recovery = imagestore.read_json(_legacy_recovery_report(ctx.root))
    if isinstance(last_recovery, dict):
        result["legacy_recovery"] = last_recovery
    try:
        result["legacy_inventory_candidates"] = len(_grant_image_candidates(ctx, ctx.now()))
    except (OSError, ValueError, ProgonError) as exc:
        result["legacy_inventory_error"] = exc.code if isinstance(exc, ProgonError) else "image_gc_unavailable"
    return result


_IMAGE_RECOVERY_INTERVAL = 3600  # one host-wide inventory per root per hour, outside every builder lock
_IMAGE_LIST_RETRY_INTERVAL = 300


def _legacy_recovery_report(root):
    return store.state_dir(root) / "grant-image-recovery-report.json"


def _gc_legacy_images(ctx, now, scheduled):
    """Run the history-based collector independently of the shared image store's housekeeping."""
    report = {"eligible": 0, "removed": 0}
    try:
        if ctx.config.image_gc_mode != "enforce":
            report["skipped"] = "dry_run"
        else:
            path = store.state_dir(ctx.root) / "grant-image-recovery.lock"
            with imagestore.attempt(path, shared=False) as free:
                if free:
                    _recover_grant_images(ctx, now, report, scheduled)
                else:
                    report["skipped"] = "recovery_busy"
    except preparation.PreparationError as exc:
        report["skipped"] = exc.code
    except _ImageRetryBudget:
        report["skipped"] = "budget"
    except (OSError, ValueError, ProgonError) as exc:
        report["error"] = exc.code if isinstance(exc, ProgonError) else "image_recovery_unavailable"
    with contextlib.suppress(OSError):
        store.write_json(_legacy_recovery_report(ctx.root), report)
    return report


def _dangling_grant_images(ctx):
    for image in ctx.docker.dangling_image_summaries(grants.LABEL_GRANT):
        labels = image.get("Labels") if isinstance(image, dict) else None
        if not isinstance(labels, dict):
            continue
        gid, image_id = labels.get(grants.LABEL_GRANT), image.get("Id")
        if store.valid_grant_id(gid) and isinstance(image_id, str) and IMAGE_ID.fullmatch(image_id):
            yield gid, image_id, labels, image.get("Created")


def _refresh_legacy_image_lists(ctx, now, grants_left):
    """Find missing heads and newly exposed parents in one inventory outside the builder locks."""
    path = store.state_dir(ctx.root) / "grant-image-recovery.lock"
    with imagestore.attempt(path, shared=False) as free:
        if not free:
            return
        due, cached = {}, None
        for gid in grants_left:
            with contextlib.suppress(OSError, ValueError, ProgonError):
                grant = store.read_grant(ctx.root, gid)
                left = (grant or {}).get("images_left") or {}
                discovery = left.get("discovery") or {}
                initial = bool(discovery and not discovery.get("listed") and now >= discovery.get("retry_at", 0))
                heads = left.get("legacy_heads") or {}
                ready = {}
                if heads and now >= left.get("legacy_retry_at", 0):
                    if cached is None:
                        cached = buildcache.read(ctx.root)
                    pending = cached.keys() | (left.get("images") or {}).keys() | (left.get("peer_wait") or {}).keys()
                    ready = {image_id: parent for image_id, parent in heads.items() if image_id not in pending}
                if initial or ready:
                    due[gid] = (initial, ready)
        if not due:
            return
        found = {gid: [] for gid in due}
        failure = None
        try:
            for gid, image_id, _, _ in _dangling_grant_images(ctx):
                if gid in found:
                    found[gid].append(image_id)
        except (OSError, ValueError, ProgonError) as exc:
            failure = str(exc)[:80]
        for gid, (initial, ready) in due.items():
            with contextlib.suppress(OSError, ValueError, ProgonError), store.grant_lock(ctx.root, gid):
                grant = store.read_grant(ctx.root, gid)
                left = (grant or {}).get("images_left") or {}
                discovery = left.get("discovery") or {}
                initial = initial and discovery and not discovery.get("listed")
                heads = left.get("legacy_heads") or {}
                ready = {image_id: parent for image_id, parent in ready.items() if heads.get(image_id) == parent}
                if not initial and not ready:
                    continue
                if failure is not None:
                    if initial:
                        discovery["retry_at"] = now + _IMAGE_LIST_RETRY_INTERVAL
                    if ready:
                        left["legacy_retry_at"] = now + _IMAGE_LIST_RETRY_INTERVAL
                    grants.record(ctx, grant, "image_list_failed", failure, "image_list_failed")
                else:
                    parents = set(ready.values())
                    candidates = found[gid] if initial else [image_id for image_id in found[gid] if image_id in parents]
                    if candidates or initial:
                        known = _merged(discovery.get("candidates", ()), left.get("images") or {})
                        known_ids = set(known)
                        legacy = [image_id for image_id in candidates if image_id not in known_ids]
                        left["discovery"] = {"candidates": _merged(known, candidates),
                                             "legacy": _merged(discovery.get("legacy", ()), legacy), "listed": True}
                        left.pop("retry", None)
                    if ready:
                        left.pop("legacy_retry_at", None)
                        left["legacy_heads"] = {image_id: parent for image_id, parent in heads.items()
                                                if image_id not in ready}
                store.write_grant(ctx.root, grant)


_RECOVERY_FENCE_WAIT_SECONDS = 120


@contextlib.contextmanager
def _recovery_fence(ctx, bound, scheduled):
    build_lock = bound.path / "builds.lock"
    if not scheduled:
        with preparation.preparation_lock(ctx.root, None, 0), imagestore.attempt(build_lock, shared=False) as held:
            yield held
        return

    deadline = ctx.monotonic() + _RECOVERY_FENCE_WAIT_SECONDS

    def stop():
        return "builds_busy" if ctx.monotonic() >= deadline else None

    def sleep(seconds):
        ctx.sleep(min(seconds, max(0.0, deadline - ctx.monotonic())))

    # Classic builds take the same locks in the same order. Close admission before draining the shared readers.
    # The exclusive build fence is sufficient once taken, so reopen admission while scanning and removing.
    with preparation.preparation_lock(ctx.root, None, _RECOVERY_FENCE_WAIT_SECONDS, stop=stop,
                                      monotonic=ctx.monotonic, sleep=sleep), contextlib.ExitStack() as fence:
        try:
            with imagestore.hold(build_lock.with_name(preparation.BUILD_ADMISSION_LOCK), shared=False,
                                 stop=stop, sleep=sleep):
                fence.enter_context(imagestore.hold(build_lock, shared=False, stop=stop, sleep=sleep))
        except imagestore.Stopped:
            yield False
        else:
            yield True


def _recover_grant_images(ctx, now, report, scheduled):
    """Recover classic label steps lost by old cleanup. Keep the scan cursor across short GC turns."""
    cursor = store.state_dir(ctx.root) / "grant-image-recovery.json"
    saved = {}
    with contextlib.suppress(FileNotFoundError, ValueError):
        saved = json.loads(cursor.read_text())
    if not isinstance(saved, dict):
        saved = {}
    todo = saved.get("images") or []
    if not isinstance(todo, list) or not all(
            isinstance(item, list) and len(item) == 3 and all(isinstance(part, str) for part in item)
            and IMAGE_ID.fullmatch(item[0]) and store.valid_grant_id(item[1]) for item in todo):
        todo = []
    scanned = saved.get("scanned_at", 0)
    recent = isinstance(scanned, (int, float)) and 0 <= now - scanned < _IMAGE_RECOVERY_INTERVAL
    if not todo and recent:
        report["skipped"] = "recent"
        return
    _, bound = diskledger.verified_store(ctx.config, ctx.docker)
    if bound is None:
        report["skipped"] = "image_store_unavailable"
        return  # the builder fence and ownership records must describe this daemon
    imagestore.register_root(bound.path, ctx.root)
    same_daemon = saved.get("daemon") == bound.daemon_id
    if not same_daemon:
        todo = []
    if not recent or not same_daemon:
        scanned = now
        # Preserve retries if this inventory fails. New candidates join the queue without duplicating
        # unconsumed candidates from this daemon.
        store.write_json(cursor, {"scanned_at": scanned, "daemon": bound.daemon_id, "images": todo})
        known = {image_id for image_id, _, _ in todo}
        new = [item for item in _grant_image_candidates(ctx, now) if item[0] not in known]
        if new:
            todo.extend(new)
            store.write_json(cursor, {"scanned_at": scanned, "daemon": bound.daemon_id, "images": todo})
        if not todo:
            report["skipped"] = "no_candidates"
            return
    until = ctx.monotonic() + buildcache.GC_SECONDS

    def check():
        if ctx.monotonic() >= until:
            raise _ImageRetryBudget

    ready, retry_checks = {}, []
    examined = 0
    scope = imagestage.root_hash(ctx.root)
    for image_id, gid, owner in todo[:buildcache.GC_AT_ONCE]:
        if ctx.monotonic() >= until:
            report["skipped"] = "budget"
            break
        try:
            grant = store.read_grant(ctx.root, gid)
            if grant is None or (grants.is_terminal(grant) and not grant.get("cleanup_pending")
                                 and not grant.get("images_left") and grant["owner"] == owner):
                # The step's command is immutable for its full id. Check this outside the build fences.
                command = ctx.docker.image_creation_command(image_id)
                if command in (f"/bin/sh -c #(nop)  LABEL progon.grant={gid}",
                               f"/bin/sh -c #(nop)  LABEL progon.image.grant={gid}",
                               f"/bin/sh -c #(nop)  LABEL progon.image.root={scope}",
                               f"/bin/sh -c #(nop)  LABEL progon.owner={owner}"):
                    ready[examined] = (image_id, gid, owner)
        except (OSError, ValueError, ProgonError) as exc:
            report["error"] = exc.code if isinstance(exc, ProgonError) else "image_recovery_unavailable"
            retry_checks.append(examined)
        examined += 1
    consumed = min(ready, default=examined)
    try:
        if ready:
            with _recovery_fence(ctx, bound, scheduled) as free:
                if not free:
                    report["skipped"] = "builds_busy"
                    return
                inspect_until = ctx.monotonic() + buildcache.GC_SECONDS
                protected = _peer_images(ctx, recovery_store=bound, inspect=lambda ref: _retry_inspect(
                    ctx, ref, lambda: ctx.monotonic() >= inspect_until))
                until = ctx.monotonic() + buildcache.GC_SECONDS
                for index, (image_id, gid, owner) in ready.items():
                    consumed = index
                    if image_id in protected:
                        report["protected"] = report.get("protected", 0) + 1
                        continue
                    try:
                        check()
                        state, _ = _grant_image(ctx, {"grant_id": gid, "owner": owner}, image_id)
                        if state == "live":
                            check()
                            report["eligible"] += 1
                            if ctx.docker.remove_image(image_id):
                                report["removed"] += 1
                    except (OSError, ValueError, ProgonError) as exc:
                        report["error"] = exc.code if isinstance(exc, ProgonError) else "docker_unavailable"
                consumed = examined
    finally:
        if consumed:
            remaining = todo[consumed:] + [todo[index] for index in retry_checks if index < consumed]
            store.write_json(cursor, {"scanned_at": scanned, "daemon": bound.daemon_id, "images": remaining})
    if not report["removed"] and "skipped" not in report and "error" not in report:
        report["skipped"] = ("docker_refused" if report["eligible"] else "protected" if report.get("protected")
                             else "no_safe_candidates")


def _grant_image_candidates(ctx, now):
    """A reserved label alone is insufficient. Narrow the inventory to builds of this root's closed grants."""
    first = history.retention_start(now, ctx.config.history_months)
    lines, _, _, _ = history.read_months(ctx.root, history.month_of(first), history.month_of(now))
    with_base = {line["grant_id"] for line in lines
                 if line.get("kind") == "grant" and store.valid_grant_id(line.get("grant_id"))}
    finished = {grant["grant_id"]: grant for grant in stats.merge(ctx.root, [], lines)
                if grant["grant_id"] in with_base and grant.get("end") and grant.get("cleanup_pending") is False
                and "build" in (grant.get("preparation_seconds") or {})}
    if not finished:
        return []
    candidates = []
    scope = imagestage.root_hash(ctx.root)
    for gid, image_id, labels, created in _dangling_grant_images(ctx):
        grant = finished.get(gid)
        if grant is None:
            continue
        owner = grant["owner"]
        acquired = stats.moment_of(grant.get("acquired_at"))
        ended = stats.moment_of(grant.get("ended_at"))
        if (isinstance(owner, str) and owner and labels.get(grants.LABEL_OWNER) in (None, owner)
                and labels.get("progon.image.root") in (None, scope)
                and type(created) is int and acquired is not None and ended is not None
                and acquired <= created <= ended):
            candidates.append((image_id, gid, owner))
    return candidates


def _sweep_stages(ctx):
    """The image stage files of the grants whose cleanup is done, or whose record is gone (imagestage.sweep): what an
    `image-stage` started late wrote after the cleanup removed them. A live grant's stage, and one of a grant whose
    cleanup is pending, stay. What cannot be read or removed now is left to the next pass, as nothing of a run."""
    try:
        stage_ids = imagestage.stage_grant_ids(ctx.root)
    except OSError:
        return
    for gid in stage_ids:
        try:
            grant = store.read_grant(ctx.root, gid)
            if grant is None or (grants.is_terminal(grant) and not grant.get("cleanup_pending")):
                imagestage.sweep(ctx, gid)
        except (OSError, ValueError, ProgonError):
            continue


def _gc_image_store(ctx, now):
    """The lifecycle of the image store the daemon's roots share (imagedisk.gc): {removed} or {error}. A store not
    made or not bound yet has nothing to remove; one that cannot be used, or is another daemon's, is left as it is:
    nothing is written in it, not even a lock. After the lifecycle the store's snapshot of what is evictable
    (`inventory.json`, protocol §4) is written anew, so the passes that acquires start keep it fresh for admission
    and `status`; a snapshot that cannot be written now is left to the next pass, the pass's answer unchanged."""
    from . import imagedisk, imagestore
    try:
        info = ctx.docker.daemon_info()
        path, daemon_id, anchored, _ = imagestore.check_binding(ctx.config, ctx.docker, info)
        if path.is_dir():
            with contextlib.suppress(OSError):
                imagestore.register_root(path, ctx.root)
        if not anchored:
            return {"removed": None}
        bound = imagestore.Store(path, daemon_id)
        removed = imagedisk.gc(bound, now, ctx.config.context_keep_seconds, sleep=ctx.sleep)
        with contextlib.suppress(OSError, ValueError, ProgonError):
            imagedisk.snapshot(bound, ctx.docker, ctx.device, ctx.now(), info,
                               image_directory=ctx.config.docker_image_dir)
        return {"removed": removed}
    except imagestore.Unusable as exc:
        return {"error": exc.reason}
    except (OSError, ValueError, ProgonError):
        return {"error": "image_store_unavailable"}


def _gc_build_cache(ctx, now, left=()):
    """The root's build cache (buildcache), with what the releases of the grants `left` could not remove: its images unused for `build_cache_keep_seconds` removed, children first,
    at most GC_AT_ONCE in a pass and none started later than GC_SECONDS, under the preparation flock taken without
    waiting: {removed, kept}, {skipped} when a cleanup lock is busy or unavailable,
    or {error} when the daemon does not answer."""
    until = ctx.monotonic() + buildcache.GC_SECONDS
    enough = lambda: ctx.monotonic() >= until
    try:
        with preparation.preparation_lock(ctx.root, None, 0):
            if left:
                return _gc_image_turns(ctx, now, left, enough)
            return _reclaim_old_cache(ctx, now, enough)
    except preparation.PreparationError as exc:
        return {"skipped": exc.code}
    except ProgonError as exc:
        return {"error": exc.code}
    except OSError:
        return {"error": "state_unavailable"}


_CACHE_TURN = "old-cache"  # sorts after the hexadecimal grant ids


def _gc_image_turns(ctx, now, left, enough):
    """Run each pending grant and the cache at most once, starting after the last attempted turn."""
    cursor = store.state_dir(ctx.root) / "build-cache-gc.json"
    previous = ""
    with contextlib.suppress(OSError, ValueError):
        value = json.loads(cursor.read_text())
        if isinstance(value, str) and (value == _CACHE_TURN or store.valid_grant_id(value)):
            previous = value
    turns = sorted([*left, _CACHE_TURN])
    start = bisect.bisect_right(turns, previous)
    last, report = None, None
    inspect_budget_deferred = 0
    ancestry_budget_deferred = []
    try:
        for turn in turns[start:] + turns[:start]:
            if enough():
                break
            last = turn
            if turn == _CACHE_TURN:
                report = _reclaim_old_cache(ctx, now, enough)
            else:
                with contextlib.suppress(ProgonError, OSError):  # its record keeps it; the others go on
                    try:
                        _take_left(ctx, turn, enough)
                    except _ImageInspectBudget as exc:
                        inspect_budget_deferred += 1
                        if exc.ancestor is not None:
                            ancestry_budget_deferred.append({"grant_id": turn, "image_id": exc.ancestor})
    finally:
        if last is not None and last != previous:
            with contextlib.suppress(OSError):
                store.write_json(cursor, last)
    if report is None:
        report = {"removed": 0, "kept": len(buildcache.read(ctx.root))}
    if inspect_budget_deferred:
        report["inspect_budget_deferred"] = inspect_budget_deferred
    if ancestry_budget_deferred:
        report["ancestry_budget_deferred"] = ancestry_budget_deferred
    return report


def _reclaim_old_cache(ctx, now, enough):
    entries = buildcache.read(ctx.root)
    if not entries:  # nothing to remove: the image store is not touched for its lock
        return {"removed": 0, "kept": 0}
    if ctx.config.image_gc_mode == "dry-run":
        return {"skipped": "dry_run", "kept": len(entries)}
    with preparation.build_lock_blocker(ctx.root, ctx.docker) as blocker:
        if blocker is not None:
            return {"skipped": blocker}
        return buildcache.reclaim(ctx.root, ctx.docker, limit=buildcache.GC_AT_ONCE,
                                  unused_before=now - ctx.config.build_cache_keep_seconds, enough=enough)


def _gc_source_store(ctx):
    """The pass over the source store the roots of this user share (sourcestore.gc), by this root's keep time and
    ceiling, whether it enables the store or not: None without one, {unusable} for a path that is not one."""
    with contextlib.suppress(OSError, ValueError, ProgonError):
        sourceroom.sweep_writes(ctx)  # before the store's lock: ledger.lock is never taken under it
    try:
        return sourcestore.gc(ctx, ctx.config.source_keep_seconds, ctx.config.source_store_max_bytes)
    except (OSError, ProgonError):
        return {"unusable": "unavailable"}


class _FinalizedJobIndex(preparation.JobIndex):
    """Share a job snapshot only for grants whose cleanup was known complete before it was taken."""

    def __init__(self, root):
        super().__init__(root)
        self.finalized = None

    def get(self, gid, default):
        if self.finalized is None:
            finalized = set()
            for candidate in store.list_grant_ids(self.root):
                try:
                    grant = store.read_grant(self.root, candidate)
                except (OSError, ProgonError):
                    continue  # the main scan reports the unreadable grant
                if grant is not None and grants.is_terminal(grant) and not grant.get("cleanup_pending"):
                    finalized.add(candidate)
            self.finalized = finalized
        if gid in self.finalized:
            return super().get(gid, default)
        return preparation.grant_jobs(self.root, gid)


def _sync_history(ctx, gid, errors, jobs):
    """The lines the history lacks of the grant. The history lock is tried without waiting, since the grant's lock is
    held: a held history lock leaves the grant to the next pass, and the record stays the source. A failure is the
    pass's `history.errors`, never `pending`."""
    try:
        history.sync(ctx, gid, wait=False, jobs=jobs)
    except history.HistoryUnavailable as exc:
        if exc.code != history.BUSY:
            errors.setdefault(gid, exc.code)
    except (OSError, ValueError):
        errors.setdefault(gid, "history_write_failed")


def _delete_after_history(ctx, gid, now, retention, errors, durability, jobs):
    """Delete the finished grant's record past its retention once the history holds its facts for good: under its
    grant lock, on the record read again (a fact may have changed since the pass began), the missing lines are
    written, then the month files of its lines and the history directory are fsynced; only then the record goes.
    False, with the code in `errors`, while any of it fails: the record stays for the next pass."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        if grant is None or not grants.is_terminal(grant) or grant.get("cleanup_pending") or grant.get("images_left") \
                or now - store.epoch(grant.get("released_at") or grant["created_at"]) <= retention:
            return False
        try:
            history.require_enabled(ctx.root)
            if not history.settled(ctx.root, grant, jobs):
                history.sync(ctx, gid, wait=False, jobs=jobs)  # a held history lock: the record waits for the next pass
                grant = store.read_grant(ctx.root, gid)
                if not history.settled(ctx.root, grant, jobs):
                    raise history.HistoryUnavailable("history_write_failed")
            durability.verify(grant)
        except history.HistoryUnavailable as exc:
            if exc.code != history.BUSY:
                errors[gid] = exc.code
            return False
        except (OSError, ValueError):
            errors[gid] = "history_write_failed"
            return False
        store.delete_grant(ctx.root, gid)
        return True


def _labelled(ctx):
    """Grant ids that a container, network or volume on the host carries (one listing per kind), or the ProgonError
    of a listing Docker did not answer: then the inventory is unknown, not empty."""
    try:
        return ctx.docker.labelled_grants(grants.LABEL_GRANT)
    except ProgonError as exc:
        return exc


def _adopt_open_marker(ctx, gid):
    """Give a live grant recorded by an older server its open marker while the disk has room, so a later cleanup of
    it on a full disk is closed to preparation and found again by gc like one of a new grant. Skipped while a cleanup
    of the grant runs, and when the files or the record cannot be written (the next pass tries again)."""
    try:
        with store.cleanup_lock(ctx.root, gid, shared=True):
            with store.grant_lock(ctx.root, gid, wait=False) as locked:
                if not locked:
                    return
                grant = store.read_grant(ctx.root, gid)
                if grant is None or grant.get("open_file") or grant.get("closing") or grant.get("cleanup_pending") \
                        or grants.is_terminal(grant):
                    return
                store.make_grant_files(ctx.root, gid)
                grant["open_file"] = True
                store.write_grant(ctx.root, grant)
    except (OSError, ProgonError):
        pass


def _mark_expiring(ctx, gid, reason):
    """Re-check the deadline under the grant lock; True when the grant must expire (also when the record of it
    cannot be written: the cleanup frees the disk all the same)."""
    with store.grant_lock(ctx.root, gid):
        grant = store.read_grant(ctx.root, gid)
        if grant is None or grants.is_terminal(grant) or grants.deadline_passed(ctx, grant) != reason:
            return False
        grants.record(ctx, grant, "expiring", "%s deadline passed" % reason, "grant_expired")
        _write(ctx, grant)
        return True
