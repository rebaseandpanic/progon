"""The tar.gz archives of the protocol: the snapshot sent by `upload`, the results received from `results`.

Member names are relative: the snapshot's to the run's `repo/`, the results' to its `results/`.
"""

import os
import shutil
import tarfile
from pathlib import Path, PurePosixPath


class ArchiveError(Exception):
    pass


def pack(src, output):
    """Write the tree `src` (directories, regular files and symlinks inside it) as tar.gz to the binary file
    `output`."""
    src = Path(src)
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for directory, dirs, files in os.walk(src):
            dirs.sort()
            base = Path(directory)
            for name in dirs + sorted(files):
                path = base / name
                relative = path.relative_to(src).as_posix()
                if path.is_symlink():
                    # a link inside the tree (the snapshot keeps the tree's own); the server makes it again
                    from .snapshot import link_inside
                    if not link_inside(relative, os.readlink(path)):
                        raise ArchiveError("%s: a symlink can only point inside the tree" % relative)
                elif not (path.is_dir() or path.is_file()):
                    raise ArchiveError("%s: only directories, regular files and inner symlinks can be sent" % relative)
                info = tar.gettarinfo(str(path), arcname=relative)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if info.isfile():
                    with open(path, "rb") as handle:
                        tar.addfile(info, handle)
                else:
                    tar.addfile(info)


def _member_path(name):
    path = PurePosixPath(name)
    parts = [p for p in path.parts if p not in ("", ".")]
    if path.is_absolute() or ".." in parts:
        raise ArchiveError("unsafe member name %r" % name)
    return parts


def unpack(archive, dest):
    """Extract a tar.gz (binary file) into `dest`: regular files and directories only, nothing outside it.

    Files are written readable by the user only; links, devices and names with
    `..` or a leading `/` are refused before anything of that member is written.
    Returns the number of files.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    count = 0
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for member in tar:
                parts = _member_path(member.name)
                if not parts:
                    continue
                target = dest.joinpath(*parts)
                for parent in [dest.joinpath(*parts[:i]) for i in range(1, len(parts))]:
                    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                        raise ArchiveError("member %r is below a non-directory" % member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, 0o700)
                elif member.isfile():
                    if target.is_symlink() or target.is_dir():
                        raise ArchiveError("member %r would replace a link or directory" % member.name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = tar.extractfile(member)
                    with open(target, "wb") as handle:
                        shutil.copyfileobj(source, handle)
                    os.chmod(target, 0o600)
                    count += 1
                else:
                    raise ArchiveError("member %r is not a regular file or directory" % member.name)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise ArchiveError("cannot extract the archive: %s" % exc) from None
    return count
