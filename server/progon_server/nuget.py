"""Shared NuGet package cache (`<root>/cache/nuget`), filled by the operator only.

Before a run, completed packages are copied into the grant's private
`<workdir>/nuget` (the runner sees `NUGET_PACKAGES=/work/nuget`). Nothing flows back:
the private cache is written by the run, and a package's `.nupkg.sha512` there is the
run's own word, so a package from it could hand any content to every later grant. The
private cache goes with the workdir at release. The shared cache is never mounted into a
container. A package version is "completed" when its directory holds exactly one
`.nupkg` whose sha512 matches the `.nupkg.sha512` file, plus `.nupkg.metadata`.

Servers up to 0.5.7 copied a run's packages into the shared cache, so a cache they used may hold a
planted package. The shared cache is read only once it holds `.progon-cache-version` with `1`, which the
server never writes: the operator writes it after emptying the cache, or refilling it from trusted feeds.
"""

import base64
import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from . import store
from .errors import ProgonError

PACKAGE_LIMIT = 512 * 1024 * 1024
ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]*")
VERSION_PATTERN = re.compile(r"[a-z0-9][a-z0-9.+_-]*")
FORBIDDEN_NAMES = {"nuget.config", "credentials", "credentials.json"}
TRUST_MARK = ".progon-cache-version"
TRUST_VERSION = "1"


def shared_cache(root):
    return Path(root) / "cache" / "nuget"


def private_cache(workdir):
    return Path(workdir) / "nuget"


def prepare(root, workdir):
    """Copy completed shared packages into the private cache; returns the count copied, or None when the shared
    cache carries no trust mark of the operator (nothing is copied then)."""
    private = private_cache(workdir)
    _owned_directory(private)
    if not trusted(root):
        return None
    return _transfer(root, shared_cache(root), private)


def trusted(root):
    """Whether the operator marked the shared cache as filled from trusted feeds only (TRUST_MARK)."""
    mark = shared_cache(root) / TRUST_MARK
    try:
        info = mark.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return False
        return mark.read_text().strip() == TRUST_VERSION
    except (OSError, UnicodeDecodeError):
        return False


def _transfer(root, source, target):
    cache_root = Path(root) / "cache"
    _owned_directory(cache_root)
    _owned_directory(shared_cache(root))
    copied = 0
    with _cache_lock(cache_root):
        for package in sorted(source.iterdir()):
            if not ID_PATTERN.fullmatch(package.name):
                continue
            if package.is_symlink() or not package.is_dir():
                continue
            for version in sorted(package.iterdir()):
                if not VERSION_PATTERN.fullmatch(version.name):
                    continue
                if not _safe_tree(version) or not _completed(version):
                    continue
                destination = target / package.name / version.name
                if destination.exists():
                    continue
                _owned_directory(destination.parent)
                _copy_package(cache_root, version, destination)
                copied += 1
    return copied


def _copy_package(cache_root, version, destination):
    stage = Path(tempfile.mkdtemp(prefix=".nuget-stage-", dir=cache_root))
    try:
        stage.chmod(0o700)
        staged = stage / "package"
        _copy_private_tree(version, staged)
        os.replace(staged, destination)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _copy_private_tree(source, destination):
    store.make_private_dir(destination)
    with os.scandir(source) as entries:
        for entry in entries:
            target = destination / entry.name
            if entry.is_dir(follow_symlinks=False):
                _copy_private_tree(entry.path, target)
            else:
                shutil.copy2(entry.path, target, follow_symlinks=False)


def _safe_tree(directory):
    """Only owned regular files and directories, no links, no credentials."""
    uid = os.getuid()
    for path in [directory, *directory.rglob("*")]:
        info = path.lstat()
        if info.st_uid != uid or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return False
        if path.name.lower() in FORBIDDEN_NAMES:
            return False
    return True


def _completed(version):
    if not (version / ".nupkg.metadata").is_file():
        return False
    packages = list(version.glob("*.nupkg"))
    if len(packages) != 1:
        return False
    nupkg = packages[0]
    checksum = version / (nupkg.name + ".sha512")
    if not checksum.is_file() or nupkg.stat().st_size > PACKAGE_LIMIT:
        return False
    digest = hashlib.sha512()
    with open(nupkg, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return base64.b64encode(digest.digest()).decode() == checksum.read_text().strip()


def _owned_directory(path):
    store.make_private_dirs(path)
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProgonError("unsafe_path", "NuGet cache directory is not an owned directory", {"path": str(path)})


@contextlib.contextmanager
def _cache_lock(cache_root):
    fd = os.open(cache_root / "nuget.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
