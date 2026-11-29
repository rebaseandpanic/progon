"""The acceptance set (e2e/README.md): run the projects of e2e/ through progon on the VMs, compare with expectations.

    python3 client/scripts/e2e_check.py [name...]        the whole set over the pool, or the named projects
    python3 client/scripts/e2e_check.py --each-vm        the whole set on each configured VM alone
    (e2e/run.sh is the entry point)

The set is the rows `e2e/matrix.toml` lists (`project kind [args]`); each project has `e2e/expect/<name>.toml` with
its rows and what its tests are designed to give, and `e2e/.progon/<name>.toml`. Before anything runs, the set
must be whole: every listed row has its expectation and no expectation is unlisted, every adapter of progon runs in
at least one row, and every image with a tag is resolved to the digest the registry serves now (profiles with the
digest go to e2e/.work/profiles/). Every row is started with `--profile <that file> --background --keep`, all are
waited for with one `progon wait`, and each run is compared with its row: its identity (run id, project, kind,
adapter, selection, pinned commit), that its runner started, the verdict and counters of its summary and progon's
exit, the counted tests, failures and skips of report.json, its failed stages, the versions its preparation
printed, and for a mutation run every mutant against the tool's own report of the same run. A mismatch a row's
`known` names exactly (a defect of progon already filed) is printed apart and fails nothing; a known mismatch that
is not seen any more fails, as any other mismatch does. The whole set must also have run on every configured VM.

Exit 0: every row matches, known mismatches aside; 1: a mismatch; 2: the set cannot run (not whole, not understood,
an image not resolved, a row progon refused to start, no VM configured).
"""

import fnmatch
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent
REPO = CLIENT.parent
E2E = REPO / "e2e"
sys.path.insert(0, str(CLIENT))

from progon import model, store  # noqa: E402  (the checkout's client, the one the runs use)

PROGON = CLIENT / "bin" / "progon"
QUOTA_WAIT = 3600
VERSION_MARK = "e2e-version:"
VERSION_RE = re.compile(r"\d+\.\d+")
STARTED = re.compile(r"^started (\S+) in the background$")
SUMMARY_HEAD = re.compile(r"^progon \S+ \S+: (.+)$")
TOTAL_RE = re.compile(r"^total: (\d+) passed, (\d+) failed(?:, (\d+) skipped)?")
MUTATION_LINE_RE = re.compile(r"^mutation: .*?(\d+) killed, (\d+) survived(?:, (\d+) timeout)?(?:, (\d+) no coverage)?")
RUNNER_STAGES = {"since", "fixture", "preparation", "since-repo", "test", "finalize", "baseline"}
STATUSES = ("Killed", "Survived", "NoCoverage", "CompileError", "RuntimeError", "Timeout", "Ignored", "Pending")

TOP_KEYS = {"project", "source", "workspace", "row"}
SOURCE_KEYS = {"url", "commit"}
WORKSPACE_KEYS = {"copy", "file", "line", "text"}
ROW_KEYS = {"kind", "args", "verdict", "exit", "passed", "failed", "skipped", "min_passed", "failure", "skip",
            "failed_stages", "stage_reason", "versions", "statuses", "killed_lines", "timeout_lines",
            "survived_lines", "survived_allowed", "absent_lines", "absent_files", "known", "note"}
FAILURE_KEYS = {"name", "suite", "file", "line", "message"}
SKIP_KEYS = {"name", "suite", "reason"}
BOUND_KEYS = {"min", "max"}
KNOWN_KEYS = {"reason", "mismatches", "evidence"}


class SetError(Exception):
    """The set cannot run as written (exit 2)."""


# -- expectations ---------------------------------------------------------------------------------------------------

def _check_keys(table, allowed, where):
    if not isinstance(table, dict):
        raise SetError("%s: expected a table" % where)
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise SetError("%s: unknown key(s) %s (known: %s)" % (where, ", ".join(unknown), ", ".join(sorted(allowed))))


def _strings(table, key, here):
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SetError("%s: `%s` is a list of strings" % (here, key))


def row_key(project, row):
    """The row's place in the matrix: `project kind args...`."""
    return " ".join([project, row["kind"], *row.get("args", [])])


def parse_expectations(document, where):
    """The rows of one expectation document: [(project, row, source, workspace)]; SetError when not understood."""
    _check_keys(document, TOP_KEYS, where)
    project = document.get("project")
    if not isinstance(project, str) or not project:
        raise SetError("%s: `project` (the profile's name) is required" % where)
    source = document.get("source")
    if source is not None:
        _check_keys(source, SOURCE_KEYS, where + ": source")
    workspace = document.get("workspace")
    if workspace is not None:
        _check_keys(workspace, WORKSPACE_KEYS, where + ": workspace")
    if source is not None and workspace is not None:
        raise SetError("%s: a project has a source or a workspace, not both" % where)
    rows = document.get("row")
    if not isinstance(rows, list) or not rows:
        raise SetError("%s: at least one [[row]] is required" % where)
    result = []
    for number, row in enumerate(rows, 1):
        here = "%s: row %d" % (where, number)
        _check_keys(row, ROW_KEYS, here)
        for key in ("kind", "verdict"):
            if not isinstance(row.get(key), str):
                raise SetError("%s: `%s` is required" % (here, key))
        if not isinstance(row.get("exit"), int):
            raise SetError("%s: `exit` is required" % here)
        for key in ("args", "versions", "killed_lines", "timeout_lines", "survived_lines", "survived_allowed",
                    "absent_lines", "absent_files", "failed_stages"):
            _strings(row, key, here)
        if not row.get("versions") and not row.get("failed_stages"):
            raise SetError("%s: `versions` (the tools whose version the run must print) is required" % here)
        for failure in row.get("failure", []):
            _check_keys(failure, FAILURE_KEYS, here + ": failure")
            if "name" not in failure:
                raise SetError("%s: a failure needs `name`" % here)
        for skip in row.get("skip", []):
            _check_keys(skip, SKIP_KEYS, here + ": skip")
            if "name" not in skip:
                raise SetError("%s: a skip needs `name`" % here)
        for status, bound in row.get("statuses", {}).items():
            if status not in STATUSES:
                raise SetError("%s: unknown mutant status %r (known: %s)" % (here, status, ", ".join(STATUSES)))
            _check_keys(bound, BOUND_KEYS, "%s: statuses.%s" % (here, status))
        if "known" in row:
            known = row["known"]
            _check_keys(known, KNOWN_KEYS, here + ": known")
            if not isinstance(known.get("reason"), str) or not known["reason"]:
                raise SetError("%s: known needs `reason`" % here)
            _strings(known, "mismatches", here + ": known")
            if not known.get("mismatches"):
                raise SetError("%s: known needs `mismatches`, each mismatch it explains, word for word" % here)
        result.append((project, row, source, workspace))
    return result


def _effective_adapter(profile, kind):
    return ((profile.get("kind") or {}).get(kind) or {}).get("adapter") or (profile.get("defaults") or {}).get("adapter")


def load(names, directory=None, profiles=None, matrix=None, adapters=None):
    """[(project, row, source, workspace, profile path)] of the whole set, or of the named projects. SetError when the
    set is not whole: an expectation without a profile or the reverse, a row of the matrix without an expectation
    or the reverse (or twice), an adapter of progon that no row of the matrix runs."""
    directory = Path(directory or E2E / "expect")
    profiles = Path(profiles or E2E / ".progon")
    matrix = Path(matrix or E2E / "matrix.toml")
    files = {f.stem: f for f in sorted(directory.glob("*.toml"))}
    profile_files = {f.stem: f for f in sorted(profiles.glob("*.toml"))}
    unpaired = sorted(set(files) ^ set(profile_files))
    if unpaired:
        raise SetError("each project needs both an expectation file and a profile; one is missing for: %s"
                       % ", ".join(unpaired))
    all_rows = []
    for path in files.values():
        with path.open("rb") as handle:
            try:
                document = tomllib.load(handle)
            except tomllib.TOMLDecodeError as exc:
                raise SetError("%s: %s" % (path.name, exc)) from None
        found = parse_expectations(document, path.name)
        if found[0][0] != path.stem:
            raise SetError("%s: `project` must be %r, the name of its file" % (path.name, path.stem))
        all_rows += [(project, row, source, workspace, profile_files[path.stem])
                     for project, row, source, workspace in found]
    with matrix.open("rb") as handle:
        listed = tomllib.load(handle).get("rows")
    if not isinstance(listed, list) or not all(isinstance(r, str) for r in listed):
        raise SetError("%s: `rows` is the list of `project kind [args]` of the set" % matrix.name)
    keys = Counter(row_key(r[0], r[1]) for r in all_rows)
    problems = ["listed twice in %s: %s" % (matrix.name, k) for k, n in Counter(listed).items() if n > 1]
    problems += ["an expectation row twice: %s" % k for k, n in keys.items() if n > 1]
    problems += ["in %s, no expectation row: %s" % (matrix.name, k) for k in listed if k not in keys]
    problems += ["an expectation row not in %s: %s" % (matrix.name, k) for k in keys if k not in listed]
    if problems:
        raise SetError("the set is not whole:\n  " + "\n  ".join(problems))
    if adapters is None:
        from progon.adapters import adapter_names
        adapters = set(adapter_names())
    used = set()
    for project, row, _, _, profile in all_rows:
        with profile.open("rb") as handle:
            used.add(_effective_adapter(tomllib.load(handle), row["kind"]))
    missing = sorted(set(adapters) - used)
    if missing:
        raise SetError("adapter(s) that no row of the set runs: %s" % ", ".join(missing))
    if names:
        unknown = [n for n in names if n not in files]
        if unknown:
            raise SetError("no project named: %s (known: %s)" % (", ".join(unknown), ", ".join(sorted(files))))
        return [r for r in all_rows if r[0] in names]
    return all_rows


# -- comparison -----------------------------------------------------------------------------------------------------

def counted(report):
    """The tests that count in totals (client/docs/model.md, "Counting")."""
    return [t for t in report["results"]["tests"] if model.is_counted(t)]


def counts(report):
    tests = counted(report)
    return {status: sum(1 for t in tests if t["status"] == status)
            for status in (model.PASSED, model.FAILED, model.SKIPPED)}


def first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def summary_label(summary):
    """The verdict on the summary's first line, `progon <project> <kind>: <LABEL> (...)`; None when not there."""
    match = SUMMARY_HEAD.match(first_line(summary))
    if not match:
        return None
    rest = match.group(1)  # `<LABEL> (<selection>, <vm>, <seconds>)`; the selection may hold parentheses itself
    if rest.startswith("NOT GREEN (") and ")" in rest:
        return rest[:rest.index(")") + 1]  # the one label with parentheses of its own
    return rest.split(" (", 1)[0]


def same_path(wanted, found):
    """Whether `found` is `wanted` or ends with it, compared by whole path components (`src/a.js` is not
    `other_src/a.js`)."""
    if not found:
        return False
    want = [p for p in posixpath.normpath(wanted).split("/") if p not in ("", ".")]
    got = [p for p in posixpath.normpath(found).split("/") if p not in ("", ".")]
    return len(got) >= len(want) and got[len(got) - len(want):] == want


def _matches(test, wanted):
    """`name` exactly, or its start when it ends with `*` (a parameterized test the frameworks name each their way);
    `suite`, when given, is a part of the suite."""
    name = wanted["name"]
    named = test["name"].startswith(name[:-1]) if name.endswith("*") else test["name"] == name
    return named and ("suite" not in wanted or wanted["suite"] in model.suite_key(test))


def _assign(wanted_list, tests):
    """Each expected entry to a test of its own, in order: [(wanted, test or None)], and the tests left over."""
    left = list(tests)
    pairs = []
    for wanted in wanted_list:
        found = next((t for t in left if _matches(t, wanted)), None)
        if found is not None:
            left.remove(found)
        pairs.append((wanted, found))
    return pairs, left


def _mutants(report):
    return (report.get("mutation") or {}).get("mutants") or []


def _place(mutant):
    return "%s:%s" % (mutant.get("file"), (mutant.get("location") or {}).get("start", {}).get("line"))


def _on(wanted, place):
    """Whether `place` (`file:line`) is `wanted`, whose file is compared by whole path components."""
    path, _, line = wanted.rpartition(":")
    found_path, _, found_line = place.rpartition(":")
    return found_line == line and same_path(path, found_path)


def _has_version(tool, found):
    for value in found:
        name, _, version = value.partition(" ")
        if name == tool and VERSION_RE.search(version):
            return True
    return False


def compare(row, report, exit_code, summary, found_versions):
    """The mismatches of a finished run against its row, one line each; [] when it matches."""
    if report is None:
        return ["no report: the run left no report.json (exit %s)" % exit_code]
    problems = []
    label = summary_label(summary)
    if label != row["verdict"]:
        problems.append("verdict: expected %s, got %s" % (row["verdict"], label))
    if exit_code != row["exit"]:
        problems.append("exit: expected %d, got %s" % (row["exit"], exit_code))
    failed_stages = [s["name"] for s in report.get("stages", []) if s.get("status") == "fail"]
    expected_stages = row.get("failed_stages", [])
    if sorted(failed_stages) != sorted(expected_stages):
        problems.append("failed stages: expected %s, got %s" % (", ".join(expected_stages) or "none",
                                                                ", ".join(failed_stages) or "none"))
    if "stage_reason" in row:
        texts = [" ".join([s.get("reason") or "", *(s.get("tail") or [])]) for s in report.get("stages", [])
                 if s.get("status") == "fail"]
        if not any(row["stage_reason"] in text for text in texts):
            problems.append("stage reason: no failed stage says %r" % row["stage_reason"])
    got = counts(report)
    for key, status in (("passed", model.PASSED), ("failed", model.FAILED), ("skipped", model.SKIPPED)):
        if key in row and got[status] != row[key]:
            problems.append("%s: expected %d, got %d" % (key, row[key], got[status]))
    if "min_passed" in row and got[model.PASSED] < row["min_passed"]:
        problems.append("passed: expected at least %d, got %d" % (row["min_passed"], got[model.PASSED]))
    problems += _compare_summary(row, report, summary)
    tests = counted(report)
    failures = [t for t in tests if t["status"] == model.FAILED]
    if "failure" in row:
        pairs, extra = _assign(row["failure"], failures)
        for wanted, test in pairs:
            if test is None:
                problems.append("failure %s: not among the failed tests" % wanted["name"])
                continue
            if "file" in wanted and not same_path(wanted["file"], test.get("filePath")):
                problems.append("failure %s: file expected %s, got %s" % (wanted["name"], wanted["file"],
                                                                           test.get("filePath")))
            if "line" in wanted and test.get("line") != wanted["line"]:
                problems.append("failure %s: line expected %d, got %s" % (wanted["name"], wanted["line"],
                                                                           test.get("line")))
            if "message" in wanted and wanted["message"] not in first_line(test.get("message")):
                problems.append("failure %s: first message line expected to contain %r, got %r"
                                % (wanted["name"], wanted["message"], first_line(test.get("message"))))
        if extra:
            problems.append("failures not expected: %s" % ", ".join("%s (%s)" % (t["name"], model.suite_key(t))
                                                                      for t in extra))
    skipped = [t for t in tests if t["status"] == model.SKIPPED]
    pairs, _ = _assign(row.get("skip", []), skipped)
    for wanted, test in pairs:
        if test is None:
            problems.append("skip %s: not among the skipped tests" % wanted["name"])
        elif "reason" in wanted and wanted["reason"] not in (test.get("message") or ""):
            problems.append("skip %s: reason expected to contain %r, got %r"
                            % (wanted["name"], wanted["reason"], first_line(test.get("message"))))
    problems += _compare_mutants(row, report)
    for tool in row.get("versions", []):
        if not _has_version(tool, found_versions):
            problems.append("versions: the run printed no version of %s" % tool)
    return problems


def _compare_summary(row, report, summary):
    """What the agent reads: the summary's totals, FAIL lines and mutation line agree with the report."""
    problems = []
    lines = (summary or "").splitlines()
    total = next((TOTAL_RE.match(l) for l in lines if TOTAL_RE.match(l)), None)
    got = counts(report)
    if total and any(k in row for k in ("passed", "failed", "skipped")):
        shown = (int(total.group(1)), int(total.group(2)), int(total.group(3) or 0))
        wanted = (got[model.PASSED], got[model.FAILED], got[model.SKIPPED])
        if shown != wanted:
            problems.append("summary total: %d passed, %d failed, %d skipped, the report counts %d, %d, %d"
                            % (shown + wanted))
    for wanted in row.get("failure", []):
        name = wanted["name"].rstrip("*")
        if not any(l.startswith("FAIL ") and name in l for l in lines):
            problems.append("summary: no FAIL line names %s" % wanted["name"])
    mutation = next((MUTATION_LINE_RE.match(l) for l in lines if MUTATION_LINE_RE.match(l)), None)
    if _mutants(report) and mutation:
        statuses = Counter(m.get("status") for m in _mutants(report))
        shown = tuple(int(g or 0) for g in mutation.groups())
        wanted = (statuses["Killed"], statuses["Survived"], statuses["Timeout"], statuses["NoCoverage"])
        if shown != wanted:
            problems.append("summary mutation: %d killed, %d survived, %d timeout, %d no coverage; the report has "
                            "%d, %d, %d, %d" % (shown + wanted))
    return problems


def _compare_mutants(row, report):
    problems = []
    mutants = _mutants(report)
    by_status = {status: [m for m in mutants if m.get("status") == status] for status in STATUSES}
    for status, bound in row.get("statuses", {}).items():
        number = len(by_status[status])
        if "min" in bound and number < bound["min"]:
            problems.append("mutants %s: expected at least %d, got %d" % (status, bound["min"], number))
        if "max" in bound and number > bound["max"]:
            problems.append("mutants %s: expected at most %d, got %d (%s)" % (
                status, bound["max"], number, ", ".join(sorted(_place(m) for m in by_status[status]))))
    places = {status: [_place(m) for m in found] for status, found in by_status.items()}
    undetected = places["Survived"] + places["NoCoverage"]
    tried = [_place(m) for m in mutants if m.get("status") != "Ignored"]  # Ignored: the tool left it out, not run
    for key, status in (("killed_lines", "Killed"), ("timeout_lines", "Timeout"), ("survived_lines", "Survived")):
        for wanted in row.get(key, []):
            if not any(_on(wanted, p) for p in places[status]):
                problems.append("%s: no %s mutant on %s" % (key, status, wanted))
    if "survived_allowed" in row:
        outside = sorted({p for p in undetected if not any(_on(w, p) for w in row["survived_allowed"])})
        if outside:
            problems.append("survived_allowed: undetected mutants where the tests should kill: %s" % ", ".join(outside))
    for wanted in row.get("absent_lines", []):
        if any(_on(wanted, p) for p in tried):
            problems.append("absent_lines: a mutant on %s, outside what the run selects" % wanted)
    for wanted in row.get("absent_files", []):
        if any(same_path(wanted, p.rpartition(":")[0]) for p in tried):
            problems.append("absent_files: a mutant in %s, outside what the run selects" % wanted)
    return problems


# -- the tool's own report ------------------------------------------------------------------------------------------

GOMUTANTS_STATUS = {"KILLED": "Killed", "LIVED": "Survived", "NOT COVERED": "NoCoverage", "NOT VIABLE": "CompileError",
                    "TIMED OUT": "Timeout", "SKIPPED": "Ignored"}
MUTMUT_STATUS = {"killed": "Killed", "survived": "Survived", "no tests": "NoCoverage", "timeout": "Timeout",
                 "suspicious": "Timeout", "segfault": "RuntimeError", "not checked": "Pending", "skipped": "Ignored",
                 "caught by type check": "CompileError"}


def _repo_path(path, root="/work/repo"):
    path = posixpath.normpath(path)
    return path[len(root) + 1:] if path.startswith(root + "/") else path


def native_mutants(adapter, results, targets=()):
    """[(identity, status)] of the mutants the tool's own report of the run lists, its statuses mapped as the model
    names them (client/docs/model.md, "Mutants"); the identity is `file:line`, or the mutant's name for mutmut, whose
    report has no place. A mutant the tool lists without having been asked for it is left out, as the model leaves it
    out: mutmut's "not checked" outside the run's targets, Cosmic Ray's mutant skipped by its git filter (--since).
    None when the run kept no such report; ValueError when it cannot be read."""
    results = Path(results)
    if adapter in ("stryker-js", "stryker-net"):
        if adapter == "stryker-js":
            path = results / "stryker-js" / "mutation.json"
        else:  # Stryker.NET writes it under its output directory, in a folder named after the time
            found = sorted((results / "stryker-net").rglob("mutation-report.json")) if (results / "stryker-net").is_dir() else []
            path = found[-1] if found else None
        if path is None or not path.is_file():
            return None
        document = json.loads(path.read_text())
        return [("%s:%s" % (_repo_path(name), m["location"]["start"]["line"]), m["status"])
                for name, entry in document.get("files", {}).items() for m in entry.get("mutants", [])]
    if adapter == "gomutants":
        path = results / "gomutants" / "gomutants.json"
        if not path.is_file():
            return None
        document = json.loads(path.read_text())
        return [("%s:%s" % (m["id"].split(":", 1)[0], m["line"]),
                 GOMUTANTS_STATUS.get(m["status"].replace("_", " "), m["status"]))
                for entry in document.get("files") or [] for m in entry.get("mutations") or []]
    if adapter == "mutmut":
        path = results / "mutmut" / "results.txt"
        if not path.is_file():
            return None
        found = []
        for line in path.read_text(errors="replace").splitlines():
            name, sep, status = line.strip().rpartition(": ")
            status = status.strip()
            if not sep or not name:
                continue
            if status == "not checked" and targets and not _named(name, targets):
                continue  # outside the run's names: not selected, rather than not measured
            found.append((name, MUTMUT_STATUS.get(status, "Pending" if status == "not checked" else status)))
        return found
    if adapter == "cosmic-ray":
        path = results / "cosmic-ray" / "dump.jsonl"
        if not path.is_file():
            return None
        found = []
        for line in path.read_text(errors="replace").splitlines():
            if not line.strip():
                continue
            item, result = json.loads(line)
            result = result or {}
            worker, test, output = result.get("worker_outcome"), result.get("test_outcome"), result.get("output")
            if worker == "skipped" and (output or "").startswith("Filtered git"):
                continue  # cr-filter-git for --since: outside the change
            if worker is None:
                status = "Pending"
            elif worker == "normal" and test in ("killed", "survived"):
                # Cosmic Ray records a timed-out test run as killed with the output `timeout`
                status = "Survived" if test == "survived" else "Timeout" if output == "timeout" else "Killed"
            elif worker in ("skipped", "no-test"):
                status = "Ignored"
            else:
                status = "RuntimeError"
            for mutation in item.get("mutations") or []:
                found.append(("%s:%s" % (mutation["module_path"], mutation["start_pos"][0]), status))
        return found
    return None


def _named(name, targets):
    """Whether `mutmut run <targets>` picks the mutant `name`: by equality or fnmatch, as mutmut filters."""
    return name in targets or any(fnmatch.fnmatch(name, pattern) for pattern in targets)


def compare_native(adapter, report, results):
    """The mutants of the report against the tool's own report of the same run: the same number of each status on
    each place (or name), so that a mutant lost, doubled or given another status is a mismatch, whatever the tool's
    version and operators. [] when they agree; a mismatch when the tool's report is missing."""
    if not _mutants(report):
        return []
    targets = ((report or {}).get("meta") or {}).get("targets") or []
    try:
        native = native_mutants(adapter, results, targets)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        return ["mutants: the tool's own report of the run cannot be read: %s: %s" % (type(exc).__name__, exc)]
    if native is None:
        return ["mutants: the tool's own report of the run is not in its results"]
    by_name = adapter == "mutmut"
    lines = []
    if by_name and targets:  # a run that mutated beyond its names: mutmut gives no place, so the name tells
        outside = sorted({name for name, status in native if status != "Pending" and not _named(name, targets)})
        if outside:
            lines.append("mutants: run outside the run's targets %s: %s" % (" ".join(targets), ", ".join(outside)))
    ours = Counter((m.get("id") if by_name else _place(m), m.get("status")) for m in _mutants(report))
    theirs = Counter(native)
    if ours == theirs:
        return lines
    missing = theirs - ours
    extra = ours - theirs
    if missing:
        lines.append("mutants not in the report as the tool reported them: %s" % ", ".join(
            "%s %s%s" % (place, status, " x%d" % n if n > 1 else "") for (place, status), n in sorted(missing.items())))
    if extra:
        lines.append("mutants in the report the tool did not report so: %s" % ", ".join(
            "%s %s%s" % (place, status, " x%d" % n if n > 1 else "") for (place, status), n in sorted(extra.items())))
    return lines


# -- identity, the runner, versions ---------------------------------------------------------------------------------

def versions(text):
    """The `e2e-version: <tool> <version>` lines of a preparation log, in order, without repeats."""
    seen = []
    for line in (text or "").splitlines():
        if line.startswith(VERSION_MARK):
            value = line[len(VERSION_MARK):].strip()
            if value and value not in seen:
                seen.append(value)
    return seen


def split_known(row, problems):
    """(known, new): the mismatches the row's `known` names word for word (a defect of progon already filed), and
    the others; a named mismatch that did not happen is a new one: the defect is gone or changed, and the
    expectation must say so."""
    named = (row.get("known") or {}).get("mismatches", [])
    known = [p for p in problems if p in named]
    new = [p for p in problems if p not in named]
    new += ["known mismatch not seen (%s): %s" % (row["known"]["reason"], p) for p in named if p not in problems]
    return known, new


def known_evidence(row, report):
    """A mismatch when the row's known defect names evidence that no failed stage of the run shows."""
    evidence = (row.get("known") or {}).get("evidence")
    if not evidence or report is None:
        return []
    texts = [" ".join([s.get("reason") or "", *(s.get("tail") or [])]) for s in report.get("stages", [])
             if s.get("status") == "fail"]
    if any(evidence in text for text in texts):
        return []
    return ["known defect's evidence %r is not in the run's failed stages: another failure" % evidence]


def identity(row, project, run_id, report, state, adapter, source):
    """Mismatches when the run is not the row's, or its runner never started: another run id, project, kind,
    adapter, selection or pinned commit, a state that did not finish, no grant or no stage of the runner."""
    if report is None:
        return []
    meta = report.get("meta") or {}
    problems = []
    if meta.get("run_id") != run_id:
        problems.append("run: the report is of run %s, not %s" % (meta.get("run_id"), run_id))
    if (meta.get("project"), meta.get("kind")) != (project, row["kind"]):
        problems.append("run: expected %s %s, got %s %s" % (project, row["kind"], meta.get("project"), meta.get("kind")))
    if meta.get("adapter") != adapter:
        problems.append("run: expected adapter %s, got %s" % (adapter, meta.get("adapter")))
    selection = " ".join([meta.get("selection") or "", *(meta.get("targets") or [])])
    for arg in row.get("args", []):
        # a line range is shown as the adapter selects it (Stryker.NET: characters); its file must be named
        named = re.sub(r":\d+-\d+$", "", arg)
        if not arg.startswith("-") and named not in selection:
            problems.append("run: its selection %r does not name %s" % (meta.get("selection"), arg))
    if source is not None:
        heads = [r.get("head") or "" for r in (meta.get("snapshot") or {}).get("repositories", [])]
        if not any(h and source["commit"].startswith(h[:12]) for h in heads):
            problems.append("run: the snapshot is of %s, not the pinned %s" % (", ".join(heads), source["commit"][:12]))
    if state.get("status") != "finished":
        problems.append("run: its state is %s, not finished" % state.get("status"))
    if not started(report):
        problems.append("runner: no grant or no stage of the runner: the run did not reach a VM's runner")
    return problems


def started(report):
    """Whether the run reached a runner on a VM: a grant and a stage the runner writes."""
    meta = (report or {}).get("meta") or {}
    return bool(meta.get("grant_id")) and any(s.get("name") in RUNNER_STAGES for s in (report or {}).get("stages", []))


def vm_coverage(results, hosts):
    """A mismatch per configured VM (vm1, vm2, ...) on which no row's runner started."""
    ran = {((r["report"] or {}).get("meta") or {}).get("vm") for r in results if started(r["report"])}
    return ["vm%d (%s): no row of the set ran on it" % (number, host)
            for number, host in enumerate(hosts, 1) if "vm%d" % number not in ran]


# -- images ---------------------------------------------------------------------------------------------------------

def _registry(reference):
    """(registry, repository, tag) of an image reference with a tag; None when it has a digest already."""
    if "@sha256:" in reference:
        return None
    name, _, tag = reference.rpartition(":") if ":" in reference.rsplit("/", 1)[-1] else (reference, None, "latest")
    first = name.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        registry, repository = first, name.split("/", 1)[1]
    else:
        registry, repository = "registry-1.docker.io", name if "/" in name else "library/" + name
    return registry, repository, tag


MANIFEST_TYPES = ", ".join(["application/vnd.oci.image.index.v1+json",
                            "application/vnd.docker.distribution.manifest.list.v2+json",
                            "application/vnd.oci.image.manifest.v1+json",
                            "application/vnd.docker.distribution.manifest.v2+json"])


def resolve_digest(reference, opener=urllib.request.urlopen):
    """The digest the registry serves now for `reference` (`name:tag`), asked the way the registry API v2 says
    (an anonymous token when the registry asks for one). SetError when it cannot be told."""
    parts = _registry(reference)
    if parts is None:
        return reference.split("@", 1)[1]
    registry, repository, tag = parts
    url = "https://%s/v2/%s/manifests/%s" % (registry, repository, tag)
    headers = {"Accept": MANIFEST_TYPES}
    for _ in range(2):
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with opener(request, timeout=30) as response:
                digest = response.headers.get("Docker-Content-Digest")
                if digest:
                    return digest
                raise SetError("%s: the registry named no digest" % reference)
        except urllib.error.HTTPError as exc:
            challenge = exc.headers.get("WWW-Authenticate", "") if exc.code == 401 else ""
            fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
            if not fields.get("realm") or "Authorization" in headers:
                raise SetError("%s: the registry answered %d" % (reference, exc.code)) from None
            token_url = "%s?service=%s&scope=%s" % (fields["realm"], fields.get("service", ""),
                                                    fields.get("scope", "repository:%s:pull" % repository))
            with opener(urllib.request.Request(token_url), timeout=30) as response:
                token = json.loads(response.read().decode()).get("token")
            headers = dict(headers, Authorization="Bearer %s" % token)
        except (urllib.error.URLError, OSError) as exc:
            raise SetError("%s: cannot ask its registry for the current digest: %s" % (reference, exc)) from None
    raise SetError("%s: the registry refused the token" % reference)


IMAGE_LINE = re.compile(r'^(\s*image\s*=\s*)"([^"]+)"', re.M)
ROOT_LINE = re.compile(r'^(\s*root\s*=\s*)"([^"]+)"', re.M)


def pin_images(profile, target, resolve=resolve_digest):
    """A copy of `profile` in `target` whose images are pinned to the digest their tags have now, and whose `root`
    is absolute (so the copy works from elsewhere); [(image, digest)] it pinned. A cached `:latest` on a VM is thus
    never what a run uses after a newer one is out."""
    text = Path(profile).read_text()
    pinned = []

    def image(match):
        reference = match.group(2)
        digest = resolve(reference)
        pinned.append((reference, digest))
        name = reference.split("@", 1)[0]
        name = name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name
        return '%s"%s@%s"' % (match.group(1), name, digest)

    def root(match):
        return '%s"%s"' % (match.group(1), (Path(profile).parent / match.group(2)).resolve())

    text = IMAGE_LINE.sub(image, text)
    text = ROOT_LINE.sub(root, text) if ROOT_LINE.search(text) else text
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return pinned


# -- output ---------------------------------------------------------------------------------------------------------

def expected_text(row):
    parts = [row["verdict"]]
    parts += ["%s %d" % (k, row[k]) for k in ("passed", "failed", "skipped") if k in row]
    if "min_passed" in row:
        parts.append("passed >= %d" % row["min_passed"])
    return ", ".join(parts)


def got_text(report, label):
    if report is None:
        return "no report"
    got = counts(report)
    text = "%s, passed %d, failed %d, skipped %d" % (label, got["passed"], got["failed"], got["skipped"])
    mutants = _mutants(report)
    if mutants:
        numbers = Counter(m.get("status") for m in mutants)
        text += ", mutants " + ", ".join("%d %s" % (numbers[s], s) for s in STATUSES if numbers[s])
    return text


def table(results):
    """`project · kind · expected · got · versions`, then each row's mismatches and its run."""
    lines = []
    for r in results:
        row = r["row"]
        meta = (r["report"] or {}).get("meta") or {}
        known = r.get("known") or []
        lines.append("%s %s · %s%s · expected %s · got %s · versions %s" % (
            "FAIL" if r["problems"] else "KNOWN" if known else "ok  ", r["project"], row["kind"],
            (" " + " ".join(row.get("args", []))) if row.get("args") else "", expected_text(row),
            got_text(r["report"], summary_label(r["summary"])), "; ".join(r["versions"]) or "none"))
        lines += ["       %s" % p for p in r["problems"]]
        if known:
            lines.append("       known (%s):" % row["known"]["reason"])
            lines += ["         %s" % p for p in known]
        lines.append("       run %s%s%s" % (r["run_id"], " on %s" % meta["vm"] if meta.get("vm") else "",
                                           "; images " + ", ".join("%s@%s" % i for i in r.get("images", []))
                                           if r.get("images") else ""))
    return lines


# -- running --------------------------------------------------------------------------------------------------------

def _git(*argv):
    subprocess.run(["git", *argv], check=True, capture_output=True, text=True)


def prepare_source(project, source):
    """An external repository at its pinned commit in e2e/.work/<project>, its profile's root."""
    target = E2E / ".work" / project
    if not (target / ".git").is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", source["url"], str(target))
    subprocess.run(["git", "-C", str(target), "fetch", "--quiet", "origin", source["commit"]], capture_output=True)
    _git("-C", str(target), "checkout", "--quiet", "--force", "--detach", source["commit"])
    _git("-C", str(target), "clean", "-qfdx")


def prepare_workspace(project, workspace):
    """A git repository in e2e/.work/<project>: the files of `copy` committed as its base, then line `line` of
    `file` replaced by `text` in the working tree: the one change a `--since HEAD` row selects."""
    target = E2E / ".work" / project
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(REPO / workspace["copy"], target, ignore=shutil.ignore_patterns("__pycache__", "node_modules",
                                                                                     "bin", "obj"))
    _git("-C", str(target), "init", "--quiet")
    _git("-C", str(target), "add", "-A")
    _git("-C", str(target), "-c", "user.name=e2e", "-c", "user.email=e2e@example.com", "commit", "--quiet", "-m",
         "base")
    path = target / workspace["file"]
    lines = path.read_text().splitlines(keepends=True)
    if not 1 <= workspace["line"] <= len(lines):
        raise SetError("%s: workspace line %d is not in %s" % (project, workspace["line"], workspace["file"]))
    lines[workspace["line"] - 1] = workspace["text"] + "\n"
    path.write_text("".join(lines))


def start(project, row, profile, env, run=subprocess.run):
    """Start one row in the background (its own profile file, never a search); its run id. SetError when progon does
    not start it."""
    argv = [sys.executable, str(PROGON), project, row["kind"], "--profile", str(profile), "--background", "--keep",
            "--quota-wait", str(QUOTA_WAIT), *row.get("args", [])]
    result = run(argv, env=env, cwd=str(REPO), capture_output=True, text=True)
    for line in (result.stdout or "").splitlines():
        match = STARTED.match(line.strip())
        if match:
            return match.group(1)
    raise SetError("%s %s did not start (exit %d): %s\n%s" % (
        project, row["kind"], result.returncode, " ".join(shlex.quote(a) for a in argv[1:]),
        ((result.stdout or "") + (result.stderr or "")).strip()))


def collect(runs_dir, project, row, run_id, adapter, source=None):
    run_dir = Path(runs_dir) / run_id
    report = model.read_report(run_dir / "report.json") if (run_dir / "report.json").is_file() else None
    summary = (run_dir / "summary.txt").read_text() if (run_dir / "summary.txt").is_file() else ""
    log = run_dir / "results" / "progon" / "preparation.log"
    found = versions(log.read_text(errors="replace") if log.is_file() else "")
    state = store.read_state(run_dir)
    problems = (identity(row, project, run_id, report, state, adapter, source)
                + compare(row, report, state.get("exit"), summary, found)
                + (compare_native(adapter, report, run_dir / "results") if report is not None else []))
    known, problems = split_known(row, problems)
    problems += known_evidence(row, report) if known else []
    return {"project": project, "row": row, "run_id": run_id, "report": report, "summary": summary,
            "versions": found, "problems": problems, "known": known}


def run_set(rows, config, env, run=subprocess.run, out=print, whole=True, work=None, log_name="wait.log",
            resolve=resolve_digest):
    """Start every row, one `progon wait` for all, compare; the exit code of the set. The whole set must also have
    run on every configured VM; a selection need not."""
    work = Path(work or E2E / ".work")
    # Everything a row needs is made before the first row starts: a source, a copy or an image that fails stops the
    # set with nothing on the VMs.
    prepared, pinned, sources, workspaces = [], {}, set(), set()
    for project, row, source, workspace, profile in rows:
        if source is not None and project not in sources:
            prepare_source(project, source)
            sources.add(project)
        if workspace is not None and project not in workspaces:
            prepare_workspace(project, workspace)
            workspaces.add(project)
        if profile not in pinned:
            target = work / "profiles" / Path(profile).name
            pinned[profile] = (target, pin_images(profile, target, resolve))
        with Path(profile).open("rb") as handle:
            adapter = _effective_adapter(tomllib.load(handle), row["kind"])
        prepared.append((project, row, adapter, source, pinned[profile]))
    started_rows = []
    try:
        for project, row, adapter, source, (target, images) in prepared:
            run_id = start(project, row, target, env, run)
            started_rows.append((project, row, run_id, adapter, source, images))
        ids = [r[2] for r in started_rows]
        if len(set(ids)) != len(ids):
            raise SetError("progon gave one run id to two rows: %s" % " ".join(ids))
    except SetError:
        # the runs already started would hold their grants until their timeouts: cancel them
        for run_id in dict.fromkeys(r[2] for r in started_rows):
            run([sys.executable, str(PROGON), "cancel", run_id], env=env, cwd=str(REPO), capture_output=True,
                text=True)
        raise
    out("e2e: %d run(s) started, VM root %s, VMs %s: %s" % (len(ids), config.root, " ".join(config.hosts),
                                                            " ".join(ids)))
    log = work / log_name
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as handle:  # every summary, for the record; the table below is what counts
        run([sys.executable, str(PROGON), "wait", *ids], env=env, cwd=str(REPO), stdout=handle,
            stderr=subprocess.STDOUT)
    results = []
    for project, row, run_id, adapter, source, images in started_rows:
        result = collect(config.runs_dir, project, row, run_id, adapter, source)
        result["images"] = images
        results.append(result)
    for line in table(results):
        out(line)
    set_problems = vm_coverage(results, config.hosts) if whole else []
    for problem in set_problems:
        out("FAIL " + problem)
    bad = sum(1 for r in results if r["problems"])
    known = sum(1 for r in results if not r["problems"] and r.get("known"))
    out("e2e: %d of %d row(s) match%s%s; summaries in %s" % (
        len(results) - bad - known, len(results), ", %d known" % known if known else "",
        ", %d mismatch" % bad if bad else "", log))
    return 1 if bad or set_problems else 0


def each_vm(rows, config, env, run=subprocess.run, out=print, work=None, resolve=resolve_digest):
    """The whole set on every configured VM in turn, each run alone in `PROGON_VM_HOSTS`; the worst exit."""
    import types
    if not config.hosts:
        raise SetError("--each-vm: no VM is configured (vm.hosts, PROGON_VM_HOSTS)")
    code = 0
    for number, host in enumerate(config.hosts, 1):
        out("e2e: VM %d of %d, %s" % (number, len(config.hosts), host))
        one = types.SimpleNamespace(root=config.root, runs_dir=config.runs_dir, hosts=[host])
        code = max(code, run_set(rows, one, dict(env, PROGON_VM_HOSTS=host), run, out, True, work,
                                 "wait-vm%d.log" % number, resolve))
    return code


def main(argv=None, run=subprocess.run, out=print):
    names = list(sys.argv[1:] if argv is None else argv)
    every = "--each-vm" in names
    names = [n for n in names if n != "--each-vm"]
    try:
        if every and names:
            raise SetError("--each-vm runs the whole set; it takes no project names")
        rows = load(names)
        os.chdir(REPO)  # the configuration as the runs see it: they start in the repository root
        from progon.config import load_config
        config = load_config()
        if not config.hosts:
            raise SetError("no VM is configured (vm.hosts, PROGON_VM_HOSTS)")
        env = config.child_environment(dict(os.environ))  # absolute settings: every progon of the set, one context
        if every:
            return each_vm(rows, config, env, run, out)
        return run_set(rows, config, env, run, out, whole=not names)
    except (SetError, subprocess.CalledProcessError) as exc:
        sys.stderr.write("e2e: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
