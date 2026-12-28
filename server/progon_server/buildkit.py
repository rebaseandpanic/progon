"""The per-grant BuildKit daemon of a run with `buildkit` in its runner spec (protocol §6).

The server creates it itself (not through the broker), from `buildkit_image` of server.toml
(a pinned rootless `moby/buildkit` image), as a container of the grant:

- labelled `progon.grant`, `progon.owner` and `progon.role=buildkit`: release, expiry and gc
  remove it with the grant's other objects; the broker counts its caps in the grant's budget
  but hides it (and its volume) from the run, which can neither see, exec into, stop nor mount them;
- capped by the spec's `buildkit.cpu` / `buildkit.memory_mib` (memory without swap) and a pids
  limit, with the daemon's default cgroup parent like every container of the grant, so every
  RUN step of a build runs inside these caps;
- on the grant network only (never the host network), listening on TCP port 1234 there;
- with its state and cache in the grant's volume `pg-<12>-buildkit`, removed with the grant;
- without insecure entitlements: buildkitd starts without `--allow-insecure-entitlement`, so
  `network.host` and `security.insecure` are refused for every build.

Rootless BuildKit needs relaxed confinement for this one trusted container (moby/buildkit
docs/rootless.md): `seccomp=unconfined` (runc's `unshare`, snapshotter mounts),
`apparmor=unconfined` (mounts), `systempaths=unconfined` (a fresh /proc per RUN step) and the
SETUID/SETGID capabilities without no-new-privileges (newuidmap/newgidmap, file capabilities,
map the build user namespace). Every other capability is dropped. The broker's rules for the
containers a run creates are not changed.

The image's user is uid 1000 with the subordinate ids 100000-165535: run as is, buildkitd and the
RUN steps it runs as root would be host uid 1000 and the steps' other users host uids from 100000,
ids that belong to whoever has them on the host. The daemon therefore runs from a derived image
(`runner_image`): its user is the runner's uid and gid of server.toml, and its subordinate ids are
the runner user's own ranges in the host's /etc/subuid and /etc/subgid. A RUN step as root is then
the runner uid on the host, any other user of a step an id the host allotted to the runner user.
"""

import hashlib
import json
import pwd
import time

from . import grants, hostimage, imageownership, store
from .errors import ProgonError

ROLE = "buildkit"
LABEL_ROLE = "progon.role"
SUFFIX = "buildkit"
PORT = 1234
PIDS_LIMIT = 4096
STATE_DIR = "/home/user/.local/share/buildkit"
READY_SECONDS = 30
READY_MARK = b"running server on"
LOG_TAIL_BYTES = 2048
# The run container finds the daemon through these (the docker shim creates the buildx builder from them).
BUILDER_NAME = "progon"
BUILDX_CONFIG = "/work/home/.docker/buildx"
ENV_NAMES = ("BUILDX_BUILDER", "BUILDX_CONFIG", "PROGON_BUILDKIT_HOST")
# The user of moby/buildkit's rootless image, its home and runtime directory (owned by it, made the runner's).
IMAGE_USER = "user"
IMAGE_USER_PATHS = ("/home/user", "/run/user/1000")
SUBUID_FILE = "/etc/subuid"
SUBGID_FILE = "/etc/subgid"
# Fewer subordinate ids than this cannot map the users of common base images (nobody is 65534).
MIN_SUBORDINATE_IDS = 65536
DERIVED_REPOSITORY = "progon-buildkit"
DERIVED_LABEL = "progon.buildkit.base"
DERIVE_SECONDS = 300


def labels(grant):
    return {grants.LABEL_GRANT: grant["grant_id"], grants.LABEL_OWNER: grant["owner"], LABEL_ROLE: ROLE}


def name(gid):
    return store.name_prefix(gid) + SUFFIX


def environment(address):
    """The run container's variables for the daemon at `address` (tcp://IP:PORT)."""
    return {"BUILDX_BUILDER": BUILDER_NAME, "BUILDX_CONFIG": BUILDX_CONFIG, "PROGON_BUILDKIT_HOST": address}


def container_arguments(grant, spec, image_id, user):
    """Arguments of `docker create` for the grant's buildkitd, run as `user` (`uid:gid`, the runner's)."""
    gid = grant["grant_id"]
    memory_bytes = str(spec["buildkit"]["memory_mib"] * 1024 * 1024)
    arguments = ["--name", name(gid), "--user", user]
    for key, value in labels(grant).items():
        arguments += ["--label", "%s=%s" % (key, value)]
    arguments += [
        "--cpus", repr(spec["buildkit"]["cpu"]),
        "--memory", memory_bytes,
        "--memory-swap", memory_bytes,
        "--pids-limit", str(PIDS_LIMIT),
        "--ulimit", "core=0:0",
        "--cap-drop", "ALL",
        "--cap-add", "SETUID",
        "--cap-add", "SETGID",
        "--security-opt", "seccomp=unconfined",
        "--security-opt", "apparmor=unconfined",
        "--security-opt", "systempaths=unconfined",
        "--network", store.network_name(gid),
        "--restart", "no",
        "--mount", "type=volume,src=%s,dst=%s" % (name(gid), STATE_DIR),
        image_id,
        "--addr", "tcp://0.0.0.0:%d" % PORT,
    ]
    return arguments


def start(ctx, grant, spec):
    """Start the grant's buildkitd (idempotent); returns {container_id, volume, address}.

    `grant` is a snapshot: the caller records the container and the volume in the grant under its lock.
    """
    gid = grant["grant_id"]
    ref = ctx.config.buildkit_image
    if not ref:
        raise ProgonError("buildkit_unavailable", "this host has no buildkit_image in server.toml",
                          {"key": "buildkit_image"})
    base = hostimage.ensure(ctx, grant, ref, "buildkit_failed", "buildkit image", "buildkit_image_pulled")
    image = runner_image(ctx, grant, base)  # may take minutes: the grant may be released meanwhile
    made = {}
    try:
        # The check that the grant is open and the create are one step under the grant lock, which a release
        # holds while it closes the grant and while it removes its Docker objects: an object is made either before
        # (and removed by that release) or not at all.
        with store.grant_lock(ctx.root, gid):
            _require_open(ctx, gid)
            volume = _volume(ctx, grant, made)
            info = _existing(ctx, grant)
            if info is not None and not (info.get("State") or {}).get("Running"):
                ctx.docker.remove_container(info["Id"])  # left by an interrupted start: start it afresh
                info = None
            if info is None:
                user = "%d:%d" % (ctx.config.runner_uid, ctx.config.runner_gid)
                cid = ctx.docker.create_container(container_arguments(grant, spec, image["Id"], user))
                made["container_id"] = cid
                ctx.docker.start(cid)
            else:
                cid = info["Id"]
        address = _wait_ready(ctx, grant, cid)
    except BaseException:
        _undo(ctx, gid, made)
        raise
    return {"container_id": cid, "volume": volume, "address": address}


def _require_open(ctx, gid):
    """Refuse to make the daemon's objects for a grant whose release or expiry has begun: its cleanup may be past
    them already."""
    grant = store.read_grant(ctx.root, gid)
    if grant is None or grants.is_terminal(grant) or store.is_closing(ctx.root, grant):
        raise ProgonError("cleanup_pending", "the grant is being released", {"grant_id": gid})


def _undo(ctx, gid, made):
    """Remove what a failed start made, when the grant closed meanwhile (an open grant keeps them for the next
    start, and its release removes them). What cannot be removed leaves the grant's cleanup pending; gc also finds
    such objects by their label."""
    grant = store.read_grant(ctx.root, gid)
    if grant is not None and not grants.is_terminal(grant) and not store.is_closing(ctx.root, grant):
        return
    try:
        remove(ctx, gid, made, strict=True)
    except ProgonError:
        with store.grant_lock(ctx.root, gid):
            fresh = store.read_grant(ctx.root, gid)
            if fresh is not None:
                fresh["cleanup_pending"] = True
                grants.record(ctx, fresh, "cleanup_failed", "buildkit objects of a failed start remain",
                              "buildkit_failed")
                store.write_grant(ctx.root, fresh)


def subordinate_ids(path, uid):
    """(start, count) of the first range `path` (/etc/subuid or /etc/subgid) allots to the user `uid`,
    named by its login name or its number as newuidmap reads it; None when it allots none."""
    try:
        names = {str(uid), pwd.getpwuid(uid).pw_name}
    except KeyError:
        names = {str(uid)}
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.strip().split(":")
        if len(fields) == 3 and fields[0] in names and fields[1].isdigit() and fields[2].isdigit():
            return int(fields[1]), int(fields[2])
    return None


def derived_dockerfile(ref, uid, gid, subuid, subgid):
    """The Dockerfile of the daemon's image: `ref` whose user is uid:gid with these subordinate ranges."""
    script = " && ".join([
        "awk -F: -v OFS=: '$1==\"%s\"{$3=%d;$4=%d}1' /etc/passwd > /tmp/passwd" % (IMAGE_USER, uid, gid),
        "awk -F: -v OFS=: '$1==\"%s\"{$3=%d}1' /etc/group > /tmp/group" % (IMAGE_USER, gid),
        "cat /tmp/passwd > /etc/passwd",
        "cat /tmp/group > /etc/group",
        "rm /tmp/passwd /tmp/group",
        "grep -qx '%s:x:%d:%d:.*' /etc/passwd" % (IMAGE_USER, uid, gid),
        "echo %s:%d:%d > /etc/subuid" % (IMAGE_USER, subuid[0], subuid[1]),
        "echo %s:%d:%d > /etc/subgid" % (IMAGE_USER, subgid[0], subgid[1]),
        "chown -R %d:%d %s" % (uid, gid, " ".join(IMAGE_USER_PATHS)),
    ])
    return "FROM %s\nUSER 0:0\nRUN %s\nUSER %d:%d\n" % (ref, json.dumps(["/bin/sh", "-c", script]), uid, gid)


def runner_image(ctx, grant, base, stop=None):
    """The daemon's image derived from `base` (protocol §6): built once per host, base and runner ids, then reused."""
    cache = imageownership.cache_path(ctx.root)
    imageownership.note_use(cache, base, ctx.now())
    uid, gid = ctx.config.runner_uid, ctx.config.runner_gid
    if uid == 0 or gid == 0:
        raise ProgonError("buildkit_unavailable", "buildkitd does not run as root: runner_uid and runner_gid "
                          "must not be 0", {"reason": "runner_is_root"})
    subuid, subgid = subordinate_ids(SUBUID_FILE, uid), subordinate_ids(SUBGID_FILE, uid)
    for path, found in ((SUBUID_FILE, subuid), (SUBGID_FILE, subgid)):
        if found is None or found[1] < MIN_SUBORDINATE_IDS:
            raise ProgonError("buildkit_unavailable", "the host allots the runner user no %d subordinate ids in %s"
                              % (MIN_SUBORDINATE_IDS, path),
                              {"reason": "no_subordinate_ids", "file": path, "runner_uid": uid})
    dockerfile = derived_dockerfile(ctx.config.buildkit_image, uid, gid, subuid, subgid)
    # A new base (the tag pulled again), runner or range is a new image; an unchanged one is reused.
    digest = hashlib.sha256(("%s\n%s" % (base["Id"], dockerfile)).encode()).hexdigest()[:16]
    tag = "%s:%s" % (DERIVED_REPOSITORY, digest)
    labels = {DERIVED_LABEL: base["Id"], **imageownership.build_labels(ctx.root)}
    options = {"stop": stop} if stop is not None else {}
    image = ctx.docker.image_inspect(tag, **options)
    build_needed = image is None
    if build_needed:
        try:
            ctx.docker.build_image(tag, dockerfile, labels, DERIVE_SECONDS, **options)
        except ProgonError as exc:
            details = {"image": tag, "reason": "derive_failed", "build_error": exc.message}
            if exc.details.get("stderr"):
                details["stderr"] = exc.details["stderr"]
            raise ProgonError("buildkit_failed", "the buildkit daemon's image could not be built", details)
        image = ctx.docker.image_inspect(tag, **options)
        if image is None:
            raise ProgonError("buildkit_failed", "the buildkit daemon's image is absent after its build",
                              {"image": tag, "reason": "derive_failed"})
    imageownership.note_derived_use(cache, image, ctx.now(), owner_labels=labels)
    if build_needed:
        grants.record(ctx, grant, "buildkit_image_derived", tag)
    return image


def remove(ctx, gid, started, strict=False):
    """Remove what `start` made when the grant closed meanwhile; release removes it otherwise. Best effort, or with
    `strict` the first failure is raised after every removal was tried."""
    failure = None
    for action, ref in ((ctx.docker.remove_container, started.get("container_id")),
                        (ctx.docker.remove_volume, started.get("volume"))):
        if ref:
            try:
                action(ref)
            except ProgonError as exc:
                failure = failure or exc
    if strict and failure is not None:
        raise failure


def _volume(ctx, grant, made):
    volume = name(grant["grant_id"])
    info = ctx.docker.inspect_volume(volume)
    if info is None:
        ctx.docker.create_volume(volume, labels(grant))
        made["volume"] = volume
    elif not _ours(grant, info.get("Labels")):
        raise ProgonError("ownership_mismatch", "buildkit volume name is taken by a foreign volume", {"volume": volume})
    return volume


def _existing(ctx, grant):
    info = ctx.docker.inspect_container(name(grant["grant_id"]))
    if info is not None and not _ours(grant, (info.get("Config") or {}).get("Labels")):
        raise ProgonError("ownership_mismatch", "buildkit container name is taken by a foreign container",
                          {"name": name(grant["grant_id"])})
    return info


def _ours(grant, found):
    found = found or {}
    return found == {**found, **labels(grant)}


def _wait_ready(ctx, grant, cid):
    """The daemon's address once it listens; buildkit_failed when it exits or does not listen in time."""
    network = store.network_name(grant["grant_id"])
    deadline = time.monotonic() + READY_SECONDS
    while True:
        info = ctx.docker.inspect_container(cid) or {}
        state = info.get("State") or {}
        if not state.get("Running"):
            raise _failed(ctx, cid, "buildkitd exited during start-up", {"exit_code": state.get("ExitCode")})
        logs, _ = ctx.docker.logs(cid, LOG_TAIL_BYTES, timeout=30)
        address = (((info.get("NetworkSettings") or {}).get("Networks") or {}).get(network) or {}).get("IPAddress")
        if READY_MARK in logs and address:
            return "tcp://%s:%d" % (address, PORT)
        if time.monotonic() > deadline:
            raise _failed(ctx, cid, "buildkitd did not listen in time", {"waited_seconds": READY_SECONDS})
        time.sleep(0.2)


def _failed(ctx, cid, message, details):
    try:
        logs, _ = ctx.docker.logs(cid, 400, timeout=30)
        details["log_tail"] = logs.decode(errors="replace")
    except ProgonError:
        pass
    return ProgonError("buildkit_failed", message, details)
