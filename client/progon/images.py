"""The folders of project images: `.progon/images/<name>/` next to the profile (`image_build`).

A folder is taken from beside the profile file, whatever `root`, `[[source]]`, `dest` and `exclude` say, and must lie
in a git working tree. Its files are chosen as a snapshot chooses a source's (`snapshot.list_files`): tracked files
(ignored ones included) and untracked files that are not ignored; never the ones a snapshot never takes
(`snapshot.ALWAYS_EXCLUDED_PARTS`), and never the configured netrc, by its identity. A folder holds only regular files
and directories: a link, a device or fifo, or a file with the setuid or setgid bit is refused with its rule and path,
as are the limits of the content of all the folders of an image together (`check_total`) and a folder without a
`Dockerfile` at its top. An empty directory is not sent; a directory that holds a file is, with its mode.

Each file is read once, from a descriptor opened without following a link: its bytes go into the folder's archive
and into its `tree` from that one read, so the working tree is never read again and every use of a `Folder` (a check,
a run in front or in the background, the parts of a group) sees the same content. The archive is a gzip tar with
every time 0 and every owner 0 and nameless, its members sorted by path: the same files, names and modes make the
same bytes. The canonical `tree` is the one of protocol §5 "Image folders".

`describe` takes the folder of a kind's `image_build` and every folder its Dockerfiles name as `progon.local/<name>`,
each read once however many name it, and refuses before any VM is asked what the server would refuse of the
description: a Dockerfile its parser refuses (`dockerfile`, the client's copy of the server's), a neighbour that is
not there, a chain that reaches a folder again or is deeper than CHAIN_DEPTH folders, the content limits of all the
folders together. `write` puts the fixed folders into a run's or a group's directory once, for every use after.
Every refusal is a configuration error (exit 64) that names the code, the rule, the place and the hint.
"""

import gzip
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from . import dockerfile, links
from .errors import ProgonError
from .snapshot import _inside_work_tree, excluded, list_files

DIRECTORY = "images"  # next to the profile: `.progon/images/`
DOCKERFILE = "Dockerfile"
TREE_PREFIX = "sha256:"
# What the folders of one image may hold together (protocol §5 "Image folders"): bytes sent, bytes of the files
# unpacked, entries (files and directories)
TRANSFER_LIMIT = 128 * 1024 * 1024
UNPACKED_LIMIT = 512 * 1024 * 1024
ENTRY_LIMIT = 10000
CHUNK = 1024 * 1024
SPOOL_BYTES = 8 * 1024 * 1024  # a file larger than this is held in a temporary file between its read and the archive
DEFAULT_DIRECTORY_MODE = 0o755
DOCKERFILE_LIMIT = 1024 * 1024
CHAIN_DEPTH = 8  # folders of one chain, the final one included
FOLDERS_LIMIT = 64  # folders of one image
CODE = "image_build_invalid"
HINT = "the rules of an image folder: \"Building the runner image\" in `progon help profiles`"
STORE = "images"  # the folders of a run or a group, in its directory
STORE_FILE = "images.json"


class Folder:
    """One folder, fixed: `name`, `path` (where it was read), `tree`, `archive` (the gzip tar, bytes), `bytes` (of the
    archive), `entries` (files and directories sent), `unpacked` (bytes of its files) and `files` {path: mode}."""

    def __init__(self, name, path, tree, archive, entries, unpacked, files, dockerfile_text=None):
        self.name = name
        self.dockerfile = dockerfile_text  # the text of its Dockerfile, from the one read
        self.path = path
        self.tree = tree
        self.archive = archive
        self.bytes = len(archive)
        self.entries = entries
        self.unpacked = unpacked
        self.files = files


def directory_of(profile_file):
    """`.progon/images/` of the profile file `profile_file`: beside it, also for a profile given with `--profile`."""
    return Path(profile_file).resolve().parent / DIRECTORY


def refused(name, rule, path, message):
    """A refusal of the description: the folder, the place, the message, the code and rule, the hint."""
    return ProgonError("config", "image folder %s: %s: %s (%s, rule %s); %s" % (name, path, message, CODE, rule, HINT))


def tree_of(files, directories):
    """The canonical tree of `files` {path: (mode, hex sha256)} and `directories` {path: mode} (protocol §5): a
    directory counts only when a file lies below it, with 0755 when it has no mode of its own."""
    holding = set()
    for path in files:
        parent = PurePosixPath(path).parent
        while str(parent) != ".":
            holding.add(str(parent))
            parent = parent.parent
    records = [(path.encode("utf-8", "surrogateescape"), "%s\0%04o\0%s\0" % (path, mode & 0o777, digest))
               for path, (mode, digest) in files.items()]
    records += [((path + "/").encode("utf-8", "surrogateescape"),
                 "%s/\0%04o\0" % (path, directories.get(path, DEFAULT_DIRECTORY_MODE) & 0o777)) for path in holding]
    sha = hashlib.sha256()
    for _, record in sorted(records):
        sha.update(record.encode("utf-8", "surrogateescape"))
    return TREE_PREFIX + sha.hexdigest()


def collect(profile_file, name, secret=None):
    """Read the folder `name` of the profile file's `.progon/images/` once and fix it as a Folder. `secret`: the
    snapshot.Secret of the configured netrc, or None. Refusals are configuration errors, exit 64."""
    top = directory_of(profile_file) / name
    for path in (top.parent, top):
        if path.is_symlink():
            raise refused(name, "link", str(path), "the folder is reached through a symlink")
    if not top.is_dir():
        raise refused(name, "folder_missing", str(top), "there is no such folder next to the profile")
    if not _inside_work_tree(top):
        raise refused(name, "not_in_git", str(top), "the folder is not inside a git working tree")
    if secret is not None:
        secret.refresh()
    chosen = [entry for entry in list_files(top) if not excluded(entry, [])]
    files, directories, unpacked, text = {}, {}, 0, None
    with links.Tree(top) as tree, _Archive() as archive:
        for entry in chosen:
            parts = PurePosixPath(entry).parts
            info = tree.lstat(parts)
            if info is None or stat.S_ISDIR(info.st_mode):
                continue  # tracked but deleted, below a link, or a submodule: no file of the folder
            if stat.S_ISLNK(info.st_mode):
                raise refused(name, "link", entry, "a folder holds no symlink")
            if not stat.S_ISREG(info.st_mode):
                raise refused(name, "device", entry, "a folder holds only regular files and directories")
            if info.st_mode & 0o6000:
                raise refused(name, "setuid_setgid_mode", entry, "a file of a folder has no setuid or setgid bit")
            for depth in range(1, len(parts)):
                directory = "/".join(parts[:depth])
                if directory not in directories:
                    fd = tree.directory(parts[:depth])
                    if fd is None:
                        raise _changed(name, entry)
                    directories[directory] = os.fstat(fd).st_mode & 0o777
                    archive.directory(directory, directories[directory])
            try:
                fd = tree.open(parts)
            except links.Changed:
                raise _changed(name, entry) from None
            mode, digest, size, data = archive.file(entry, fd, secret, name, UNPACKED_LIMIT - unpacked,
                                                    keep=entry == DOCKERFILE)
            if data is not None:
                text = _dockerfile_text(name, data)
            unpacked += size
            files[entry] = (mode, digest)
            if len(files) + len(directories) > ENTRY_LIMIT:
                raise refused(name, "member_count_limit", entry, "the folders have more than %d entries" % ENTRY_LIMIT)
        data = archive.close()
    if DOCKERFILE not in files:
        raise refused(name, "dockerfile_missing", DOCKERFILE, "the folder has no Dockerfile at its top")
    if len(data) > TRANSFER_LIMIT:
        raise refused(name, "transfer_limit", str(top), "the folders are larger than %d bytes to send" % TRANSFER_LIMIT)
    return Folder(name, top, tree_of(files, directories), data, len(files) + len(directories), unpacked,
                  {path: mode for path, (mode, _) in files.items()}, text)


def _dockerfile_text(name, data):
    """The Dockerfile's text as the server reads it: at most DOCKERFILE_LIMIT bytes of UTF-8."""
    if len(data) > DOCKERFILE_LIMIT:
        raise refused(name, "dockerfile_too_large", DOCKERFILE, "the Dockerfile is larger than %d bytes"
                      % DOCKERFILE_LIMIT)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise refused(name, "dockerfile_syntax", DOCKERFILE, "the Dockerfile is not UTF-8") from None


def _changed(name, path):
    return ProgonError("snapshot", "image folder %s: %s changed while it was read; run again" % (name, path))


def _distinct_content(folders):
    seen = set()
    for folder in folders:
        if folder.tree not in seen:
            seen.add(folder.tree)
            yield folder


def check_total(folders):
    """Refuse the folders of one image when together they pass a limit of the content: the rule and the
    folder at which the sum passes it."""
    sent = unpacked = entries = 0
    for folder in _distinct_content(folders):
        sent += folder.bytes
        unpacked += folder.unpacked
        entries += folder.entries
        for rule, total, limit, what in (("transfer_limit", sent, TRANSFER_LIMIT, "bytes to send"),
                                         ("unpacked_limit", unpacked, UNPACKED_LIMIT, "bytes"),
                                         ("member_count_limit", entries, ENTRY_LIMIT, "entries")):
            if total > limit:
                raise refused(folder.name, rule, str(folder.path), "the folders of the image together have more "
                                                                   "than %d %s" % (limit, what))


class Description:
    """The folders of one image, fixed: `final` (the kind's `image_build`), `folders` {name: Folder} in the order
    they are reached (the final one first), `graphs` {name: dockerfile.Graph}, `timeout_seconds`."""

    def __init__(self, final, folders, graphs, timeout_seconds):
        self.final, self.folders, self.graphs, self.timeout_seconds = final, folders, graphs, timeout_seconds

    def document(self):
        """What `image-build --begin` is asked (protocol §3 "Image stage")."""
        return {"final": self.final, "timeout_seconds": self.timeout_seconds,
                "folders": [{"name": f.name, "tree": f.tree, "bytes": f.bytes, "entries": f.entries}
                            for f in self.folders.values()]}


def _local_refs(graph):
    """Local references reachable from the final stage. Keep all written references when a base's triggers
    are unknown: a trigger can reach any stage, and the begin request has to declare its folders up front."""
    by_stage = [[] for _ in graph.stages]
    for ref in graph.refs:
        if ref.stage is not None:
            by_stage[ref.stage].append(ref)

    pending = [len(graph.stages) - 1]
    reached = set()
    unknown_triggers = False
    trigger_refs = []
    while pending:
        index = pending.pop()
        if index in reached:
            continue
        reached.add(index)
        pending.extend(ref.target for ref in by_stage[index] if ref.kind == dockerfile.STAGE)
        stage = graph.stages[index]
        if stage.base is None:
            continue
        base = graph.refs[stage.base]
        if base.kind != dockerfile.STAGE:
            unknown_triggers = True
            continue
        for trigger in graph.stages[base.target].onbuild:
            try:
                refs = dockerfile.parse_trigger(trigger, graph, index)
            except dockerfile.DockerfileError:
                # The VM reports invalid triggers in its image-stage outcome.
                unknown_triggers = True
                continue
            pending.extend(ref.target for ref in refs if ref.kind == dockerfile.STAGE)
            trigger_refs.extend(ref for ref in refs if ref.kind == dockerfile.LOCAL)

    direct = [ref for ref in graph.refs if ref.kind == dockerfile.LOCAL
              and (unknown_triggers or ref.stage in reached)]
    return direct + trigger_refs


def describe(profile_file, final, timeout_seconds, secret=None):
    """The Description of the image of `image_build = final`: its folder and every neighbour its chain names, each
    collected once, every Dockerfile parsed; refused before any VM is asked."""
    folders, graphs, neighbours = {}, {}, {}

    def visit(name, path, origin):
        if name in path:
            raise refused(path[0], "chain_cycle", " -> ".join(path + [name]),
                          "the image folder %s reaches itself" % name)
        if len(path) >= CHAIN_DEPTH:
            raise refused(path[0], "chain_depth", " -> ".join(path + [name]), "the chain of image folders is deeper "
                                                                              "than %d" % CHAIN_DEPTH)
        if name not in folders:
            if origin is not None and not (directory_of(profile_file) / name).is_dir():
                folder, line = origin
                raise refused(folder, "folder_missing", "%s line %s" % (DOCKERFILE, line),
                              "progon.local/%s names no folder .progon/images/%s/" % (name, name))
            if len(folders) >= FOLDERS_LIMIT:
                raise refused(path[0], "folder_count_limit", name, "an image has at most %d folders" % FOLDERS_LIMIT)
            folders[name] = collect(profile_file, name, secret)
            graph = graphs[name] = _graph(folders[name])
            neighbours[name] = _local_refs(graph)
        for ref in neighbours[name]:
            line = ref.line if ref.line is not None else graphs[name].stages[ref.stage].line
            visit(ref.name, path + [name], (name, line))

    visit(final, [], None)
    check_total(folders.values())
    return Description(final, folders, graphs, timeout_seconds)


def _graph(folder):
    try:
        return dockerfile.parse(folder.dockerfile)
    except dockerfile.DockerfileError as exc:
        line = exc.details.get("line")
        place = DOCKERFILE if line is None else "%s line %d" % (DOCKERFILE, line)
        raise refused(folder.name, exc.details["rule"], place, exc.message) from None


def write(description, directory):
    """Put the fixed folders into `directory`/images/ once: one `<hex of tree>.tar.gz` per folder and `images.json`
    (the `--begin` document). A directory that has them already is left as it is. Returns that directory."""
    target = Path(directory) / STORE
    if (target / STORE_FILE).is_file():
        return target
    target.mkdir(mode=0o700, exist_ok=True)
    for folder in _distinct_content(description.folders.values()):
        (target / (folder.tree[len(TREE_PREFIX):] + ".tar.gz")).write_bytes(folder.archive)
    temporary = target / (STORE_FILE + ".tmp")
    temporary.write_text(json.dumps(description.document(), sort_keys=True), encoding="utf-8")
    os.replace(temporary, target / STORE_FILE)
    return target


def archive_path(directory, tree):
    """The archive of the folder of `tree` that `write` put into `directory` (its `images/`)."""
    return Path(directory) / (tree[len(TREE_PREFIX):] + ".tar.gz")


class _Archive:
    """The folder's gzip tar as it is written: every time 0, every owner 0 and nameless, the gzip header without a
    name or a time."""

    def __init__(self):
        self.buffer = io.BytesIO()
        self.gzip = gzip.GzipFile(filename="", mode="wb", fileobj=self.buffer, mtime=0)
        self.tar = tarfile.open(fileobj=self.gzip, mode="w", format=tarfile.PAX_FORMAT)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if not self.closed:
            self.close()

    def _info(self, path, kind, mode, size=0):
        info = tarfile.TarInfo(path)
        info.type, info.mode, info.size = kind, mode, size
        info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
        return info

    def directory(self, path, mode):
        self.tar.addfile(self._info(path, tarfile.DIRTYPE, mode))

    def file(self, path, fd, secret, name, room, keep=False):
        """Read the open regular file `fd` (closed here) once: its bytes into the archive and its digest from that
        read. Returns (mode, hex sha256, size, its bytes when `keep` else None)."""
        with os.fdopen(fd, "rb") as source, tempfile.SpooledTemporaryFile(SPOOL_BYTES) as spool:
            info = os.fstat(source.fileno())
            if secret is not None and secret.matches(info):
                secret.refuse("is the file %s of the image folder %s" % (path, name),
                              "move it out of the folder, or git-ignore it")
            sha, size = hashlib.sha256(), 0
            while True:
                chunk = source.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > room:
                    raise refused(name, "unpacked_limit", path, "the folders are larger than %d bytes" % UNPACKED_LIMIT)
                sha.update(chunk)
                spool.write(chunk)
            spool.seek(0)
            data = spool.read() if keep else None
            spool.seek(0)
            mode = info.st_mode & 0o777
            self.tar.addfile(self._info(path, tarfile.REGTYPE, mode, size), spool)
        return mode, sha.hexdigest(), size, data

    def close(self):
        self.tar.close()
        self.gzip.close()
        self.closed = True
        return self.buffer.getvalue()
