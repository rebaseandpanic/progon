"""Shared NuGet package cache (`<root>/cache/nuget`).

Before a run, completed packages are copied into the grant's private
`<workdir>/nuget` (the runner sees `NUGET_PACKAGES=/work/nuget`); at release, packages
the run completed are published back. The shared cache is never mounted into a
container. A package version is "completed" when its directory holds exactly one
`.nupkg` whose sha512 matches the `.nupkg.sha512` file, plus `.nupkg.metadata`.
"""

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .errors import ProgonError

PACKAGE_LIMIT = 512 * 1024 * 1024
ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]*")
VERSION_PATTERN = re.compile(r"[a-z0-9][a-z0-9.+_-]*")
FORBIDDEN_NAMES = {"nuget.config", "credentials", "credentials.json"}


def shared_cache(root):
    return Path(root) / "cache" / "nuget"


def private_cache(workdir):
    return Path(workdir) / "nuget"


def prepare(root, workdir):
    """Copy completed shared packages into the private cache; returns the count copied."""
    private = private_cache(workdir)
    _owned_directory(private)
    return _transfer(root, shared_cache(root), private, publish=False)


def publish(root, workdir):
    """Copy completed private packages into the shared cache; returns the count copied."""
    private = private_cache(workdir)
    if not private.exists():
        return 0
    return _transfer(root, private, shared_cache(root), publish=True)


def _transfer(root, source, target, publish):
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
                _copy_package(cache_root, version, destination, publish)
                copied += 1
    return copied


def _copy_package(cache_root, version, destination, publish):
    stage = Path(tempfile.mkdtemp(prefix=".nuget-stage-", dir=cache_root))
    try:
        staged = stage / "package"
        shutil.copytree(version, staged, symlinks=True)
        if publish:
            nupkg = next(staged.glob("*.nupkg"))
            content_hash = (staged / (nupkg.name + ".sha512")).read_text().strip()
            (staged / ".nupkg.metadata").write_text(json.dumps({"version": 2, "contentHash": content_hash}))
        os.replace(staged, destination)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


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
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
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
