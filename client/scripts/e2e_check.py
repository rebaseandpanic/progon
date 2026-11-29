"""The acceptance set (e2e/README.md): run the projects of e2e/ through progon on the VMs, compare with expectations.

    python3 client/scripts/e2e_check.py [--each-vm] [name...]      (e2e/run.sh is the entry point)

Each `e2e/expect/<name>.toml` goes with the profile `e2e/.progon/<name>.toml` and lists rows: a kind, its arguments,
and what the project's tests are designed to give. Every row is started with `--profile <that file> --background
--keep`, all are waited for with one `progon wait`, then each run is compared with its row field by field: the
verdict of its summary and progon's exit, the counted tests, the failures and skips, the mutants, the versions its
preparation printed; and every configured VM must have run a row (`--each-vm`: the whole set on each VM alone). A
mismatch a row's `known` explains (a defect of progon already filed) is printed apart and fails nothing; any other
mismatch does. Exit 0 when every row matches or only known mismatches remain, 1 on any other mismatch,
2 when the set itself cannot run (an expectation file or profile missing or not understood, an adapter of progon
without a project, a row progon refused to start).
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent
REPO = CLIENT.parent
E2E = REPO / "e2e"
sys.path.insert(0, str(CLIENT))

from progon import model, store  # noqa: E402  (the checkout's client, the one the runs use)

PROGON = CLIENT / "bin" / "progon"
QUOTA_WAIT = 3600
VERSION_MARK = "e2e-version:"
STARTED = re.compile(r"^started (\S+) in the background$")
SUMMARY_HEAD = re.compile(r"^progon \S+ \S+: (.+)$")
STATUSES = ("Killed", "Survived", "NoCoverage", "CompileError", "RuntimeError", "Timeout", "Ignored", "Pending")

TOP_KEYS = {"project", "source", "workspace", "row"}
SOURCE_KEYS = {"url", "commit"}
WORKSPACE_KEYS = {"copy", "file", "line", "text"}
ROW_KEYS = {"kind", "args", "verdict", "exit", "passed", "failed", "skipped", "min_passed", "failure", "skip",
            "failed_stage", "versions", "statuses", "killed_lines", "survived_lines", "survived_allowed",
            "absent_lines", "note", "known"}
KNOWN_KEYS = {"reason", "mismatch"}
FAILURE_KEYS = {"name", "suite", "file", "line", "message"}
SKIP_KEYS = {"name", "suite", "reason"}
BOUND_KEYS = {"min", "max"}


class SetError(Exception):
    """The set cannot run as written (exit 2)."""


# -- expectations ---------------------------------------------------------------------------------------------------

def _check_keys(table, allowed, where):
    if not isinstance(table, dict):
        raise SetError("%s: expected a table" % where)
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise SetError("%s: unknown key(s) %s (known: %s)" % (where, ", ".join(unknown), ", ".join(sorted(allowed))))


def _strings(row, key, here):
    value = row.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise SetError("%s: `%s` is a list of strings" % (here, key))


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
        for key in ("args", "versions", "killed_lines", "survived_lines", "survived_allowed", "absent_lines"):
            _strings(row, key, here)
        if not row.get("versions") and "failed_stage" not in row:
            raise SetError("%s: `versions` (the tools whose version the run must print) is required" % here)
        for failure in row.get("failure", []):
            _check_keys(failure, FAILURE_KEYS, here + ": failure")
            if "name" not in failure:
                raise SetError("%s: a failure needs `name`" % here)
        for skip in row.get("skip", []):
            _check_keys(skip, SKIP_KEYS, here + ": skip")
            if "name" not in skip:
                raise SetError("%s: a skip needs `name`" % here)
        if "known" in row:
            _check_keys(row["known"], KNOWN_KEYS, here + ": known")
            if not isinstance(row["known"].get("reason"), str) or not row["known"]["reason"]:
                raise SetError("%s: known needs `reason`" % here)
            _strings(row["known"], "mismatch", here + ": known")
            if not row["known"].get("mismatch"):
                raise SetError("%s: known needs `mismatch`, the start of each mismatch it explains" % here)
        for status, bound in row.get("statuses", {}).items():
            if status not in STATUSES:
                raise SetError("%s: unknown mutant status %r (known: %s)" % (here, status, ", ".join(STATUSES)))
            _check_keys(bound, BOUND_KEYS, "%s: statuses.%s" % (here, status))
        result.append((project, row, source, workspace))
    return result


def _adapters_of(profile):
    used = {(profile.get("defaults") or {}).get("adapter")}
    return used | {kind.get("adapter") for kind in (profile.get("kind") or {}).values()}


def load(names, directory=None, profiles=None, adapters=None):
    """[(project, row, source, workspace, profile path)] of the whole set, or of the named projects. SetError when the
    set is not whole: an expectation without a profile or the reverse, an adapter of progon no profile uses."""
    directory = Path(directory or E2E / "expect")
    profiles = Path(profiles or E2E / ".progon")
    files = {f.stem: f for f in sorted(directory.glob("*.toml"))}
    profile_files = {f.stem: f for f in sorted(profiles.glob("*.toml"))}
    unpaired = sorted(set(files) ^ set(profile_files))
    if unpaired:
        raise SetError("each project needs both an expectation file and a profile; one is missing for: %s"
                       % ", ".join(unpaired))
    if adapters is None:
        from progon.adapters import adapter_names
        adapters = set(adapter_names())
    used = set()
    for path in profile_files.values():
        with path.open("rb") as handle:
            used |= _adapters_of(tomllib.load(handle))
    missing = sorted(set(adapters) - used)
    if missing:
        raise SetError("adapter(s) without a project in the set: %s" % ", ".join(missing))
    if names:
        unknown = [n for n in names if n not in files]
        if unknown:
            raise SetError("no project named: %s (known: %s)" % (", ".join(unknown), ", ".join(sorted(files))))
        selected = [files[n] for n in names]
    else:
        selected = list(files.values())
    rows = []
    for path in selected:
        with path.open("rb") as handle:
            try:
                document = tomllib.load(handle)
            except tomllib.TOMLDecodeError as exc:
                raise SetError("%s: %s" % (path.name, exc)) from None
        found = parse_expectations(document, path.name)
        if found[0][0] != path.stem:
            raise SetError("%s: `project` must be %r, the name of its file" % (path.name, path.stem))
        rows += [(project, row, source, workspace, profile_files[path.stem])
                 for project, row, source, workspace in found]
    return rows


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


def _matches(test, wanted):
    """`name` exactly, or its start when it ends with `*` (a parameterized test the frameworks name each their way);
    `suite`, when given, is a part of the suite."""
    name = wanted["name"]
    named = test["name"].startswith(name[:-1]) if name.endswith("*") else test["name"] == name
    return named and ("suite" not in wanted or wanted["suite"] in model.suite_key(test))


def _mutants(report):
    return (report.get("mutation") or {}).get("mutants") or []


def _place(mutant):
    return "%s:%s" % (mutant.get("file"), (mutant.get("location") or {}).get("start", {}).get("line"))


def _on(wanted, place):
    """Whether `place` (`file:line`) is `wanted`, whose file may be given as the end of the path."""
    path, _, line = wanted.rpartition(":")
    found_path, _, found_line = place.rpartition(":")
    return found_line == line and found_path.endswith(path)


def _has_version(tool, found):
    for value in found:
        name, _, version = value.partition(" ")
        if name == tool and version.strip():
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
    if "failed_stage" in row:
        if row["failed_stage"] not in failed_stages:
            problems.append("stage %s: expected failed, failed stages: %s" % (row["failed_stage"],
                                                                              ", ".join(failed_stages) or "none"))
    elif failed_stages:
        problems.append("infrastructure: expected no failed stage, got %s" % ", ".join(failed_stages))
    got = counts(report)
    for key, status in (("passed", model.PASSED), ("failed", model.FAILED), ("skipped", model.SKIPPED)):
        if key in row and got[status] != row[key]:
            problems.append("%s: expected %d, got %d" % (key, row[key], got[status]))
    if "min_passed" in row and got[model.PASSED] < row["min_passed"]:
        problems.append("passed: expected at least %d, got %d" % (row["min_passed"], got[model.PASSED]))
    tests = counted(report)
    failures = [t for t in tests if t["status"] == model.FAILED]
    if "failure" in row:
        for wanted in row["failure"]:
            found = [t for t in failures if _matches(t, wanted)]
            if not found:
                problems.append("failure %s: not among the failed tests" % wanted["name"])
                continue
            test = found[0]
            if "file" in wanted and not (test.get("filePath") or "").endswith(wanted["file"]):
                problems.append("failure %s: file expected %s, got %s" % (wanted["name"], wanted["file"],
                                                                           test.get("filePath")))
            if "line" in wanted and test.get("line") != wanted["line"]:
                problems.append("failure %s: line expected %d, got %s" % (wanted["name"], wanted["line"],
                                                                           test.get("line")))
            if "message" in wanted and wanted["message"] not in first_line(test.get("message")):
                problems.append("failure %s: first message line expected to contain %r, got %r"
                                % (wanted["name"], wanted["message"], first_line(test.get("message"))))
        extra = ["%s (%s)" % (t["name"], model.suite_key(t)) for t in failures
                 if not any(_matches(t, w) for w in row["failure"])]
        if extra:
            problems.append("failures not expected: %s" % ", ".join(extra))
    for wanted in row.get("skip", []):
        found = [t for t in tests if t["status"] == model.SKIPPED and _matches(t, wanted)]
        if not found:
            problems.append("skip %s: not among the skipped tests" % wanted["name"])
        elif "reason" in wanted and wanted["reason"] not in (found[0].get("message") or ""):
            problems.append("skip %s: reason expected to contain %r, got %r"
                            % (wanted["name"], wanted["reason"], first_line(found[0].get("message"))))
    problems += _compare_mutants(row, report)
    for tool in row.get("versions", []):
        if not _has_version(tool, found_versions):
            problems.append("versions: the run printed no version of %s" % tool)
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
    killed = [_place(m) for m in by_status["Killed"] + by_status["Timeout"]]
    survived = [_place(m) for m in by_status["Survived"]]
    undetected = survived + [_place(m) for m in by_status["NoCoverage"]]
    tried = [_place(m) for m in mutants if m.get("status") != "Ignored"]  # Ignored: the tool left it out, not run
    for wanted in row.get("killed_lines", []):
        if not any(_on(wanted, p) for p in killed):
            problems.append("killed_lines: no killed mutant on %s" % wanted)
    for wanted in row.get("survived_lines", []):
        if not any(_on(wanted, p) for p in survived):
            problems.append("survived_lines: no surviving mutant on %s" % wanted)
    if "survived_allowed" in row:
        outside = sorted({p for p in undetected if not any(_on(w, p) for w in row["survived_allowed"])})
        if outside:
            problems.append("survived_allowed: undetected mutants where the tests should kill: %s" % ", ".join(outside))
    for wanted in row.get("absent_lines", []):
        if any(_on(wanted, p) for p in tried):
            problems.append("absent_lines: a mutant on %s, outside what the run selects" % wanted)
    return problems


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
    """(known, new): the mismatches a row's `known` explains (each starts with one of its `mismatch` entries: a
    defect of progon already filed), and the others."""
    starts = (row.get("known") or {}).get("mismatch", [])
    known = [p for p in problems if any(p.startswith(start) for start in starts)]
    return known, [p for p in problems if p not in known]


def identity(row, project, report):
    """A mismatch when the run is not the row's (another project or kind)."""
    if report is None:
        return []
    meta = report.get("meta") or {}
    if (meta.get("project"), meta.get("kind")) != (project, row["kind"]):
        return ["run: expected %s %s, got %s %s" % (project, row["kind"], meta.get("project"), meta.get("kind"))]
    return []


def vm_coverage(results, hosts):
    """A mismatch per configured VM (vm1, vm2, ...) that ran no row."""
    ran = {((r["report"] or {}).get("meta") or {}).get("vm") for r in results}
    return ["vm%d (%s): ran no row of the set" % (number, host)
            for number, host in enumerate(hosts, 1) if "vm%d" % number not in ran]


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
        numbers = [(s, sum(1 for m in mutants if m.get("status") == s)) for s in STATUSES]
        text += ", mutants " + ", ".join("%d %s" % (n, s) for s, n in numbers if n)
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
        elif "known" in row:
            lines.append("       known issue not seen any more (%s): drop `known` from its expectation"
                         % row["known"]["reason"])
        lines.append("       run %s%s" % (r["run_id"], " on %s" % meta["vm"] if meta.get("vm") else ""))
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
    shutil.copytree(REPO / workspace["copy"], target, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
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


def collect(runs_dir, project, row, run_id):
    run_dir = Path(runs_dir) / run_id
    report = model.read_report(run_dir / "report.json") if (run_dir / "report.json").is_file() else None
    summary = (run_dir / "summary.txt").read_text() if (run_dir / "summary.txt").is_file() else ""
    log = run_dir / "results" / "progon" / "preparation.log"
    found = versions(log.read_text(errors="replace") if log.is_file() else "")
    exit_code = store.read_state(run_dir).get("exit")
    known, problems = split_known(row, identity(row, project, report) + compare(row, report, exit_code, summary, found))
    return {"project": project, "row": row, "run_id": run_id, "report": report, "summary": summary,
            "versions": found, "problems": problems, "known": known}


def run_set(rows, config, env, run=subprocess.run, out=print, whole=True, work=None, log_name="wait.log"):
    """Start every row, one `progon wait` for all, compare; the exit code of the set. The whole set must also have
    run on every configured VM; a selection need not."""
    started = []
    for project, row, source, workspace, profile in rows:
        if source is not None:
            prepare_source(project, source)
        if workspace is not None:
            prepare_workspace(project, workspace)
        started.append((project, row, start(project, row, profile, env, run)))
    ids = [run_id for _, _, run_id in started]
    out("e2e: %d run(s) started, VM root %s: %s" % (len(ids), config.root, " ".join(ids)))
    log = Path(work or E2E / ".work") / log_name
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as handle:  # every summary, for the record; the table below is what counts
        run([sys.executable, str(PROGON), "wait", *ids], env=env, cwd=str(REPO), stdout=handle,
            stderr=subprocess.STDOUT)
    results = [collect(config.runs_dir, project, row, run_id) for project, row, run_id in started]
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


def each_vm(rows, config, env, run=subprocess.run, out=print, work=None):
    """The whole set on every configured VM in turn, each run alone in `PROGON_VM_HOSTS`; the worst exit."""
    import types
    code = 0
    for number, host in enumerate(config.hosts, 1):
        out("e2e: VM %d of %d, %s" % (number, len(config.hosts), host))
        one = types.SimpleNamespace(root=config.root, runs_dir=config.runs_dir, hosts=[host])
        code = max(code, run_set(rows, one, dict(env, PROGON_VM_HOSTS=host), run, out, True, work,
                                 "wait-vm%d.log" % number))
    return code


def main(argv=None, run=subprocess.run, out=print):
    names = list(sys.argv[1:] if argv is None else argv)
    every = "--each-vm" in names
    names = [n for n in names if n != "--each-vm"]
    try:
        rows = load(names)
        from progon.config import load_config
        if every:
            return each_vm(rows, load_config(), dict(os.environ), run, out)
        return run_set(rows, load_config(), dict(os.environ), run, out, whole=not names)
    except (SetError, subprocess.CalledProcessError) as exc:
        sys.stderr.write("e2e: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
