"""The builder of one folder's image (protocol §5 "Image folders", "Building a folder"): `build(ctx, job)`, given an
imagestage.BuildJob by the stage that holds the key's flock, returns the image id once the image is `progon-image:<key>`
and its record and keymeta are written.

One attempt:

  0. the fence: every container of another attempt at the key (`progon.image.keyhash`, any grant, any root of the
     daemon: one whose executor died and left it running) is removed, and its absence seen, before the attempt is
     written to `keys/<key>.attempt`; only the attempt that file names is imported, tagged and recorded, so a late
     output of an earlier one is never published. The attempt's log is also written to
     `attempts/<key>/<attempt>/build.*`, which the stages waiting for the key read;
  1. the inputs (imageinputs): the Dockerfile rewritten to synthetic context names and the source policy that denies
     `docker-image://*`, written to `attempts/<key>/<attempt>/`, and each context an image of `oci/` by its digest;
  2. the attempt's container `pg-<12>-imgbuild`, from the builder image (`buildkit.runner_image`) with the
     confinement of the grant's BuildKit daemon (protocol §6) and the cpu and memory of the grant that builds, on a
     network of its own `pg-<12>-imgbuild`, labelled for the grant (`progon.role=image-build`,
     `progon.image.attempt`, `progon.image.keyhash`); buildkitd runs in it as the runner and listens on the
     container's loopback. The inputs are mounted read-only, the attempt's `out/` writable. A start that fails is
     recorded in `health.json` (imageready), and so is the next one that succeeds;
  3. `buildctl build` by `docker exec` in that container, as the server's uid and gid: buildctl is the client that
     reads the folder, the Dockerfile and `oci/` and sends them to buildkitd, so it needs the store's files and
     buildkitd does not; the RUN steps stay buildkitd's, the runner's. Its `--progress rawjson` stream becomes the
     folder's log, the step `i/n` the stage's progress; every synthetic name is given back as written;
  4. a build that failed: a source the policy denied, or a frontend that refused the Dockerfile before any step, is
     `image_build_invalid`; a failed step, or any other failure, `image_build_failed`;
  5. the image archive the build wrote (`type=docker`) is checked (one image, linux/amd64) and loaded
     (`POST /images/load`) under a temporary name, the daemon's filesystem at the grant's line first (evicting when
     short); the loaded image's `Id` must be the digest of the archive's root manifest (the containerd image store
     names an image by it), and both filesystems the build wrote must be at the line again (evicting when short, else
     `image_disk_full`). Only then is it tagged `progon-image:<key>` (a tag there before, without a record, is
     replaced, never adopted) and its keymeta and record written.

The attempt requires the build's room (imagedisk.Room) before it starts a builder; `job.stop` then also watches those
filesystems, and a step it stops below the line is the attempt's `image_disk_full` with the filesystem and its numbers.

The container, its network and the attempt's inputs and output go when the attempt ends, however it ends; a failed
or stopped attempt leaves no image under the key, no record, no keymeta and no temporary name. A failed attempt that
is still the key's leaves its log and `outcome.json` (the error): the stages that waited for it end with that error
and that log and do not build it again. A stopped one leaves nothing: the next holder of the lock builds the key.
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import tarfile

from . import buildkit, dockerfile, grants, imagecontext, imageexternal, imageinputs, imageoci, imageready
from . import imagedisk, imagestage, imagestore, store
from .errors import ProgonError
from .imagestore import Stopped

ROLE = "image-build"
SUFFIX = "imgbuild"  # the attempt's container and network: pg-<12>-imgbuild
LABEL_ATTEMPT = "progon.image.attempt"
LABEL_KEYHASH = "progon.image.keyhash"
FORMAT_LABEL = "progon.image.format=1"
PLATFORM = "linux/amd64"
ADDRESS = "tcp://127.0.0.1:%d" % buildkit.PORT
READY_SECONDS = 30
POLL_SECONDS = 0.2
ATTEMPT_REPOSITORY = "progon-attempt"  # the temporary name of a loaded image: progon-attempt:<attempt>
ARCHIVE = "image.tar"
# where the attempt's container sees its inputs and its output
CONTEXT_DIR, DOCKERFILE_DIR, POLICY_FILE, LAYOUT_DIR, OUT_DIR = (
    "/in/context", "/in/dockerfile", "/in/policy.json", "/in/oci", "/out")
STEP = re.compile(r"^\[(?:\S+ )?(\d+)/(\d+)\]")  # a numbered vertex: [3/4], [stage-1 2/5], [prep 1/2]
DENIED = re.compile(r'source "docker-image://([^"]+)" denied by policy')
NOISE = (b"failed check for fsverity support",)  # buildctl's warning on every build with --oci-layout
ERROR_PREFIX = "error: "
LINE_LIMIT = 64 * 1024  # bytes of one line of buildctl's output kept; the rest of it is dropped


def build(ctx, job):
    attempt = secrets.token_hex(8)
    started = ctx.monotonic()
    directory = job.store.attempt_dir(job.key, attempt)
    made = {}
    failure = None
    try:
        _fence(ctx, job, attempt)
        store.make_private_dirs(directory, exist_ok=False)
        job.store.write_attempt(job.key, attempt)
        own, shared = job.log, imagestage.attempt_log(job.store, job.key, attempt)

        def log(data):
            own(data)
            shared.write(data)
        job.log = log
        job.log(("attempt %s at %s: checking disk\n" % (attempt, job.key)).encode())
        job.before_build()
        job.log(b"the builder starts\n")
        inputs = _inputs(job)
        written = imageinputs.write(job.store, job.key, attempt, inputs, imagecontext.content_path(job.store, job.tree))
        out = directory / "out"
        store.make_private_dir(out)
        cid = _start(ctx, job, attempt, inputs, written, out, made)
        temporary = "%s:%s" % (ATTEMPT_REPOSITORY, attempt)
        _run(ctx, job, cid, inputs, temporary, attempt)
        return _import(ctx, job, out / ARCHIVE, temporary, started, attempt)
    except ProgonError as exc:
        failure = exc
        raise
    except Stopped as exc:
        if exc.reason != imagedisk.DISK_FULL:
            raise
        # a filesystem fell below the line: the attempt's failure, with that filesystem and its numbers, which the
        # stages waiting for it share
        failure = job.disk_full()
        raise failure from None
    finally:
        _remove(ctx, made)
        _end_attempt(job, attempt, directory, failure)


def keyhash(key):
    return hashlib.sha256(key.encode("ascii")).hexdigest()


def _fence(ctx, job, attempt):
    """Remove every container of another attempt at the key, whoever made it, until none is listed: a builder whose
    executor died runs on, and two attempts at one key never run at once."""
    label = "%s=%s" % (LABEL_KEYHASH, keyhash(job.key))
    while True:
        job.check_active()
        others = []
        for cid in ctx.docker.list_containers(label):
            info = ctx.docker.inspect_container(cid) or {}
            if ((info.get("Config") or {}).get("Labels") or {}).get(LABEL_ATTEMPT) != attempt:
                others.append(cid)
        if not others:
            return
        for cid in others:
            job.log(("removing the builder of an earlier attempt at this image: %s\n" % cid[:12]).encode())
            try:
                ctx.docker.remove_container(cid)
            except ProgonError:
                pass  # listed again below: the attempt does not start while it is there
        ctx.sleep(POLL_SECONDS)


def _end_attempt(job, attempt, directory, failure):
    """The attempt's inputs and output removed; a failure of the key's current attempt kept with its log."""
    current = job.store.read_attempt(job.key) == attempt
    if failure is not None and current and directory.is_dir():
        job.store.write_outcome(job.key, attempt, {"code": failure.code, "message": failure.message,
                                                   "details": dict(failure.details)})
        for item in directory.iterdir():
            if item.name not in ("outcome.json", "steps.json") and not item.name.startswith(imagestage.ATTEMPT_LOG + "."):
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    _discard(item)
        return
    shutil.rmtree(directory, ignore_errors=True)
    _remove_empty(directory.parent)


# ---- the inputs ------------------------------------------------------------------------------------------------------

def _inputs(job):
    """The Inputs of the folder: every image its build reaches must be a root of `oci/` by now."""
    text = (imagecontext.content_path(job.store, job.tree) / imagecontext.DOCKERFILE).read_text(encoding="utf-8")
    graph = dockerfile.parse(text)
    digests = imageinputs.digests_of(job.store, job.resolved, job.neighbours)
    missing = [name for name in job.reach.externals() + job.reach.neighbours() if name not in digests]
    if missing:
        raise ProgonError("docker_error", "the image of %s is not in the image store's layout" % missing[0],
                          {"folder": job.folder, "ref": missing[0]})
    return imageinputs.prepare(text, graph, job.reach, digests)


# ---- the attempt's container -----------------------------------------------------------------------------------------

def name(gid):
    return store.name_prefix(gid) + SUFFIX


def labels(grant, attempt, key):
    return {grants.LABEL_GRANT: grant["grant_id"], grants.LABEL_OWNER: grant["owner"], buildkit.LABEL_ROLE: ROLE,
            LABEL_ATTEMPT: attempt, LABEL_KEYHASH: keyhash(key)}


def container_arguments(ctx, grant, builder, attempt, key, mounts):
    """Arguments of `docker create` for the attempt's container: the builder image as the runner, capped by the
    grant's cpu and memory, on the attempt's network. `mounts` [(source, target, read-only)]."""
    gid = grant["grant_id"]
    memory_bytes = str(int(grant["memory_mib"]) * 1024 * 1024)
    arguments = ["--name", name(gid), "--user", "%d:%d" % (ctx.config.runner_uid, ctx.config.runner_gid)]
    for label, value in labels(grant, attempt, key).items():
        arguments += ["--label", "%s=%s" % (label, value)]
    arguments += [
        "--cpus", repr(float(grant["cpu"])),
        "--memory", memory_bytes,
        "--memory-swap", memory_bytes,
        "--pids-limit", str(buildkit.PIDS_LIMIT),
        "--ulimit", "core=0:0",
        "--cap-drop", "ALL",
        "--cap-add", "SETUID",
        "--cap-add", "SETGID",
        "--security-opt", "seccomp=unconfined",
        "--security-opt", "apparmor=unconfined",
        "--security-opt", "systempaths=unconfined",
        "--network", name(gid),
        "--restart", "no",
    ]
    for source, target, read_only in mounts:
        arguments += ["--mount", "type=bind,src=%s,dst=%s%s" % (source, target, ",readonly" if read_only else "")]
    return arguments + [builder, "--addr", ADDRESS]


def _start(ctx, job, attempt, inputs, written, out, made):
    """The id of the attempt's running container, buildkitd listening in it; its start recorded in `health.json`."""
    grant = job.grant
    gid = grant["grant_id"]
    mounts = [(imagecontext.content_path(job.store, job.tree), CONTEXT_DIR, True),
              (written["dockerfile_dir"], DOCKERFILE_DIR, True),
              (written["policy"], POLICY_FILE, True)]
    if inputs.contexts:
        mounts.append((imageoci.layout_path(job.store), LAYOUT_DIR, True))
    mounts.append((out, OUT_DIR, False))
    try:
        # created under the grant lock, which a release holds while it closes the grant and removes its objects:
        # they are made before that release (and removed by it) or not at all
        with store.grant_lock(ctx.root, gid):
            fresh = store.read_grant(ctx.root, gid)
            if fresh is None or grants.is_terminal(fresh) or store.is_closing(ctx.root, fresh):
                raise Stopped("grant_closed")
            _clear(ctx, grant)
            made["network"] = ctx.docker.create_network(name(gid), labels(grant, attempt, job.key))
            made["container"] = ctx.docker.create_container(
                container_arguments(ctx, grant, job.builder, attempt, job.key, mounts))
        ctx.docker.start(made["container"])
        _wait_ready(ctx, job, made["container"])
    except ProgonError as exc:
        message = "%s: %s" % (exc.message, exc.details.get("log_tail") or exc.details.get("stderr") or "")
        imageready.record_builder_start(job.store.path, False, ctx.now(), message.strip(": "))
        details = {"reason": "builder_failed", "folder": job.folder, "error": exc.code}
        details.update({key: exc.details[key] for key in ("exit_code", "log_tail") if key in exc.details})
        raise ProgonError("image_builder_unavailable", "the image builder did not start: %s" % exc.message,
                          details) from None
    imageready.record_builder_start(job.store.path, True, ctx.now())
    return made["container"]


def _clear(ctx, grant):
    """Remove an earlier attempt's container and network of this grant (left by an executor that died); a container
    or network of that name that is not the grant's is ownership_mismatch."""
    gid = grant["grant_id"]
    ours = {grants.LABEL_GRANT: gid, grants.LABEL_OWNER: grant["owner"], buildkit.LABEL_ROLE: ROLE}
    info = ctx.docker.inspect_container(name(gid))
    if info is not None:
        found = (info.get("Config") or {}).get("Labels") or {}
        if found != {**found, **ours}:
            raise ProgonError("ownership_mismatch", "the image builder's container name is taken by a foreign "
                              "container", {"name": name(gid)})
        ctx.docker.remove_container(info["Id"])
    network = ctx.docker.inspect_network(name(gid))
    if network is not None:
        found = network.get("Labels") or {}
        if found != {**found, **ours}:
            raise ProgonError("ownership_mismatch", "the image builder's network name is taken by a foreign network",
                              {"name": name(gid)})
        ctx.docker.remove_network(network.get("Id") or name(gid))


def _wait_ready(ctx, job, cid):
    deadline = ctx.monotonic() + READY_SECONDS
    while True:
        _check_stop(job)
        state = (ctx.docker.inspect_container(cid) or {}).get("State") or {}
        if not state.get("Running"):
            raise _start_failed(ctx, cid, "buildkitd exited during start-up", {"exit_code": state.get("ExitCode")})
        logs, _ = ctx.docker.logs(cid, buildkit.LOG_TAIL_BYTES, timeout=30)
        if buildkit.READY_MARK in logs:
            return
        if ctx.monotonic() > deadline:
            raise _start_failed(ctx, cid, "buildkitd did not listen in time", {"waited_seconds": READY_SECONDS})
        ctx.sleep(POLL_SECONDS)


def _start_failed(ctx, cid, message, details):
    try:
        logs, _ = ctx.docker.logs(cid, 400, timeout=30)
        details["log_tail"] = logs.decode(errors="replace")
    except ProgonError:
        pass
    return ProgonError("buildkit_failed", message, details)


def _remove(ctx, made):
    """Remove the attempt's container and network. What cannot be removed stays labelled for the grant: its release
    or gc removes it."""
    for action, ref in ((ctx.docker.remove_container, made.get("container")),
                        (ctx.docker.remove_network, made.get("network"))):
        if ref:
            try:
                action(ref)
            except ProgonError:
                pass


def _remove_empty(path):
    try:
        path.rmdir()
    except OSError:
        pass


def _check_stop(job):
    reason = job.stop()
    if reason:
        raise Stopped(reason)


# ---- the build -------------------------------------------------------------------------------------------------------

def buildctl_command(inputs, temporary, labels=None):
    oci_layout = ["--oci-layout", "%s=%s" % (imageinputs.LAYOUT, LAYOUT_DIR)] if inputs.contexts else []
    ownership = [argument for key, value in (labels or {}).items() for argument in ("--opt", f"label:{key}={value}")]
    return ["buildctl", "--addr", ADDRESS, "build", "--frontend", "dockerfile.v0",
            "--local", "context=" + CONTEXT_DIR, "--local", "dockerfile=" + DOCKERFILE_DIR,
            *oci_layout,
            "--source-policy-file", POLICY_FILE,
            "--opt", "platform=" + PLATFORM, "--opt", "label:" + FORMAT_LABEL, *ownership,
            *inputs.options(),
            "--progress", "rawjson",
            "--output", "type=docker,dest=%s/%s,name=%s" % (OUT_DIR, ARCHIVE, temporary)]


def _run(ctx, job, cid, inputs, temporary, attempt):
    from .imageownership import build_labels

    started_steps = False

    def progress(step, steps):
        nonlocal started_steps
        if not started_steps:
            pid = os.getpid()
            store.write_json(job.store.attempt_steps_path(job.key, attempt),
                             {"pid": pid, "pid_start_ticks": imagestage._process_start_ticks(pid)})
            started_steps = True
        job.progress(step, steps)

    stream = Stream(inputs.restore, job.log, progress)
    reasons = []

    def stopped():
        reason = job.stop()
        if reason:
            reasons.append(reason)
        return reason
    user = "%d:%d" % (os.getuid(), os.getgid())
    labels = build_labels(ctx.root)
    code = ctx.docker.exec_stream(cid, user, buildctl_command(inputs, temporary, labels), stream.feed, stopped)
    stream.close()
    if code is None:
        raise Stopped(reasons[-1])
    if code != 0:
        raise stream.failure(job.folder, code)


class Stream:
    """buildctl's `--progress rawjson` output (one JSON object a line: `vertexes`, `statuses`, `logs`) and the plain
    lines it prints at its end, made a log of plain lines:

        #<n> <vertex name>              when a vertex starts
        #<n> <line>                     each line a step prints (stdout and stderr)
        #<n> DONE | CACHED | ERROR: <error>
        <a plain line as printed>

    Every line goes through `restore` before `log`. `progress(i, n)` follows the numbered vertex started last
    (`[i/n]`, `[stage i/n]`)."""

    def __init__(self, restore, log, progress):
        self.restore, self.log, self.progress = restore, log, progress
        self.pending = b""
        self.numbers = {}  # vertex digest → its number in the log
        self.started, self.ended = set(), set()
        self.names = {}
        self.partial = {}  # vertex digest → the start of a line it has not ended yet
        self.step = None  # (i, n) of the numbered vertex started last
        self.failed = None  # (vertex name, error) of the first vertex that failed
        self.denied = None  # the reference a source policy denied
        self.errors = []  # plain `error: ...` lines

    def feed(self, data):
        self.pending += data
        *lines, self.pending = self.pending.split(b"\n")
        for line in lines:
            self._line(line[:LINE_LIMIT])
        if len(self.pending) > LINE_LIMIT:
            self._line(self.pending[:LINE_LIMIT])
            self.pending = b""

    def close(self):
        if self.pending:
            self._line(self.pending)
            self.pending = b""
        for digest, rest in list(self.partial.items()):
            self._write("#%d %s" % (self._number(digest), rest))
        self.partial.clear()

    def _line(self, raw):
        raw = raw.rstrip(b"\r")
        if not raw.strip() or any(mark in raw for mark in NOISE):
            return
        message = None
        if raw.startswith(b"{"):
            try:
                message = json.loads(raw)
            except ValueError:
                message = None
        if not isinstance(message, dict):
            self._plain(raw.decode("utf-8", "replace"))
            return
        for vertex in message.get("vertexes") or ():
            if isinstance(vertex, dict):
                self._vertex(vertex)
        for entry in message.get("logs") or ():
            if isinstance(entry, dict):
                self._output(entry)

    def _plain(self, text):
        text = self.restore(text)
        self._write(text)
        if text.startswith(ERROR_PREFIX):
            self.errors.append(text[len(ERROR_PREFIX):])
        denied = DENIED.search(text)
        if denied is not None and self.denied is None:
            self.denied = denied.group(1)

    def _vertex(self, vertex):
        digest, vertex_name = vertex.get("digest"), vertex.get("name")
        if not isinstance(digest, str) or not isinstance(vertex_name, str):
            return
        vertex_name = self.restore(vertex_name)
        self.names[digest] = vertex_name
        if vertex.get("started") and digest not in self.started:
            self.started.add(digest)
            self._write("#%d %s" % (self._number(digest), vertex_name))
            numbered = STEP.match(vertex_name)
            if numbered is not None:
                self.step = (int(numbered.group(1)), int(numbered.group(2)))
                self.progress(*self.step)
        if vertex.get("completed") and digest not in self.ended:
            self.ended.add(digest)
            error = vertex.get("error")
            if error:
                error = self.restore(str(error))
                self._write("#%d ERROR: %s" % (self._number(digest), error))
                if self.failed is None:
                    self.failed = (vertex_name, error)
            else:
                self._write("#%d %s" % (self._number(digest), "CACHED" if vertex.get("cached") else "DONE"))

    def _output(self, entry):
        digest = entry.get("vertex")
        try:
            data = base64.b64decode(entry.get("data") or "", validate=True).decode("utf-8", "replace")
        except ValueError:
            return
        if not isinstance(digest, str):
            return
        text = self.partial.pop(digest, "") + data
        *lines, rest = text.split("\n")
        for line in lines:
            self._write("#%d %s" % (self._number(digest), line.rstrip("\r")))
        if rest:
            self.partial[digest] = rest[:LINE_LIMIT]

    def _number(self, digest):
        if digest not in self.numbers:
            self.numbers[digest] = len(self.numbers) + 1
        return self.numbers[digest]

    def _write(self, text):
        self.log(self.restore(text).encode("utf-8") + b"\n")

    @property
    def started_steps(self):
        return any(STEP.match(self.names.get(digest, "")) for digest in self.started)

    def failure(self, folder, code):
        """The ProgonError of a build that exited with `code`."""
        last = self.errors[-1] if self.errors else "buildctl exited with %d" % code
        if self.denied is not None:
            return ProgonError("image_build_invalid", "the builder refused the image %s: the Dockerfile reaches an "
                               "image that was not resolved for it" % self.denied,
                               {"rule": "source_denied", "ref": self.denied, "folder": folder})
        if self.failed is not None:
            vertex_name, error = self.failed
            details = {"folder": folder, "instruction": vertex_name, "error": error}
            numbered = STEP.match(vertex_name)
            if numbered is not None:
                details.update(step=int(numbered.group(1)), steps=int(numbered.group(2)))
            return ProgonError("image_build_failed", "%s: %s" % (vertex_name, error), details)
        if not self.started_steps:
            return ProgonError("image_build_invalid", "the Dockerfile was refused before its steps: %s" % last,
                               {"rule": "frontend_refused", "folder": folder, "message": last})
        return ProgonError("image_build_failed", "the build failed: %s" % last,
                           {"folder": folder, "exit_code": code})


# ---- the import ------------------------------------------------------------------------------------------------------

def _check_attempt(job, attempt):
    """Only the key's attempt publishes (`keys/<key>.attempt`): one another holder replaced stops here."""
    if job.store.read_attempt(job.key) != attempt:
        raise ProgonError("docker_error", "another attempt at the image replaced this one",
                          {"folder": job.folder, "reason": "attempt_replaced"})


def _import(ctx, job, archive, temporary, started, attempt):
    job.check_active()
    _check_attempt(job, attempt)
    root, config_digest, config = _archive_image(archive, job.folder)
    daemon = ctx.image_daemon or imageexternal.Daemon()
    reference = imagestore.image_reference(job.key)
    with contextlib.ExitStack() as rollback:
        job.before_import()  # reclaim on any filesystem the import's watch checks, before loading
        job.check_active()
        _check_attempt(job, attempt)
        job.log(b"importing the image\n")
        # Docker can apply a load or tag before the caller sees a stop or loses the reply.
        rollback.callback(_remove_import_tag, daemon, temporary)
        daemon.load(str(archive), job.watch())
        image_id = daemon.image_id(temporary)
        if image_id != root:
            raise ProgonError("docker_error", "the loaded image is %s, not the image the build wrote (%s)"
                              % (image_id, root), {"folder": job.folder, "reason": "image_mismatch",
                                                   "image_id": image_id, "manifest_digest": root})
        job.after_import()  # the line on the daemon's and the image store's filesystems, or image_disk_full: it goes
        job.check_active()
        _check_attempt(job, attempt)
        rollback.callback(_remove_import_tag, daemon, reference)
        daemon.tag(image_id, reference)
        job.check_active()
        daemon.remove(temporary)
        now = store.iso(ctx.now())
        rollback.callback(_discard, job.store.keymeta_path(job.key))
        job.store.write_keymeta(job.key, {
            "key": job.key, "config_digest": config_digest, "onbuild": _triggers(config), "tree": job.tree,
            "refs": dict(job.refs), "neighbours": dict(job.neighbours), "builder": job.builder})
        with store.grant_lock(ctx.root, job.grant["grant_id"]):
            job.check_active()
            # A directory sync can fail after the record has been renamed into place.
            rollback.callback(_discard, job.store.record_path(job.key))
            job.store.write_record(job.key, {"key": job.key, "image_id": image_id,
                                             "root": imagestage.root_hash(ctx.root), "builder": job.builder,
                                             "projects": [[job.project, job.folder]], "built_at": now,
                                             "used_at": now, "build_seconds": int(ctx.monotonic() - started)})
            job.log(("built: %s as %s\n" % (job.key, image_id)).encode())
        rollback.pop_all()
    return image_id


def _remove_import_tag(daemon, reference):
    with contextlib.suppress(ProgonError):
        daemon.remove(reference)


def _archive_image(archive, folder):
    """(root manifest digest, config digest, config) of the one linux/amd64 image of the build's archive."""
    if not archive.is_file():
        raise ProgonError("image_build_failed", "the build wrote no image", {"folder": folder, "reason": "output"})
    try:
        roots = imageoci.archive_roots(archive)
        if len(roots) != 1 or not isinstance(roots[0], str) or imageoci.DIGEST_PATTERN.fullmatch(roots[0]) is None:
            raise ValueError("the archive holds %d images, not one" % len(roots))
        with tarfile.open(archive, "r:*") as tar:
            blobs = {member.name.lstrip("./"): member for member in tar.getmembers() if member.isfile()}
            manifest = _document(tar, blobs, roots[0])
            config_digest = (manifest.get("config") or {}).get("digest")
            if not isinstance(config_digest, str) or imageoci.DIGEST_PATTERN.fullmatch(config_digest) is None:
                raise ValueError("its manifest names no image config")
            config = _document(tar, blobs, config_digest)
    except (OSError, ValueError, tarfile.TarError, imageoci.LayoutError) as exc:
        raise ProgonError("image_build_failed", "the image the build wrote cannot be read: %s" % exc,
                          {"folder": folder, "reason": "output"}) from None
    platform = "%s/%s" % (config.get("os"), config.get("architecture"))
    if platform != PLATFORM:
        raise ProgonError("image_build_failed", "the build made an image for %s, not %s: a platform set by ARG or "
                          "--platform does not apply to the image" % (platform, PLATFORM),
                          {"folder": folder, "reason": "platform", "platform": platform})
    return roots[0], config_digest, config


def _document(tar, blobs, digest):
    member = blobs.get("blobs/sha256/" + digest.split(":", 1)[1])
    if member is None or member.size > imageoci.DOCUMENT_LIMIT:
        raise ValueError("blob %s is missing" % digest)
    source = tar.extractfile(member)
    data = source.read() if source is not None else b""
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("blob %s does not match its digest" % digest)
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("blob %s is not a document" % digest)
    return document


def _triggers(config):
    triggers = (config.get("config") or {}).get("OnBuild") or []
    return [str(trigger) for trigger in triggers if isinstance(trigger, str)]


def _discard(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
