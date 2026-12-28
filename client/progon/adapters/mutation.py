"""Shared parts of the mutation adapters.

- `parse_mte`: a Stryker mutation-testing-elements JSON report → normalized mutants.
- `workers`: tool parallelism from the grant (CPU and memory).
- `MutationAdapter`: common options, the verdict-neutral collect contract, and the
  units `--split` divides.

A mutation run is green when the tool finished; surviving mutants are listed
for a verdict by the reader, never turned into a failure by a score.
"""

import json
import math
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import place
from .base import Adapter, quote

STATUS_SUFFIX = ".status"  # `<exit file>.status`: the raw status of the tool's process per phase (tool_pipeline)


def status_file(ctx):
    """The file `progon_tool` appends `phase<TAB>exit|signal|unknown<TAB>value<TAB>epoch` lines to."""
    return ctx.exit_file + STATUS_SUFFIX


def tool_pipeline(argv, ctx, stream, phase="main", filters=()):
    """The line that runs a mutation tool: `argv` through the runner's `progon_tool` (its process's raw status into
    `status_file(ctx)` under `phase`), its output (stderr too) through `filters` and `progon_progress` into `stream`,
    and `$?` into the exit file. The final pipe stays open even when the console file can no longer be written."""
    return (
        "{ progon_tool \"%s\" %s %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; }%s | progon_progress"
        " | { if ! cat 2>/dev/null > \"%s\"; then"
        " printf 'progon: could not keep the complete mutation console: %%s\\n' \"%s\" >&2;"
        " cat >/dev/null; fi; }"
    ) % (status_file(ctx), phase, quote(argv), ctx.exit_file, "".join(" | " + f for f in filters), stream, stream)

REPO_PREFIX = "/work/repo/"
RANGE_RE = re.compile(r":\d+-\d+$")  # a `file:first-last` target
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
INITIAL_RUN = "initial-run"  # rawStatus of a test that failed in the tool's initial (unmutated) test run


def initial_failure(name, suite, message, file_path=None, line=None):
    """A test the mutation tool's initial test run reported as failed: a test failure, not infrastructure."""
    return model.new_test(name, model.FAILED, [suite], message=message, filePath=file_path, line=line,
                          rawStatus=INITIAL_RUN)


def read_stream(path):
    """A tool's console output without colour codes, or "" when there is none."""
    path = Path(path)
    return ANSI_RE.sub("", path.read_text(errors="replace")) if path.is_file() else ""


# What a tool's column counts, 1-based: characters (code points), UTF-16 code units (JavaScript's strings: StrykerJS)
# or UTF-8 bytes (gomutants).
CHARACTERS, UTF16, UTF8 = "characters", "utf-16", "utf-8"


def parse_mte(path, file_of=None, columns=CHARACTERS):
    """Read a mutation-testing-elements report: (mutants, unreadable, nameless), as `mte_mutants`. `file_of(key, mutant)` may fix
    up a file path; `columns` is what the tool's columns count."""
    with open(path, encoding="utf-8") as handle:
        document = json.load(handle)
    return mte_mutants(document, path, file_of, columns)


LINE_END = re.compile(r"\r\n|\r|\n")  # the line ends a file's lines are counted by (as `place` counts them)


def character_column(line, column, unit):
    """The 1-based column in characters of `column` (1-based, in `unit`) on the tool's `line`; the column after the
    last character is the line's end. None when it falls inside a character or past the line's end."""
    if unit == CHARACTERS:
        return column if column <= len(line) + 1 else None
    encoding, width = ("utf-8", 1) if unit == UTF8 else ("utf-16-le", 2)
    data = line.encode(encoding, "surrogatepass")
    offset = (column - 1) * width
    if offset > len(data):
        return None
    try:
        return len(data[:offset].decode(encoding)) + 1
    except UnicodeDecodeError:
        return None  # inside a character: no column of the text


def mte_place(mutant, lines, columns=CHARACTERS, text=None):
    """What the shared hook (`mte_fingerprint`) needs of an MTE mutant, as `_place`: `start` and `end` as [line,
    column], the column in characters of the tool's own text (`columns`: what the tool counts; None when the report
    has no such position or it does not fall between two characters of that line), `source` the report's whole text
    of the file (`text`, its `lines` split at every line end; None when the report carries none), and `replacement`:
    the mutant's replacement, "" for `null` (a deletion), None when the report has none (not known). An end at column
    1 of the empty line after the file's last line end is the end of the file."""
    location = mutant.get("location") if isinstance(mutant.get("location"), dict) else {}

    def position(key):
        found = location.get(key)
        if not isinstance(found, dict):
            return None
        line, column = found.get("line"), found.get("column")
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 1 for v in (line, column)):
            return None
        if lines is None:
            return [line, column] if columns == CHARACTERS else None
        if line > len(lines):
            return None
        column = character_column(lines[line - 1], column, columns)
        return None if column is None else [line, column]

    start, end = position("start"), position("end")
    source = text if isinstance(text, str) else None
    if "replacement" in mutant:
        replacement = mutant["replacement"] if mutant["replacement"] is not None else ""
        if not isinstance(replacement, str):
            replacement = None
    else:
        replacement = None
    return {"start": start, "end": end, "source": source, "replacement": replacement}


def mte_fingerprint(mutation, snapshot, from_root=False, scope_of=None):
    """The fingerprint hook (`MutationAdapter.fingerprint`) of the adapters that read a mutation-testing-elements
    report: each mutant with its `_place` (`mte_place`) gets `place.fingerprint` of its span, with the area of the
    whole file.
    The fragment and the area come from the snapshot; the tool's `source` of the file is only checked against it, as
    a whole and once per file: a report whose text of the file is not the snapshot's, to the character, gives no
    fingerprint to any mutant of that file (its columns may point anywhere). No fingerprint either without an end,
    without the tool's source of the file, or with a replacement that is not known. A mutant's `file`
    is relative to the run's working directory, or with `from_root` to the snapshot's root (a tool that names files
    by their path in the container's repository). `scope_of(mutant)` gives the tool's scope of a mutant, when the
    adapter can tell it (else None)."""
    if from_root:
        snapshot = place.Snapshot(snapshot.root)
    agrees = {}  # file -> whether the report's text of it is the snapshot's
    for mutant in mutation.get("mutants") or []:
        found = mutant.get("_place")
        if not found or found["start"] is None or found["end"] is None or found["source"] is None:
            continue
        if mutant["file"] not in agrees:
            tree = snapshot.tree_path(mutant["file"])
            source = snapshot.source(tree) if tree is not None else None
            agrees[mutant["file"]] = source is not None and source.text == found["source"]
        if not agrees[mutant["file"]]:
            continue
        made = place.fingerprint(snapshot, mutant["file"], place.Span(tuple(found["start"]), tuple(found["end"])),
                                 found["replacement"], mutant["mutatorName"],
                                 scope=scope_of(mutant) if scope_of else None)
        if made is not None:
            mutant["fingerprint"] = made


def mte_mutants(document, where, file_of=None, columns=CHARACTERS, broken=None):
    """(mutants, unreadable, nameless) of a mutation-testing-elements report already read (`where` names it in
    errors): each mutant with its `_place` (`mte_place`, its columns counted in `columns`) for the shared fingerprint
    hook; the count of records not of the schema's types (`record_problem`); and of those, the records of no id of
    the plan. A record that cannot be read but has an id is its mutant's result lost (`Pending`, `result lost`), or
    `Ignored` when its status reads so (out of the plan, as the tool left it); one of no id is no mutant at all, only
    counted: a mutant of the plan not listed (the adapter's `unlisted`), unless its status reads `Ignored` (out of the
    plan). The mutants of records that cannot be read also go to the list `broken`, when one is given: their status
    says nothing measured. Its neighbours are read as before. A document that is no report at all, or a file entry
    that is no object or whose mutants are no list, is a ValueError."""
    path = where
    if not isinstance(document, dict) or not isinstance(document.get("files"), dict):
        raise ValueError("%s: not a mutation-testing-elements report (no files)" % path)
    mutants, unreadable, nameless = [], 0, 0
    for key, info in sorted(document["files"].items()):
        if info is None:
            continue
        if not isinstance(info, dict) or not isinstance(info.get("mutants", []), list):
            raise ValueError("%s: the file %r is not a mutation-testing-elements file" % (path, key))
        raw = info.get("source")
        lines = LINE_END.split(raw) if isinstance(raw, str) else None
        source = raw.splitlines() if isinstance(raw, str) else []
        for mutant in info.get("mutants", []):
            problem = record_problem(mutant)
            if problem == NO_ID:
                unreadable += 1
                if not (isinstance(mutant, dict) and mutant.get("status") == "Ignored"):
                    nameless += 1
                continue
            file = file_of(key, mutant) if file_of else key
            if file.startswith(REPO_PREFIX):
                file = file[len(REPO_PREFIX):]
            if problem:
                # what was measured of it is not known (where it is neither), unless the tool left it out of the plan
                unreadable += 1
                why = "its record of the report cannot be read: %s" % problem
                if mutant.get("status") == "Ignored":
                    found = model.new_mutant(mutant["id"], file, "?", "Ignored", 0, status_reason=why)
                else:
                    found = model.new_mutant(mutant["id"], file, "?", "Pending", 0, pending_reason="result lost",
                                             status_reason=why)
                found["_place"] = mte_place({}, lines, columns, raw)
                mutants.append(found)
                if broken is not None:
                    broken.append(found)
                continue
            start = (mutant.get("location") or {}).get("start") or {}
            line = start.get("line") or 0
            # The source line of every mutant: a survivor is matched by it across runs (`show --survived --new`), also
            # against a mutant that was not a survivor then; the report carries the file.
            text = source[line - 1].strip() if 0 < line <= len(source) else None
            found = model.new_mutant(mutant["id"], file, mutant.get("mutatorName") or "?", mutant["status"],
                                     line, start.get("column"), mutant.get("replacement"),
                                     mutant.get("statusReason"), source_line=text)
            end = (mutant.get("location") or {}).get("end") or {}
            if type(end.get("line")) is int and end["line"] >= line:
                found["location"]["end"] = dict(end)
            found["_place"] = mte_place(mutant, lines, columns, raw)
            mutants.append(found)
    return mutants, unreadable, nameless


NO_ID = "it has no id"
MTE_TEXTS = ("mutatorName", "replacement", "statusReason")  # optional texts of a record (`null` read as none)


def record_problem(mutant):
    """Why a mutant record of a mutation-testing-elements report is not of the types its schema gives the fields read
    here, or None: an object with an id (a non-empty string or an integer), a known status, a location that is an
    object whose `start` and `end` are objects of integer `line` and `column`, and texts where texts go. NO_ID when
    the record names no mutant."""
    if not isinstance(mutant, dict):
        return NO_ID
    key = mutant.get("id")
    if isinstance(key, bool) or not isinstance(key, (str, int)) or key == "":
        return NO_ID
    if mutant.get("status") not in model.MUTANT_STATUSES:
        return "unknown status %r" % (mutant.get("status"),)
    location = mutant.get("location", {})
    if location is not None and not isinstance(location, dict):
        return "its location is not an object"
    for end in ("start", "end"):
        position = (location or {}).get(end)
        if position is None:
            continue
        if not isinstance(position, dict):
            return "its location's %s is not an object" % end
        for field in ("line", "column"):
            value = position.get(field)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                return "its location's %s %s is not a number" % (end, field)
    for field in MTE_TEXTS:
        if mutant.get(field) is not None and not isinstance(mutant[field], str):
            return "its %s is not a text" % field
    return None


def unreadable_reason(unreadable, what="the report"):
    """The reason of a result some of whose records could not be read."""
    return "%d record(s) of %s cannot be read" % (unreadable, what)


# The results of a kept run a later run may reuse: a mutant the tests detected. Every other outcome (Survived,
# NoCoverage, an error) is tested again.
REUSED_STATUSES = ("Killed", "Timeout")


def prune_json(path, prune):
    """Rewrite the run's copy `path` of a kept JSON file with `prune(document)` (which returns how many results it
    dropped, and raises ValueError for a shape it does not know); returns that count. A copy that is not JSON, or not
    of the shape `prune` knows, is removed, so the tool starts without it rather than reuse what was not checked."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
        document = json.loads(text)
        if not isinstance(document, dict):
            raise ValueError("not a JSON object")
        dropped = prune(document)
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        return 0
    if document != json.loads(text):  # `prune` may also rewrite what it keeps (Stryker.NET's file keys)
        path.write_text(json.dumps(document), encoding="utf-8")
    return dropped


def prune_mte_report(document):
    """Drop every mutant of a mutation-testing-elements report whose status is not in REUSED_STATUSES, or that has no
    id. ValueError for
    a document that is not such a report (`files` not an object of files with a list of mutants)."""
    files = document.get("files")
    if not isinstance(files, dict) or not all(isinstance(entry, dict) and isinstance(entry.get("mutants"), list)
                                              for entry in files.values()):
        raise ValueError("not a mutation-testing-elements report")  # its schema requires a list of mutants per file
    dropped = 0
    for entry in files.values():
        # a record of no id is no known mutant's: never reused
        kept = [m for m in entry["mutants"] if isinstance(m, dict) and m.get("status") in REUSED_STATUSES
                and m.get("id") not in (None, "")]
        dropped += len(entry["mutants"]) - len(kept)
        entry["mutants"] = kept
    return dropped


def workers(profile):
    """Parallel workers that fit the grant: CPUs, and memory per worker."""
    explicit = profile.options.get("workers")
    if explicit:
        return explicit
    by_cpu = max(1, math.floor(profile.cpu))
    by_memory = max(1, profile.memory_mib // profile.options["worker_memory_mib"])
    return min(by_cpu, by_memory)


class MutationAdapter(Adapter):
    kind = "mutation"
    console_file = "stream.log"  # every mutation adapter writes the tool's console there
    extra_options = {}
    default_worker_memory_mib = 512

    def validate_options(self, options, fail):
        allowed = {"workers", "worker_memory_mib", "install", "args", "since_paths", "since", "baseline"} | set(
            self.extra_options)
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"workers": None, "worker_memory_mib": self.default_worker_memory_mib,
                  "install": self.default_install, "args": [], "since_paths": [], "since": None, "baseline": False}
        for key in ("workers", "worker_memory_mib"):
            if key in options:
                value = options[key]
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    fail(key, "must be a positive integer")
                result[key] = value
        if "install" in options:
            if not isinstance(options["install"], str):
                fail("install", "must be a shell command, or \"\" when the tool is already in the image")
            result["install"] = options["install"]
        if "args" in options:
            args = options["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
                fail("args", "must be a list of tool arguments")
            result["args"] = list(args)
        if "since_paths" in options:
            paths = options["since_paths"]
            if (not isinstance(paths, list) or not all(isinstance(p, str) and p and not p.startswith("/")
                                                       and ".." not in p.split("/") for p in paths)):
                fail("since_paths", "must be a list of directories or globs inside the tree, e.g. [\"src/\"]")
            result["since_paths"] = list(paths)
        if "since" in options:
            ref = options["since"]
            if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
                fail("since", "must be a git ref, e.g. \"origin/main\": the base of the diff a run without targets "
                              "mutates")
            result["since"] = options["since"]
        if "baseline" in options:
            if not isinstance(options["baseline"], bool):
                fail("baseline", "must be true or false")
            result["baseline"] = options["baseline"]
        for key, (checker, default) in self.extra_options.items():
            result[key] = checker(options[key], fail, key) if key in options else default
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key != "default":
                fail(key, "unknown key (known: default)")
        default = selection.get("default", [])
        if not isinstance(default, list) or not all(isinstance(p, str) and p for p in default):
            fail("default", "must be a list of targets")
        return {"default": list(default)}

    def parse_narrowing(self, args, profile):
        for token in args:
            if token.startswith("-"):
                raise UsageError("%s: unknown narrowing argument %s" % (self.name, token))
        return {"targets": list(args) or list(profile.selection["default"]), "since": None}

    def check_mode(self, selection, profile):
        """Refuse what the profile's options would change of the run's mode (`selection["mode"]`: "diff", "targets"
        or "full"); raise UsageError. Default: nothing to refuse."""

    def check_targets(self, selection, profile, files, hidden):
        """Fail on a target that matches nothing in the snapshot. Returns (selection, notes).

        `files`: the snapshot's files {snapshot-relative path: local path}; `hidden`: files the
        profile's `exclude` keeps out of it. Targets come back as the tool takes them (workdir-relative).
        """
        return selection, []

    def apply_since(self, selection, since, profile):
        raise UsageError("%s: --since is not supported (no diff mode); narrow with targets instead" % self.name)

    # The estimate's basis of named targets (estimate.basis_of): its weights are comparable only with the same basis's.
    explicit_basis = "explicit"

    def work_basis(self, selection, profile, explicit, since, files):
        """Only runs weighed on the same basis supply an estimate."""
        from ..estimate import basis_of
        return basis_of(explicit, since, bool(selection.get("lines")), self.explicit_basis)

    def split_units(self, selection, profile, explicit, since, files):
        """The targets `--split` divides, as [(target, weight)] in a stable order.

        `explicit`: the caller named targets (they are in `selection`). `since`: the
        `--since` change set ({"ref", "base", "changes"}) or None. `files`: the
        snapshot's files, {snapshot-relative path: local path}. The weight is an
        estimate of the work in a unit (e.g. source lines); parts are balanced by it.
        A weight of None cannot be counted (it counts as 1, and the run stays out of
        the estimate's history). A unit (target, weight, {item: weight}) says what its
        weight covers: a run or part weighs each item its units cover once; a fourth
        element False keeps its run out of the history (estimate.known).
        Raise UsageError when the units cannot be known without running the tool.
        """
        if explicit:
            return [(target, 1) for target in _unique(t for t in selection["targets"] if not self.shared_target(t))]
        if since is not None:
            raise UsageError("%s: --split of a diff run (--since, or no targets and no --full) needs explicit targets; "
                             "--full --split divides everything" % self.name)
        return self.enumerate_units(selection, profile, files)

    def enumerate_units(self, selection, profile, files):
        """Units when the caller names no targets; by default they are not known without the tool."""
        raise UsageError("%s: --split needs explicit targets: what the tool mutates by default is decided by the "
                         "tool and the project's configuration, which progon does not reproduce" % self.name)

    def shared_target(self, target):
        """A target that belongs to every part (an exclusion pattern), not to one."""
        return False

    def part_selection(self, selection, targets):
        """The selection of one part: its share of the units, plus the targets every part keeps."""
        shared = [t for t in selection["targets"] if self.shared_target(t)]
        return dict(selection, targets=list(targets) + shared)

    def describe_selection(self, selection):
        """The targets; with --since, line ranges are counted instead of listed (the list is in the plan)."""
        targets = selection["targets"]
        if selection.get("since"):
            if targets and all(RANGE_RE.search(t) for t in targets):
                files = {RANGE_RE.sub("", t) for t in targets}
                return "--since %s: %d range(s) in %d file(s)" % (selection["since"]["ref"], len(targets), len(files))
            return ("%s --since %s" % (" ".join(targets), selection["since"]["ref"])).strip()
        return " ".join(targets)

    def preparation(self, profile, ctx):
        return [profile.options["install"]] if profile.options["install"] else []

    def fingerprint(self, mutation, snapshot):
        """Give the mutants of `mutation` (the part `collect` returned) their `fingerprint`, built with
        `place.fingerprint` from the run's snapshot (`snapshot`, a `place.Snapshot`) and what `collect` left in a
        mutant's `_place`. Called after `collect`, while the snapshot is still there; the core removes every `_place`
        afterwards. A mutant that cannot have one gets none. Default: nothing, so no mutant of this adapter can be
        accepted."""


def _unique(items):
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def string_option(value, fail, key):
    if not isinstance(value, str) or not value:
        fail(key, "must be a non-empty string")
    return value


VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}")  # the whole value (fullmatch)
TOOL_VERSION_MAX = 80  # characters of a recorded tool version kept for the report


def version_option(value, fail, key):
    """`version`: the tool's version to install, as its package index names it (`3.10.0`, `v0.7.4`, `latest` for Go)."""
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        fail(key, "must be a version, e.g. \"3.10.0\" (letters, digits, . + ! _ -)")
    return value


def pip_install(package, version=None):
    """The default install of a Python tool: its latest release (`--upgrade`: an older one the image or a prepare step
    brought would satisfy the bare name), or `version` when the profile pins one."""
    return "python3 -m pip install --user --quiet --disable-pip-version-check %s" % (
        "%s==%s" % (package, version) if version else "--upgrade " + package)


def recorded_version(path, prefix=""):
    """The tool version the runner recorded in the file `path` (its first line, without `prefix`), or None: written by
    the run's tool, so only a short line of printable characters is taken."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            line = handle.readline(TOOL_VERSION_MAX * 4).strip()
    except OSError:
        return None
    if prefix and line.startswith(prefix):
        line = line[len(prefix):].strip()
    if not line or len(line) > TOOL_VERSION_MAX or not line.isprintable():
        return None
    return line


def mutants_progress_line(done, total, survived):
    """The mutants.tsv line; unknown values are written as empty fields."""
    return "%s\t%s\t%s" % (done, "" if total is None else total, survived)


def read_report_or_none(path, file_of=None, columns=CHARACTERS):
    """(mutants, unreadable, nameless) of the report at `path` (`parse_mte`), None when there is no file."""
    path = Path(path)
    if not path.is_file():
        return None
    return parse_mte(path, file_of, columns)
