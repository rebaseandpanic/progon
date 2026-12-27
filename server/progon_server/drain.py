"""Operator drain of a VM (protocol §3 `drain`, `undrain`): an empty window for maintenance.

While the VM is drained, `acquire` refuses new grants with `draining` (exit 10, retryable);
every grant that exists keeps working to its end, and a replayed acquire of one still
answers. `state/drain.json` (`{reason, since, owner}`) exists exactly while the VM is drained.

A drain may have an owner, an opaque token its caller chooses (`rollout.sh` makes one per walk): another drain and
an undrain must then name the same owner, checked under the same lock as the write, so that nobody lifts or takes
over a drain they did not set by mistake; `undrain --force` is the operator's way to lift any drain.
It is written and removed under the global lock, which `acquire` holds when it checks
it and creates a grant: an acquire either sees the drain or created its grant before
the drain was written, and then that grant is one `drain --status` counts.
"""

import contextlib
import json
import math

from . import store
from .errors import ProgonError

DRAIN_NAME = "drain.json"
REASON_LIMIT = 200
OWNER_LIMIT = 128


def drain_path(root):
    return store.state_dir(root) / DRAIN_NAME


def current(root):
    """`{reason, since, owner}` while the VM is drained (owner None for a drain without one), else None."""
    path = drain_path(root)
    try:
        document = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ProgonError("internal_error", "drain state is corrupt", {"path": str(path), "reason": str(exc)})
    if not isinstance(document, dict) or not isinstance(document.get("since"), str):
        raise ProgonError("internal_error", "drain state is corrupt", {"path": str(path)})
    reason = document.get("reason")
    owner = document.get("owner")
    return {"reason": reason if isinstance(reason, str) else None, "since": document["since"],
            "owner": owner if isinstance(owner, str) else None}


def public(state):
    """What clients see of a drain (`status`): `{reason, since}`, or None; the owner is the operator's."""
    return None if state is None else {"reason": state["reason"], "since": state["since"]}


def _refuse_owner(state, wanted, action):
    """`drain_owned` (exit 4): the drain belongs to another owner (or to none, or has one and none was named)."""
    raise ProgonError("drain_owned", "%s refused: the VM is drained by %s" % (
        action, "owner %s" % state["owner"] if state["owner"] else "a drain without an owner"),
        {"reason": state["reason"], "since": state["since"], "owner": state["owner"], "requested_owner": wanted})


def refuse_if_drained(root):
    """Raise `draining` while the VM is drained (acquire calls it under the global lock)."""
    state = current(root)
    if state is not None:
        text = " (%s)" % state["reason"] if state["reason"] else ""
        raise ProgonError("draining", "the VM is drained for maintenance%s; grants come back after undrain" % text,
                          {"reason": state["reason"], "since": state["since"], "retryable": True})


def drain(ctx, reason, owner=None, *, no_wait=False):
    """Drain the VM, with `owner` when given. Idempotent for the same owner (none counts as an owner): a second drain
    keeps `since` and replaces the reason when one is given. A drain of another owner refuses it (`drain_owned`).
    With `no_wait`, acknowledge the recorded drain and start the gc pass detached."""
    from . import grants, release  # both import this module

    if reason is not None:
        grants.validate_text("reason", reason, REASON_LIMIT)
    if owner is not None:
        grants.validate_text("owner", owner, OWNER_LIMIT)
    store.ensure_layout(ctx.root)
    with store.global_lock(ctx.root):
        before = current(ctx.root)
        if before is not None and before["owner"] != owner:
            _refuse_owner(before, owner, "drain")
        since = before["since"] if before else store.iso(ctx.now())
        kept = before["reason"] if before else None
        state = {"reason": reason if reason is not None else kept, "since": since, "owner": owner}
        store.write_json(drain_path(ctx.root), state)
    if no_wait:
        (ctx.spawn_gc or release.spawn_gc)(ctx)
        return {"draining": True, **state}
    return report(ctx)


def undrain(ctx, owner=None, force=False):
    """Let new grants in again; idempotent. Only the drain's own owner lifts it (none for a drain without one): another
    owner, or none for a drain that has one, is refused (`drain_owned`) and the drain stays; `force` lifts any drain."""
    from . import grants  # grants imports this module

    if owner is not None:
        grants.validate_text("owner", owner, OWNER_LIMIT)
        if force:
            raise ProgonError("invalid_arguments", "undrain takes --owner or --force, not both", {"field": "force"})
    store.ensure_layout(ctx.root)
    with store.global_lock(ctx.root):
        before = current(ctx.root)
        if before is not None and not force and before["owner"] != owner:
            _refuse_owner(before, owner, "undrain")
        with contextlib.suppress(FileNotFoundError):
            drain_path(ctx.root).unlink()
        store.sync_directory(store.state_dir(ctx.root))
    return {"draining": False, "was_draining": before is not None,
            "owner": before["owner"] if before else None}


def report(ctx):
    """The drain state and the grants still on the VM, after a gc pass (as acquire runs one).

    A grant remains while it is not released or expired, or while its cleanup is pending:
    either one still has a workdir or Docker objects on the host. `empty` is true when none
    remains and the gc pass left nothing pending; `gc_pending` lists the grants whose cleanup the gc
    pass could not finish or check (a Docker inventory that did not answer is not an empty one).
    """
    from . import grants, release  # both import this module

    swept = release.gc(ctx)
    state = current(ctx.root)
    remaining = [g for g in store.list_grants(ctx.root) if not grants.is_terminal(g) or g.get("cleanup_pending")]
    now = ctx.now()
    listed = [{
        "grant_id": g["grant_id"], "task": g["task"], "state": g["state"],
        "cleanup_pending": bool(g.get("cleanup_pending")),
        "deadline": g.get("lease_deadline") or g.get("activation_deadline"),
        # seconds until the lease ends, by this VM's clock: a started grant's run ends by then at the latest
        # rounded up, so that "more than N s left" compares the same in whole seconds
        "lease_remaining_seconds": (max(0, math.ceil(store.epoch(g["lease_deadline"]) - now))
                                    if g.get("lease_deadline") else None),
    } for g in remaining]
    return {"draining": state is not None, "reason": state["reason"] if state else None,
            "since": state["since"] if state else None, "owner": state["owner"] if state else None,
            "live_grants": len(remaining), "empty": not remaining and not swept["pending"],
            "grants": listed, "gc_pending": swept["pending"]}
