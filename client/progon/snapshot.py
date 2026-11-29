"""Source snapshot: the `--src` tree of a run, built from one or more git working trees.

Each declared repository contributes its tracked files plus untracked files
that are not ignored (`git ls-files -co --exclude-standard`). Files are copied
with their modes; deleted-but-tracked files are skipped. Each repository's HEAD
and dirty state are recorded for the run metadata.
"""

import fnmatch
import os
import shutil
import stat
import subprocess
from pathlib import Path, PurePosixPath

from .errors import ProgonError

# Never shipped, whatever the repository tracks.
ALWAYS_EXCLUDED_PARTS = {".git", ".owner", ".mcp.json", ".netrc"}


def _git(repo, *args):
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False,
                                env=dict(os.environ, GIT_LITERAL_PATHSPECS="1"))
    except FileNotFoundError:
        raise ProgonError("snapshot", "git is not installed") from None
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip().splitlines()
        raise ProgonError("snapshot", "%s: git %s failed: %s" % (repo, args[0], message[-1] if message else result.returncode))
    return result.stdout


def _inside_work_tree(repo):
    if not Path(repo).is_dir():
        return False
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"], capture_output=True,
                            check=False)
    return result.returncode == 0 and result.stdout.strip() == b"true"


def repository_state(repo):
    """HEAD of the repository and whether the source directory (only it) has changes."""
    head = _git(repo, "rev-parse", "HEAD").decode().strip() if _has_commits(repo) else None
    status = _git(repo, "status", "--porcelain", "--untracked-files=normal", "--", ".")
    return {"head": head, "dirty": bool(status.strip())}


def _has_commits(repo):
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"],
                            capture_output=True, check=False)
    return result.returncode == 0


def list_files(repo):
    """Tracked plus untracked-but-not-ignored files, relative to `repo` (which may be a subdirectory), sorted."""
    output = _git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    names = sorted({name for name in output.decode("utf-8", errors="surrogateescape").split("\0") if name})
    return names


def excluded(path, patterns):
    """True when `path` (POSIX, relative) matches a profile exclude pattern.

    A pattern matches the whole path or any leading directory of it, so
    `reports` and `reports/**` both exclude everything under `reports/`.
    """
    pure = PurePosixPath(path)
    if ALWAYS_EXCLUDED_PARTS & set(pure.parts):
        return True
    for pattern in patterns:
        stripped = pattern.rstrip("/")
        if stripped.endswith("/**"):
            stripped = stripped[:-3]
        if fnmatch.fnmatchcase(path, pattern):
            return True
        for depth in range(1, len(pure.parts) + 1):
            if fnmatch.fnmatchcase("/".join(pure.parts[:depth]), stripped):
                return True
    return False


def link_inside(name, target):
    """Whether the symlink `name` (a path relative to its tree) with the text `target` points inside that tree: a
    relative path that, read from the link's directory, never climbs above the tree's root (as the server checks it,
    protocol §upload). Read by its text only: its target need not exist."""
    link = PurePosixPath(target)
    if not target or link.is_absolute():
        return False
    depth = len(PurePosixPath(name).parts) - 1
    for part in link.parts:
        if part == "..":
            depth -= 1
        elif part != ".":
            depth += 1
        if depth < 0:
            return False
    return True


def check_link(repo, name, secret=None):
    """The text of the symlink `name` of the source tree `repo`, which the snapshot keeps as a link; a link that
    points outside the tree (absolute, or above its root) or at `secret` is refused, exit 64."""
    path = Path(repo) / name
    try:
        target = os.readlink(path)
    except OSError as exc:
        raise ProgonError("snapshot", "cannot read the symlink %s: %s" % (path, exc.strerror or exc)) from None
    # by its text (as the server reads it) and by what it resolves to here, through every link on the way: a chain
    # (a link to a directory that is a link itself) stays inside the tree as a whole
    root = os.path.realpath(repo)
    resolved = os.path.realpath(path)
    if not link_inside(name, target) or not (resolved == root or resolved.startswith(root.rstrip("/") + "/")):
        raise ProgonError("config", "%s: the symlink %s -> %s points outside the source tree, which the run does not "
                          "have; make it relative and inside the tree, or exclude it" % (repo, name, target))
    if secret is not None:
        secret.refresh()
        try:
            info = os.stat(path)  # what it names, through every link on the way
        except OSError:
            info = None  # dangling: it names nothing the run gets
        if info is not None and secret.matches(info):
            secret.refuse("is what the symlink %s of the source tree %s names" % (name, repo))
    return target


def snapshot_files(sources):
    """{snapshot-relative path: local path} of the regular files a snapshot of `sources` takes, without copying.

    The same selection as `build_snapshot`; a symlink is no file of its own here (the snapshot keeps it as a link;
    what it names is listed when the snapshot has it).
    """
    files = {}
    for source in sources:
        repo = Path(source["repo"])
        if not _inside_work_tree(repo):
            raise ProgonError("snapshot", "%s is not inside a git working tree" % repo)
        prefix = "" if source["dest"] == "." else source["dest"].rstrip("/") + "/"
        for name in list_files(repo):
            path = repo / name
            if excluded(name, source["exclude"]) or os.path.islink(path) or not path.is_file():
                continue
            files[prefix + name] = path
    return files


class TooLarge(Exception):
    """A file `copy_checked` refused because it is larger than the bytes left (`max_bytes`)."""


def copy_checked(src, dst, secret, where, advice=None, follow=False, dir_fd=None, max_bytes=None):
    """Copy the regular file `src` to `dst` with its mode and times, refusing it when it is `secret`.

    The identity is compared on the descriptor the bytes are copied from: what is checked is what is copied. Every
    file progon puts into a snapshot from this machine goes through here. `follow`: a symlink is opened as its target
    (a file named on the command line or kept by progon); a file of a source tree never is (the runner refuses them).
    `dir_fd`: `src` is a name relative to that open directory. `max_bytes`: a larger file raises TooLarge before
    anything is written. Returns the size copied.
    """
    try:
        fd = os.open(src, os.O_RDONLY | (0 if follow else getattr(os, "O_NOFOLLOW", 0)), dir_fd=dir_fd)
    except OSError as exc:
        raise ProgonError("snapshot", "cannot read %s: %s" % (src, exc.strerror or exc)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProgonError("snapshot", "%s is no longer a regular file" % src)
        if secret is not None:
            secret.refresh()
            if secret.matches(info):
                secret.refuse(where, *([advice] if advice else []))
        if max_bytes is not None and info.st_size > max_bytes:
            raise TooLarge(info.st_size)
        copied = 0
        with os.fdopen(os.dup(fd), "rb") as source, open(dst, "wb") as target:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if max_bytes is not None and copied > max_bytes:
                    raise TooLarge(copied)  # it grew while being copied
                target.write(chunk)
    finally:
        os.close(fd)
    os.chmod(dst, info.st_mode & 0o777)
    os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    return copied


class Secret:
    """A file that must never leave with the sources, such as the configured netrc: known by its identity.

    `st_dev` and `st_ino` are compared, not names, so a hard link or a path through another name of a directory
    is the same file. `key` names the setting in the refusal.
    """

    def __init__(self, path, key):
        self.path = path
        self.key = key
        self.identities = set()
        self._blob = None
        self.refresh()

    def refresh(self):
        """Add the identity the path has now: a file put in its place since stays refused, as the first one does."""
        try:
            info = os.stat(self.path)
        except OSError:
            if not self.identities:
                raise
            return
        self.identities.add((info.st_dev, info.st_ino))

    def matches(self, info):
        return (info.st_dev, info.st_ino) in self.identities

    def blob(self, repo):
        """The git blob id of the file's content (`git hash-object`), to find it in commits; None when unreadable."""
        if self._blob is None:
            try:
                self._blob = subprocess.run(["git", "-C", str(repo), "hash-object", "--",
                                             os.path.realpath(self.path)], capture_output=True,
                                            check=True).stdout.decode().strip()
            except (OSError, subprocess.CalledProcessError):
                return None
        return self._blob

    def refuse(self, where, advice="move it out of the tree, or git-ignore or exclude it"):
        raise ProgonError("config", "%s %s %s, so it would be uploaded with the snapshot; %s"
                          % (self.key, self.path, where, advice))


def secret_of(path, key):
    """The Secret of `path`, or None when no file is configured or none exists there (then nothing can copy it).

    A file whose identity cannot be read (permissions, I/O) is a configuration error: it could not be told apart.
    """
    if not path:
        return None
    try:
        return Secret(path, key)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ProgonError("config", "%s %s cannot be checked: %s" % (key, path, exc.strerror or exc)) from None


def refuse_secret(sources, secret):
    """Refuse a snapshot of `sources` that would take `secret` (a Secret or None), under any name."""
    if secret is None:
        return
    secret.refresh()
    for source in sources:
        repo = Path(source["repo"])
        if not _inside_work_tree(repo):
            continue
        for name in list_files(repo):
            if excluded(name, source["exclude"]):
                continue
            try:
                info = os.lstat(repo / name)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and secret.matches(info):
                secret.refuse("is the file %s of the source tree %s" % (name, repo))
            if stat.S_ISLNK(info.st_mode):
                check_link(repo, name, secret)


def excluded_files(sources):
    """The snapshot-relative names the profile's `exclude` keeps out of a snapshot of `sources`."""
    hidden = set()
    for source in sources:
        prefix = "" if source["dest"] == "." else source["dest"].rstrip("/") + "/"
        hidden.update(prefix + name for name in list_files(Path(source["repo"])) if excluded(name, source["exclude"]))
    return hidden


HISTORY_BUNDLE = "history.bundle"


def history_bundle(repo, target, secret=None):
    """Write the commit history of HEAD of `repo` as a git bundle into `target` (the snapshot has no .git).

    The bundle holds every object its tip reaches, also files the snapshot leaves out (`exclude`, `.netrc`), files
    since deleted and the trees of merge commits. With `secret`, the bundle written is checked: the objects its own
    tip reaches (`git bundle list-heads`, `git rev-list --objects`) must hold neither the secret's path nor its
    content. A refused bundle stays where it was written; the caller removes the run's snapshot.
    """
    _git(repo, "bundle", "create", str(target), "HEAD")
    if secret is not None:
        _refuse_secret_in_bundle(repo, target, secret)


HISTORY_ADVICE = "turn git_history off for this kind (a commit stays in the history after the file is removed)"


def _refuse_secret_in_bundle(repo, bundle, secret):
    top = Path(os.path.realpath(_git(repo, "rev-parse", "--show-toplevel").decode().strip()))
    where = "the git history of %s (git_history = true sends that history)" % top
    tips = [line.split()[0] for line in _git(top, "bundle", "list-heads", str(bundle)).decode().splitlines()
            if line.strip()]
    real = Path(os.path.realpath(secret.path))
    relative = real.relative_to(top).as_posix() if real.is_relative_to(top) else None
    blob = secret.blob(top)
    if blob is None:
        secret.refuse("cannot be checked against " + where, HISTORY_ADVICE)
    if not tips:
        return
    process = subprocess.Popen(["git", "-C", str(top), "rev-list", "--objects", *tips], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
    found = None
    try:
        for raw in process.stdout:
            oid, _, path = raw.rstrip(b"\n").decode("utf-8", "surrogateescape").partition(" ")
            if oid == blob:
                found = "has its content in %s (as %s)" % (where, path or oid)
            elif relative is not None and path == relative:
                found = "is in %s" % where
            if found:
                break
    finally:
        process.stdout.close()
        if found:
            process.kill()
        code = process.wait()
    if found:
        secret.refuse(found, HISTORY_ADVICE)
    if code != 0:
        secret.refuse("cannot be checked against %s (git rev-list exited %d)" % (where, code), HISTORY_ADVICE)


def build_snapshot(sources, target, max_mib, secret=None):
    """Copy every source into `target`. Returns metadata: per-repo state, file count and bytes.

    Each file is opened without following a symlink and copied from that descriptor, after its identity is
    compared with `secret` (a Secret or None): what is checked is what is copied. A symlink of a tree is kept as a
    link when it points inside that tree and not at `secret` (`check_link`), refused otherwise.
    """
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    if secret is not None:
        secret.refresh()
    limit = max_mib * 1024 * 1024
    total_bytes = 0
    total_files = 0
    repos = []
    for source in sources:
        repo = Path(source["repo"])
        if not _inside_work_tree(repo):
            raise ProgonError("snapshot", "%s is not inside a git working tree" % repo)
        state = repository_state(repo)
        dest_root = target if source["dest"] == "." else target / source["dest"]
        count = 0
        for name in list_files(repo):
            if excluded(name, source["exclude"]):
                continue
            src = repo / name
            try:
                info = src.lstat()
            except FileNotFoundError:
                continue  # tracked but deleted in the working tree
            if stat.S_ISLNK(info.st_mode):
                # kept as a link: the run resolves it in its own tree, as the working tree does
                text = check_link(repo, name, secret)
                total_bytes += len(text)
                if total_bytes > limit:
                    raise ProgonError("snapshot", "snapshot exceeds snapshot.max_mib=%d (at %s/%s)"
                                      % (max_mib, repo, name))
                dst = dest_root / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(text, dst)
                count += 1
                continue
            if not src.is_file():
                continue  # e.g. a submodule directory entry
            total_bytes += info.st_size
            if total_bytes > limit:
                raise ProgonError("snapshot", "snapshot exceeds snapshot.max_mib=%d (at %s/%s)" % (max_mib, repo, name))
            dst = dest_root / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            copy_checked(src, dst, secret, "is the file %s of the source tree %s" % (name, repo))
            count += 1
        total_files += count
        repos.append({"path": str(repo), "dest": source["dest"], "head": state["head"], "dirty": state["dirty"],
                      "files": count})
    return {"repositories": repos, "files": total_files, "bytes": total_bytes}
