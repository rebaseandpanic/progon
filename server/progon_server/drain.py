"""Operator drain of a VM (protocol §3 `drain`, `undrain`): an empty window for maintenance.

While the VM is drained, `acquire` refuses new grants with `draining` (exit 10, retryable);
every grant that exists keeps working to its end, and a replayed acquire of one still
answers. `state/drain.json` (`{reason, since}`) exists exactly while the VM is drained.
It is written and removed under the global lock, which `acquire` holds when it checks
it and creates a grant: an acquire either sees the drain or created its grant before
the drain was written, and then that grant is one `drain --status` counts.
"""

import contextlib
import json

from . import store
from .errors import ProgonError

DRAIN_NAME = "drain.json"
REASON_LIMIT = 200


def drain_path(root):
    return store.state_dir(root) / DRAIN_NAME


def current(root):
    """`{reason, since}` while the VM is drained, else None."""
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
    return {"reason": reason if isinstance(reason, str) else None, "since": document["since"]}


def refuse_if_drained(root):
    """Raise `draining` while the VM is drained (acquire calls it under the global lock)."""
    state = current(root)
    if state is not None:
        text = " (%s)" % state["reason"] if state["reason"] else ""
        raise ProgonError("draining", "the VM is drained for maintenance%s; grants come back after undrain" % text,
                          {"reason": state["reason"], "since": state["since"], "retryable": True})


def drain(ctx, reason):
    """Drain the VM; idempotent: a second drain keeps `since` and replaces the reason when one is given."""
    from . import grants  # grants imports this module

    if reason is not None:
        grants.validate_text("reason", reason, REASON_LIMIT)
    store.ensure_layout(ctx.root)
    with store.global_lock(ctx.root):
        before = current(ctx.root)
        since = before["since"] if before else store.iso(ctx.now())
        kept = before["reason"] if before else None
        store.write_json(drain_path(ctx.root), {"reason": reason if reason is not None else kept, "since": since})
    return report(ctx)


def undrain(ctx):
    """Let new grants in again; idempotent."""
    store.ensure_layout(ctx.root)
    with store.global_lock(ctx.root):
        before = current(ctx.root)
        with contextlib.suppress(FileNotFoundError):
            drain_path(ctx.root).unlink()
        store.sync_directory(store.state_dir(ctx.root))
    return {"draining": False, "was_draining": before is not None}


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
    listed = [{
        "grant_id": g["grant_id"], "task": g["task"], "state": g["state"],
        "cleanup_pending": bool(g.get("cleanup_pending")),
        "deadline": g.get("lease_deadline") or g.get("activation_deadline"),
    } for g in remaining]
    return {"draining": state is not None, "reason": state["reason"] if state else None,
            "since": state["since"] if state else None, "live_grants": len(remaining), "empty": not remaining and not swept["pending"],
            "grants": listed, "gc_pending": swept["pending"]}
