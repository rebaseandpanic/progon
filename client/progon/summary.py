"""The completion summary and the `progon show` views."""

import json
import os
import re
from pathlib import Path

from . import diagnostics, files, model
from .errors import CONFIGURATION_STAGES, EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, EXIT_USAGE

MAX_SUITE_LINES = 6
MAX_FAILURE_LINES = 30
SHOW_OUTPUT_LINES = 20
# `show --skipped`: one line per test up to this many tests, else one line per distinct reason.
MAX_SKIPPED_LINES = 30
MAX_SKIP_GROUP_SUITES = 5
NO_SKIP_REASON = "no reason recorded"
KEY_LINE_RE = re.compile(r"\b(error|fatal|panic|exception)\b", re.IGNORECASE)
SUMMARY_TAIL_LINES = 5  # log lines of a failed stage in the summary
SHOW_TAIL_LINES = 50
REASON_LOCATION_RE = re.compile(r"^(\S+?:\d+): ")
# A failure's first line that starts with its place: file, line, an optional column.
REASON_PLACE_RE = re.compile(r"^(.+?):(\d+)((?::\d+)?): ?")  # a path may hold blanks: the file decides
# Raw statuses worth naming in a FAIL line; an ordinary failure needs no tag.
SPECIAL_RAW_STATUSES = ("timeout", "build-failed", "package-failed", "incomplete", "file-failed", "crashed",
                        "initial-run")


def verdict(report):
    """(exit code, label) from a finished report. Precedence: infrastructure, timeout, failures."""
    failed_stage = next((s for s in report["stages"] if s["status"] == "fail"), None)
    if failed_stage:
        if failed_stage.get("timeout"):
            return EXIT_TIMEOUT, "TIMEOUT"
        if failed_stage.get("cancelled"):
            return EXIT_INFRASTRUCTURE, "CANCELLED"
        if failed_stage["name"] in CONFIGURATION_STAGES:
            # The caller's setup (config, profile, this client's protocol), found before any grant: as the command
            # line reports it before a run starts.
            return EXIT_USAGE, "CONFIGURATION ERROR"
        return EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"
    tests = report["results"]["tests"]
    _, overall = model.totals(tests)
    if report.get("meta", {}).get("nothing_to_mutate"):
        return EXIT_TESTS_FAILED, "NOT GREEN (nothing to mutate)"
    if any(t.get("rawStatus") == "timeout" for t in tests):
        return EXIT_TIMEOUT, "TIMEOUT"
    mutation = report.get("mutation")
    baseline = report.get("baseline")
    if overall["failed"]:
        return EXIT_TESTS_FAILED, "FAILED"
    if mutation is None and overall["passed"] == 0 and overall["other"] == 0:
        return EXIT_TESTS_FAILED, "NOT GREEN (no test executed)"
    if mutation is not None:
        counts, _ = model.mutation_counts(mutation["mutants"])
        if counts["Killed"] + counts["Survived"] + counts["Timeout"] == 0:
            return EXIT_TESTS_FAILED, "NOT GREEN (no mutant measured)"
        if incomplete_mutants(mutation) or mutation.get("unbound_oom") or mutation.get("unbound_signal"):
            # a mutant not measured, or kills during the mutations no evidence binds to an attempt: the Killed and
            # Timeout results may not be what the tests did
            return EXIT_TESTS_FAILED, INCOMPLETE_MUTANTS
    if overall["other"]:
        return EXIT_TESTS_FAILED, "NOT GREEN (incomplete tests)"
    if baseline is not None and not baseline["holds"]:
        return EXIT_TESTS_FAILED, "BASELINE NOT CONFIRMED" + (" (cannot tell)" if baseline.get("undecided") else "")
    return EXIT_GREEN, "GREEN"


INCOMPLETE_MUTANTS = "NOT GREEN (incomplete mutants)"


def incomplete_mutants(mutation):
    """The mutation data is not complete (model.completeness, the rule the summary's line follows too): a mutant of
    the plan not measured (Pending, unlisted), a known M the plan does not add up to, or data said to be partial, a
    counter or none."""
    return model.completeness(mutation) != model.COMPLETE


UNMEASURED_CAUSES = {
    "NoCoverage": "no test reaches them",
    "Ignored": "the tool's configuration ignores them",
    "CompileError": "they do not compile",
    "RuntimeError": "they crashed the tool's run",
    "Pending": "the tool stopped before running them",
}


RAN = ("Killed", "Survived", "Timeout")  # what the verdict counts as a measured mutant


def none_ran(mutants):
    return not any(m["status"] in RAN for m in mutants)


def unmeasured_reason(mutants):
    """Why a mutation run measured no mutant (nothing Killed, Survived or Timeout), as one line."""
    if not mutants:
        return ("no mutant measured: the tool generated 0 mutants, so the selection holds no mutable code "
                "(a target that matches no file is refused before the run; with --since, the changed lines "
                "contain only code the tool does not mutate)")
    counts, _ = model.mutation_counts(mutants)
    causes = ["%d %s (%s)" % (counts[status], status, why) for status, why in UNMEASURED_CAUSES.items() if counts[status]]
    return "no mutant measured: the tool listed %d mutant(s), none ran: %s" % (len(mutants), "; ".join(causes) or "unknown")


def _counts_text(counts):
    text = "%d passed, %d failed" % (counts["passed"], counts["failed"])
    if counts["skipped"]:
        text += ", %d skipped" % counts["skipped"]
    if counts["other"]:
        text += ", %d incomplete" % counts["other"]
    return text


def part_counts(report, run_id):
    """The counters of a part of an independent group, in compact form."""
    if report["meta"].get("nothing_to_mutate"):
        return ["0 mutants measured"]
    _, tests = model.totals(report["results"]["tests"])
    mutation = report.get("mutation")
    if mutation is None:
        return [_counts_text(tests)]
    mutants = mutation["mutants"]
    line = (partial_line(mutation, run_id) if incomplete_mutants(mutation)
            else mutation_line(mutants))
    return ([_counts_text(tests)] if tests["tests"] else []) + [line]


def part_failure(report):
    """The first test failure, or the reason no mutant was measured."""
    for test in report["results"]["tests"]:
        if model.is_counted(test) and (test["status"] == model.FAILED or test.get("rawStatus") == "timeout"):
            return failure_text(test)
    mutation = report.get("mutation")
    if mutation is not None and not incomplete_mutants(mutation) and none_ran(mutation["mutants"]):
        return unmeasured_reason(mutation["mutants"])
    return report["meta"].get("nothing_to_mutate")


def _first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def subtest_of(test):
    """The test a subtest belongs to, None for a test that is not one: a Python `subTest`'s test, a Node subtest's
    outermost test, a Go subtest's top-level test."""
    extra = test.get("extra") or {}
    for field in ("subtestOf", "parentTest"):
        if extra.get(field):
            return extra[field]
    return test["name"].split("/", 1)[0] if extra.get("parent") else None


def _subtest_key(test):
    """What tells the test a subtest belongs to apart: a Node test's id in its file's process (two tests may share a
    name), else its name (subtest_of); None for a test that is not a subtest."""
    extra = test.get("extra") or {}
    if extra.get("parentTestId") is not None:
        return ("id", str(extra["parentTestId"]))
    parent = subtest_of(test)
    return ("name", parent) if parent is not None else None


def failure_groups(failures):
    """The failed tests as the summary's FAIL lines take them, in the order they first appear: the failed subtests of
    one test (in one suite) together, every other test alone."""
    groups = []
    by_key = {}
    for test in failures:
        parent = _subtest_key(test)
        key = (model.suite_key(test), parent) if parent is not None else None
        if key is not None and key in by_key:
            by_key[key].append(test)
            continue
        group = [test]
        groups.append(group)
        if key is not None:
            by_key[key] = group
    return groups


def same_file(said, path):
    """Whether the path a message starts with (`said`) names the report's file (`path`, from the repository's root):
    the same path; its tail at a directory's edge (a tool's short name, as Go's `x_test.go`); or, absolute, that path
    under the snapshot's root on the VM. A file of the same name in another directory, or the same tail under another
    root, is another file."""
    from .script import REPO
    said, path = (p.replace("\\", "/") for p in (said, path))
    said, path = (p[2:] if p.startswith("./") else p for p in (said, path))
    if said.startswith("/"):
        return said == REPO + "/" + path
    return said == path or path.endswith("/" + said)


def failure_text(test):
    """A failed test as its FAIL line names it: `<name>[ [<raw status>]][ at <file>:<line>][: <first message line>]`.
    The place is the model's (`filePath`, `line`); a first line that starts with the same place (the same file, the
    line, a column: same_file) leaves it there, so it is not said twice and its column is kept."""
    reason = _first_line(test.get("message"))
    tag = " [%s]" % test["rawStatus"] if test.get("rawStatus") in SPECIAL_RAW_STATUSES else ""
    place = ""
    if test.get("filePath") and test.get("line"):
        place = "%s:%s" % (test["filePath"], test["line"])
        match = REASON_PLACE_RE.match(reason)
        if match and match.group(2) == str(test["line"]) and same_file(match.group(1), test["filePath"]):
            place += match.group(3)
            # a place alone on the first line (Go's `x_test.go:12:` before a multi-line message): the next line says it
            reason = reason[match.end():].strip() or _first_line(test["message"].split(reason, 1)[1])
        place = " at " + place
    return "%s%s%s%s" % (test["name"], tag, place, ": " + reason if reason else "")


def _failure_kind(stage):
    """What a failed stage's line is called: as the verdict (verdict) and the command line (errors.ProgonError)."""
    if stage.get("timeout"):
        return "timeout"
    if stage.get("cancelled"):
        return "cancelled"
    return "configuration error" if stage["name"] in CONFIGURATION_STAGES else "infrastructure failure"


def image_line(image):
    """The summary's line of the image a run used: `image: rust:latest sha256:0123456789ab` (its registry digest, else
    `id sha256:...`), with `, updated` or `, registry not checked (<reason>): the VM's image`."""
    if image.get("digest"):
        text = "image: %s %s" % (image["reference"], image["digest"].rsplit("@", 1)[-1][:19])
    else:  # a server that names no registry digest, or an image with none: its id
        text = "image: %s id %s" % (image["reference"], (image.get("id") or "?")[:19])
    if image.get("check_failed"):
        text += ", registry not checked (%s): the VM's image" % image["check_failed"]
    elif image.get("refreshed"):
        text += ", updated"
    return text


def source_state(snapshot):
    """What a run tested, as its snapshot's meta records it: [(dest, HEAD or None, dirty)] per source, [] when none is
    recorded. Two runs with the same state name the same commits with the same uncommitted-changes mark. Meta of
    another shape (a plan or report edited by hand, or damaged) records none: the line is left out, never a failure."""
    repos = snapshot.get("repositories") if isinstance(snapshot, dict) else None
    if not isinstance(repos, list):
        return []
    state = []
    for repo in repos:
        if not (isinstance(repo, dict) and isinstance(repo.get("dest"), str) and "head" in repo
                and (repo["head"] is None or isinstance(repo["head"], str) and _OBJECT_ID.fullmatch(repo["head"]))
                and isinstance(repo.get("dirty"), bool)):
            return []
        state.append((repo["dest"], repo["head"], repo["dirty"]))
    return state


_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")  # what `git rev-parse HEAD` prints: SHA-1 or SHA-256


def report_snapshot(report):
    """The snapshot meta a report records, or None (an earlier client's report, or a meta that is not an object)."""
    meta = report.get("meta") if isinstance(report, dict) else None
    return meta.get("snapshot") if isinstance(meta, dict) else None


def verdict_line_count(report):
    """The physical lines the first line of a report's summary takes, as a file read in text mode splits it: one, and
    one more per line break in the project, kind, selection or VM it names (a selection may hold one). None when the
    report's meta is not an object."""
    meta = report.get("meta") if isinstance(report, dict) else None
    if not isinstance(meta, dict):
        return None
    named = [meta.get(key) for key in ("project", "kind", "selection", "vm")]
    return 1 + sum(len(re.findall(r"\r\n|\r|\n", text)) for text in named if isinstance(text, str))


def source_line(snapshot):
    """The line of what a run tested, from its snapshot's meta (taken when the run started, before a grant was asked):
    each source's commit (HEAD, 12 hex digits; `no commit` in a repository without one), followed by
    ` + uncommitted changes` when that source's directory had changes, e.g. `source: 0123456789ab + uncommitted changes`;
    with several sources each is named by its `dest`, `source: . 0123456789ab + uncommitted changes, lib 89abcdef0123`
    (a `dest` with a space, a comma, a quote, a backslash or a character that is not printable ASCII is written as an
    ASCII JSON string, so the line stays one ASCII line and two destinations never share a label). None without a
    recorded source."""
    repos = source_state(snapshot)
    if not repos:
        return None

    def state(head, dirty):
        text = (head or "no commit")[:12]
        return text + " + uncommitted changes" if dirty else text

    if len(repos) == 1:
        return "source: " + state(*repos[0][1:])
    return "source: " + ", ".join("%s %s" % (_dest_label(dest), state(head, dirty)) for dest, head, dirty in repos)


def _dest_label(dest):
    if dest and all(c.isascii() and c.isprintable() and c not in ' ,"\\' for c in dest):
        return dest
    return json.dumps(dest)


def plan_snapshot(run_dir):
    """The snapshot meta of a run's plan.json (written when the run was prepared), or None when the plan cannot be read:
    the line it gives is best effort and never keeps `status` from showing the rest."""
    try:
        with open(Path(run_dir) / "plan.json", encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, ValueError, RecursionError):  # RecursionError: nested deeper than the decoder goes
        return None
    return plan.get("snapshot") if isinstance(plan, dict) else None


def summary_lines(report):
    meta = report["meta"]
    code, label = verdict(report)
    lines = []
    head = "progon %s %s: %s" % (meta["project"], meta["kind"], label)
    details = []
    if meta.get("selection"):
        details.append(meta["selection"])
    if meta.get("vm"):
        details.append(model.vm_text(meta["vm"], meta.get("vm_host")))
    if meta.get("seconds") is not None:
        details.append("%ds" % meta["seconds"])
    if details:
        head += " (%s)" % ", ".join(details)
    lines.append(head)
    if meta.get("nothing_to_mutate"):
        lines += ["  " + meta["nothing_to_mutate"], "hint: --full mutates everything"]
        return lines, code
    line = source_line(meta.get("snapshot"))
    if line:
        lines.append(line)
    # VMs the choice skipped as unreachable, or that gave no reply to acquire: one line each.
    lines += meta.get("vm_notes") or []
    lines += ["WARNING: " + warning for warning in meta.get("warnings") or []]
    if meta.get("image"):
        lines.append(image_line(meta["image"]))
    lines += image_build_lines(meta.get("image_build"))
    lines += image_failure_lines(meta.get("image_build"), meta["run_id"])
    if meta.get("tool"):
        lines.append("tool: %s %s" % (meta["tool"]["name"], meta["tool"]["version"]))

    tests = report["results"]["tests"]
    suites, overall = model.totals(tests)
    if suites:
        if len(suites) <= MAX_SUITE_LINES:
            shown = suites
        else:
            shown = [(name, c) for name, c in suites if c["failed"] or c["other"]][:MAX_SUITE_LINES]
        for name, counts in shown:
            lines.append("  %s: %s" % (name, _counts_text(counts)))
        lines.append("total: %s in %d suite(s)" % (_counts_text(overall), len(suites)))
        if meta.get("ignored_tests"):
            lines.append("not counted: %d test(s) matched ignore_tests" % meta["ignored_tests"])
        if overall["skipped"]:
            text = "WARNING: %d test(s) skipped" % overall["skipped"]
            if len(suites) > 1:
                top = sorted((c["skipped"], name) for name, c in suites if c["skipped"])[::-1][:3]
                text += " (most in %s)" % ", ".join("%s %d" % (name, count) for count, name in top)
            lines.append(text + "; details: progon show %s --skipped" % meta["run_id"])

    failures = [t for t in tests if model.is_counted(t) and t["status"] == model.FAILED]
    groups = failure_groups(failures)
    shown_builds = set()
    for group in groups[:MAX_FAILURE_LINES]:
        test = group[0]
        if len(group) > 1:
            lines.append("FAIL %s %s: %d subtests failed, first: %s" % (
                model.suite_key(test), subtest_of(test), len(group), failure_text(test)))
        else:
            lines.append("FAIL %s %s" % (model.suite_key(test), failure_text(test)))
        if test.get("rawStatus") == "build-failed":
            # The compiler output (bounded by the adapter), once: packages failing on one dependency share it.
            rest = [l for l in (test.get("message") or "").splitlines() if l.strip()][1:]
            if rest and test["message"] in shown_builds:
                lines.append("  | (the same build output as above)")
            elif rest:
                lines += ["  | " + l for l in rest]
            shown_builds.add(test.get("message"))
    if len(groups) > MAX_FAILURE_LINES:
        lines.append("... %d more failure(s): progon show %s --failed" % (
            sum(len(group) for group in groups[MAX_FAILURE_LINES:]), meta["run_id"]))

    mutation = report.get("mutation")
    initial = any(t.get("rawStatus") == "initial-run" for t in failures)
    measured = mutation and any(m["status"] in MEASURED for m in mutation["mutants"])
    death = meta.get("death")
    if death:
        lines.append(death_line(death))
    if initial and not measured:
        lines.append("mutation: not run, tests failed in the tool's initial test run")
    elif mutation:
        if model.completeness(mutation) != model.COMPLETE:
            # the data is not complete: what is known, and how much of the plan that is, instead of the score
            lines.append(partial_line(mutation, meta["run_id"]))
        else:
            lines.append(mutation_line(mutation["mutants"]))
        uncovered = since_uncovered(meta.get("since_files"), mutation["mutants"])
        if uncovered:
            lines.append(uncovered)
        if none_ran(mutation["mutants"]) and model.completeness(mutation) == model.COMPLETE:
            # why none ran, only from complete data: a counter or no data lists no mutant, and a Pending one of
            # incomplete data may have run (its result lost, its tests killed)
            lines.append(unmeasured_reason(mutation["mutants"]))
        lines += mutation.get("notes") or []
        warning = timeout_warning(mutation["mutants"])
        if warning:
            lines.append(warning + "; list: progon show %s --timeouts" % meta["run_id"])
        if initial:
            lines.append("mutation results are affected: tests failed in the tool's initial test run")
    line = memory_line(report)
    if line:
        lines.append(line)
    line = cpu_line(report)
    if line:
        lines.append(line)

    baseline = report.get("baseline")
    if baseline:
        lines.append(baseline["line"])
        for name in baseline.get("fail_to_pass", [])[:5]:
            lines.append("  fails without the patch: %s" % name)
    lines += files.summary_lines(meta.get("files"))

    failed_stages = [stage for stage in report["stages"] if stage["status"] == "fail"]
    for stage in failed_stages:
        kind = _failure_kind(stage)
        text = "%s: stage=%s reason=%s" % (kind, stage["name"], stage.get("reason", "unknown"))
        if stage.get("log"):
            text += " log=%s" % on_disk(stage["log"])  # a summary built again later: the raw results may be gone
        lines.append(text)
        lines += ["  | " + line for line in stage_tail(stage, SUMMARY_TAIL_LINES)]
    if failed_stages:
        broker = diagnostics.refused_line(meta.get("broker"))
        if broker:
            lines.append(broker)
        if meta.get("grant_id"):
            lines.append("where: %s, grant %s" % (model.vm_text(meta.get("vm"), meta.get("vm_host")) or "?",
                                                 meta["grant_id"]))
    if code != EXIT_GREEN:
        views = ["--failed"] if failures or not failed_stages else []
        if failed_stages:
            views.append("--infra")
        lines.append("details: %s" % ", ".join("progon show %s %s" % (meta["run_id"], v) for v in views))
    return lines, code


def stage_tail(stage, count, drop_reason=True):
    """The last `count` log lines of a failed stage, a run of equal lines as one `<line>  ×N`.

    With drop_reason, a last line that the stage's reason already repeats is left out.
    """
    tail = list(stage.get("tail") or [])
    if drop_reason and tail and tail[-1].strip() and (stage.get("reason") or "").endswith(tail[-1].strip()):
        tail.pop()
    runs = []
    for line in tail:
        if runs and runs[-1][0] == line:
            runs[-1][1] += 1
        else:
            runs.append([line, 1])
    # The lines that say what went wrong first (at most half of the budget), then the most recent ones.
    keys = [i for i, (line, _) in enumerate(runs) if KEY_LINE_RE.search(line)][-(count // 2 or 1):]
    chosen = set(keys)
    for index in range(len(runs) - 1, -1, -1):
        if len(chosen) >= count:
            break
        chosen.add(index)
    return [line if n == 1 else "%s  \u00d7%d" % (line, n) for i, (line, n) in enumerate(runs) if i in chosen]


def infra_lines(report, *, run_id=None):
    """`show --infra`: where the run ran, each failed stage with its log tail, and the grant diagnostics digest."""
    meta = report["meta"]
    vm = model.vm_text(meta.get("vm"), meta.get("vm_host"))
    lines = ["run %s: %s, grant %s" % (meta.get("run_id") or run_id, vm or "no VM", meta.get("grant_id") or "none")]
    if meta.get("cleanup"):
        lines[0] += ", cleanup %s" % meta["cleanup"]
    failed = [stage for stage in report["stages"] if stage["status"] == "fail"]
    if not failed:
        lines.append("no failed stage")
    for stage in failed:
        kind = _failure_kind(stage)
        lines.append("%s: stage=%s reason=%s" % (kind, stage["name"], stage.get("reason", "unknown")))
        if stage.get("log"):
            tail = stage.get("tail") or []
            lines.append("log %s, its last %d line(s):" % (on_disk(stage["log"]), len(tail)))
            lines += ["  " + line for line in stage_tail(stage, SHOW_TAIL_LINES, drop_reason=False)]
    error = (meta.get("image_build") or {}).get("error") or {}
    registry = diagnostics.registry_line(error)
    if registry:
        lines.append(registry)
    lines += data_lines(report)
    broker = meta.get("broker")
    if broker is None:
        lines.append("no grant diagnostics (the server keeps them only for a run that got a grant)")
    else:
        lines.append(diagnostics.refused_line(broker) or "broker refused no request")
        lines += diagnostics.latest_lines(broker)
        if diagnostics.benign_line(broker):
            lines.append(diagnostics.benign_line(broker))
        lines += diagnostics.containers_lines(broker)
    return lines


def data_lines(report):
    """What `show --infra` says of a run's data, in this order: the cause of death, the runner's CPU and memory, then of
    a mutation run's data: data that is not complete, an export of the declared files that did not arrive whole, a
    server that does not take them, records the adapter could not read."""
    from .adapters.base import Export
    meta = report["meta"]
    mutation = report.get("mutation")
    lines = []
    if meta.get("death"):
        lines.append(death_line(meta["death"]))
    if meta.get("runner_cpu"):
        lines.append(runner_cpu_text(meta["runner_cpu"]))  # always, when there is a journal
    runner_memory = meta.get("runner_memory")
    if runner_memory:
        # always, when there is a journal: also without kills, and `none`
        text = runner_memory_text(runner_memory) or "runner memory: not measured (no cgroup v2 memory files)"
        if runner_memory["state"] == "final" and runner_memory.get("oom_kills_test") is not None:
            text += ", %d of them during the tests" % runner_memory["oom_kills_test"]
        lines.append(text)
    if mutation:
        line = incomplete_line(model.completeness(mutation), mutation.get("incomplete_reason"))
        if line:
            lines.append(line)
    export = meta.get("export")
    if export and not export.get("server_unsupported"):
        reason = Export(sent=True, marker=export.get("marker")).incomplete_reason()
        if reason:
            lines.append("declared export incomplete: %s" % reason)
    unmatched = ((export or {}).get("marker") or {}).get("unmatched") or []
    if unmatched:
        # a note, not an incomplete export: the adapter's patterns do not say which must match
        lines.append("declared export: %d pattern(s) matched nothing: %s" % (len(unmatched), ", ".join(unmatched)))
    if export and export.get("server_unsupported"):
        lines.append("declared export not sent: the server does not take declared exports (%d pattern(s))"
                     % len(export.get("declared") or []))
    unreadable = int((mutation or {}).get("unreadable") or 0)
    if unreadable:
        lines.append("unreadable records of the tool: %d" % unreadable)
    return lines


MEASURED = ("Killed", "Survived", "Timeout", "NoCoverage")
TIMEOUT_WARNING_SHARE = 0.2


def timeout_warning(mutants):
    """A warning when timeouts are a large share of the measured mutants: the score counts them as detected."""
    counts, _ = model.mutation_counts(mutants)
    measured = sum(counts[s] for s in MEASURED)
    if not measured or counts["Timeout"] <= TIMEOUT_WARNING_SHARE * measured:
        return None
    return ("WARNING: %d of %d mutants timed out; the score counts them as detected and may be inflated: check "
            "the workers per CPU and the tool's timeout" % (counts["Timeout"], measured))


def since_uncovered(changed, mutants, shown=8):
    """A warning naming the changed source files (`--since`) in which the run has no mutant, or None.

    The tool may find nothing mutable in a file, or the project's arguments may exclude it; a file added by the
    change that the tool never saw would otherwise leave a green run that did not look at it.
    """
    if not changed:
        return None
    files = {m["file"] for m in mutants}
    missing = [name for name in changed if not any(f == name or f.endswith("/" + name) or name.endswith("/" + f)
                                                    for f in files)]
    if not missing:
        return None
    text = "WARNING: --since: no mutant in %d of %d changed source file(s): %s" % (
        len(missing), len(changed), ", ".join(missing[:shown]))
    if len(missing) > shown:
        text += " (+%d more)" % (len(missing) - shown)
    return text + " (nothing mutable in them, excluded by the tool's arguments, or not seen by the tool)"


def mutation_line(mutants):
    counts, score = model.mutation_counts(mutants)
    score_text = "%.1f%%" % score if score is not None else "n/a"
    text = ("mutation: score %s, %d killed, %d survived, %d timeout, %d no coverage"
            % (score_text, counts["Killed"], counts["Survived"], counts["Timeout"], counts["NoCoverage"]))
    unmeasured = counts["Pending"] + counts["CompileError"] + counts["RuntimeError"]
    if unmeasured:
        text += ", %d not measured" % unmeasured
        if counts["CompileError"] + counts["RuntimeError"]:
            text += " (the tool's errors: progon show <run> --errors)"
    return text


MEMORY_KILLS_WARNING = "Killed/Timeout results may be affected by memory kills"
SIGNAL_KILLS_WARNING = "Killed/Timeout results may be affected by signal kills"


MEMORY_UNAVAILABLE = "memory measurement unavailable"


def _mib(value):
    return "unlimited" if value == "max" else "?" if value is None else "%d MiB" % (int(value) // (1024 * 1024))


def runner_memory_text(runner_memory):
    """The runner's memory as the summary and `show --infra` say it, by the journal's state; None for `none`."""
    state = runner_memory["state"]
    if state == "final":
        return "runner memory: peak %s of %s, %d process(es) killed for memory" % (
            _mib(runner_memory["peak"]), _mib(runner_memory["limit"]), runner_memory["oom_kills"] or 0)
    if state == "last_known":
        # the runner died before its final reading: no count of the processes killed is made up
        return "runner memory: last known peak %s of %s" % (_mib(runner_memory["peak"]), _mib(runner_memory["limit"]))
    if state == "unavailable":
        return MEMORY_UNAVAILABLE
    return None


def memory_line(report):
    """One line, or None: the runner's memory when processes were killed for memory (or the last reading of a runner
    that died before its final one; "memory measurement unavailable" only next to a cause of death), the warnings of
    kills no evidence binds to a mutant's attempt, and the adapter's advice, together."""
    meta = report["meta"]
    mutation = report.get("mutation") or {}
    runner_memory = meta.get("runner_memory")
    parts = []
    killed = False
    if runner_memory is None and meta.get("death"):
        # a runner that died without a journal at all: nothing was measured (a journal that says `none` stays silent)
        parts.append(MEMORY_UNAVAILABLE)
    if runner_memory:
        state = runner_memory["state"]
        killed = state == "final" and bool(runner_memory["oom_kills"])
        if killed or state == "last_known" or (state == "unavailable" and meta.get("death")):
            parts.append(runner_memory_text(runner_memory))
    if mutation.get("unbound_oom"):
        parts.append(MEMORY_KILLS_WARNING)
    if mutation.get("unbound_signal"):
        parts.append(SIGNAL_KILLS_WARNING)
    if not parts:
        return None
    if (killed or mutation.get("unbound_oom")) and meta.get("memory_advice"):
        parts.append(meta["memory_advice"])
    warned = mutation.get("unbound_oom") or mutation.get("unbound_signal")
    return ("WARNING: " if warned else "") + "; ".join(parts)


# The percentages above which the summary of a run that timed out or failed names the CPU as a likely cause
# (docs/model.md, "Runner CPU"): periods in which the run hit its own CPU limit, and time in which the run's own tasks
# waited for a core while it was not at that limit. Compared as printed, in whole percent.
THROTTLED_WARN = 25
PRESSURE_WARN = 25


def _whole_percent(share):
    return round(share * 100)


def _percent(share):
    return "%d%%" % _whole_percent(share)


# What the CPU was read over, by the reading's scope; fixed words: the scope comes with the report.
SPAN_NAMES = {"fixture": "fixture stage", "since-repo": "since-repo stage", "since": "since stage",
              "preparation": "preparation stage", "test": "tests", "finalize": "finalize stage",
              "baseline": "baseline stage", "runner": "whole runner"}


def _span_name(scope):
    return SPAN_NAMES.get(scope, "run")


def runner_cpu_text(runner_cpu):
    """The runner's CPU as `show --infra` says it, by the journal's state."""
    state = runner_cpu["state"]
    if state == "none":
        return "runner cpu: not measured (no cgroup v2 CPU files)"
    if state == "unavailable":
        return "runner cpu: measurement unavailable"
    unknown = "unknown"
    if runner_cpu["throttled_share"] is not None:
        throttled = "throttled in %s of CPU periods (%d of %d, %s s)" % (
            _percent(runner_cpu["throttled_share"]), runner_cpu["throttled"], runner_cpu["periods"],
            runner_cpu["throttled_seconds"] if runner_cpu["throttled_seconds"] is not None else "?")
    else:
        throttled = "throttling " + unknown
    own = _percent(runner_cpu["pressure"]) if runner_cpu["pressure"] is not None else unknown
    host = _percent(runner_cpu["host_pressure"]) if runner_cpu["host_pressure"] is not None else unknown
    return "runner cpu over the %s (%d s): %s; its tasks waited for a core %s of the time, the VM's %s" % (
        _span_name(runner_cpu["scope"]), runner_cpu["seconds"], throttled, own, host)


def cpu_line(report):
    """One line, or None: for a run that timed out or failed, the CPU as a likely cause, read over the stage that timed
    out (else the tests) and only when the journal has that stage. The run's own CPU limit when it was held in more than THROTTLED_WARN percent of its periods,
    over a span long enough to say so (cpu.MIN_PRESSURE_SECONDS, cpu.MIN_DIAGNOSIS_PERIODS); else, when the run, known
    not to be at its own limit, had its tasks wait for a core more than PRESSURE_WARN percent of the time, that wait:
    as a saturated VM when the VM's tasks waited more than PRESSURE_WARN percent too, else as the run's own. The VM's
    pressure alone is no evidence about this run (another load, a test waiting for a service): `show --infra` has
    it."""
    from . import cpu
    runner_cpu = report["meta"].get("runner_cpu")
    exit_code = verdict(report)[0]
    if not runner_cpu or runner_cpu["state"] != "measured" or exit_code not in (EXIT_TIMEOUT, EXIT_TESTS_FAILED):
        return None
    stopped = cpu.stage_of(report)  # None for a name not of the runner's stages: `runner` among them
    if stopped is None or runner_cpu["scope"] != stopped:
        # a reading of another stage, or of the whole runner when this stage has none, says nothing of this one
        return None
    share = runner_cpu["throttled_share"]
    if share is None:
        return None
    if _whole_percent(share) > THROTTLED_WARN:
        if runner_cpu["seconds"] >= cpu.MIN_PRESSURE_SECONDS and runner_cpu["periods"] >= cpu.MIN_DIAGNOSIS_PERIODS:
            return "cpu: the run hit its own CPU limit in %s of its CPU periods (throttled; cpu in the profile)" % (
                _percent(share))
        return None
    pressure = runner_cpu["pressure"]
    if pressure is None or _whole_percent(pressure) <= PRESSURE_WARN:
        return None
    host = runner_cpu["host_pressure"]
    if host is not None and _whole_percent(host) > PRESSURE_WARN:
        return "cpu: the VM was CPU-saturated: the run's tasks waited for a core %s of the time below its own CPU " \
               "limit, the VM's %s" % (_percent(pressure), _percent(host))
    # the run waited, the VM is not known to be busy: its tasks may have shared the cores they had among themselves
    return "cpu: the run's tasks waited for a core %s of the time below its own CPU limit (the VM's: %s)" % (
        _percent(pressure), _percent(host) if host is not None else "unknown")


def death_line(death):
    """`cause of death: <cause>; <observation>; ...`: why the run ended before its tool (death.py)."""
    return "; ".join(["cause of death: %s" % death["cause"]] + list(death.get("observations") or []))


def _known(value):
    return "?" if value is None else str(value)


def partial_line(mutation, run_id):
    """`mutation: measured N of M (reused R): K killed, S survived, T timeout, C no coverage, errors E, not measured U;
    data <completeness> (<why>); survivors: progon show <run> --survived`, with `?` for what is not known; a counter
    gives `done K of M` only."""
    return partial_text(model.measured_counts(mutation), mutation.get("incomplete_reason"), run_id)


def partial_text(counts, reason, ref):
    """partial_line from counts (model.measured_counts, or a group's: group.counts)."""
    if counts["completeness"] == model.COUNTER:
        text = "mutation: done %s of %s" % (_known(counts["done"]), _known(counts["plan_size"]))
    else:
        text = "mutation: measured %s of %s" % (_known(counts["measured"]), _known(counts["plan_size"]))
        if counts["reused"] is not None:
            text += " (reused %d)" % counts["reused"]
        text += ": %s killed, %s survived, %s timeout, %s no coverage, errors %s, not measured %s" % tuple(
            _known(counts[key]) for key in ("killed", "survived", "timeout", "no_coverage", "errors", "not_measured"))
    text += "; data %s" % counts["completeness"]
    if reason:
        text += " (%s)" % reason
    return text + "; survivors: progon show %s --survived" % ref


def find_tests(report, ref):
    tests = report["results"]["tests"]
    exact = [t for t in tests if t["name"] == ref or "%s/%s" % (model.suite_key(t), t["name"]) == ref
             or "%s %s" % (model.suite_key(t), t["name"]) == ref]
    if exact:
        return exact
    return [t for t in tests if ref in "%s %s" % (model.suite_key(t), t["name"])]


def on_disk(path):
    """A path `show` names, with ` (not on disk)` when nothing is there: a run's raw results can be removed after it
    ended (orchestrate._cleanup)."""
    return str(path) if os.path.lexists(path) else "%s (not on disk)" % path


def test_detail_lines(test, results=None):
    """The lines `progon show` prints for a test. `results`: the run's local results directory, under which the
    test's attachments (`extra.attachments`: traces, screenshots) are named."""
    lines = ["%s %s: %s%s" % (model.suite_key(test), test["name"], test["status"],
                              " (%s)" % test["rawStatus"] if test.get("rawStatus") else "")]
    if test.get("filePath"):
        lines.append("at %s:%s" % (test["filePath"], test.get("line", "?")))
    if test.get("duration"):
        lines.append("duration: %d ms" % test["duration"])
    if test.get("message"):
        lines.append("message:")
        lines += ["  " + l for l in test["message"].splitlines()]
    if test.get("trace"):
        lines.append("stack:")
        lines += ["  " + l for l in test["trace"].splitlines()]
    output = ((test.get("extra") or {}).get("output") or "").splitlines()
    if output:
        lines.append("output (last %d lines):" % min(len(output), SHOW_OUTPUT_LINES))
        lines += ["  " + l for l in output[-SHOW_OUTPUT_LINES:]]
    attachments = (test.get("extra") or {}).get("attachments") or []
    if attachments:
        lines.append("attachments:")
        lines += ["  " + (on_disk(Path(results) / a) if results else a) for a in attachments]
    return lines


def skip_reason(test):
    """The first line of the tool's skip message, its `file:line:` kept."""
    return _first_line(test.get("message")) or NO_SKIP_REASON


def skipped_of(report, suite_filter=None):
    tests = [t for t in report["results"]["tests"] if t["status"] == model.SKIPPED and model.is_counted(t)]
    if suite_filter:
        tests = [t for t in tests if suite_filter in model.suite_key(t)]
    return tests


def skipped_lines(report, suite_filter=None):
    """Skipped tests with their reasons: one line per test, or one per distinct reason when there are many.

    Grouping ignores the `file:line:` of a reason, because a helper that skips
    (t.Helper, a fixture) reports the line of each caller; the location is kept
    when all tests of the group share it. A suite filter always lists the tests.
    """
    tests = skipped_of(report, suite_filter)
    if not tests:
        return ["no skipped tests" + (" in suites matching %r" % suite_filter if suite_filter else "")]
    suites = []
    for test in tests:
        if model.suite_key(test) not in suites:
            suites.append(model.suite_key(test))
    head = "%d skipped test(s) in %d suite(s)" % (len(tests), len(suites))
    if suite_filter or len(tests) <= MAX_SKIPPED_LINES:
        lines = [head]
        for suite in suites:
            lines += ["%s %s  %s" % (suite, t["name"], skip_reason(t)) for t in tests if model.suite_key(t) == suite]
        return lines
    groups = {}
    for test in tests:
        reason = skip_reason(test)
        match = REASON_LOCATION_RE.match(reason)
        location, text = (match.group(1), reason[match.end():]) if match else (None, reason)
        group = groups.setdefault(text, {"count": 0, "suites": {}, "locations": set()})
        group["count"] += 1
        group["suites"][model.suite_key(test)] = group["suites"].get(model.suite_key(test), 0) + 1
        group["locations"].add(location)
    ordered = sorted(groups.items(), key=lambda item: (-item[1]["count"], item[0]))
    lines = ["%s, %d distinct reason(s); the tests of one suite: progon show %s --skipped <suite>"
             % (head, len(groups), report["meta"]["run_id"])]
    for text, group in ordered[:MAX_SKIPPED_LINES]:
        locations = group["locations"]
        reason = "%s: %s" % (next(iter(locations)), text) if len(locations) == 1 and None not in locations else text
        counts = sorted(group["suites"].items(), key=lambda item: (-item[1], item[0]))
        shown = ", ".join("%s %d" % item for item in counts[:MAX_SKIP_GROUP_SUITES])
        if len(counts) > MAX_SKIP_GROUP_SUITES:
            shown += ", %d more suite(s)" % (len(counts) - MAX_SKIP_GROUP_SUITES)
        lines.append("%s  \u00d7%d (%s)" % (reason, group["count"], shown))
    rest = ordered[MAX_SKIPPED_LINES:]
    if rest:
        lines.append("... %d more reason(s) of %d test(s)" % (len(rest), sum(g["count"] for _, g in rest)))
    return lines


UNDETECTED = ("Survived", "NoCoverage")


def incomplete_line(completeness, reason=None):
    """`data incomplete: <completeness> (<why>)`, the line before a list of mutants whose data is not complete, or
    None: an empty list then never reads as "none"."""
    if completeness == model.COMPLETE:
        return None
    return "data incomplete: %s" % completeness + (" (%s)" % reason if reason else "")


def mutation_view(mutation):
    """(completeness, why incomplete, done, plan_size) of a run's mutation part; a run without one has `none`."""
    if not mutation:
        return model.NONE, None, None, None
    counts = model.measured_counts(mutation)
    return counts["completeness"], mutation.get("incomplete_reason"), counts["done"], counts["plan_size"]


def view_object(view, rows, **more):
    """`show --survived|--timeouts|--errors --json`: the completeness of the data with the mutants listed, so an empty
    complete list, an empty incomplete one, a counter and no data are told apart."""
    completeness, reason, done, plan_size = view
    return dict({"completeness": completeness, "incomplete_reason": reason, "done": done, "plan_size": plan_size,
                 "mutants": rows}, **more)


def _plan(mutants):
    """The mutants of the plan, one record each (model.outcomes), without Ignored."""
    return [m for m in model.outcomes(mutants) if m["status"] != "Ignored"]


def survivors_of(report, file_filter=None):
    mutation = report.get("mutation") or {"mutants": []}
    rows = [m for m in _plan(mutation["mutants"]) if m["status"] in UNDETECTED]
    if file_filter:
        rows = [m for m in rows if file_filter in m["file"]]
    return rows


def survivor_key(mutant):
    """Identity of a survivor across runs: not its line number, which moves when code above it changes."""
    return (mutant["file"], mutant["mutatorName"], mutant.get("replacement"), (mutant.get("sourceLine") or "").strip())


NEW = "new"
KNOWN = "known"
NOTHING_TO_COMPARE = "nothing to compare"


def compare_survivors(rows, previous):
    """Each of `rows` (survivors now) by what the previous run measured of the same mutant (survivor_key): `new` (it
    was measured and not a survivor, or it was not there while the previous data was complete), `known` (a survivor
    then), `nothing to compare` (Pending or an error then, absent from incomplete previous data, no previous mutation
    result, more than one mutant with that identity, or an earlier record of the same file, mutator and replacement
    without its source line, which may be this one). {class: [rows]}."""
    result = {NEW: [], KNOWN: [], NOTHING_TO_COMPARE: []}
    mutation = (previous or {}).get("mutation")
    before = {}
    legacy = set()  # (file, mutator, replacement) of earlier records without their source line
    if mutation:
        for mutant in _plan(mutation["mutants"]):
            before.setdefault(survivor_key(mutant), []).append(mutant)
            if not (mutant.get("sourceLine") or "").strip():
                legacy.add(survivor_key(mutant)[:3])
    now = {}
    for row in rows:
        now[survivor_key(row)] = now.get(survivor_key(row), 0) + 1
    complete = bool(mutation) and model.completeness(mutation) == model.COMPLETE
    for row in rows:
        key = survivor_key(row)
        then = before.get(key, [])
        if not mutation or now[key] > 1 or len(then) > 1:
            kind = NOTHING_TO_COMPARE
        elif not then:
            # absent from complete data is new, unless an earlier record without its source line may be this mutant
            kind = NEW if complete and key[:3] not in legacy else NOTHING_TO_COMPARE
        elif then[0]["status"] in UNDETECTED:
            kind = KNOWN
        elif then[0]["status"] in ("Killed", "Timeout"):
            kind = NEW
        else:
            kind = NOTHING_TO_COMPARE
        result[kind].append(row)
    return result


def _by_file_lines(rows, text=None):
    """Survivors grouped by file: a header with counts, then `line mutator: source -> replacement` (`text` of each
    mutant: by default `_mutant_text`)."""
    text = text or _mutant_text
    lines = []
    by_file = {}
    for mutant in rows:
        by_file.setdefault(mutant["file"], []).append(mutant)
    for file in sorted(by_file):
        group = sorted(by_file[file], key=lambda m: (m["location"]["start"]["line"], m["mutatorName"]))
        survived = sum(1 for m in group if m["status"] == "Survived")
        uncovered = len(group) - survived
        header = "%s: %d survived" % (file, survived)
        if uncovered:
            header += ", %d no coverage" % uncovered
        lines.append(header)
        for mutant in group:
            lines.append(text(mutant))
            lines += change_lines(mutant)
    return lines


MAX_CHANGE_LINES = 8  # of a mutant's diff under its line in a text view; `--json` has the whole diff


HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def diff_changes(diff):
    """The lines a unified diff removes and adds, in order: the body of each hunk, as many lines on each side as its
    `@@` header counts (a removed line `-- x` is `--- x` in the diff, and is no file header). Split at newlines alone:
    a line separator inside a source line stays in it."""
    changed = []
    old = new = 0
    for line in (diff or "").split("\n"):
        if old > 0 or new > 0:
            if line.startswith("-"):
                old -= 1
            elif line.startswith("+"):
                new -= 1
            elif line.startswith("\\"):
                continue  # `\ No newline at end of file`: of the line before
            else:
                old, new = old - 1, new - 1
                continue
            changed.append(line)
            continue
        header = HUNK_HEADER_RE.match(line)
        if header:
            old, new = (int(count) if count is not None else 1 for count in header.groups())
    return changed


def _shown(text):
    """A diff line as a terminal can show it: control characters and line separators escaped, blanks kept."""
    return "".join(c if c == "\t" or not (ord(c) < 32 or 127 <= ord(c) < 160 or c in "\u2028\u2029")
                   else "\\x%02x" % ord(c) if ord(c) < 256 else "\\u%04x" % ord(c) for c in text)


def change_lines(mutant):
    """The lines a mutant's diff (`diff`, mutmut) removes and adds, under its line, when `source -> replacement` does
    not say all of it (it changes more than one line on a side, or only removes or adds): at most MAX_CHANGE_LINES,
    then how many more there are; each as it is, its control characters escaped. [] for a mutant without a diff."""
    changed = diff_changes(mutant.get("diff"))
    removed = sum(1 for line in changed if line.startswith("-"))
    if not changed or (removed == 1 and len(changed) == 2):
        return []
    lines = ["      " + _shown(line) for line in changed[:MAX_CHANGE_LINES]]
    if len(changed) > MAX_CHANGE_LINES:
        lines.append("      ... %d more changed line(s); the whole diff: --json" % (len(changed) - MAX_CHANGE_LINES))
    return lines


def survivor_lines(report, file_filter=None, compared=None, previous_id=None, view=None, run=None):
    """Survivors grouped by file. Data that is not complete says so first, and an empty list then is not "no
    survivors". `compared` (compare_survivors, for --new): the new ones, then those with nothing to compare; with the
    `view` of survivors of a finished run or group (acceptance.survivors_view) and its id `run`, the classes stay
    those of every survivor, but the accepted ones are not listed, each listed one has its handle and marks, a known
    one is listed only when the history marks it (a kill or timeout is seen in any class), and the lines that end the
    view follow."""
    if not report.get("mutation"):
        return ["no mutation results in this run"]
    completeness, reason, _, _ = mutation_view(report["mutation"])
    header = incomplete_line(completeness, reason)
    lines = [header] if header else []
    rows = survivors_of(report, file_filter)
    if compared is not None:
        against = previous_id or "no earlier finished run"
        lines.append("%d new survivor(s) compared with %s (%d in total, %d known, %d with nothing to compare)"
                     % (len(compared[NEW]), against, len(rows), len(compared[KNOWN]), len(compared[NOTHING_TO_COMPARE])))
        if view is None:
            lines += _by_file_lines(compared[NEW])
            if compared[NOTHING_TO_COMPARE]:
                lines.append("nothing to compare (%d):" % len(compared[NOTHING_TO_COMPARE]))
                lines += _by_file_lines(compared[NOTHING_TO_COMPARE])
            return lines
        from . import acceptance
        look = _view_lookup(view)

        def text(mutant):
            handle, verdict = look(mutant)
            return "  %s %s%s" % (handle, _mutant_text(mutant).lstrip(), _acceptance_note(verdict, False))

        def shown(rows):
            return [row for row in rows if (look(row)[1] is None or look(row)[1].cls != acceptance.ACCEPTED)]
        lines += _by_file_lines(shown(compared[NEW]), text)
        if shown(compared[NOTHING_TO_COMPARE]):
            lines.append("nothing to compare (%d):" % len(compared[NOTHING_TO_COMPARE]))
            lines += _by_file_lines(shown(compared[NOTHING_TO_COMPARE]), text)
        marked = [row for row in shown(compared[KNOWN]) if look(row)[1] is not None and look(row)[1].mark is not None]
        if marked:  # a known survivor is not listed, unless the history marks it (US-5: in any class)
            lines.append("known with a history mark (%d):" % len(marked))
            lines += _by_file_lines(marked, text)
        return lines + acceptance.tail_lines(run, acceptance.view_counts(view, file_filter), completeness,
                                             view.warnings)
    if not rows:
        return lines if header else ["no survivors" + (" in files matching %r" % file_filter if file_filter else "")]
    return lines + _by_file_lines(rows)


def _acceptance_note(verdict, show_all):
    """` [...]` after a survivor's line: ambiguous, the history's mark, and with --all its class; "" for nothing."""
    from . import acceptance
    if verdict is None:
        return ""
    parts = []
    if verdict.cls == acceptance.AMBIGUOUS:
        parts.append("ambiguous")
    elif show_all:
        parts.append("accepted" if verdict.cls == acceptance.ACCEPTED else "to review")
    if verdict.mark is not None:
        parts.append(acceptance.mark_text(verdict.mark))
    return " [%s]" % ", ".join(parts) if parts else ""


def listed_survivors(view, file_filter=None, show_all=False):
    """(mutant, handle, verdict or None) of the survivors and NoCoverage mutants a view of survivors lists, in the
    plan's order: an accepted one only with --all (`show_all`)."""
    from . import acceptance
    listed = []
    for key, _, mutant, _ in view.rows:
        if mutant["status"] not in UNDETECTED or not acceptance.in_view(mutant["file"], file_filter):
            continue
        verdict = view.matching.mutants.get(key)
        if verdict is not None and verdict.cls == acceptance.ACCEPTED and not show_all:
            continue
        listed.append((mutant, view.handles[key], verdict))
    return listed


def accepted_survivor_lines(report, view, run, file_filter=None, show_all=False):
    """`show <run> --survived [FILE] [--all]` of a finished run (`view`, acceptance.survivors_view): the survivors to
    review and the ambiguous ones by file, each with its handle and marks, NoCoverage as before; accepted ones only
    with --all, with their class; then the lines that end the view (acceptance.tail_lines)."""
    from . import acceptance
    if not report.get("mutation"):
        return ["no mutation results in this run"]
    completeness, reason, _, _ = mutation_view(report["mutation"])
    header = incomplete_line(completeness, reason)
    lines = [header] if header else []
    listed = listed_survivors(view, file_filter, show_all)
    counts = acceptance.view_counts(view, file_filter)
    if listed:
        notes = {id(mutant): (handle, verdict) for mutant, handle, verdict in listed}

        def text(mutant):
            handle, verdict = notes[id(mutant)]
            return "  %s %s%s" % (handle, _mutant_text(mutant).lstrip(), _acceptance_note(verdict, show_all))
        lines += _by_file_lines([mutant for mutant, _, _ in listed], text)
    elif not header and not counts.survived and not counts.no_coverage:
        lines.append("no survivors" + (" in files matching %r" % file_filter if file_filter else ""))
    return lines + acceptance.tail_lines(run, counts, completeness, view.warnings, view.unfinished)


def _view_lookup(view):
    """(handle, verdict or None) of a mutant record as a view of survivors lists it: by its `part` (a group's
    records) or the view's own part (a run, a part's projection) and its id."""
    own = view.rows[0][0][0] if view.rows else None
    found = {(key[0], mutant["id"]): (view.handles[key], view.matching.mutants.get(key))
             for key, _, mutant, _ in view.rows}
    return lambda record: found.get((record.get("part", own), record["id"]), (None, None))


def accepted_new_object(view_tuple, view, compared, file_filter=None, **more):
    """`show <run|group> --survived --new --json` of a finished run or group: the arrays of before, every survivor in
    its class (accepted ones too), each with its `acceptance`; the view's `acceptance` and `warnings`."""
    from . import acceptance
    look = _view_lookup(view)

    def rows(found):
        return [dict(row, acceptance=_row_acceptance(*look(row))) for row in found]
    summary = dict(acceptance.view_counts(view, file_filter)._asdict(), registry=view.registry)
    return view_object(view_tuple, rows(compared[NEW]), known=rows(compared[KNOWN]),
                       nothing_to_compare=rows(compared[NOTHING_TO_COMPARE]), acceptance=summary,
                       warnings=list(view.warnings), **more)


def _row_acceptance(handle, verdict):
    """The `acceptance` of one mutant of `show --survived --json`: its handle, its class (null for NoCoverage), the
    id of the entry it matched and the history's mark."""
    from . import acceptance
    mark = None
    if verdict is not None and verdict.mark is not None:
        mark = ({"status": acceptance.UNVERIFIABLE, "run": None} if verdict.mark == acceptance.UNVERIFIABLE
                else {"status": verdict.mark[0], "run": verdict.mark[1]})
    return {"handle": handle, "state": verdict.cls if verdict is not None else None,
            "entry": verdict.entry if verdict is not None else None, "mark": mark}


def accepted_view_object(view_tuple, view, file_filter=None, **more):
    """`show <run|group> --survived --json` of a finished run or group: the view object as before (`mutants` every
    survivor and NoCoverage mutant, accepted ones included; `more`, a group's own keys), each mutant with its
    `acceptance`; the view's `acceptance` (its counters and the registry's path) and `warnings`."""
    from . import acceptance
    rows = [dict(mutant, acceptance=_row_acceptance(handle, verdict))
            for mutant, handle, verdict in listed_survivors(view, file_filter, show_all=True)]
    summary = dict(acceptance.view_counts(view, file_filter)._asdict(), registry=view.registry)
    return view_object(view_tuple, rows, acceptance=summary, warnings=list(view.warnings), **more)


def _mutant_text(mutant):
    """`  line mutator: source -> replacement` of one mutant, as listed under its file; the source and the replacement
    as a terminal can show them (_shown), as its diff's lines are."""
    text = "  %s %s" % (mutant["location"]["start"]["line"], mutant["mutatorName"])
    if mutant["status"] == "NoCoverage":
        text += " (no coverage)"
    if mutant.get("sourceLine"):
        text += ": %s" % _shown(mutant["sourceLine"])
    if mutant.get("replacement") is not None:
        text += " -> %s" % _shown(json.dumps(mutant["replacement"], ensure_ascii=False))
    return text


def timeouts_of(mutants, file_filter=None):
    return [m for m in _plan(mutants) if m["status"] == "Timeout" and (not file_filter or file_filter in m["file"])]


def timeout_lines(mutants, file_filter=None, incomplete=None):
    """Mutants that timed out, grouped by file like survivors: a loop the mutant made, or a slow runner. `incomplete`
    (incomplete_line) goes first, and an empty list then says nothing more."""
    rows = timeouts_of(mutants, file_filter)
    if not rows:
        return [incomplete] if incomplete else ["no mutant timed out" + (" in files matching %r" % file_filter
                                                                         if file_filter else "")]
    lines = [incomplete] if incomplete else []
    by_file = {}
    for mutant in rows:
        by_file.setdefault(mutant["file"], []).append(mutant)
    for file in sorted(by_file):
        group = sorted(by_file[file], key=lambda m: (m["location"]["start"]["line"], m["mutatorName"]))
        lines.append("%s: %d timed out" % (file, len(group)))
        for mutant in group:
            lines.append(_mutant_text(mutant))
            lines += change_lines(mutant)
    return lines


ERROR_STATUSES = ("RuntimeError", "CompileError")
ERROR_REASON_LINES = 12  # lines of the tool's own error kept per mutant


KILLED_TESTS = ("memory", "signal")  # pendingReason of a mutant whose tests died (bound evidence): listed with errors


def errors_of(mutants, file_filter=None):
    """Mutants the tool could not measure (RuntimeError, CompileError), and those Pending because their tests died for
    memory or of a signal."""
    return [m for m in _plan(mutants)
            if (m["status"] in ERROR_STATUSES or (m["status"] == "Pending" and m.get("pendingReason") in KILLED_TESTS))
            and (not file_filter or file_filter in m["file"])]


def error_lines(mutants, file_filter=None, incomplete=None):
    """Mutants the tool could not measure (RuntimeError, CompileError) with the error the tool reported for each, and
    those whose tests died (Pending, memory or signal). `incomplete` (incomplete_line) goes first, and an empty list
    then says nothing more."""
    rows = errors_of(mutants, file_filter)
    if not rows:
        return [incomplete] if incomplete else ["no mutant ended with an error" + (" in files matching %r" % file_filter
                                                                                   if file_filter else "")]
    lines = [incomplete] if incomplete else []
    by_file = {}
    for mutant in rows:
        by_file.setdefault(mutant["file"], []).append(mutant)
    for file in sorted(by_file):
        group = sorted(by_file[file], key=lambda m: (m["location"]["start"]["line"], m["mutatorName"]))
        lines.append("%s: %d with an error" % (file, len(group)))
        for mutant in group:
            status = mutant["status"] + (", " + mutant["pendingReason"] if mutant.get("pendingReason") else "")
            lines.append(_mutant_text(mutant) + " [%s, mutant %s]" % (status, mutant["id"]))
            reason = [l.rstrip() for l in (mutant.get("statusReason") or "").splitlines() if l.strip()]
            lines += ["      " + l for l in reason[:ERROR_REASON_LINES]] or ["      (the tool gave no reason)"]
            if len(reason) > ERROR_REASON_LINES:
                lines.append("      ... %d more line(s): progon show <run> --errors --json" % (len(reason) - ERROR_REASON_LINES))
    return lines


def survivor_line(mutant):
    """`SURVIVED file:line mutator -> replacement` of a finished run's mutant record."""
    text = "%s %s:%s %s" % (mutant["status"].upper(), mutant["file"], mutant["location"]["start"]["line"],
                            mutant["mutatorName"])
    if mutant.get("replacement") is not None:
        text += " -> %s" % json.dumps(mutant["replacement"])
    return text


def live_survivor_line(row):
    """The same for a survivor known while the run is going (live rows: file, line, mutator, replacement)."""
    text = "SURVIVED %s:%s" % (row["file"], row["line"])
    if row["mutator"]:
        text += " " + row["mutator"]
    if row["replacement"]:
        text += " -> " + row["replacement"]
    return text


def image_build_lines(image_build):
    """One line per folder of the image stage's chain: `image <folder>: built <key12> in <N>s`, `present <key12>`,
    `waited <key12> <N>s` or `unknown <key12>`, with `, registry not checked` when the VM could not ask a base's registry."""
    lines = []
    for image in (image_build or {}).get("images") or []:
        key = (image.get("key") or "?")[:12]
        seconds = int(image.get("seconds") or 0)
        result = image.get("result")
        if result == "built":
            text = "image %s: built %s in %ds" % (image["folder"], key, seconds)
        elif result == "waited":
            text = "image %s: waited %s %ds" % (image["folder"], key, seconds)
        else:
            text = "image %s: %s %s" % (image["folder"], "present" if result == "present" else "unknown", key)
        if image.get("registry_checked") is False:
            text += ", registry not checked"
        lines.append(text)
    return lines


def image_failure_lines(image_build, run_id):
    """A failed image stage: the folder and step it failed at, the last lines of its build output, the folders whose
    full log did not arrive, and where the full log is."""
    image_build = image_build or {}
    error = image_build.get("error")
    lines = []
    if error:
        folder = error.get("folder") or image_build.get("final")
        at = " at step %s" % error["step"] if error.get("step") is not None else ""
        why = ""
        if error.get("code") == "image_build_timeout":
            why = (" while it waited for another run's build of the image (image_build_timeout_seconds; that build "
                   "goes on)" if error.get("mode") == "wait" else " (the build took longer than "
                   "image_build_timeout_seconds)")
        elif error.get("code") == "image_grant_closed" and "cancel" in (error.get("message") or ""):
            why = " (the run was cancelled)"
        lines.append("image %s: %s%s%s%s" % (folder, error.get("code"), why, at,
                                            ", the last lines of its build:" if error.get("tail") else ""))
        lines += ["  | " + line for line in error.get("tail") or []]
    logs = {log["folder"]: log for log in image_build.get("logs") or []}
    for folder in image_build.get("log_incomplete") or []:
        log = logs.get(folder) or {}
        lines.append("image %s: the full build log did not arrive (%s of %s bytes kept)"
                     % (folder, log.get("kept", 0), log.get("size", "?")))
    if lines:
        lines.append("build log: progon show %s --build-log" % run_id)
    return lines


def build_log_lines(run_dir, report):
    """`progon show <run> --build-log`: each folder of the image stage, its build log as the run kept it, or why
    there is none: no build in this run (present, waited for) with its key, a build that had not started its steps,
    a previously saved log no longer on disk, or a log that did not arrive (with the failure's code and its last
    lines). Of a failed stage only the folder its
    error names (the final one when it names none) is `not built`: the outcome of a failed stage reports no result
    of the other folders, so their heading claims none."""
    meta = report.get("meta") or {}
    image_build = meta.get("image_build")
    if not image_build:
        return ["run %s has no image stage: its kind builds no image (image_build), or the stage never began"
                % (meta.get("run_id") or Path(run_dir).name)]
    images = {image["folder"]: image for image in image_build.get("images") or []}
    logs = {log["folder"]: log for log in image_build.get("logs") or []}
    error = image_build.get("error") or {}
    failed = (error.get("folder") or image_build.get("final")) if error else None  # the folder the failure names
    folders = list(images) + [folder for folder in logs if folder not in images]
    if error.get("folder") and error["folder"] not in folders:
        folders.append(error["folder"])
    lines = []
    for folder in folders:
        image, log = images.get(folder), logs.get(folder)
        if image and image.get("result") in ("present", "waited"):
            lines.append("image %s: no build in this run (%s), key %s"
                         % (folder, "the VM had the image" if image["result"] == "present"
                            else "another run on the VM built it", image.get("key")))
            continue
        path = Path(run_dir) / "image" / (folder + ".log")
        try:
            text = path.read_text(errors="replace")
        except (FileNotFoundError, IsADirectoryError):
            text = None
        if image:
            state = "built, key %s" % image.get("key")
        elif folder == failed:
            state = "not built (%s)" % (error.get("code") or "failed")
        else:
            state = "result not reported (the stage failed)"
        incomplete = folder in (image_build.get("log_incomplete") or [])
        if log is None or (incomplete and not text and not log.get("kept")):
            lines.append("image %s: %s; the full build log did not arrive" % (folder, state))
            if folder == failed:
                lines += ["  | " + line for line in error.get("tail") or []]
            continue
        lines.append("== image %s: %s%s ==" % (folder, state, ", log incomplete (%s of %s bytes)"
                                                % (log["kept"], log["size"]) if incomplete else ""))
        if text is None:
            lines.append("%s (not on disk)" % path)
            if folder == failed:
                lines += ["  | " + line for line in error.get("tail") or []]
        elif text:
            lines += text.splitlines()
        elif folder == failed and (error.get("mode") == "wait" or not error.get("step")):
            lines.append("(the build had not started its steps)")
        else:
            lines.append("(the log is empty)")
    return lines
