"""Checking the targets of a mutation run against the source snapshot, before anything is sent anywhere.

A target that matches nothing in the snapshot is refused at once, in `progon <project> <kind>`
and in `progon check`, with the files that look like what was meant, before any VM is asked
for a grant. Nothing here contacts a VM.

Paths are accepted in both forms: relative to the repository (`src/Auth/X.cs`) and relative to the
profile's `workdir` (`Auth/X.cs` for workdir `src`). The target comes back relative to the workdir, or,
with `anchor="repository"`, relative to the repository, for a tool that is handed absolute paths.
"""

import fnmatch
import posixpath
import re

from .errors import UsageError

SUGGESTIONS = 3
GLOB_CHARS = "*?["


def glob_match(pattern, path):
    """Minimatch-like: `**` crosses directories, `*` and `?` stay within one path segment. A pattern with a bracket
    expression no regular expression takes (a reversed range such as `[z-a]`) is a usage error."""
    try:
        return re.fullmatch(_regex(pattern), path) is not None
    except re.error as exc:
        raise UsageError("invalid glob %r: %s" % (pattern, exc)) from None


def _regex(pattern):
    out = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
            continue
        if pattern.startswith("**", index):
            out.append(".*")
            index += 2
            continue
        if char == "{" and "}" in pattern[index:]:
            end = pattern.index("}", index)
            out.append("(?:" + "|".join(_regex(alt) for alt in pattern[index + 1:end].split(",")) + ")")
            index = end
        elif char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            end = pattern.find("]", index + 1)
            if end == -1:
                out.append(re.escape(char))
            else:
                body = pattern[index + 1:end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                index = end
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)


def workdir_prefix(profile):
    """The workdir as a prefix of paths in the tree: "" or `app/` (no empty or `.` component, as the server's export
    patterns and git's paths have none)."""
    from .files import workdir_prefix as prefix
    return prefix(profile.workdir)


def under_workdir(files, profile):
    """{workdir-relative path: whatever the snapshot maps it to} for the files inside the workdir."""
    prefix = workdir_prefix(profile)
    return {name[len(prefix):]: value for name, value in files.items() if name.startswith(prefix)}


def forms(core, profile):
    """The workdir-relative readings of a path: as written, and with the workdir (or `./`) taken off."""
    core = posixpath.normpath(core) if not any(c in core for c in GLOB_CHARS) else core
    while core.startswith("./"):
        core = core[2:]
    prefix = workdir_prefix(profile)
    result = [core]
    if prefix and core.startswith(prefix):
        result.append(core[len(prefix):])
    return result


def ancestors(profile):
    """Directories above the workdir, nearest first, as prefixes: `src/` then `` for workdir `src/Tests`."""
    if profile.workdir == ".":
        return []
    parts = profile.workdir.strip("/").split("/")[:-1]
    return ["/".join(parts[:count]) + "/" if count else "" for count in range(len(parts), -1, -1)]


def outside_workdir(core, profile, files):
    """(reading, matched files, base) for a target that names files above the workdir, or None.

    Stryker.NET runs in the test project, and the files it mutates are in the project under test, next to it
    (`src/Tests` and `src/Auth/X.cs`). The target is read relative to each directory above the workdir, nearest
    first (`Auth/X.cs` relative to `src/`); a path written from the repository (`src/Auth/X.cs`) or from the workdir
    (`../Auth/X.cs`) is cut down to it. The reading is relative to `base`, that directory (`src/`, or `` for the
    repository root).
    """
    prefix = workdir_prefix(profile)
    written = [core]
    if prefix and not core.startswith("/"):
        joined = posixpath.normpath(prefix + core)
        if not joined.startswith(".."):
            written.append(joined)
    for base in ancestors(profile):
        below = {name[len(base):]: True for name in files if name.startswith(base)}
        for path in written:
            reading = path[len(base):] if base and path.startswith(base) else path
            matched = sorted(n for n in below if glob_match(reading, n))
            if matched:
                return reading, matched, base
    return None


def filter_changes(changes, profile, patterns):
    """The part of a `--since` change set {path: ranges} that lies under `patterns`: the product's own directories.

    A pattern is a directory (`src/`, `packages`) or a glob (`packages/*/src/**`), read relative to the repository
    or to `workdir`, like a target.
    """
    wanted = []
    for pattern in patterns:
        for reading in forms(pattern.rstrip("/") if not any(c in pattern for c in GLOB_CHARS) else pattern, profile):
            wanted.append(reading)
            if not any(c in reading for c in GLOB_CHARS):
                wanted.append(reading + "/**")
    prefix = workdir_prefix(profile)
    kept = {}
    for path, ranges in changes.items():
        inside = path[len(prefix):] if path.startswith(prefix) else None
        if any(glob_match(w, path) or (inside is not None and glob_match(w, inside)) for w in wanted):
            kept[path] = ranges
    return kept


def close_files(core, names):
    """Files whose name ends like the target, or has the same base name: what was probably meant."""
    base = posixpath.basename(core.rstrip("/"))
    if not base or any(c in base for c in GLOB_CHARS):
        return []
    found = [n for n in names if posixpath.basename(n) == base or n.endswith("/" + core) or core.endswith("/" + n)]
    return sorted(found)[:SUGGESTIONS]


# Stryker.NET file.cs{1..5} or file.cs{1..5}{9..12} (character offsets); StrykerJS file:3-9 (lines).
SPAN_RE = re.compile(r"((?:\{[0-9., ]+\})+|:\d+-\d+)$")
LINE_RANGE_RE = re.compile(r":(\d+)-(\d+)$")


def split_span(target):
    match = SPAN_RE.search(target)
    return (target[:match.start()], match.group(1)) if match else (target, "")


def _is_glob(core):
    return any(c in core for c in GLOB_CHARS + "{")


def _line_range(span):
    """(first, last) of a `:first-last` span, or None for any other span."""
    match = LINE_RANGE_RE.fullmatch(span)
    return (int(match.group(1)), int(match.group(2))) if match else None


def check_line_range(first, last, count=None):
    """ValueError with the reason when first..last (1-based, inclusive) are no lines of a file of `count` lines.

    Without `count` only the range itself is checked.
    """
    if first < 1 or first > last:
        raise ValueError("lines %d-%d are no range: the first line is 1 or more and not after the last" % (first, last))
    if count is not None and last > count:
        raise ValueError("the file has %d line(s), line %d is past its end" % (count, last))


def text_lines(data):
    """The lines of `data` (bytes) with their line breaks, as git numbers them: a line ends at `\\n`, and text after
    the last `\\n` is one more line."""
    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def merge_ranges(ranges):
    """[[first, last], ...] sorted, with overlapping and adjacent ranges joined."""
    merged = []
    for first, last in sorted(ranges):
        if merged and first <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return merged


def _range_span(target, core, span, path, files, line_span, problems):
    """The tool's span for the line range of a target that names one file, or None after adding a problem.

    `path`: the snapshot-relative file the target names, or None when it names none.
    """
    if _is_glob(core):
        problems.append("%s: a line range needs one file, not a glob; name the file" % target)
        return None
    if path is None:
        problems.append("%s: no file of the snapshot matches, so its lines cannot be counted" % target)
        return None
    first, last = _line_range(span)
    try:
        return line_span(files[path], first, last)
    except ValueError as exc:
        problems.append("%s: %s" % (target, exc))
        return None


def check_file_globs(targets, profile, files, hidden, extensions, tool, anchor="workdir", line_span=None,
                     ordered_exclusions=False):
    """Check `--mutate` patterns (Stryker): returns (targets, notes), one target back for each target given.

    `files`: snapshot files; `hidden`: files of the repositories that the profile's source
    `exclude` keeps out of the snapshot; `extensions`: what the tool mutates. The targets come back
    relative to the directory they were read from: the workdir (`anchor="workdir"`; a target above it
    stays relative to the directory above it that it was found in), or the repository
    (`anchor="repository"`), with the workdir or that directory put in front.

    `line_span(local path, first, last)`: for a tool whose spans are not lines, the tool's span of lines
    first..last (1-based, inclusive) of that file; it raises ValueError with the reason when they are not
    lines of the file. A `file:first-last` target (an exclusion too) must then name exactly one file, and
    comes back with that span. Without it, `:first-last` goes to the tool as written.
    With `ordered_exclusions`, exclusions clear a file and later includes can select it again.
    """
    if anchor not in ("workdir", "repository"):
        raise ValueError("anchor must be \"workdir\" or \"repository\"")
    prefix = workdir_prefix(profile) if anchor == "repository" else ""
    in_snapshot = workdir_prefix(profile)  # a workdir-relative name → its snapshot-relative path
    local = under_workdir(files, profile)
    hidden_local = under_workdir({name: True for name in hidden}, profile)
    names = sorted(local)
    exclusions = []
    for index, target in enumerate(targets):
        if target.startswith("!"):
            core, span = split_span(target[1:])
            if not span or ordered_exclusions:
                exclusions.extend((index, pattern) for pattern in forms(core, profile))
    problems = []
    range_problems = []
    notes = []
    result = []
    surviving, included = False, False
    for index, target in enumerate(targets):
        if target.startswith("!"):
            core, span = split_span(target[1:])
            readings = forms(core, profile)
            keep = next((r for r in readings if any(glob_match(r, n) for n in names)), None)
            above = None
            if keep is None and anchor == "repository":
                above = outside_workdir(core, profile, files)
            if line_span is not None and _line_range(span):
                path = (in_snapshot + keep if keep is not None else above[2] + above[0] if above is not None
                        else None)
                converted = _range_span(target, core, span, path, files, line_span, range_problems)
                if converted is None:
                    continue
                notes.append(_converted_note(target, span, converted, tool))
                span = converted
            if keep is not None:
                result.append("!" + prefix + keep + span)
            elif above is not None:
                result.append("!" + above[2] + above[0] + span)  # it excludes files of the project under test
            else:
                result.append("!" + prefix + readings[-1] + span)
            continue
        core, span = split_span(target)
        ranged = line_span is not None and _line_range(span) is not None
        if ranged and _is_glob(core):
            _range_span(target, core, span, None, files, line_span, range_problems)
            continue
        readings = forms(core, profile)
        chosen = None
        for reading in readings:
            matched = [n for n in names if glob_match(reading, n)]
            if matched:
                chosen = (reading, matched, None)
                break
        if chosen is None:
            chosen = outside_workdir(core, profile, files)
        if chosen is None:
            problems.append(_not_found(target, readings, names, hidden_local))
            continue
        reading, matched, base = chosen
        outside = base is not None
        included = True
        left = [n for n in matched if not any(glob_match(x, n) for position, x in exclusions
                                              if not ordered_exclusions or position > index)]
        if not left and not ordered_exclusions:
            problems.append("%s: matches %d file(s), all excluded by the ! patterns of the targets"
                            % (target, len(matched)))
            continue
        candidates = matched if ordered_exclusions else left
        if not any(n.endswith(extensions) for n in candidates):
            problems.append("%s: matches only files %s does not mutate (%s), e.g. %s"
                            % (target, tool, ", ".join(extensions), candidates[0]))
            continue
        surviving |= any(n.endswith(extensions) for n in left)
        if outside:
            notes.append("target %s is read as %s (relative to a directory above workdir %s: the project under test)"
                         % (target, reading + span, profile.workdir))
        elif reading != core:
            notes.append("target %s is read as %s (relative to workdir %s)" % (target, reading + span, profile.workdir))
        if ranged:
            converted = _range_span(target, core, span, (in_snapshot if base is None else base) + reading, files,
                                    line_span, range_problems)
            if converted is None:
                continue
            notes.append(_converted_note(target, span, converted, tool))
            span = converted
        if anchor == "repository":
            result.append((prefix if base is None else base) + reading + span)
        else:
            result.append(reading + span)
    if ordered_exclusions and included and not surviving and not problems and not range_problems:
        problems.append("all source files matched are excluded by the ! patterns of the targets")
    if problems or range_problems:
        raise UsageError(_message(problems, range_problems, tool, profile))
    return result, notes


def _converted_note(target, span, converted, tool):
    return "target %s: lines %s are %s for %s (character offsets)" % (target, span[1:], converted, tool)


def _not_found(target, readings, names, hidden_local):
    text = "%s: no file of the snapshot matches" % target
    if any(glob_match(r, n) for r in readings for n in hidden_local):
        return text + " (the file exists, but the profile's [[source]] exclude keeps it out of the snapshot)"
    close = close_files(readings[-1], names)
    if close:
        return text + "; did you mean: %s" % ", ".join(close)
    return text


def _message(problems, range_problems, tool, profile):
    lines = []
    if problems:
        lines += ["%s: %d target(s) match nothing, the run would measure no mutant" % (tool, len(problems))]
        lines += ["  " + p for p in problems]
    if range_problems:
        lines += ["%s: %d line range(s) cannot be used" % (tool, len(range_problems))]
        lines += ["  " + p for p in range_problems]
        lines += ["  (file:first-last names lines of one file, 1-based and inclusive)"]
    lines += ["  (targets are paths or globs relative to workdir %s, or to the repository; "
              "`progon check` repeats this check without a VM)" % profile.workdir]
    return "\n".join(lines)


def check_go_packages(targets, profile, files, packages_of):
    """Check Go package patterns: `./dir`, `./dir/...`, `./...`, with or without the leading `./`.

    A path of a `.go` file stands for its package, and says so. Import paths (`example.com/m/calc`)
    cannot be checked without the go tool and go through. Returns (targets, notes, lines).

    `file.go:first-last` names lines of one non-test source file (1-based, inclusive); the tool still takes its
    package. `lines` is None without such a target; with one it is {"lines": {snapshot-relative file: [[first,
    last], ...]}, "written": [[target as given, package pattern], ...], "units": {package pattern: [snapshot-relative
    file, ...]}}: the lines of the ranged targets, and every line of the non-test `.go` files of the other targets'
    packages, and which pattern brought which file. Their targets come back once each.
    """
    local = under_workdir(files, profile)
    packages = packages_of(local)
    if not any(_line_range(split_span(t)[1]) for t in targets):
        return _check_go_packages(targets, profile, local, packages) + (None,)
    problems = []
    range_problems = []
    notes = []
    lines = {}
    written = []
    units = {}
    prefix = workdir_prefix(profile)
    for target in targets:
        core, span = split_span(target)
        if _line_range(span):
            pattern = _go_range_file(target, core, span, profile, local, packages, files, lines, problems,
                                     range_problems)
            if pattern is not None:
                written.append([target, pattern])
                units.setdefault(pattern, set()).add(prefix + _go_reading(core, profile, local)[0])
                notes.append("target %s: gomutants takes packages, so %s runs and keeps only the mutants that start "
                             "on the selected lines" % (target, pattern))
            continue
        pattern, note, problem = _go_package(target, profile, local, packages)
        if problem:
            problems.append(problem)
            continue
        if not pattern.startswith("."):
            range_problems.append("%s: an import path cannot be combined with line ranges; name the package as ./dir"
                                  % target)
            continue
        if note:
            notes.append(note)
        for name in _package_files(pattern, local, packages):
            count = len(text_lines(_read(files[prefix + name])))
            if count:
                lines.setdefault(prefix + name, []).append([1, count])
                units.setdefault(pattern, set()).add(prefix + name)
        written.append([target, pattern])
    if problems or range_problems:
        raise UsageError(_go_message(problems, range_problems, profile))
    result = []
    for _, pattern in written:
        if pattern not in result:
            result.append(pattern)
    return result, notes, {"lines": {name: merge_ranges(r) for name, r in sorted(lines.items())}, "written": written,
                           "units": {pattern: sorted(names) for pattern, names in units.items()}}


def _go_range_file(target, core, span, profile, local, packages, files, lines, problems, range_problems):
    """The package pattern of a `file.go:first-last` target, after adding its lines to `lines`; None after a problem."""
    if _is_glob(core):
        range_problems.append("%s: a line range needs one file, not a glob; name the file" % target)
        return None
    reading = _go_reading(core, profile, local)
    if reading is None or not reading[0].endswith(".go") or reading[0].startswith("./"):
        range_problems.append("%s: a line range needs one .go file, not a package; name the file" % target)
        return None
    text = reading[0]
    if text not in local:
        problems.append(_go_not_found(target, text, local, packages))
        return None
    directory, base = posixpath.split(text)
    if base.endswith("_test.go"):
        range_problems.append("%s: a test file; gomutants mutates no test file, name lines of the code under test"
                              % target)
        return None
    if directory not in packages or base.startswith((".", "_")):
        range_problems.append("%s: gomutants does not mutate this file (testdata, vendor, a name starting with . or _, "
                              "or another module)" % target)
        return None
    first, last = _line_range(span)
    path = workdir_prefix(profile) + text
    try:
        check_line_range(first, last, len(text_lines(_read(files[path]))))
    except ValueError as exc:
        range_problems.append("%s: %s" % (target, exc))
        return None
    lines.setdefault(path, []).append([first, last])
    return "./" + directory if directory else "."


def _package_files(pattern, local, packages):
    """The workdir-relative non-test `.go` files of the packages a `./dir`, `./dir/...` or `./...` pattern names."""
    wanted = {d for d in packages if _package_covers(pattern, d)}
    return sorted(name for name in local if posixpath.dirname(name) in wanted and name.endswith(".go")
                  and not name.endswith("_test.go") and not posixpath.basename(name).startswith((".", "_")))


def _package_covers(pattern, directory):
    """Whether a `./dir`, `./dir/...` or `./...` pattern names the package in workdir-relative `directory`."""
    recursive = pattern == "./..." or pattern.endswith("/...")
    root = posixpath.normpath(pattern[:-4] if recursive else pattern)
    root = "" if root == "." else root
    if recursive:
        return not root or directory == root or directory.startswith(root + "/")
    return directory == root


def _read(path):
    with open(path, "rb") as handle:
        return handle.read()


def _check_go_packages(targets, profile, local, packages):
    result = []
    notes = []
    problems = []
    for target in targets:
        pattern, note, problem = _go_package(target, profile, local, packages)
        if problem:
            problems.append(problem)
            continue
        if note:
            notes.append(note)
        result.append(pattern)
    if problems:
        raise UsageError(_go_message(problems, [], profile))
    return result, notes


def _go_package(target, profile, local, packages):
    """(pattern the tool takes, note or None, problem or None) of one target without a line range."""
    reading = _go_reading(target, profile, local)
    if reading is None:
        return target, None, None
    text, note = reading
    if text.endswith(".go") and not text.startswith("./"):  # a file (a package's pattern starts with ./)
        directory, base = posixpath.split(text)
        if text not in local:
            return None, None, _go_not_found(target, text, local, packages)
        if directory not in packages or base.startswith((".", "_")):
            # the go tool leaves the file out of any package (a name starting with . or _, testdata, vendor, another
            # module): its package would be another file's
            return None, None, ("%s: gomutants does not mutate this file (testdata, vendor, a name starting with . or "
                                "_, or another module)" % target)
        text = "./" + directory if directory else "."
        note = "target %s is a file; the tool takes packages, so the whole package %s is mutated" % (target, text)
    elif text == "./...":
        if not packages:
            return None, None, "%s: no Go package under workdir %s" % (target, profile.workdir)
    else:
        recursive = text.endswith("/...")
        directory = posixpath.normpath(text[2:-4] if recursive else text[2:]) if text != "." else "."
        directory = "" if directory == "." else directory
        if recursive:
            found = [d for d in packages if not directory or d == directory or d.startswith(directory + "/")]
        else:
            found = [directory] if directory in packages else []
        if not found:
            return None, None, _go_not_found(target, text, local, packages)
    return text, note, None


def _go_message(problems, range_problems, profile):
    text = []
    if problems:
        text += ["gomutants: %d target(s) match no Go package, the run would measure no mutant" % len(problems)]
        text += ["  " + p for p in problems]
    if range_problems:
        text += ["gomutants: %d line range(s) cannot be used" % len(range_problems)]
        text += ["  " + p for p in range_problems]
        text += ["  (file.go:first-last names lines of one non-test .go file, 1-based and inclusive)"]
    text += ["  (name packages as ./dir or ./dir/... relative to workdir %s, or to the repository; "
             "`progon check` repeats this check without a VM)" % profile.workdir]
    return "\n".join(text)


def _go_reading(target, profile, local=None):
    """(`./`-form target, note) of a path-like target; None for an import path or anything else.

    As the go tool reads its arguments: one ending in `.go` is a file when that very path, from workdir, is a regular
    file there (`main.go` of the root package, `api.v1/a.go`), a package when it is a directory (`./codec.go`); any
    other argument whose first element has a dot is an import path (`example.com/m/calc`, `domain.test/m/codec.go`
    when no such file is under workdir, whatever a path from the repository root would name)."""
    if target in (".", "./..."):
        return target, None
    first = target.split("/", 1)[0]
    bare = target.rstrip("/")
    while bare.startswith("./"):
        bare = bare[2:]
    if bare.endswith(".go") and local is not None and bare not in local and any(
            name.startswith(bare + "/") for name in local):
        return "./" + bare, None  # a directory whose name ends in .go: a package
    if "." in first and first not in (".", "..") and not target.startswith("./"):
        if not (target.endswith(".go") and (local is not None and target in local or "/" not in target)):
            return None  # an import path
        # a file of workdir, its dot the extension's (one name, `nope.go`, can be nothing else: it is looked for)
        return target, None
    text = target
    while text.startswith("./"):
        text = text[2:]
    prefix = workdir_prefix(profile)
    note = None
    if prefix and (text + "/").startswith(prefix):
        text = text[len(prefix):]
        note = "target %s is read relative to workdir %s" % (target, profile.workdir)
    if text.endswith(".go"):
        return text, note
    if text in ("", "."):
        return ".", note
    if text == "...":
        return "./...", note
    return "./" + text, note if note or text == target else None


def _go_not_found(target, text, local, packages):
    base = posixpath.basename(text.rstrip("/").replace("/...", ""))
    close = sorted(("./" + d) for d in packages if base and posixpath.basename(d) == base)[:SUGGESTIONS]
    if text.endswith(".go"):
        close = close_files(text, sorted(local))
    out = "%s: no Go package matches" % target if not text.endswith(".go") else "%s: no such file in the snapshot" % target
    return out + ("; did you mean: %s" % ", ".join(close) if close else "")


def module_names(files, profile):
    """Dotted module names of the Python files of the workdir, with every leading directory dropped in turn.

    mutmut names mutants after the module path below its configured source root, which progon does not
    read: `src/pkg/mod.py` can be `pkg.mod` or `src.pkg.mod`, so both are known.
    """
    names = set()
    for name in under_workdir(files, profile):
        if not name.endswith(".py"):
            continue
        parts = name[:-3].split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        for start in range(len(parts)):
            if parts[start:]:
                names.add(".".join(parts[start:]))
    return names


def check_mutant_names(targets, profile, files):
    """Check mutmut targets: mutant name patterns `pkg.module.x_function*`; the module must exist.

    mutmut takes names, not paths; a path is refused with the module name it would be.
    """
    modules = module_names(files, profile)
    problems = []
    for target in targets:
        if "/" in target or target.endswith(".py"):
            dotted = target[:-3] if target.endswith(".py") else target
            dotted = ".".join(p for p in dotted.split("/") if p and p != ".")
            hints = sorted(m for m in modules if dotted.endswith(m) or m.endswith(dotted))[:SUGGESTIONS]
            problems.append("%s: mutmut takes mutant names, not paths%s" % (
                target, "; this file is %s, so try %s" % (hints[-1], hints[-1] + ".*") if hints else ""))
            continue
        head = re.split(r"\.(?:x_|xǁ)", target, maxsplit=1)[0]
        if all(c in GLOB_CHARS for c in head) or not head:
            continue
        if not any(fnmatch.fnmatchcase(m, head) or fnmatch.fnmatchcase(m + ".", head) for m in modules):
            close = sorted(m for m in modules if m.split(".")[-1] == head.split(".")[-1])[:SUGGESTIONS]
            problems.append("%s: no Python module %s in the snapshot%s" % (
                target, head, "; did you mean: %s" % ", ".join(close) if close else ""))
    if problems:
        raise UsageError("mutmut: %d target(s) match no module, the run would measure no mutant\n  %s\n"
                         "  (names look like pkg.module.x_function*; `progon check` repeats this check without a VM)"
                         % (len(problems), "\n  ".join(problems)))
    return list(targets), []
