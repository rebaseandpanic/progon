"""Source snapshot: the `--src` tree of a run, built from one or more git working trees.

Each declared repository contributes its tracked files plus untracked files
that are not ignored (`git ls-files -co --exclude-standard`). Files are copied
with their modes; deleted-but-tracked files are skipped. Each repository's HEAD
and dirty state are recorded for the run metadata.
"""

import fnmatch
import os
import re
import shutil
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import links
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


def repository_state(source):
    """HEAD and whether Git reports changes to paths that the source would include."""
    repo = source["repo"]
    head = _git(repo, "rev-parse", "HEAD").decode().strip() if _has_commits(repo) else None
    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all",
                  "--no-renames", "--", ".")
    if not status:
        return {"head": head, "dirty": False}
    # Porcelain names are relative to the repository root, even for a source in a subdirectory.
    prefix = _git(repo, "rev-parse", "--show-prefix").removesuffix(b"\n")
    # Git reports an untracked nested checkout as a single directory even with --untracked-files=all.
    # The snapshot skips that entry, so it cannot make the source dirty.
    names = (entry[3:].removeprefix(prefix).decode("utf-8", errors="surrogateescape")
             for entry in status.split(b"\0") if entry and not (entry.startswith(b"?? ") and entry.endswith(b"/")))
    return {"head": head, "dirty": any(not source_excluded(name, source) for name in names)}


# The longest repository name `acquire` takes (protocol §3 `--repository`).
REPOSITORY_LIMIT = 256
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_DRIVE = re.compile(r"[A-Za-z]:(?!:)")
# git's `<transport>::<address>`, a remote helper given explicitly
_HELPER = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*::")


def _scp_host(head):
    """The host of git's scp-like `[user@]host:path` whose part before the first `/` is `head`, and where in `head`
    its `:` is; None when `head` is no such form or is ambiguous about where a userinfo ends."""
    at = head.find("@")
    start = at + 1 if at != -1 else 0
    if head.startswith("[", start):  # a bracketed IPv6 address
        end = head.find("]", start)
        colon = end + 1 if end != -1 and head.startswith(":", end + 1) else -1
    else:
        colon = head.find(":", start)
    if colon == -1 or head.find(":") < start:
        # no `host:`, or a `:` before the first `@` (`user:token@host:path` or `host:dir@x:y`): which part is the
        # host cannot be told for sure, so neither is named
        return None
    host = head[start:colon]
    if not host or "@" in host:
        return None
    return host, colon


def strip_credentials(url):
    """A remote's URL without what may hold a credential: the userinfo (`user:token@`), the query and the fragment of
    `scheme://` and of git's scp-like `user@host:path`, also inside `<transport>::<address>`. None for a local
    repository (`file://`, a path, a drive, a name with no `host:` before its first `/`) and for an address that
    cannot be read for sure: the grant names it by its directory instead (repository_name)."""
    offset = 0
    while helper := _HELPER.match(url, offset):
        offset = helper.end()
        if offset >= REPOSITORY_LIMIT:  # no room for an address after the kept prefixes
            return None
    prefix, url = url[:offset], url[offset:]
    if _DRIVE.match(url):
        return None
    scheme = _SCHEME.match(url)
    if scheme:
        if url[:scheme.end()].lower() == "file://":
            return None
        rest = re.split(r"[?#]", url[scheme.end():], maxsplit=1)[0]
        authority, slash, path = rest.partition("/")
        return prefix + url[:scheme.end()] + authority.rpartition("@")[2] + slash + path
    url = re.split(r"[?#]", url, maxsplit=1)[0]
    if url.startswith(("/", ".", "~")) or "\\" in url:
        return None
    found = _scp_host(url.partition("/")[0])
    if found is None:
        return None
    host, colon = found
    return prefix + host + url[colon:]


def _git_text(repo, *args):
    """The output of a git command without its final newline; None when it fails or git is missing."""
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace").removesuffix("\n") or None


def _usable_name(text):
    return isinstance(text, str) and 0 < len(text) <= REPOSITORY_LIMIT and text.isprintable()


def repository_name(repo):
    """The repository a run's sources come from, as its grant names it (protocol §3 `acquire --repository`): the URL
    of the remote `origin` without credentials (strip_credentials); without a usable one (none, a local one, too
    long, not printable), the name of the top-level
    directory of the git working tree around `repo` (of `repo` itself outside one). None when neither is 1..256
    printable characters."""
    url = _git_text(repo, "remote", "get-url", "origin")  # the URL git fetches from: the first of several
    stripped = strip_credentials(url.strip()) if url is not None else None
    if _usable_name(stripped):
        return stripped
    top = _git_text(repo, "rev-parse", "--show-toplevel")
    name = Path(top).name if top is not None else Path(repo).resolve().name
    return name if _usable_name(name) else None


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


def reserved(profile_dir, repo):
    """The literal paths in the tree of the source `repo` that no snapshot nor diff takes, sorted: the directories
    next to the profile that are progon's own, the registry of accepted mutants (`accepted/`, registry.reserved) and
    the folders of project images (`images/`, images.DIRECTORY); ["."] when the tree is one of them or lies below
    one, [] when neither meets it."""
    from . import images, registry  # local import: both read this module
    paths = {registry.reserved(profile_dir, repo, directory) for directory in (registry.DIRECTORY, images.DIRECTORY)}
    paths.discard(None)
    return ["."] if "." in paths else sorted(paths)


def source_excluded(name, source):
    """True when `name` (POSIX, relative to the tree of `source`) is not taken from that source: the profile's
    `exclude` (`excluded`), or one of the source's `reserved` paths (`reserved`) or a path below one. They are
    compared part by part, never as patterns; a source without them reserves nothing."""
    if excluded(name, source["exclude"]):
        return True
    parts = PurePosixPath(name).parts
    for path in source.get("reserved") or ():
        kept = () if path == "." else PurePosixPath(path).parts
        if parts[:len(kept)] == kept:
            return True
    return False


def link_inside(name, target):
    """Whether the symlink `name` (a path relative to its tree) with the text `target` points inside that tree by
    its text: as the server checks it, protocol §upload (links.text_inside)."""
    return links.text_inside(name, target)


def _outside(repo, name, target):
    return ProgonError("config", "%s: the symlink %s -> %s points outside the source tree, which the run does not "
                       "have; make it relative and inside the tree, or exclude it" % (repo, name, target))


def _changed(repo, name):
    return ProgonError("snapshot", "%s: %s changed while the snapshot read it; run again" % (repo, name))


def check_link(repo, name, secret=None, tree=None):
    """The text of the symlink `name` of the source tree `repo`, read once, which the snapshot keeps as a link. A
    link that points outside the tree, by its text (as the server reads it) or through any link on the way
    (links.resolve), is refused, exit 64; so is one that names `secret`. `tree`: the open links.Tree of `repo`."""
    own = tree is None
    tree = links.Tree(repo) if own else tree
    try:
        parts = PurePosixPath(name).parts
        try:
            target = tree.readlink(parts)
            if not links.text_inside(name, target):
                raise _outside(repo, name, target)
            resolved = tree.resolve(name, target)
        except links.Changed:
            raise _changed(repo, name) from None
        except OSError as exc:
            raise ProgonError("snapshot", "cannot read the symlink %s/%s: %s" % (repo, name, exc.strerror or exc)) \
                from None
        if resolved is None:
            raise _outside(repo, name, target)
        if secret is not None:
            secret.refresh()
            info = tree.lstat(resolved) if resolved else None  # None: dangling, it names nothing the run gets
            if info is not None and secret.matches(info):
                secret.refuse("is what the symlink %s -> %s of the source tree %s names" % (name, target, repo))
        return target
    finally:
        if own:
            tree.close()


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
        dest = PurePosixPath(source["dest"])
        with links.Tree(repo) as tree:
            for name in list_files(repo):
                if source_excluded(name, source):
                    continue
                info = tree.lstat(PurePosixPath(name).parts)  # a path below a link is not one of the tree
                if info is not None and stat.S_ISREG(info.st_mode):
                    files[(dest / name).as_posix()] = repo / name
    return files


def snapshot_links(sources):
    """{snapshot-relative path: local path} of the symlinks a snapshot of `sources` keeps as links, without reading
    them: the same selection as `snapshot_files`, which leaves them out (the snapshot checks each when it takes it)."""
    found = {}
    for source in sources:
        repo = Path(source["repo"])
        if not _inside_work_tree(repo):
            raise ProgonError("snapshot", "%s is not inside a git working tree" % repo)
        dest = PurePosixPath(source["dest"])
        with links.Tree(repo) as tree:
            for name in list_files(repo):
                if source_excluded(name, source):
                    continue
                info = tree.lstat(PurePosixPath(name).parts)
                if info is not None and stat.S_ISLNK(info.st_mode):
                    found[(dest / name).as_posix()] = repo / name
    return found


class TooLarge(Exception):
    """A file `copy_checked` refused because it is larger than the bytes left (`max_bytes`)."""


@contextmanager
def reading_source(path):
    """Classify source I/O failures separately from failures to write a snapshot."""
    try:
        yield
    except (OSError, UnicodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else None
        raise ProgonError("snapshot", "cannot read %s: %s" % (path, reason or exc)) from None


def copy_checked(src, dst, secret, where, advice=None, follow=False, dir_fd=None, max_bytes=None, dst_dir_fd=None):
    """Copy the regular file `src` to `dst` with its mode and times, refusing it when it is `secret`.

    The identity is compared on the descriptor the bytes are copied from: what is checked is what is copied. Every
    file progon puts into a snapshot from this machine goes through here. `follow`: a symlink is opened as its target
    (a file named on the command line or kept by progon); a file of a source tree never is (the runner refuses them).
    `dir_fd`: `src` is a name relative to that open directory. `dst_dir_fd`: `dst` is a name relative to that one,
    and a link in its place is not written through. `max_bytes`: a larger file raises TooLarge before anything is
    written. Returns the size copied.
    """
    with reading_source(src):
        fd = os.open(src, os.O_RDONLY | (0 if follow else getattr(os, "O_NOFOLLOW", 0)), dir_fd=dir_fd)
    try:
        with reading_source(src):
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
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC | (os.O_NOFOLLOW if dst_dir_fd is not None else 0)
        with reading_source(src):
            source = os.fdopen(fd, "rb", closefd=False)
        with source, os.fdopen(os.open(dst, flags, 0o600, dir_fd=dst_dir_fd), "wb") as target:
            os.fchmod(target.fileno(), info.st_mode & 0o777)
            while True:
                with reading_source(src):
                    chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if max_bytes is not None and copied > max_bytes:
                    raise TooLarge(copied)  # it grew while being copied
                target.write(chunk)
            target.flush()
            os.utime(target.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
    finally:
        os.close(fd)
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
    """Refuse a snapshot of `sources` that would take `secret` (a Secret or None) under any name, or a link the
    snapshot refuses (`check_link`; also without a secret): before anything is selected or sent."""
    if secret is not None:
        secret.refresh()
    for source in sources:
        repo = Path(source["repo"])
        if not _inside_work_tree(repo):
            continue
        with links.Tree(repo) as tree:
            for name in list_files(repo):
                if source_excluded(name, source):
                    continue
                info = tree.lstat(PurePosixPath(name).parts)
                if info is None:
                    continue
                if secret is not None and stat.S_ISREG(info.st_mode) and secret.matches(info):
                    secret.refuse("is the file %s of the source tree %s" % (name, repo))
                if stat.S_ISLNK(info.st_mode):
                    check_link(repo, name, secret, tree)


def excluded_files(sources):
    """The snapshot-relative names the profile's `exclude` keeps out of a snapshot of `sources`."""
    hidden = set()
    for source in sources:
        dest = PurePosixPath(source["dest"])
        hidden.update((dest / name).as_posix() for name in list_files(Path(source["repo"])) if source_excluded(name, source))
    return hidden


HISTORY_BUNDLE = "history.bundle"


def history_graph(repo, bundle=None):
    """The commit graph shipped with git_history, including any shallow boundaries."""
    tip = "HEAD"
    if bundle is not None:
        heads = _git(repo, "bundle", "list-heads", str(bundle), "HEAD").decode().split()
        if not heads:
            raise ProgonError("snapshot", "the git history bundle has no HEAD")
        tip = heads[0]
    return _git(repo, "rev-list", "--parents", tip)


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


def build_snapshot(sources, target, max_mib, secret=None, origins=None):
    """Copy every source into `target`. Returns metadata: per-repo state, file count and bytes.

    `origins`, when a dict, gets which source put each entry (a file or a link) of the snapshot there:
    {snapshot path (POSIX, with the source's `dest`): [[index of the source, its name in the source], ...]} in the
    order of copying; more than one item is a path a later source wrote over.

    A source is read from its root without following a link (links.Tree): a path below a link is no file of the
    tree, as git sees it. Each file is opened without following a symlink and copied from that descriptor, after its
    identity is compared with `secret` (a Secret or None): what is checked is what is copied. A symlink of a tree is
    kept as a link when it points inside that tree and not at `secret` (`check_link`), refused otherwise. Nothing is
    written through a link already in the snapshot: sources whose destinations meet at one (a link of one on the
    path of another) are refused, exit 64.
    """
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    if secret is not None:
        secret.refresh()
    limit = max_mib * 1024 * 1024
    total_bytes = 0
    total_files = 0
    repos = []
    if origins is None and len(sources) > 1:
        origins = {}  # the previous placement to name when files and directories collide
    with _Output(target, sources, origins) as out:
        for index, source in enumerate(sources):
            repo = Path(source["repo"])
            if not _inside_work_tree(repo):
                raise ProgonError("snapshot", "%s is not inside a git working tree" % repo)
            state = repository_state(source)
            dest = PurePosixPath(source["dest"]).parts
            count = 0
            with links.Tree(repo) as tree:
                for name in list_files(repo):
                    if source_excluded(name, source):
                        continue
                    parts = PurePosixPath(name).parts
                    info = tree.lstat(parts)
                    if info is None:
                        continue  # tracked but deleted in the working tree, or below a link
                    if stat.S_ISLNK(info.st_mode):
                        # kept as a link: the run resolves it in its own tree, as the working tree does
                        text = check_link(repo, name, secret, tree)
                        total_bytes += len(os.fsencode(text))
                        if total_bytes > limit:
                            raise ProgonError("snapshot", "snapshot exceeds snapshot.max_mib=%d (at %s/%s)"
                                              % (max_mib, repo, name))
                        out.link(dest + parts, text, repo, name)
                        _origin(origins, dest + parts, index, name)
                        count += 1
                        continue
                    if not stat.S_ISREG(info.st_mode):
                        continue  # e.g. a submodule directory entry
                    total_bytes += info.st_size
                    if total_bytes > limit:
                        raise ProgonError("snapshot", "snapshot exceeds snapshot.max_mib=%d (at %s/%s)"
                                          % (max_mib, repo, name))
                    into = out.directory(dest + parts[:-1], repo, name)
                    out.refuse_link_at(into, dest + parts, repo, name)
                    copy_checked(parts[-1], parts[-1], secret, "is the file %s of the source tree %s" % (name, repo),
                                 dir_fd=tree.directory(parts[:-1]), dst_dir_fd=into)
                    _origin(origins, dest + parts, index, name)
                    count += 1
            total_files += count
            # The state is taken before the copy and again after it: a HEAD moved meanwhile (a checkout or a commit
            # while the files were read) leaves a tree that may be of neither commit, so the snapshot is refused; a
            # tree that had changes at either time is marked as having them.
            after = repository_state(source)
            if after["head"] != state["head"]:
                raise ProgonError("snapshot", "%s: HEAD moved from %s to %s while the snapshot was taken; run again"
                                  % (repo, state["head"] or "no commit", after["head"] or "no commit"))
            repos.append({"path": str(repo), "dest": source["dest"], "head": state["head"],
                          "dirty": state["dirty"] or after["dirty"], "files": count})
    # Each link stays inside its own source; the sources together must keep it inside the snapshot too (a link of
    # one through a link of another), before anything reads the snapshot
    try:
        out = links.outside(target)
    except links.Changed as exc:
        raise ProgonError("snapshot", "%s changed while the snapshot was checked: %s" % (target, exc)) from None
    if out is not None:
        raise ProgonError("config", "the symlink %s -> %s of the snapshot points outside it through a link of "
                          "another source; give the sources destinations that do not meet so" % out)
    return {"repositories": repos, "files": total_files, "bytes": total_bytes}


def _origin(origins, parts, index, name):
    if origins is not None:
        origins.setdefault("/".join(parts), []).append([index, name])


class _Output:
    """The snapshot being written: its directories are made and opened one by one without following a link, so a
    link one source put there is never written through by another."""

    def __init__(self, target, sources, origins):
        self.tree = links.Tree(target)
        self.sources = sources
        self.origins = origins if origins is not None else {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.tree.close()

    def _overlap(self, parts, repo, name):
        path = "/".join(parts)
        # A previous file or link can block a parent component, or an earlier source can need this path as a directory.
        conflict = next((self.origins[key][-1] for n in range(len(parts), 0, -1)
                         if (key := "/".join(parts[:n])) in self.origins), None)
        if conflict is None:
            prefix = path + "/"
            conflict = next((placed[-1] for key, placed in self.origins.items() if key.startswith(prefix)), None)
        other = "an existing entry in the snapshot"
        if conflict is not None:
            index, previous = conflict
            other = "%s of source %s" % (previous, self.sources[index]["repo"])
        return ProgonError("config", "%s of source %s cannot be placed at %s: it conflicts with %s"
                           % (name, repo, path, other))

    def directory(self, parts, repo, name):
        fd = self.tree.directory(parts)
        if fd is not None:
            return fd
        for depth in range(1, len(parts) + 1):  # make what is missing, one directory at a time
            parent = self.tree.directory(parts[:depth - 1])
            if parent is None:
                raise self._overlap(parts, repo, name)
            try:
                os.mkdir(parts[depth - 1], 0o777, dir_fd=parent)
            except FileExistsError:
                pass
        fd = self.tree.directory(parts)
        if fd is None:
            raise self._overlap(parts, repo, name)
        return fd

    def refuse_link_at(self, into, parts, repo, name):
        try:
            info = os.stat(parts[-1], dir_fd=into, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            raise self._overlap(parts, repo, name)

    def link(self, parts, text, repo, name):
        into = self.directory(parts[:-1], repo, name)
        try:
            os.symlink(text, parts[-1], dir_fd=into)
        except FileExistsError:
            raise self._overlap(parts, repo, name) from None
