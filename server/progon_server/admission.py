"""Measured admission (protocol §4).

room = measured free - reserve - startup debt - CPU floor debt, per resource. Disk room
also subtracts the unused part of the disk budgets of live grants. Past its startup window
a live grant counts with at least `cpu_floor` (server.toml) of its granted CPU, so a run in
a quiet phase does not let in grants that overload the host once it is busy again. The host is sampled outside any
lock; the decision itself is taken under the global lock on fresh grant files, where
a grant created after the sample counts with its full budget as startup debt.
"""

import contextlib
import math
import os
import time
from collections import namedtuple
from dataclasses import dataclass, field
from pathlib import Path

from . import docker, store, tree
from .errors import ProgonError

MIB = 1024 * 1024
STARTUP_WINDOW_SECONDS = 60
MIN_FREE_INODES = 1000
MAX_HOLDERS = 8
# What one sample may spend finding the cgroups of the grants' containers (a `docker container inspect` each): a
# `status` or `acquire` must answer well within the client's bound even when Docker is slow. Past it, the grants left
# are counted as unmeasured.
CGROUP_LOOKUP_BUDGET_SECONDS = 10.0


@dataclass
class HostSample:
    cpu_total: float
    cpu_busy: float
    memory_total_mib: float
    memory_available_mib: float
    disk_total_mib: float
    disk_free_mib: float  # what an unprivileged writer may use (f_bavail): the free space admission counts
    disk_bfree_mib: float  # free blocks with the filesystem's reserve (f_bfree): what `df` counts as not used
    inodes_free: int
    # gid -> {"cpu": cores, "memory_mib": MiB} measured over the sample, or None if unknown
    own_usage: dict = field(default_factory=dict)
    # gid -> MiB actually used by the grant's workdir
    workdir_mib: dict = field(default_factory=dict)


# ---- sampling (reads /proc and the filesystem; no lock) -------------------------

HostCapacity = namedtuple("HostCapacity", "cpu_total memory_total_mib disk_total_mib")


def sample_capacity(ctx):
    """Host totals, without inspecting grants, walking workdirs or sampling usage over time."""
    disk = ctx.statvfs(ctx.root)
    return HostCapacity(float(os.cpu_count() or 1), _meminfo().get("MemTotal", 0) / 1024,
                        disk.f_blocks * disk.f_frsize / MIB)


def sample_host(ctx, grants, seconds=1.0):
    now = ctx.now()
    measured = {}
    deadline = time.monotonic() + CGROUP_LOOKUP_BUDGET_SECONDS
    # the grants in their startup window first: theirs is the larger debt when their usage is unknown
    counted = sorted((grant for grant in grants if usage_counts(grant, now, ctx.config.cpu_floor)),
                     key=lambda grant: not in_startup_window(grant, now))
    for grant in counted:
        items = []
        for cid in grant.get("containers", []):
            left = deadline - time.monotonic()
            items.append((cid, _container_cgroup(ctx, cid, min(left, docker.DEFAULT_TIMEOUT)) if left > 0
                          else "unknown"))
        measured[grant["grant_id"]] = items
    first = {gid: [(cid, _cgroup_usage(group)) for cid, group in items] for gid, items in measured.items()}
    cpu_before = _cpu_times()
    started = time.monotonic()
    time.sleep(seconds)
    cpu_after = _cpu_times()
    elapsed = max(1e-6, time.monotonic() - started)
    own_usage = {}
    for gid, items in measured.items():
        cpu = 0.0
        memory = 0
        known = True
        for (cid, group), (_, before) in zip(items, first[gid]):
            after = _cgroup_usage(group)
            if group is not None and (before is None or after is None):
                known = False
                break
            if group is None:
                continue
            cpu += max(0, after[0] - before[0]) / 1e6 / elapsed
            memory += after[1]
        own_usage[gid] = {"cpu": cpu, "memory_mib": memory / MIB} if known else None
    cpu_count = os.cpu_count() or 1
    total_delta = max(1, cpu_after[0] - cpu_before[0])
    idle_delta = cpu_after[1] - cpu_before[1]
    meminfo = _meminfo()
    disk = os.statvfs(ctx.root)  # one measure: the space and inodes of the sample all come from it
    workdir_mib = {}
    for grant in grants:
        if grant["state"] not in store.TERMINAL_STATES:
            workdir_mib[grant["grant_id"]] = directory_bytes(Path(grant["workdir"])) / MIB
    return HostSample(
        cpu_total=float(cpu_count),
        cpu_busy=max(0.0, (1 - idle_delta / total_delta) * cpu_count),
        memory_total_mib=meminfo.get("MemTotal", 0) / 1024,
        memory_available_mib=meminfo.get("MemAvailable", 0) / 1024,
        disk_total_mib=disk.f_blocks * disk.f_frsize / MIB,
        disk_free_mib=disk.f_bavail * disk.f_frsize / MIB,
        disk_bfree_mib=disk.f_bfree * disk.f_frsize / MIB,
        inodes_free=disk.f_favail,
        own_usage=own_usage,
        workdir_mib=workdir_mib,
    )


def host_load(ctx, sample):
    """The host's load as `status` gives it (protocol §3 `host`): the 1-minute load average read now, everything else
    from `sample`, the one `room` is counted on, so the two never disagree; MiB as measured, not rounded. None when
    the load average cannot be read: the rest of the answer does not depend on it."""
    try:
        load1 = ctx.loadavg()[0]
    except OSError:
        return None
    return {"load1": load1, "cores": int(sample.cpu_total), "memory_total_mib": sample.memory_total_mib,
            "memory_available_mib": sample.memory_available_mib, "disk_total_mib": sample.disk_total_mib,
            "disk_free_mib": sample.disk_bfree_mib, "disk_available_mib": sample.disk_free_mib}


def _cpu_times():
    with open("/proc/stat") as handle:
        fields = [int(value) for value in handle.readline().split()[1:9]]
    # idle + iowait count as idle; steal counts as busy
    return sum(fields), fields[3] + fields[4]


def _meminfo():
    values = {}
    with open("/proc/meminfo") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0])
    return values


RTF_UP = 0x0001
RTF_REJECT = 0x0200


def ipv6_default_route(path="/proc/net/ipv6_route"):
    """Whether the host has a usable IPv6 default route: `::/0` up, not a reject route, through a device other than
    the loopback (a host without IPv6 egress has only the kernel's reject routes on `lo`)."""
    try:
        with open(path) as handle:
            lines = handle.read().splitlines()
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) < 10 or fields[0] != "0" * 32 or fields[1] != "00" or fields[9] == "lo":
            continue
        try:
            flags = int(fields[8], 16)
        except ValueError:
            continue
        if flags & RTF_UP and not flags & RTF_REJECT:
            return True
    return False


def _container_cgroup(ctx, cid, timeout):
    """cgroup v2 directory of a running container, None if it does not run, "unknown" when Docker does not say within
    `timeout` seconds or the cgroup cannot be read."""
    try:
        info = ctx.docker.inspect_container(cid, timeout=timeout)
    except ProgonError:
        return "unknown"
    pid = ((info or {}).get("State") or {}).get("Pid") or 0
    if not pid:
        return None
    try:
        with open("/proc/%d/cgroup" % pid) as handle:
            for line in handle:
                if line.startswith("0::"):
                    return Path("/sys/fs/cgroup") / line[3:].strip().lstrip("/")
    except OSError:
        return "unknown"
    return "unknown"


def _cgroup_usage(group):
    """(cpu usage in microseconds, memory bytes) or None when unreadable."""
    if group is None:
        return (0, 0)
    if group == "unknown":
        return None
    try:
        cpu = {}
        for line in (group / "cpu.stat").read_text().splitlines():
            key, _, value = line.partition(" ")
            cpu[key] = value
        return int(cpu["usage_usec"]), int((group / "memory.current").read_text())
    except (OSError, KeyError, ValueError):
        return None


def directory_bytes(path):
    """Allocated bytes below `path`, without following symlinks; a tree of any depth (tree.directory_bytes)."""
    return tree.directory_bytes(path)


# ---- decision (pure) -----------------------------------------------------------

def in_startup_window(grant, now):
    started = store.epoch(grant.get("started_at"))
    return started is None or now - started < STARTUP_WINDOW_SECONDS


def floored(grant, now, cpu_floor):
    """Whether the grant keeps a CPU floor: a run going on (`running`) past its startup window, with a floor. A grant
    whose run has exited takes no more CPU, one not started yet is in its startup window."""
    return grant["state"] == "running" and not in_startup_window(grant, now) and cpu_floor > 0


def usage_counts(grant, now, cpu_floor):
    """Whether room() reads the grant's measured usage: a live grant in its startup window, or one with a floor."""
    if grant["state"] in store.TERMINAL_STATES:
        return False
    return in_startup_window(grant, now) or floored(grant, now, cpu_floor)


def evictable_mib(config, root, now, source=None, fs=None, lives=None):
    """What eviction could free for this root's admission (protocol §4), in MiB: the evictable space on the root's
    filesystem in the image store's snapshot (`inventory.json`, at most 300 s old; other filesystems never count),
    less every live claim there and the unused reserves of the other roots' grants there. 0 without a usable store,
    a fresh snapshot or a readable ledger; never below 0 without `source`.

    With `source` (sourcestore.estimate of the root's filesystem `fs`, a root of this version) the net of the source
    store is added (`nets`), less the live writes into it that net does not cover: below 0 by those writes when the
    nets are 0. `lives(pid, start_ticks)` says whether the writer of a write into it still lives."""
    from . import diskledger, imageready  # imageready imports buildkit, which imports grants, which imports this
    if source is None:
        try:
            path = diskledger.store_path(config)
            if path is None:
                return 0
            evictable, _ = imageready.evictable(path, root, now)
            if evictable <= 0:
                return 0
            return max(0, evictable - diskledger.held(path, diskledger.filesystem(root), root) / MIB)
        except OSError:
            return 0
    image, held, source = _ledger_view(config, root, now, fs, lives, source)
    found = nets(image, held, source)
    return (found.image + found.source - found.writes_left) / MIB


def evictable_inodes(config, root, source, fs, lives=None):
    """The inodes eviction of the source store could free for this root's admission: its estimate less the live
    claims and writes on it on `fs`; below 0 by the inodes of live writes the store does not cover."""
    _, held, source = _ledger_view(config, root, None, fs, lives, source)
    found = nets(0, held, source)
    return found.source_inodes - found.writes_left_inodes


def _ledger_view(config, root, now, fs, lives, source):
    """Image and source eviction estimates and the ledger's pools on `fs`. An unreadable pool removes the credit
    for eviction, but records of live writes in a readable pool still reduce free space."""
    from . import diskledger, imageready, sourcestore
    try:
        path = diskledger.store_path(config)
    except OSError:
        return 0, diskledger.NO_POOLS, sourcestore.NOTHING
    if path is None:
        return 0, diskledger.NO_POOLS, source
    unreadable = set()
    held = diskledger.pools(path, fs, root, lives, unreadable=unreadable)
    if unreadable:
        return 0, held, sourcestore.NOTHING
    image = 0
    if now is not None:
        with contextlib.suppress(OSError):
            image = imageready.evictable(path, root, now)[0] * MIB
    return max(0, image), held, source


Nets = namedtuple("Nets", "image source source_inodes writes_left writes_left_inodes")


def nets(image_bytes, held, source):
    """What eviction may free for a new grant on one filesystem, per pool (bytes; inodes of the source store):
    the image store's data less the claims on it and the other roots' unused reserves, then the source store's
    estimate less the claims and writes on it and less what of those unused reserves the image store's data left
    uncovered (protocol §4 "Source store room"). `writes_left` and `writes_left_inodes`: what of the live writes
    into the store that net does not cover, which the free space itself must hold (each write is counted once)."""
    image_left = max(0, image_bytes - held.image_claims)
    image = max(0, image_bytes - held.image_claims - held.others_unused)
    uncovered = max(0, held.others_unused - image_left)
    store_bytes = max(0, source.bytes - held.source_claims - uncovered)
    store_inodes = max(0, source.inodes - held.source_claim_inodes)
    return Nets(image, max(0, store_bytes - held.writes), max(0, store_inodes - held.write_inodes),
                max(0, held.writes - store_bytes), max(0, held.write_inodes - store_inodes))


def room(sample, grants, reserve, now, cpu_floor, evictable_mib=0):
    """Free room per resource after reserves, startup debt, the CPU floor of grants past it and unused disk budgets.

    A grant in its startup window owes its whole budget less what it measurably uses; a running one past it,
    `cpu_floor` of its granted CPU less what it measurably uses (an unknown usage counts as none), so it counts with
    max(measured, granted × cpu_floor); an exited one, no CPU past it. In the window an exited grant owes its CPU as
    the others do: the grant's record follows its run container only, another of its containers may still run.
    Disk room adds `evictable_mib` (evictable_mib()): never below 0 without the source store, below 0 by the live
    writes into it its net does not cover."""
    cpu_debt = 0.0
    memory_debt = 0.0
    for grant in grants:
        if grant["state"] in store.TERMINAL_STATES:
            continue
        gid = grant["grant_id"]
        usage = sample.own_usage.get(gid)
        if in_startup_window(grant, now):
            cpu_debt += max(0.0, grant["cpu"] - (usage["cpu"] if usage else 0.0))
            memory_debt += max(0.0, grant["memory_mib"] - (usage["memory_mib"] if usage else 0.0))
        elif floored(grant, now, cpu_floor):
            cpu_debt += max(0.0, grant["cpu"] * cpu_floor - (usage["cpu"] if usage else 0.0))
    return {
        "cpu": round(sample.cpu_total - sample.cpu_busy - reserve.cpu - cpu_debt, 2),
        "memory_mib": math.floor(sample.memory_available_mib - reserve.memory_mib - memory_debt),
        "disk_mib": math.floor(_disk_mib(sample, grants, reserve) + evictable_mib),
    }


def _disk_mib(sample, grants, reserve):
    """The disk room without evictable space, not rounded: what is free after the reserve and the unused part of the
    live grants' budgets."""
    unused = sum(max(0.0, grant["disk_mib"] - sample.workdir_mib.get(grant["grant_id"], 0.0))
                 for grant in grants if grant["state"] not in store.TERMINAL_STATES)
    return sample.disk_free_mib - reserve.disk_mib - unused


def claim_bytes(sample, grants, reserve, disk_mib):
    """How many bytes of a disk budget of `disk_mib` the room without evictable space does not hold: what the
    grant's admission counts on eviction for (0 when it fits without)."""
    return max(0, math.ceil((disk_mib - _disk_mib(sample, grants, reserve)) * MIB))


RESOURCES = ("cpu", "memory_mib", "disk_mib")
# Refusal kinds of `insufficient_capacity` (protocol §3). Only a transient shortage can end by waiting.
TRANSIENT_SHORTAGE = "transient_shortage"
EXCEEDS_STATIC_CAP = "exceeds_static_cap"
MEASUREMENT_BOUNDARY = "measurement_boundary"
NEVER_FITS = (EXCEEDS_STATIC_CAP, MEASUREMENT_BOUNDARY)


def static_capacity(sample, reserve):
    """What an idle host could ever grant: total minus reserves, per resource."""
    return {
        "cpu": round(sample.cpu_total - reserve.cpu, 2),
        "memory_mib": math.floor(sample.memory_total_mib - reserve.memory_mib),
        "disk_mib": math.floor(sample.disk_total_mib - reserve.disk_mib),
    }


def admit(sample, grants, reserve, now, requested, cpu_floor, evictable_mib=0, evictable_inodes=0):
    """Raise `insufficient_capacity` unless `requested` {cpu, memory_mib, disk_mib} fits.

    A request above the static capacity is `exceeds_static_cap`; one equal to it is
    `measurement_boundary` (measured use of a host is never zero, so it cannot fit either).
    Both are refused before the room is looked at: waiting cannot help. Anything else that
    does not fit the room now is `transient_shortage`. The free inodes count what eviction of the source store could
    free (`evictable_inodes`).
    """
    free = room(sample, grants, reserve, now, cpu_floor, evictable_mib)
    static = static_capacity(sample, reserve)
    above = [resource for resource in RESOURCES if requested[resource] > static[resource] + 1e-9]
    at_cap = [resource for resource in RESOURCES
              if resource not in above and requested[resource] >= static[resource] - 1e-9]
    if above or at_cap:
        kind, short = (EXCEEDS_STATIC_CAP, above) if above else (MEASUREMENT_BOUNDARY, at_cap)
        message = "%s %s the host's static capacity (total minus reserves); waiting cannot help, ask for less" % (
            ", ".join(short), "exceeds" if above else "equals")
    else:
        short = [resource for resource in RESOURCES if requested[resource] > free[resource] + 1e-9]
        if sample.inodes_free + evictable_inodes < MIN_FREE_INODES:
            short.append("inodes")
        if not short:
            return free
        kind, message = TRANSIENT_SHORTAGE, "not enough room on this host for %s now" % ", ".join(short)
    raise refusal(kind, message, short, free, static, requested, grants)


def refusal(kind, message, short, free, static, requested, grants):
    """`insufficient_capacity` of `kind` with the room, the capacity, the request and the holders."""
    live = sorted((g for g in grants if g["state"] not in store.TERMINAL_STATES), key=lambda g: g["created_at"])
    holders = [{"grant_id": g["grant_id"], "task": g["task"], "cpu": g["cpu"], "memory_mib": g["memory_mib"]}
               for g in live[:MAX_HOLDERS]]
    return ProgonError("insufficient_capacity", message, {
        "kind": kind,
        "retryable": kind == TRANSIENT_SHORTAGE,
        "resources": short,
        "room": free,
        "capacity": static,
        "requested": dict(requested),
        "holders": holders,
    })
