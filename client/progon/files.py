"""Files of the project a profile names (`files`): what the run leaves in its tree, put next to its reports.

The patterns are relative to the workdir. They go to progon-server with the adapter's own as declared exports
(server/docs/protocol.md, "Declared exports"): the server reads them out of the run's `repo/` when the results are
fetched, so they come however the runner ended (its end, a stop, a timeout, a kill), and it reads with its own
guards: no link is followed, nothing outside `repo/` is reached, a hard link or a `.netrc` is never taken, and one
export takes at most 100 000 files and 256 MiB. The client copies the files that match into
`results/<adapter>/files/<path in the workdir>`, or into `files/` of the run directory, beside `results/`, when the
run wrote `results/<adapter>/files` itself, and records them in `meta.files` (docs/model.md).
"""

import filecmp
import fnmatch
import os
import re
import shutil
import stat
from pathlib import Path

DIR = "files"  # under the adapter's report directory
ASIDE = "files"  # in the run directory, beside results/: where they go when the run wrote results/<adapter>/files
PATTERNS_MAX = 32  # patterns of one kind; the server takes 64 in all, the adapter's own included
EXPORT_PATTERNS_MAX = 64  # the server's limit on the patterns of one run (protocol §3, `export_paths`)
EXPORT_PATTERN_LENGTH = 512  # the server's limit on one pattern
# A component of a pattern, as the server takes it: no `/`, control character, `\`, `[`, `]`, `{`, `}`.
COMPONENT_RE = re.compile(r"[^/\x00-\x1f\x7f\\\[\]{}]+")
LITERAL_RE = re.compile(r"[^/\x00-\x1f\x7f\\\[\]{}*?]+")  # a component of the workdir: no glob character either
LISTED = 1000  # files named in meta.files; `total` counts them all
SHOWN = 3  # files the summary names


def check_patterns(patterns, workdir, fail):
    """Validate the `files` patterns (fail(index_or_None, message)); returns them. Each is relative to the workdir,
    its components names with `*` and `?`, or `**` alone, as the server takes them."""
    if len(patterns) > PATTERNS_MAX:
        fail(None, "takes at most %d patterns" % PATTERNS_MAX)
    if patterns and not all(LITERAL_RE.fullmatch(part) for part in _workdir_parts(workdir)):
        fail(None, "needs a workdir without glob characters (* ? [ ] { } \\)")
    for index, pattern in enumerate(patterns):
        parts = pattern.split("/")
        for part in parts:
            if part in ("", ".", ".."):
                fail(index, "must be a relative path inside the workdir, without empty, . or .. components")
            if part != "**" and ("**" in part or not COMPONENT_RE.fullmatch(part)):
                fail(index, "a component is a name with * and ?, or ** alone (no [ ] { } \\)")
        if len(export_pattern(pattern, workdir)) > EXPORT_PATTERN_LENGTH:
            fail(index, "is longer than %d characters with repo/ and the workdir" % EXPORT_PATTERN_LENGTH)
    return list(patterns)


def _workdir_parts(workdir):
    """The workdir's components as the server matches them: no empty or `.` one (`./app`, `app/` and `app//x` are
    the same directory as `app` and `app/x`)."""
    return [part for part in workdir.split("/") if part not in ("", ".")]


def workdir_prefix(workdir):
    parts = _workdir_parts(workdir)
    return "/".join(parts) + "/" if parts else ""


def export_pattern(pattern, workdir):
    """The server's pattern of a `files` pattern: under the run's repo/, in the workdir."""
    return "repo/" + workdir_prefix(workdir) + pattern


def export_patterns(adapter_patterns, files, workdir):
    """What the run sends as `export_paths`: the adapter's patterns, then those of `files` it does not have."""
    combined = list(adapter_patterns)
    for pattern in files:
        full = export_pattern(pattern, workdir)
        if full not in combined:
            combined.append(full)
    return combined


def _split(pattern):
    return tuple(pattern.split("/"))


def matches(pattern, path):
    """Whether the path `path` matches the pattern `pattern`, both '/'-separated, as the server matches: `*` and `?`
    within a component, `**` any number of whole components."""
    return _matches(_split(pattern), _split(path))


def _matches(pattern, path):
    if not pattern:
        return not path
    if pattern[0] == "**":
        return _matches(pattern[1:], path) or (bool(path) and _matches(pattern, path[1:]))
    return bool(path) and fnmatch.fnmatchcase(path[0], pattern[0]) and _matches(pattern[1:], path[1:])


def _below(pattern, path):
    """Whether a match of `pattern` can lie below the directory `path` (both as tuples of components); a `**` can take
    any directories, so below a directory it reaches a match can always lie (as the server's walk decides)."""
    if not path:
        return bool(pattern)
    if not pattern:
        return False
    if pattern[0] == "**":
        return True  # it takes the rest of `path` and goes on below it
    return fnmatch.fnmatchcase(path[0], pattern[0]) and _below(pattern[1:], path[1:])


def concerns(pattern, path, maybe_place=False):
    """Whether a skipped entry `path` concerns `pattern`: it matches it, or the server names it a place it did not
    enter (a path ending with `/`: a link where a directory could be, or a directory it could not open) below which a
    match could lie. A skipped file never concerns a pattern it does not match. `maybe_place`: an `unreadable` entry
    of a marker from a server before `format` 2, which named a directory it could not open without the final `/`: it
    concerns a pattern a match of which could lie below it, too (such a marker does not tell it from a file)."""
    if path.endswith("/"):
        return _below(_split(pattern), _split(path.rstrip("/")))
    return matches(pattern, path) or (maybe_place and _below(_split(pattern), _split(path)))


def restrict(marker, patterns):
    """The server's export.json as it concerns `patterns` only, all of them among its `declared`: their matches, what
    of theirs was skipped or changed; the limit reached and a failure concern every pattern. Skipped files beyond the
    ones the marker names cannot be told apart, so they count for every subset."""
    if not isinstance(marker, dict):
        return marker
    patterns = list(patterns)

    def ours(path):
        return any(matches(p, path) for p in patterns)

    listed = [e for e in marker.get("skipped") or [] if isinstance(e, dict)]
    legacy = not (isinstance(marker.get("format"), int) and marker["format"] >= 2)
    skipped = []
    named = set()
    for entry in listed:
        path = str(entry.get("path", ""))
        maybe_place = legacy and str(entry.get("reason", "")).startswith("unreadable")
        if not any(concerns(p, path, maybe_place) for p in patterns):
            continue
        if path.rstrip("/") in named:
            continue  # a link named as a file and as a place: one skipped object of these patterns
        named.add(path.rstrip("/"))
        skipped.append(entry)
    unnamed = max(int(marker.get("skipped_total") or 0) - len(listed), 0)
    changed = [p for p in marker.get("changed") or [] if not str(p).startswith("repo/") or ours(str(p))]
    per_pattern = {p: n for p, n in (marker.get("matched_per_pattern") or {}).items() if p in patterns}
    view = dict(marker)
    view.update({"declared": patterns, "matched_per_pattern": per_pattern,
                 "unmatched": [p for p in marker.get("unmatched") or [] if p in patterns],
                 "skipped": skipped, "skipped_total": len(skipped) + unnamed, "changed": changed})
    view.pop("exported", None)  # a count of all of them: not known for a subset
    return view


def new_meta(declared, server_unsupported=False):
    """meta.files (docs/model.md, "Project files"): `declared` the patterns of the profile, `server_unsupported` when
    the server takes no declared exports (so none were sent); the rest is filled by `collect`."""
    return {"declared": list(declared), "server_unsupported": bool(server_unsupported), "dir": None, "total": 0,
            "files": [], "unmatched": [], "skipped": [], "incomplete": None, "not_placed": None}


def collect(meta, results, adapter_name, workdir, marker, incomplete, snapshot):
    """Copy the exported files that match the profile's patterns from `results/.progon-export/repo/` into
    `results/<adapter>/files/` (into `files/` beside `results/` when the run wrote that directory itself, `meta`
    names it in `not_placed`), and fill `meta`. `marker`: the server's export.json restricted to these patterns (None
    when it was not in the archive); `incomplete`: why the files did not all arrive whole, or None; `snapshot`: the
    local copy of the run's repo/, to tell a file the run left as the snapshot had it. Reads and writes only below
    the run directory (`results` and `files/` beside it), never through a link."""
    results = Path(results)
    prefix = workdir_prefix(workdir)
    meta["incomplete"] = incomplete
    meta["unmatched"] = [p[len("repo/" + prefix):] for p in (marker or {}).get("unmatched") or []
                         if p.startswith("repo/" + prefix)]
    # in the workdir: the path in it; the workdir or a directory above it (on the way to every match): its path in
    # the tree, ending with `/`
    meta["skipped"] = [{"path": _in_workdir(str(e.get("path", "")), prefix), "reason": e.get("reason")}
                       for e in (marker or {}).get("skipped") or []
                       if str(e.get("path", "")).startswith("repo/")][:LISTED]
    source = results / ".progon-export" / "repo"
    found = sorted(_regular_files(source))
    chosen = [p for p in found if p.startswith(prefix) and any(matches(d, p[len(prefix):]) for d in meta["declared"])]
    if not chosen:
        return meta
    report = results / adapter_name
    target = report / DIR
    if _exists(target):
        # the run put something there itself: its files stay, the declared ones go beside the results, to a directory
        # of the run that only progon makes (kept as the results/<adapter>/files of a green run would be)
        target = results.parent / ASIDE
        meta["not_placed"] = "%s/%s is the run's own" % (adapter_name, DIR)
        if _exists(target) or not _real_directory(target, create=True):
            meta["not_placed"] += "; cannot make %s in the run directory" % ASIDE
            return meta
    elif not _real_directory(report, create=True) or not _real_directory(target, create=True):
        meta["not_placed"] = "cannot make %s/%s in the results" % (adapter_name, DIR)
        return meta
    changed = {p[len("repo/"):] for p in (marker or {}).get("changed") or [] if p.startswith("repo/")}
    entries = []
    for path in chosen:
        relative = path[len(prefix):]
        destination = target / relative
        if not _real_directory(destination.parent, create=True, stop=target):
            continue
        shutil.copyfile(source / path, destination, follow_symlinks=False)
        entry = {"path": relative, "bytes": _size(destination), "snapshot": _same(source / path, snapshot, path)}
        if path in changed:
            entry["changed"] = True
        entries.append(entry)
    meta["dir"] = str(target)
    meta["total"] = len(entries)
    meta["files"] = entries[:LISTED]
    return meta


def _in_workdir(path, prefix):
    if path.startswith("repo/" + prefix) and path != "repo/" + prefix:
        return path[len("repo/" + prefix):]
    return path[len("repo/"):].rstrip("/") + "/"


def _regular_files(root):
    """'/'-separated paths of the regular files below `root`, never through a link."""
    if not _real_directory(Path(root)):
        return
    for directory, dirs, names in os.walk(root, followlinks=False):
        base = Path(directory)
        dirs[:] = [d for d in dirs if _real_directory(base / d)]
        for name in names:
            try:
                if stat.S_ISREG(os.lstat(base / name).st_mode):
                    yield (base / name).relative_to(root).as_posix()
            except OSError:
                continue


def _exists(path):
    try:
        os.lstat(path)
        return True
    except OSError:
        return False


def _real_directory(path, create=False, stop=None):
    """Whether `path` is a directory and no link (made, with its parents up to `stop`, when `create`)."""
    path = Path(path)
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except FileNotFoundError:
        if not create:
            return False
    except OSError:
        return False
    if stop is not None and path != Path(stop) and not _real_directory(path.parent, create=True, stop=stop):
        return False
    try:
        os.mkdir(path)
    except OSError:
        return False
    return _real_directory(path)


def _size(path):
    try:
        return os.lstat(path).st_size
    except OSError:
        return None


def _same(exported, snapshot, path):
    """Whether the run left the file as the snapshot had it: a regular file at `path` of the snapshot, reached through
    directories only (never a link, at any level), with the same bytes."""
    original = Path(snapshot)
    parts = path.split("/")
    try:
        for part in parts[:-1]:
            original = original / part
            if not stat.S_ISDIR(os.lstat(original).st_mode):
                return False
        original = original / parts[-1]
        if not stat.S_ISREG(os.lstat(original).st_mode):
            return False
        return filecmp.cmp(exported, original, shallow=False)
    except OSError:
        return False


def keep(results, adapter_name, meta):
    """results/<adapter>/files when the declared files were placed there (meta.files of the report), and it is a
    directory, else None: what a green run's cleanup keeps. A directory the run wrote there itself is not kept."""
    target = Path(results) / adapter_name / DIR
    if not meta or not meta.get("total") or meta.get("dir") != str(target):
        return None
    return target if _real_directory(target) else None


def shown(text):
    """A name the run chose, for a line of the summary: a character that is not printable (a newline, an escape that
    would drive the terminal, a byte that was not UTF-8) is written as its escape, and so is a backslash, so the line
    stays one line and says which name it was. report.json keeps the name as it is."""
    return "".join(c if c.isprintable() and c != "\\" else
                   c.encode("unicode_escape", "backslashreplace").decode("ascii") for c in str(text))


def summary_lines(meta):
    """The summary's lines on the declared files: where they are and the first few, what is missing and why."""
    if not meta:
        return []
    if meta.get("server_unsupported"):
        return ["files not exported: the server does not take declared exports (%d pattern(s))"
                % len(meta.get("declared") or [])]
    lines = []
    total = meta.get("total") or 0
    if total:
        names = []
        for entry in (meta.get("files") or [])[:SHOWN]:
            note = [n for n, on in (("as in the snapshot", entry.get("snapshot")),
                                    ("changed while read", entry.get("changed"))) if on]
            names.append(shown(entry["path"]) + (" (%s)" % ", ".join(note) if note else ""))
        more = " +%d more" % (total - len(names)) if total > len(names) else ""
        lines.append("files: %d in %s: %s%s" % (total, shown(meta.get("dir")), ", ".join(names), more))
    if meta.get("not_placed"):
        lines.append("files %s: %s" % ("elsewhere" if meta.get("dir") else "not placed", meta["not_placed"]))
    if meta.get("incomplete"):
        skipped = meta.get("skipped") or []
        named = ", ".join("%s (%s)" % (shown(e["path"]), shown(e["reason"])) for e in skipped[:SHOWN])
        if len(skipped) > SHOWN:
            named += " +%d more" % (len(skipped) - SHOWN)
        lines.append("files incomplete: %s%s" % (shown(meta["incomplete"]), ": " + named if named else ""))
    if meta.get("unmatched"):
        lines.append("files: %d pattern(s) matched nothing: %s" % (len(meta["unmatched"]), ", ".join(meta["unmatched"])))
    return lines
