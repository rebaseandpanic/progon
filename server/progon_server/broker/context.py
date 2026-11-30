"""Shared contract with the server core: paths, labels, names and the grant record.

The grant record is `<root>/state/grants/<gid>.json`, written by the core. The
broker and image preparation only read it.
"""

import datetime
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from progon_server.broker.errors import EXIT_STATE, EXIT_USAGE, BrokerError

GRANT_LABEL = "progon.grant"
OWNER_LABEL = "progon.owner"
ROLE_LABEL = "progon.role"
# The image reference a container's create gave (the broker creates it from the image's id): shown back as its image
# in list and inspect, the label itself hidden (broker/policy.py).
IMAGE_LABEL = "progon.image"
# The role of the bind-type volumes that carry the run's binds below the grant workdir (broker/policy.py), and
# their names after the grant's prefix by the directory they stand for. The core mounts these directories into the
# run container as mounts of their own (runs.py), so the run can neither rename nor replace them.
WORKDIR_ROLE = "workdir-binds"
BIND_VOLUMES = {"repo": "bind-repo", "results": "bind-results"}
# Containers and volumes the server creates for a grant that the broker never shows to the run (runs/buildkit.py,
# the workdir volume).
HIDDEN_ROLES = ("buildkit", WORKDIR_ROLE)
ACTIVE_STATES = ("offered", "running")
MIB = 1024 * 1024

# Where the core mounts the broker socket, the grant workdir and the broker's tools directory inside the run
# container (runs.py mounts them there; the broker presents host paths back in these terms).
CONTAINER_SOCKET = "/var/run/docker.sock"
CONTAINER_WORKDIR = "/work"
CONTAINER_TOOLS = CONTAINER_WORKDIR + "/.progon-tools"

_GRANT_ID = re.compile(r"[0-9a-f]{12,64}")


def check_grant_id(gid):
    if not isinstance(gid, str) or not _GRANT_ID.fullmatch(gid):
        raise BrokerError("invalid_grant", "Grant id must be 12..64 lowercase hex characters", EXIT_USAGE)
    return gid


def name_prefix(gid):
    return "pg-" + gid[:12] + "-"


def grant_network_name(gid):
    return name_prefix(gid) + "net"


def image_namespace(gid):
    return "pg-" + gid[:12]


def grant_file(root, gid):
    return Path(root) / "state" / "grants" / f"{gid}.json"


def workdir(root, gid):
    return Path(root) / "runs" / gid


def proxy_dir(root, gid):
    return Path(root) / "proxies" / gid


def socket_path(root, gid):
    return proxy_dir(root, gid) / "docker.sock"


def tools_dir(root, gid):
    return proxy_dir(root, gid) / "tools"


def features_file(root, gid):
    return proxy_dir(root, gid) / "features.json"


def process_file(root, gid):
    return proxy_dir(root, gid) / "process.json"


def load_grant_record(root, gid):
    """The grant record, `closing` set also when a cleanup removed the grant's open marker without recording it."""
    path = grant_file(root, check_grant_id(gid))
    try:
        record = json.loads(path.read_text())
        if isinstance(record, dict) and record.get("open_file") and not record.get("closing") and not os.path.lexists(
                path.with_name(f"{gid}.open")):
            record["closing"] = "released"
        return record
    except FileNotFoundError:
        raise BrokerError("grant_not_found", "Grant record does not exist", EXIT_STATE, http_status=409) from None
    except (OSError, ValueError) as error:
        raise BrokerError("grant_unreadable", f"Grant record cannot be read: {type(error).__name__}",
                          EXIT_STATE, http_status=503) from None


def atomic_write_json(path, value, mode=0o600):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def process_start_ticks(pid):
    """Field 22 of /proc/<pid>/stat: start time in clock ticks, or None when the process is gone."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def record_event(root, gid, kind, code, http_status, message, once=False):
    """Append one diagnostics event through the core store. Diagnostics never break the operation. `once`: not when
    the grant's kept events already have one of that kind."""
    try:
        from progon_server import store
    except ImportError:
        return
    event = {"at": utc_now(), "kind": kind, "code": code, "http_status": http_status, "message": message[:500]}
    try:
        (store.append_event_once if once else store.append_event)(root, gid, event)
    except Exception:  # the event log is best effort by contract; the refusal itself still reaches the caller
        logging.getLogger("progon.broker").exception("diagnostics event not recorded kind=%s code=%s", kind, code)


@dataclass(frozen=True)
class Grant:
    """The fields of a grant record the broker side relies on."""

    gid: str
    owner: str
    cpu: float
    memory_bytes: int
    disk_bytes: int
    state: str
    containers: tuple
    spec: dict
    # The container the server started for the run; the broker never stops, removes or rewires it.
    run_container: str | None = None
    # Set by the core when the grant's release or expiry starts: the grant is closed from then on.
    closing: bool = False

    @classmethod
    def from_record(cls, record):
        try:
            gid = check_grant_id(record["grant_id"])
            owner = record["owner"]
            cpu = float(record["cpu"])
            memory_bytes = int(record["memory_mib"]) * MIB
            disk_bytes = int(record["disk_mib"]) * MIB
            state = record["state"]
        except (KeyError, TypeError, ValueError):
            raise BrokerError("grant_unreadable", "Grant record lacks required fields", EXIT_STATE, http_status=503) from None
        if not isinstance(owner, str) or not owner or not isinstance(state, str):
            raise BrokerError("grant_unreadable", "Grant record lacks required fields", EXIT_STATE, http_status=503)
        containers = tuple(c for c in record.get("containers") or () if isinstance(c, str))
        spec = record.get("spec") if isinstance(record.get("spec"), dict) else {}
        run_container = record.get("run_container") if isinstance(record.get("run_container"), str) else None
        return cls(gid, owner, cpu, memory_bytes, disk_bytes, state, containers, spec, run_container,
                   bool(record.get("closing")))

    @property
    def prefix(self):
        return name_prefix(self.gid)

    @property
    def labels(self):
        return {GRANT_LABEL: self.gid, OWNER_LABEL: self.owner}

    @property
    def active(self):
        return self.state in ACTIVE_STATES and not self.closing

    def holds(self, labels):
        """Labelled as this grant's, the server-managed objects included (they count in its budget)."""
        labels = labels or {}
        return labels.get(GRANT_LABEL) == self.gid and labels.get(OWNER_LABEL) == self.owner

    def owns(self, labels):
        """The grant's own objects as the run sees them: the server-managed ones (the BuildKit daemon and its
        volume) look absent, so the run can neither inspect, exec into, stop, remove nor mount them."""
        return self.holds(labels) and (labels or {}).get(ROLE_LABEL) not in HIDDEN_ROLES
