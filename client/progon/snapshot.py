"""Source snapshot: the `--src` tree of a run, built from one or more git working trees.

Each declared repository contributes its tracked files plus untracked files
that are not ignored (`git ls-files -co --exclude-standard`). Files are copied
with their modes; deleted-but-tracked files are skipped. Each repository's HEAD
and dirty state are recorded for the run metadata.
"""

import fnmatch
import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from .errors import ProgonError

# Never shipped, whatever the repository tracks.
ALWAYS_EXCLUDED_PARTS = {".git", ".owner", ".mcp.json", ".netrc"}


def _git(repo, *args):
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False)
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


def snapshot_files(sources):
    """{snapshot-relative path: local path} of the regular files a snapshot of `sources` takes, without copying.

    The same selection as `build_snapshot`; symlinks are left out here (the snapshot refuses them).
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


def excluded_files(sources):
    """The snapshot-relative names the profile's `exclude` keeps out of a snapshot of `sources`."""
    hidden = set()
    for source in sources:
        prefix = "" if source["dest"] == "." else source["dest"].rstrip("/") + "/"
        hidden.update(prefix + name for name in list_files(Path(source["repo"])) if excluded(name, source["exclude"]))
    return hidden


HISTORY_BUNDLE = "history.bundle"


def history_bundle(repo, target):
    """Write the commit history of HEAD of `repo` as a git bundle into `target` (the snapshot has no .git)."""
    _git(repo, "bundle", "create", str(target), "HEAD")


def build_snapshot(sources, target, max_mib):
    """Copy every source into `target`. Returns metadata: per-repo state, file count and bytes."""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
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
            if os.path.islink(src):
                raise ProgonError("snapshot", "%s: symlinks are not supported by the runner: %s" % (repo, name))
            if not src.is_file():
                continue  # e.g. a submodule directory entry
            total_bytes += info.st_size
            if total_bytes > limit:
                raise ProgonError("snapshot", "snapshot exceeds snapshot.max_mib=%d (at %s/%s)" % (max_mib, repo, name))
            dst = dest_root / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)
            os.chmod(dst, info.st_mode & 0o777)
            count += 1
        total_files += count
        repos.append({"path": str(repo), "dest": source["dest"], "head": state["head"], "dirty": state["dirty"],
                      "files": count})
    return {"repositories": repos, "files": total_files, "bytes": total_bytes}
