"""Whether this VM can build project images: `status.image_build` and the check of `acquire --image-build` (protocol §3).

`status` answers from what it can read without Docker: the configuration, the host's subordinate id files and the
image store's files (its directory, `format`, `anchor.json`, `daemon.json`, `health.json`, `inventory.json`).
`acquire --image-build` reads the configuration again, asks the daemon whether it keeps images in containerd (and
records the answer in `daemon.json` of an existing store, for `status`), and binds the store with the daemon
(`imagestore.bind`): the first one binds it, every later one checks the daemon against the anchor. A builder image
absent from the VM is no unreadiness: the stage pulls it as a run with `buildkit` does.
"""

import json
import os

from . import buildkit, imagestore, store
from .errors import ProgonError

READY = "ready"
UNAVAILABLE = "unavailable"  # the VM cannot build until its operator changes something
UNKNOWN = "unknown"  # a reason that passes: retry later

BUILDER_FAILED_SECONDS = 600  # how long a failed start of the builder keeps the VM from building
# How long a classic image store recorded by an acquire keeps `status` unavailable: an older record counts nothing,
# so a VM whose operator switched the daemon to containerd is offered again and its next acquire asks the daemon.
CLASSIC_RECORD_SECONDS = 600
INVENTORY_FRESH_SECONDS = 300  # an older snapshot of what can be evicted counts nothing
HEALTH_FILE = "health.json"
DAEMON_FILE = "daemon.json"  # {image_store: containerd|classic, checked_at}: what the latest acquire saw
INVENTORY_FILE = "inventory.json"
FILE_LIMIT = 1024 * 1024

FEATURE = "image_build"  # named in `acquire`'s features when the grant may build project images

# Every reason of unreadiness, its state and the hint that says what to do (server/docs/install.md).
HINTS = {
    "buildkit_image_missing": (UNAVAILABLE, "set buildkit_image in server.toml (install.md §3)"),
    "no_subordinate_ids": (UNAVAILABLE, "allot the runner user %d subordinate ids in /etc/subuid and /etc/subgid "
                                        "(install.md §1)" % buildkit.MIN_SUBORDINATE_IDS),
    "runner_is_root": (UNAVAILABLE, "runner_uid and runner_gid must not be 0 (install.md §3)"),
    "image_store_unusable": (UNAVAILABLE, "the image store must be a directory of the server user that no one else "
                                          "may write, in format 1 (install.md §3, image_store)"),
    "image_store_not_containerd": (UNAVAILABLE, "the Docker daemon must keep its images in the containerd image "
                                                "store (install.md §1)"),
    "image_store_conflict": (UNAVAILABLE, "every root on this Docker daemon must name the same image store, one made "
                                          "for this daemon (install.md §3, image_store)"),
    "builder_failed": (UNKNOWN, "the builder failed to start within the last %d s; it is tried again after that "
                                "(install.md §1)" % BUILDER_FAILED_SECONDS),
    "check_unavailable": (UNKNOWN, "the readiness could not be checked now: the image store's files or Docker did "
                                   "not answer; retry (install.md §1)"),
}


# ---- status ----------------------------------------------------------------------------------------------------------

def status_field(ctx):
    """`status.image_build`: {state, reason, hint, evictable_mib, measured_at}, without Docker and without writing."""
    evictable_mib, measured_at = 0, None
    reason = configuration_reason(ctx.config)
    if reason is None:
        try:
            path = imagestore.check_files(ctx.config)
        except imagestore.Unusable as exc:
            reason = exc.reason
        except OSError:
            reason = "check_unavailable"
        else:
            try:
                if recorded_classic(path, ctx.now()):
                    reason = "image_store_not_containerd"
                elif builder_failed(path, ctx.now()):
                    reason = "builder_failed"
                evictable_mib, measured_at = evictable(path, ctx.root, ctx.now())
            except OSError:
                reason = "check_unavailable"
    field = {"state": READY, "reason": None, "hint": None, "evictable_mib": evictable_mib, "measured_at": measured_at}
    if reason is not None:
        field.update(state=HINTS[reason][0], reason=reason, hint=HINTS[reason][1])
    return field


def configuration_reason(config):
    """The reason this host's configuration rules out building, or None."""
    if not config.buildkit_image:
        return "buildkit_image_missing"
    if config.runner_uid == 0 or config.runner_gid == 0:
        return "runner_is_root"
    for path in (buildkit.SUBUID_FILE, buildkit.SUBGID_FILE):
        found = buildkit.subordinate_ids(path, config.runner_uid)
        if found is None or found[1] < buildkit.MIN_SUBORDINATE_IDS:
            return "no_subordinate_ids"
    return None


# ---- acquire ---------------------------------------------------------------------------------------------------------

def require(ctx):
    """The check of `acquire --image-build`: the bound store, else `image_builder_unavailable` (exit 10) with
    `details{reason, hint}`. The configuration is read again, not taken from an earlier `status`."""
    reason = configuration_reason(ctx.config)
    if reason is not None:
        raise refusal(reason)
    try:
        info = ctx.docker.daemon_info()
        containerd = imagestore.containerd_image_store(info)
        # what is there is checked whole, writing nothing, before the record is written: a store that cannot serve
        # this daemon is refused for that and left as it is
        path = imagestore.check_binding(ctx.config, ctx.docker, info)[0]
        _record_image_store(ctx, path, containerd)
        if not containerd:
            raise refusal("image_store_not_containerd")
        bound = imagestore.bind(ctx.config, ctx.docker, info)
    except imagestore.Unusable as exc:
        raise refusal(exc.reason, exc.details)
    except OSError:  # the store's files could not be read now
        raise refusal("check_unavailable")
    except ProgonError as exc:
        if exc.code in ("docker_unavailable", "docker_error"):
            raise refusal("check_unavailable", {"docker": exc.code})
        raise
    try:
        failed = builder_failed(bound.path, ctx.now())
    except OSError:
        raise refusal("check_unavailable")
    if failed:
        raise refusal("builder_failed")
    return bound


def _record_image_store(ctx, path, containerd):
    """Record in the existing store at `path`, which `imagestore.check_binding` found able to serve this daemon, which
    image store the daemon has, so that `status` can say it without Docker. A store not made yet is not made for it.
    An OSError is raised."""
    if not os.path.isdir(path):
        return
    value = "containerd" if containerd else "classic"
    found = _read_json(os.path.join(path, DAEMON_FILE))
    if containerd and isinstance(found, dict) and found.get("image_store") == value:
        return  # a classic record is written again: its `checked_at` is what keeps it counting
    store.write_json(os.path.join(path, DAEMON_FILE), {"image_store": value, "checked_at": store.iso(ctx.now())})


def recorded_classic(path, now):
    """Whether the latest `acquire --image-build` found the daemon without the containerd image store less than
    CLASSIC_RECORD_SECONDS ago. A record that is older, or whose `checked_at` is missing or unreadable, counts
    nothing; an OSError of reading it is raised."""
    found = _read_json(os.path.join(path, DAEMON_FILE))
    if not isinstance(found, dict) or found.get("image_store") != "classic":
        return False
    checked_at = _moment(found.get("checked_at"))
    return checked_at is not None and now - checked_at < CLASSIC_RECORD_SECONDS


def refusal(reason, details=None):
    extra = {key: value for key, value in (details or {}).items() if key not in ("reason", "hint")}
    return ProgonError("image_builder_unavailable", "this VM cannot build project images now: %s" % reason,
                       dict(extra, reason=reason, hint=HINTS[reason][1]))


# ---- the store's health and inventory ----------------------------------------------------------------------------------

def record_builder_start(path, ok, now, message=""):
    """Record the outcome of the latest start of a builder in the store at `path` (`health.json`): a failure keeps
    the VM from building for BUILDER_FAILED_SECONDS, a success ends that at once."""
    store.write_json(os.path.join(path, HEALTH_FILE), {"builder": {"ok": bool(ok), "at": store.iso(now),
                                                                   "message": str(message)[:500]}})


def builder_failed(path, now):
    """Whether the latest builder start recorded in the store failed less than BUILDER_FAILED_SECONDS ago. A missing
    or unreadable record is none; an OSError of reading it is raised."""
    health = _read_json(os.path.join(path, HEALTH_FILE))
    builder = health.get("builder") if isinstance(health, dict) else None
    if not isinstance(builder, dict) or builder.get("ok") is not False:
        return False
    at = _moment(builder.get("at"))
    return at is not None and now - at < BUILDER_FAILED_SECONDS


def evictable(path, root, now):
    """(evictable MiB on the filesystem of the root, measured_at) from the store's inventory snapshot: nothing counts
    when it is missing, unreadable or older than INVENTORY_FRESH_SECONDS."""
    inventory = _read_json(os.path.join(path, INVENTORY_FILE))
    if not isinstance(inventory, dict):
        return 0, None
    measured_at = inventory.get("measured_at")
    moment = _moment(measured_at)
    if moment is None:
        return 0, None
    if not _fresh(moment, now):
        return 0, measured_at
    filesystems = inventory.get("filesystems")
    if not isinstance(filesystems, list):  # a snapshot of another shape counts nothing
        return 0, measured_at
    device = os.stat(root).st_dev
    for entry in filesystems:
        if not isinstance(entry, dict):
            continue
        st_dev = entry.get("st_dev")
        if isinstance(st_dev, int) and not isinstance(st_dev, bool) and st_dev == device:
            evictable = entry.get("evictable_bytes")
            if isinstance(evictable, int) and not isinstance(evictable, bool) and evictable > 0:
                return evictable // (1024 * 1024), measured_at
    return 0, measured_at


def inventory_fresh(path, now):
    """Whether the store's inventory snapshot is there, readable and at most INVENTORY_FRESH_SECONDS old, whatever
    it counts."""
    inventory = _read_json(os.path.join(path, INVENTORY_FILE))
    moment = _moment(inventory.get("measured_at")) if isinstance(inventory, dict) else None
    return moment is not None and _fresh(moment, now)


def _fresh(moment, now):
    return 0 <= now - moment <= INVENTORY_FRESH_SECONDS


def _read_json(path):
    """The JSON document of a file, None when it is missing or not JSON; other OSErrors are raised."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(FILE_LIMIT + 1)
    except FileNotFoundError:
        return None
    if len(data) > FILE_LIMIT:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def _moment(text):
    if not isinstance(text, str):
        return None
    try:
        return store.epoch(text)
    except (ValueError, OverflowError):
        return None
