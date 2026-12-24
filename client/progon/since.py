"""`--since REF`: aim a mutation run at the lines changed since REF.

The base is `git merge-base REF HEAD`, the fork point, not the end of REF:
naming a branch would otherwise sweep in everything merged into it since.
The change set is the working tree against that base, including untracked
files that are not ignored, limited to what the snapshot contains. A moved file
(git's rename detection) has both paths in the change set: the patch deletes the
old path and adds the new one, so the base rebuilt in the runner has the file at
its old path and git there reports a rename with only the edited lines, as it does
in the repository; `changes` lists those lines under the new path.

Four products:
- `changes`: {path: [[first, last], ...]} line ranges of the new side, for
  tools that take line ranges (StrykerJS `--mutate file:a-b`);
- `removed`: {path: [[base path, first, last], ...]} the base-side lines each hunk
  removed or replaced, for a tool that maps them to what they were in the base;
- `renames`: {new path: old path} of the moved files git's rename detection found;
- `deletions`: {path: [line, ...]} where lines were only removed: the new-side
  line after which they were (0 before the first line), as git's hunk `+N,0`
  says; a deletion has no line of its own in `changes`;
- `patch`: a binary git patch base → working tree. Tools that need git history
  (gomutants `--changed-since`) set `needs_patch`, and the
  runner script rebuilds a throwaway repository around the snapshot in two stages:
  `since` (before `preparation`) reverts the patch on the snapshot as it came, and
  `since-repo` (after it) commits the base, tagged BASE_TAG, and the change on top,
  with what `prepare` did to the snapshot on both sides (`stage_lines`, `repo_lines`).
"""

import os
import re
import stat
import subprocess
from pathlib import Path, PurePosixPath
from shlex import quote as q

from .errors import ProgonError, UsageError
from . import links
from .snapshot import check_link, list_files, source_excluded
from .targets import text_lines

FULL_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
C_ESCAPES = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r",
             b'"': b'"', b"\\": b"\\"}


def header_path(text, prefix):
    """The path of a `--- a/...` or `+++ b/...` header (bytes after the marker), or None for /dev/null.

    git writes a path with a space followed by a tab, and a path with a quote, a backslash or a control character
    (or, with core.quotePath on, a byte above 0x7f) C-quoted: `"b/a\\tb.py"`, octal escapes for bytes.
    """
    if text.startswith(b'"') and text.rstrip(b"\t").endswith(b'"'):
        body, out, index = text.rstrip(b"\t")[1:-1], b"", 0
        while index < len(body):
            char = body[index:index + 1]
            if char == b"\\" and index + 1 < len(body):
                following = body[index + 1:index + 2]
                if following.isdigit():
                    out += bytes([int(body[index + 1:index + 4], 8)])
                    index += 4
                    continue
                out += C_ESCAPES.get(following, following)
                index += 2
                continue
            out += char
            index += 1
        text = out
    elif text.endswith(b"\t"):
        text = text[:-1]
    if text == b"/dev/null" or not text.startswith(prefix):
        return None
    return text[len(prefix):].decode("utf-8", errors="surrogateescape")
BASE_TAG = "progon-since-base"


# File names given to git are its literal paths, never pathspec patterns: a name such as `a*.txt` must not also
# select another file (one the snapshot leaves out) into the patch, the line ranges or the base blobs.
LITERAL_PATHSPECS = {"GIT_LITERAL_PATHSPECS": "1"}


def _git(repo, *args, ok=(0,), env=None):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False,
                            env=dict(os.environ, **LITERAL_PATHSPECS, **(env or {})))
    if result.returncode not in ok:
        lines = result.stderr.decode(errors="replace").strip().splitlines()
        raise ProgonError("snapshot", "%s: git %s failed: %s" % (repo, args[0], lines[-1] if lines else result.returncode))
    return result.stdout


# The bytes of path names one git call takes: a change of many files is given in several calls, never past the
# system's limit of an argument list.
NAMES_PER_CALL_BYTES = 64 * 1024


def _chunks(names):
    """`names` in runs whose encoded length stays under NAMES_PER_CALL_BYTES (one name alone may be longer)."""
    chunk, size = [], 0
    for name in names:
        length = len(os.fsencode(name)) + 1
        if chunk and size + length > NAMES_PER_CALL_BYTES:
            yield chunk
            chunk, size = [], 0
        chunk.append(name)
        size += length
    if chunk:
        yield chunk


# Where a mutation run without targets, --since and --full looks for the main branch, after `options.since`.
DEFAULT_REFS = ("origin/HEAD", "main", "master")


def _is_commit(repo, ref):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", ref + "^{commit}"],
                          capture_output=True, check=False).returncode == 0


def default_ref(profile):
    """The ref a mutation run without targets, `--since` and `--full` takes the diff to: `options.since` of the
    profile, else the first of DEFAULT_REFS that is a commit (`origin/HEAD` named as the branch it points to)."""
    if len(profile.sources) != 1 or PurePosixPath(profile.sources[0]["dest"]) != PurePosixPath("."):
        raise UsageError("a mutation run without targets is the diff to the main branch, which needs a profile with "
                         "one [[source]] at dest \".\"; run with --full, or name targets")
    repo = profile.sources[0]["repo"]
    configured = profile.options.get("since")
    if configured:
        if not _is_commit(repo, configured):
            raise UsageError("options.since: %s is not a commit in %s" % (configured, repo))
        return configured
    for ref in DEFAULT_REFS:
        if _is_commit(repo, ref):
            if ref == "origin/HEAD":
                named = subprocess.run(["git", "-C", str(repo), "rev-parse", "--abbrev-ref", ref], capture_output=True,
                                       check=False).stdout.decode(errors="replace").strip()
                return named if named and named != ref and _is_commit(repo, named) else ref
            return ref
    raise UsageError("a mutation run without targets is the diff to the main branch, and %s has none of %s; set "
                     "options.since of the kind, run with --since REF, or with --full to mutate everything"
                     % (repo, ", ".join(DEFAULT_REFS)))


def compute(profile, ref, secret=None, only=None):
    """Return {"ref", "base", "changes", "patch"} for a single-source profile.

    `only`: a set of paths the change set is limited to (`since_paths`), in every product, the patch included.

    A changed or new file that is `secret` (snapshot.Secret) is refused for every adapter; what else the patch
    carries is checked by `refuse_secret_in_patch` where the patch is sent (a tool with `needs_patch`).
    """
    if len(profile.sources) != 1 or PurePosixPath(profile.sources[0]["dest"]) != PurePosixPath("."):
        raise UsageError("--since needs a profile with one [[source]] at dest \".\"")
    source = profile.sources[0]
    repo = source["repo"]
    if not _is_commit(repo, ref):
        raise UsageError("--since: %s is not a commit in %s" % (ref, repo))
    fork = subprocess.run(["git", "-C", str(repo), "merge-base", ref, "HEAD"], capture_output=True, check=False)
    if fork.returncode != 0:
        # No common ancestor in the local history: a shallow clone, or unrelated histories. An empty diff here would
        # be a false "nothing to mutate", and the whole tree a false diff.
        raise UsageError("%s and HEAD have no common ancestor in %s (a shallow clone? `git fetch --unshallow`); "
                         "name another base with --since REF, or run with --full" % (ref, repo))
    base = fork.stdout.decode().strip()
    in_snapshot = set(n for n in list_files(repo) if not source_excluded(n, source))
    # --no-renames: a moved file's old path is part of the change too, so the base keeps the file there.
    tracked = [n for n in _git(repo, "diff", "--relative", "--no-renames", "--name-only", "-z", base).decode(
        errors="surrogateescape").split("\0") if n]
    untracked = [n for n in _git(repo, "ls-files", "-z", "--others", "--exclude-standard").decode(
        errors="surrogateescape").split("\0") if n]
    changed = sorted(n for n in tracked
                     if n in in_snapshot or not (repo / n).exists() and not source_excluded(n, source))
    new_files = sorted(n for n in untracked if n in in_snapshot)
    if only is not None:
        changed = [n for n in changed if n in only]
        new_files = [n for n in new_files if n in only]
    moved = _plain_moves(repo, base, [n for n in changed if not (repo / n).exists()], new_files)
    with _intent_to_add_index(repo, sorted(moved)) as env:
        return _compute(repo, ref, base, changed, new_files, moved, secret, env, source)


# A byte order mark of an encoding whose line break is not the byte `\n` alone.
WIDE_MARKS = ((b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"), (b"\xff\xfe", "utf-16-le"),
              (b"\xfe\xff", "utf-16-be"))


def line_count(data):
    """The lines of a whole new file (at least 1): as git numbers them (`text_lines`), or, for a file that starts with
    a UTF-16 or UTF-32 byte order mark, of its decoded text, so a final line break ends the last line instead of
    starting one more."""
    mark, encoding = next(((m, e) for m, e in WIDE_MARKS if data.startswith(m)), (None, None))
    if mark is not None:
        try:
            data = data[len(mark):].decode(encoding).encode("utf-8")
        except UnicodeDecodeError:
            pass
    return len(text_lines(data)) or 1  # text after the last line break is a line too


def _plain_moves(repo, base, gone, new_files):
    """{new path: (old path, identical)} of the files moved with plain `mv` (the old path gone, the new one
    untracked) that git takes for renames, found in a temporary index where the new files are intent-to-add; the
    repository's own index is never written. A new file git does not pair with a gone one stays a new file."""
    if not gone or not new_files:
        return {}
    with _intent_to_add_index(repo, new_files) as env:
        out = _git(repo, "diff", "--relative", "--find-renames", "--name-status", "-z", base, "--", *gone, *new_files,
                   env=env).decode(errors="surrogateescape").split("\0")
    pairs, index = {}, 0
    while index < len(out) and out[index]:
        status = out[index]
        if status.startswith(("R", "C")):
            old, new = out[index + 1], out[index + 2]
            if status.startswith("R") and old in gone and new in new_files:
                pairs[new] = (old, status == "R100")
            index += 3
        else:
            index += 2
    return pairs


class _intent_to_add_index:
    """A temporary copy of the repository's index with `names` added as intent-to-add; the environment that points
    git at it ({} when there is nothing to add). Removed on exit, and when making it fails."""

    def __init__(self, repo, names):
        self.repo, self.names, self.path = repo, names, None

    def __enter__(self):
        import shutil
        import tempfile
        if not self.names:
            return {}
        index = _git(self.repo, "rev-parse", "--git-path", "index").decode(errors="surrogateescape").strip()
        index = (self.repo / index) if not os.path.isabs(index) else index
        handle, self.path = tempfile.mkstemp(prefix="progon-index-")
        os.close(handle)
        try:
            if os.path.exists(index):
                shutil.copyfile(index, self.path)
            else:
                os.unlink(self.path)  # git makes an empty index there
            env = {"GIT_INDEX_FILE": self.path}
            for chunk in _chunks(self.names):
                _git(self.repo, "add", "--intent-to-add", "--", *chunk, env=env)
        except BaseException:
            self.__exit__()
            raise
        return env

    def __exit__(self, *exc):
        if self.path and os.path.exists(self.path):
            os.unlink(self.path)


def _compute(repo, ref, base, changed, new_files, moved, secret, env, source):
    checked = _refuse_links(repo, base, changed, new_files, secret, source)
    if secret is not None:
        _refuse_secret_files(repo, changed + new_files, secret)
    patch = b""
    changes = {}
    deletions = {}
    removed = {}
    renames = {}
    if changed:
        patch += _git(repo, "diff", "--relative", "--no-renames", "--binary", "--full-index", base, "--", *changed)
        # The lines git reports in the repository: a moved file counts only its edited lines.
        unified = _git(repo, "-c", "core.quotePath=false", "diff", "--relative", "--find-renames", "--unified=0",
                       "--no-color", "--no-ext-diff", base, "--", *changed, *sorted(moved), env=env)
        old_path = current = None
        hunked = set()  # the files git shows text hunks of, also hunks that only remove lines
        for raw in unified.split(b"\n"):
            if raw.startswith(b"--- "):
                old_path = header_path(raw[4:], b"a/")
            elif raw.startswith(b"+++ "):
                current = header_path(raw[4:], b"b/")
                if old_path and current and old_path != current:
                    renames[current] = old_path  # a moved file, also when its hunks only add lines
            elif current and raw.startswith(b"@@"):
                match = FULL_HUNK_RE.match(raw.decode("ascii", errors="replace"))
                if match:
                    hunked.add(current)
                    old_first = int(match.group(1))
                    old_count = int(match.group(2)) if match.group(2) is not None else 1
                    first = int(match.group(3))
                    count = int(match.group(4)) if match.group(4) is not None else 1
                    if count > 0:
                        changes.setdefault(current, []).append([first, first + count - 1])
                    else:
                        deletions.setdefault(current, []).append(first)
                    if old_count > 0 and old_path:
                        removed.setdefault(current, []).append([old_path, old_first, old_first + old_count - 1])
    if new_files:
        # From an index where they are intent-to-add, as git shows a tracked file: a link is its text (mode 120000),
        # also one to a directory, which `git diff --no-index` would go into.
        with _intent_to_add_index(repo, new_files) as added:
            for chunk in _chunks(new_files):
                patch += _git(repo, "diff", "--relative", "--no-renames", "--binary", "--full-index", base, "--",
                              *chunk, env=added)
    _same_links(repo, patch, checked)
    with links.Tree(repo) as tree:
        for name in new_files:
            if name in moved and (moved[name][1] or name in hunked):
                continue  # its edited lines came with its rename (none for a file moved as it was, or only removed)
            # A new file, or a moved one git shows no lines of (a file it takes for binary): the whole file, read
            # without following a link. A symlink's one line is its text: what it names is never read.
            if name in checked:
                lines = 1
            else:
                try:
                    fd = tree.open(PurePosixPath(name).parts)
                except links.Changed:
                    raise _changed(repo, name) from None
                with os.fdopen(fd, "rb") as handle:
                    lines = line_count(handle.read())
            changes[name] = [[1, lines]]
    for name in checked:
        if name in changes:
            changes[name] = [[1, 1]]  # a link is one line, its text, whatever characters the text holds
    renames.update((new, old) for new, (old, _) in moved.items())
    return {"ref": ref, "base": base, "changes": changes, "deletions": deletions, "removed": removed, "patch": patch,
            "changed": changed, "files": changed + new_files, "renames": renames}


def _changed(repo, name):
    return ProgonError("snapshot", "%s: %s changed while --since read it; run again" % (repo, name))


def _refuse_links(repo, base, changed, new_files, secret, source):
    """The snapshot's rule for links, on both sides of the change, before anything is selected or sent; returns
    {name: text} of the links of the change set's working side, each read once (snapshot.check_link).

    The run makes the base from the snapshot and the patch: the paths of the patch as the base has them, every
    other path as the working tree has it. Every link of that tree must stay inside it, by its text and through
    every link on the way as that tree has them, and must not name `secret`: by its name in the tree, the identity
    of a file at the base being unknown.
    """
    names = changed + new_files
    checked = {}
    with links.Tree(repo) as tree:
        for name in names:
            info = tree.lstat(PurePosixPath(name).parts)
            if info is not None and stat.S_ISLNK(info.st_mode):
                checked[name] = check_link(repo, name, secret, tree)
        patched = {tuple(PurePosixPath(n).parts): None for n in names}  # a new file is not at the base
        parents = set()
        listed = _git(repo, "ls-tree", "-z", base, "--", *changed).decode(errors="surrogateescape") if changed else ""
        for entry in listed.split("\0"):
            if not entry:
                continue
            meta, _, name = entry.partition("\t")
            mode, kind, oid = meta.split()
            parts = tuple(PurePosixPath(name).parts)
            if mode == "120000":
                patched[parts] = ("link", _git(repo, "cat-file", "blob", oid).decode(errors="surrogateescape"))
            elif kind == "tree":
                patched[parts] = links.DIRECTORY
            elif kind == "blob":
                patched[parts] = links.OTHER
            parents.update(parts[:depth] for depth in range(1, len(parts)))

        def lookup(parts):
            if patched.get(parts) is not None:
                return patched[parts]
            if parts in parents:
                # the base has files below it: reverting the patch makes it a directory again, also where the
                # working tree has a new file or link of that name
                return links.DIRECTORY
            if parts in patched:
                return None
            if source_excluded("/".join(parts), source):
                return None  # not in the snapshot
            info = tree.lstat(parts)
            if info is None:
                return None
            if stat.S_ISLNK(info.st_mode):
                try:
                    return ("link", tree.readlink(parts))
                except links.Changed:
                    raise _changed(repo, "/".join(parts)) from None
            return links.DIRECTORY if stat.S_ISDIR(info.st_mode) else links.OTHER

        at_base = [("/".join(p), k[1]) for p, k in sorted(patched.items()) if isinstance(k, tuple)]
        for name in list_files(repo):
            parts = tuple(PurePosixPath(name).parts)
            if parts not in patched and not source_excluded(name, source):
                kind = lookup(parts)
                if isinstance(kind, tuple):
                    at_base.append((name, kind[1]))
        secret_name = _secret_name(repo, secret)
        for name, text in at_base:
            resolved = links.resolve(name, text, lookup) if links.text_inside(name, text) else None
            if resolved is None:
                raise ProgonError("config", "%s: the symlink %s -> %s at the base %s of --since points outside the "
                                  "source tree, which the run does not have; make it relative and inside the tree"
                                  % (repo, name, text, base[:12]))
            if secret_name is not None and resolved == secret_name:
                secret.refuse("is what the symlink %s -> %s at the base %s of --since names (the run makes the base "
                              "from the patch)" % (name, text, base[:12]))
    return checked


def _secret_name(repo, secret):
    """The parts of `secret`'s path inside the source tree `repo`, or None."""
    if secret is None:
        return None
    real, root = Path(os.path.realpath(secret.path)), Path(os.path.realpath(repo))
    return tuple(real.relative_to(root).parts) if real.is_relative_to(root) else None


def _same_links(repo, patch, checked):
    """Every link the patch makes on its working side is one `_refuse_links` read, with the same text: the blob the
    patch names for it (its `index` line, --full-index) is the blob of that text, byte for byte. What was checked is
    what is sent, whatever changed in the tree since."""
    for name, blob in _patch_links(patch).items():
        if name not in checked or blob != _blob_id(repo, checked[name]):
            raise _changed(repo, name)


def _blob_id(repo, text):
    result = subprocess.run(["git", "-C", str(repo), "hash-object", "--stdin"], input=os.fsencode(text),
                            capture_output=True, check=False)
    if result.returncode != 0:
        raise ProgonError("snapshot", "%s: git hash-object failed: %s" % (
            repo, result.stderr.decode(errors="replace").strip()[-200:]))
    return result.stdout.decode().strip()


def _patch_links(patch):
    """{path: blob id} of the links a `git diff --full-index` patch has on its new side (mode 120000)."""
    found = {}
    for block in patch.split(b"\ndiff --git "):
        lines = block.split(b"\n")
        mode = next((l.rsplit(b" ", 1)[-1] for l in lines if l.startswith((b"new file mode ", b"new mode "))), None)
        index = next((l for l in lines if l.startswith(b"index ")), b"")
        if mode is None and index.count(b" ") == 2:
            mode = index.rsplit(b" ", 1)[-1]  # the mode both sides share
        if mode != b"120000":
            continue
        name = next((header_path(l[4:], b"b/") for l in lines if l.startswith(b"+++ ")), None)
        if not name or b".." not in index:
            # a link whose block names no new side (a mode alone changed): no text to compare, so not sent
            raise ProgonError("snapshot", "--since: a link of the patch cannot be told from its block: %s"
                              % lines[0][:200].decode(errors="replace"))
        found[name] = index.split(b" ")[1].split(b"..")[1].decode("ascii", errors="replace")
    return found


def _refuse_secret_files(repo, names, secret):
    """Refuse when a file of the change set is `secret` now (its identity)."""
    secret.refresh()
    for name in names:
        try:
            info = os.lstat(repo / name)
        except OSError:
            continue  # deleted: only its base side is in the patch
        if stat.S_ISREG(info.st_mode) and secret.matches(info):
            secret.refuse("is the changed file %s of %s (--since sends its patch)" % (name, repo))
        if stat.S_ISLNK(info.st_mode):
            check_link(repo, name, secret)  # the snapshot's own rule: inside the tree, not at the secret


def sends_patch(selection):
    """Whether the run sends the `--since` patch: a tool that needs it, and no line selection (whose synthetic
    patch is made from the checked snapshot instead, `lines_base`)."""
    return bool((selection.get("since") or {}).get("needs_patch")) and not selection.get("lines")


def refuse_secret_in_patch(profile, since, secret):
    """Refuse a `--since` patch that would carry `secret` (snapshot.Secret); called when the patch is sent.

    The patch has the working-tree side of every changed and new file, and the base side of every changed one (all
    of a deleted file). The base is a commit, so its blobs cannot change: one with the secret's content is refused.
    The working-tree files were checked before git read them (`compute`) and are checked again now, after it.
    """
    if secret is None:
        return
    repo = profile.sources[0]["repo"]
    _refuse_secret_files(repo, since["files"], secret)
    changed = since["changed"]
    if not changed:
        return
    blob = secret.blob(repo)
    if blob is None:
        secret.refuse("cannot be checked against the base of --since in %s (--since sends its patch)" % repo)
    listing = _git(repo, "ls-tree", "-r", "-z", since["base"], "--", *changed).decode(errors="surrogateescape")
    for entry in listing.split("\0"):
        info, _, name = entry.partition("\t")
        if info.split(" ")[-1:] == [blob]:
            secret.refuse("has its content in %s at the base of --since in %s (--since sends its patch, with the "
                          "base side of a changed or deleted file)" % (name, repo),
                          "move it out of the tree and change its credentials, or run without --since")


# A line selection (`selection["lines"]`, {snapshot-relative file: [[first, last], ...]}): a tool that only filters
# by `git diff` (gomutants `--changed-since`) is aimed at those lines by a synthetic base that differs from the
# snapshot on exactly them. The runner builds it with the same two stages; LINES_FILE holds the lines the tool
# must be told, and the stage `since-repo` checks that the diff says exactly that.
LINES_FILE = "since-lines.tsv"
LINES_DRIVER = "progon-lines"
# Each line is prefixed with its number before git compares the files, so every line is unique and a line is matched
# only with the line of the same number: an unchanged line equal to a selected one nearby can no longer be aligned
# with it, which moves the reported lines. Both sides have the same number of lines, so the numbers of the reported
# lines are those of the files.
LINES_TEXTCONV = "awk '{ printf \"%d:%s\\n\", NR, $0 }'"
CONTEXT = 3  # lines of context in the synthetic patch, as git writes them


def base_line(number, line):
    """The base's version of selected line `number` (bytes with its line break): any other text, same line break."""
    ending = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
    text = b"// progon: line %d of the base of the line selection" % number
    return text + (b" " if text + ending == line else b"") + ending


def lines_base(src, lines):
    """(patch, lines file) of a line selection over the snapshot in `src`.

    The patch goes from the synthetic base to the snapshot (the stage `since` reverts it, like the patch of
    `--since`); every selected line is replaced in the base by `base_line`. The lines file is `path<TAB>first<TAB>
    last` per range, sorted, as the stage `since-repo` reads the diff back.
    """
    from .targets import merge_ranges
    patch = []
    table = []
    for path in sorted(lines):
        ranges = merge_ranges(lines[path])
        with open(src / path, "rb") as handle:
            current = text_lines(handle.read())
        selected = {n for first, last in ranges for n in range(first, last + 1)}
        name = path.encode("utf-8", "surrogateescape")
        patch.append(b"diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n" % (name, name, name, name))
        for first, last in _hunks(ranges, len(current)):
            patch.append(b"@@ -%d,%d +%d,%d @@\n" % (first, last - first + 1, first, last - first + 1))
            for number in range(first, last + 1):
                line = current[number - 1]
                if number in selected:
                    patch += [b"-" + _ended(base_line(number, line)), b"+" + _ended(line)]
                else:
                    patch.append(b" " + _ended(line))
        table += [b"%s\t%d\t%d\n" % (name, first, last) for first, last in ranges]
    return b"".join(patch), b"".join(table)


def _hunks(ranges, count):
    """The line spans of the hunks of a patch that changes `ranges`: each with CONTEXT lines around, joined where
    they touch."""
    hunks = []
    for first, last in ranges:
        first, last = max(1, first - CONTEXT), min(count, last + CONTEXT)
        if hunks and first <= hunks[-1][1] + 1:
            hunks[-1][1] = last
        else:
            hunks.append([first, last])
    return hunks


def _ended(line):
    return line if line.endswith(b"\n") else line + b"\n\\ No newline at end of file\n"


def _captured(name, command):
    """`name` set to what `command` prints, through a file: a value from $(...) would keep the runner from acting on a
    stop until the command ends (script.py, run_step)."""
    return ('%s > "$W/%s" 2>> "$P/$PROGON_STAGE.log" || stage_fail 1; %s=$(cat "$W/%s")'
            % (command, name, name, name))


def lines_repo_lines(repo_dir, lines_path):
    """The end of stage `since-repo` for a line selection: the numbering diff driver, then the check that the diff a
    tool asks git for (gomutants: `git diff --unified=0 --no-color --no-ext-diff --merge-base BASE_TAG`) reports
    exactly the selected lines. A difference fails the stage: a file `prepare` rewrote is also in the diff."""
    git = "progon_run git -C %s" % q(repo_dir)
    log = '>> "$P/$PROGON_STAGE.log" 2>&1'
    awk = (r'/^\+\+\+ / { p = substr($0, 5); sub(/\t.*/, "", p); if (p == "/dev/null") p = ""; '
           r'else if (p ~ /^b\//) p = substr(p, 3); next } '
           r'/^@@/ && p != "" { n = split($3, r, ","); s = substr(r[1], 2) + 0; c = (n > 1) ? r[2] + 0 : 1; '
           r'if (c > 0) printf "%s\t%d\t%d\n", p, s, s + c - 1 }')
    merge = (r'{ if ($1 == p && $2 == l + 1) { l = $3; next } if (p != "") printf "%s\t%d\t%d\n", p, f, l; '
             r'p = $1; f = $2; l = $3 } END { if (p != "") printf "%s\t%d\t%d\n", p, f, l }')
    return [
        _captured("progon_since_info", "%s rev-parse --absolute-git-dir" % git),
        'progon_since_info="$progon_since_info/info"',
        'mkdir -p "$progon_since_info" && printf \'*.go diff=%s\\n\' > "$progon_since_info/attributes" || stage_fail 1'
        % LINES_DRIVER,
        "%s config diff.%s.textconv %s %s && %s config core.quotePath false %s || stage_fail 1"
        % (git, LINES_DRIVER, q(LINES_TEXTCONV), log, git, log),
        '%s diff --unified=0 --no-color --no-ext-diff --merge-base %s > "$W/since-lines.diff" 2>> "$P/$PROGON_STAGE.log"'
        " || stage_fail 1" % (git, BASE_TAG),
        "awk %s \"$W/since-lines.diff\" | LC_ALL=C sort -t \"$(printf '\\t')\" -k1,1 -k2,2n "
        "| awk -F'\\t' %s > \"$W/since-lines.got\" || stage_fail 1" % (q(awk), q(merge)),
        "LC_ALL=C sort -t \"$(printf '\\t')\" -k1,1 -k2,2n %s > \"$W/since-lines.want\" || stage_fail 1" % q(lines_path),
        'if [ "$(cat "$W/since-lines.want")" != "$(cat "$W/since-lines.got")" ]; then',
        "  { printf 'the diff of the line selection differs from the selected lines (a file prepare rewrote?)\\n';"
        " printf 'selected:\\n'; head -n 20 \"$W/since-lines.want\"; printf 'git diff says:\\n';"
        ' head -n 20 "$W/since-lines.got"; } %s' % log,
        "  stage_fail 1",
        "fi",
    ]


# `git merge-index` runs this for each path that both the change and `prepare` touched: the base keeps its own
# version of the path (stage 2), or goes without the path when the change added it. Arguments: the blobs of
# stages 1-3 (empty when absent), the path, the modes of stages 1-3.
KEEP_BASE = """#!/bin/sh
if [ -n "$2" ]; then exec git update-index --cacheinfo "$6" "$2" "$4"; fi
exec git update-index --force-remove -- "$4"
"""


def stage_lines(repo_dir, patch_path):
    """Stage `since`, run before `preparation`: the trees of the change and of its base, from the snapshot as it came.

    The patch was made from these very files, so it reverts cleanly here; after `prepare` has rewritten some of
    them it may not. Any git failure fails the stage with git's own message as the last line of since.log.
    """
    git = "progon_run git -C %s" % q(repo_dir)
    log = '>> "$P/$PROGON_STAGE.log" 2>&1'
    return [
        "stage_begin since",
        "if ! command -v git >/dev/null 2>&1; then printf 'git is needed for --since\\n' %s; stage_fail 1; fi" % log,
        "%s init -q %s || stage_fail 1" % (git, log),
        "%s config user.name progon %s && %s config user.email progon@localhost %s && "
        "%s config commit.gpgsign false %s || stage_fail 1" % (git, log, git, log, git, log),
        "%s add -A %s || stage_fail 1" % (git, log),
        _captured("progon_since_change", "%s write-tree" % git),
        "if [ -s %s ]; then %s apply -R --cached --whitespace=nowarn %s %s || stage_fail 1; fi"
        % (q(patch_path), git, q(patch_path), log),
        _captured("progon_since_base", "%s write-tree" % git),
        "stage_ok",
    ]


def repo_lines(repo_dir, lines_path=None):
    """Stage `since-repo`, run after `preparation`: the git repository the tool asks for the change.

    HEAD is the tree as `prepare` left it (the working tree, so git sees no uncommitted edit). The tag BASE_TAG is
    the base of the change with what `prepare` did to every other path: a three-way read-tree of (change, base,
    prepared) takes the prepared version of a path the change left alone and the base version of a path only the
    change touched; a path both touched keeps the base version (KEEP_BASE). So the diff since the tag is the
    change's own paths, and a file `prepare` rewrites (a package reference, generated code, build output) is not
    part of it unless the change touched it too. The commit of the change is a child of the base, so files the
    change adds are tracked: untracked ones are invisible to a tool asking git for the diff since the tag.

    `lines_path`: the LINES_FILE of a line selection, checked against the diff (`lines_repo_lines`).
    """
    git = "progon_run git -C %s" % q(repo_dir)
    log = '>> "$P/$PROGON_STAGE.log" 2>&1'
    index = 'GIT_INDEX_FILE="$W/since.index"'
    indexed = "progon_run env %s git -C %s" % (index, q(repo_dir))  # env runs git; progon_run runs env
    return [
        "stage_begin since-repo",
        "%s add -A %s || stage_fail 1" % (git, log),
        _captured("progon_since_prepared", "%s write-tree" % git),
        "cat > \"$W/since-keep-base\" <<'PROGON_KEEP_BASE_EOF'",
        KEEP_BASE.rstrip("\n"),
        "PROGON_KEEP_BASE_EOF",
        'chmod 755 "$W/since-keep-base" && rm -f "$W/since.index" || stage_fail 1',
        '%s read-tree -i -m --aggressive "$progon_since_change" "$progon_since_base" "$progon_since_prepared" %s'
        " || stage_fail 1" % (indexed, log),
        '%s merge-index -o "$W/since-keep-base" -a %s || stage_fail 1' % (indexed, log),
        _captured("progon_since_tree", "%s write-tree" % indexed),
        _captured("progon_since_commit", "%s commit-tree \"$progon_since_tree\" -m 'progon: base of the change'" % git),
        '%s tag -f %s "$progon_since_commit" %s || stage_fail 1' % (git, BASE_TAG, log),
        _captured("progon_since_head", "%s commit-tree \"$progon_since_prepared\" -p \"$progon_since_commit\" "
                                       "-m 'progon: the change'" % git),
        '%s reset -q "$progon_since_head" %s || stage_fail 1' % (git, log),
    ] + (lines_repo_lines(repo_dir, lines_path) if lines_path else []) + [
        "stage_ok",
    ]

