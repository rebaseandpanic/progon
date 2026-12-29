"""The normalized result model of one run.

The test part follows CTRF (https://ctrf.io): every test has `name`, `status`
and `duration` (milliseconds), plus the optional CTRF fields `suite`,
`message`, `trace`, `filePath`, `line`, `rawStatus` and `extra`. The mutation
part follows the Stryker mutation-testing-elements report schema: mutants keep
`id`, `mutatorName`, `replacement`, `location` and `status` with the schema's
status names. Stage records describe infrastructure steps.

See docs/model.md for the full description.
"""

import json
import math
from pathlib import Path

from .store import write_json

SCHEMA = "progon/1"

# CTRF statuses.
PASSED = "passed"
FAILED = "failed"
SKIPPED = "skipped"
PENDING = "pending"
OTHER = "other"
TEST_STATUSES = (PASSED, FAILED, SKIPPED, PENDING, OTHER)

# mutation-testing-elements statuses.
MUTANT_STATUSES = (
    "Killed",
    "Survived",
    "NoCoverage",
    "CompileError",
    "RuntimeError",
    "Timeout",
    "Ignored",
    "Pending",
)
# A mutant of the plan with one of these statuses is measured (N); with one of ERROR_STATUSES it is an error.
MEASURED_STATUSES = ("Killed", "Survived", "Timeout", "NoCoverage")
ERROR_STATUSES = ("CompileError", "RuntimeError")
# Why a mutant is Pending (`pendingReason`): no attempt was made; an attempt was made and its result is not known; its
# tests died for memory, or of a signal the tool did not send for its own timeout (an evidence bound to that attempt).
PENDING_REASONS = ("not reached", "result lost", "memory", "signal")

# How complete the mutation data of a run is, apart from where it came from (docs/model.md, "Partial results").
COMPLETE = "complete"
PARTIAL = "partial"
COUNTER = "counter"
NONE = "none"
COMPLETENESS = (COMPLETE, PARTIAL, COUNTER, NONE)
SOURCES = ("final", "incremental", "per-mutant", "counter")

# A value of meta.death the run could not establish.
UNKNOWN = "unknown"
RUNNER_MEMORY_STATES = ("final", "last_known", "unavailable", "none")
RUNNER_CPU_STATES = ("measured", "unavailable", "none")


def new_test(name, status, suite, duration_ms=0, **fields):
    """Build one CTRF test record. `suite` is a list of suite names, outermost first."""
    if status not in TEST_STATUSES:
        raise ValueError("invalid test status: %s" % status)
    test = {"name": name, "status": status, "duration": int(duration_ms), "suite": list(suite)}
    for key in ("message", "trace", "filePath", "line", "rawStatus"):
        value = fields.pop(key, None)
        if value not in (None, ""):
            test[key] = value
    extra = fields.pop("extra", None) or {}
    if fields:
        raise ValueError("unknown test fields: %s" % ", ".join(sorted(fields)))
    if extra:
        test["extra"] = extra
    return test


def new_mutant(mutant_id, file, mutator, status, line, column=None, replacement=None, status_reason=None,
               source_line=None, pending_reason=None):
    if status not in MUTANT_STATUSES:
        raise ValueError("invalid mutant status: %s" % status)
    if pending_reason is not None and (status != "Pending" or pending_reason not in PENDING_REASONS):
        raise ValueError("invalid pending reason %r for status %s" % (pending_reason, status))
    start = {"line": int(line)}
    if column is not None:
        start["column"] = int(column)
    mutant = {"id": str(mutant_id), "file": file, "mutatorName": mutator, "status": status,
              "location": {"start": start}}
    if replacement is not None:
        mutant["replacement"] = replacement
    if status_reason:
        mutant["statusReason"] = status_reason
    if source_line is not None:
        mutant["sourceLine"] = source_line
    if pending_reason is not None:
        mutant["pendingReason"] = pending_reason
    return mutant


def new_mutation(tool, mutants, completeness, source, plan_size=None, done=None, reused=None, unlisted=0,
                 incomplete_reason=None, bound_kernel_oom=0, unbound_signal=False, unreadable=0, notes=None):
    """The mutation part of a report. `plan_size` is M, None when the tool did not write its plan; `done` is K of a
    counter (completeness "counter" only); `reused` is R, the mutants whose result came from the incremental state,
    None when the adapter cannot tell; `unlisted`, the mutants of the plan whose identity is not known (each one not
    measured); `incomplete_reason`, one line on why the data is not complete; `bound_kernel_oom`, how many attempts
    the adapter's evidence binds to a kernel OOM kill (one each, retries of an attempt once; a managed heap running out
    is not one); `unbound_signal`, a signal kill was seen that no attempt is bound to; `unreadable`, how many records
    could not be read. `unbound_oom` is the core's (docs/model.md)."""
    if completeness not in COMPLETENESS:
        raise ValueError("invalid completeness: %s" % completeness)
    if source not in SOURCES:
        raise ValueError("invalid mutation source: %s" % source)
    if (done is not None) != (completeness == COUNTER):
        raise ValueError("done is given exactly for a counter")
    mutation = {"tool": tool, "mutants": list(mutants), "completeness": completeness, "source": source,
                "plan_size": plan_size, "reused": reused, "unlisted": int(unlisted),
                "bound_kernel_oom": int(bound_kernel_oom), "unbound_oom": False, "unbound_signal": bool(unbound_signal),
                "unreadable": int(unreadable)}
    if done is not None:
        mutation["done"] = int(done)
    if incomplete_reason:
        mutation["incomplete_reason"] = incomplete_reason
    if notes:
        mutation["notes"] = list(notes)
    return mutation


def completeness(mutation):
    """The completeness of a mutation part; one without the field (a report of an earlier progon, an adapter that does
    not say) is `partial` when a mutant is Pending, else `complete`. `complete` stands only for data that is: a Pending
    or unlisted mutant of the plan, a record that could not be read (`unreadable`), or a known M the plan's mutants do
    not add up to, makes it `partial`."""
    value = mutation.get("completeness") or COMPLETE
    if value != COMPLETE:
        return value
    plan = [m for m in outcomes(mutation.get("mutants") or ()) if m["status"] != "Ignored"]
    unlisted = int(mutation.get("unlisted") or 0)
    plan_size = mutation.get("plan_size")
    if any(m["status"] == "Pending" for m in plan) or unlisted or int(mutation.get("unreadable") or 0) or (
            plan_size is not None and plan_size != len(plan) + unlisted):
        return PARTIAL
    return COMPLETE


def outcomes(mutants):
    """One record per mutant, in the order they first appear: the last record with a result (not Pending), else the
    last one. A mutant is its `id`, within its `part` when the records come from the parts of a split run (each part's
    ids are its own)."""
    chosen = {}
    for mutant in mutants:
        key = (mutant.get("part"), mutant["id"])
        held = chosen.get(key)
        if held is None or mutant["status"] != "Pending" or held["status"] == "Pending":
            chosen[key] = mutant
    return list(chosen.values())


def measured_counts(mutation):
    """The counts of a mutation part (docs/model.md, "Partial results"): N `measured` (Killed, Survived, Timeout,
    NoCoverage) with each of the four, `errors` (CompileError, RuntimeError), `not_measured` (Pending, by
    `pending_reasons`, plus `unlisted`), M `plan_size`, R `reused`, and `consistent`: whether N + errors + not measured
    is M, None when M is not known. A counter gives only `done` K of M (every other count None); `none` gives no count.
    One mutant, one result: records of the same id count once. The plan leaves Ignored out."""
    kind = completeness(mutation)
    counts = {"completeness": kind, "source": mutation.get("source"), "plan_size": mutation.get("plan_size"),
              "reused": mutation.get("reused"), "done": None, "measured": None, "killed": None, "survived": None,
              "timeout": None, "no_coverage": None, "errors": None, "not_measured": None, "unlisted": None,
              "pending_reasons": None, "consistent": None}
    if kind == COUNTER:
        counts["done"] = mutation.get("done")
        return counts
    if kind == NONE:
        return counts
    plan = [m for m in outcomes(mutation.get("mutants") or ()) if m["status"] != "Ignored"]
    unlisted = int(mutation.get("unlisted") or 0)
    by_status = {status: 0 for status in MUTANT_STATUSES}
    reasons = {}
    for mutant in plan:
        by_status[mutant["status"]] += 1
        if mutant["status"] == "Pending":
            reason = mutant.get("pendingReason")
            reasons[reason] = reasons.get(reason, 0) + 1
    counts.update(killed=by_status["Killed"], survived=by_status["Survived"], timeout=by_status["Timeout"],
                  no_coverage=by_status["NoCoverage"], unlisted=unlisted, pending_reasons=reasons,
                  measured=sum(by_status[s] for s in MEASURED_STATUSES),
                  errors=sum(by_status[s] for s in ERROR_STATUSES),
                  not_measured=by_status["Pending"] + unlisted)
    if "plan_size" not in mutation:
        # a report without the field (an earlier progon, an adapter that does not say): its records are the plan
        counts["plan_size"] = len(plan) + unlisted
    if counts["plan_size"] is not None:
        counts["consistent"] = counts["measured"] + counts["errors"] + counts["not_measured"] == counts["plan_size"]
    return counts


def new_death(cause, observations=(), tool_exit=UNKNOWN, tool_status=UNKNOWN, container_exit=UNKNOWN,
              finished_at=UNKNOWN):
    """meta.death: why a run ended before its tool (docs/model.md, "Cause of death"); each value may be "unknown"."""
    return {"cause": cause, "observations": list(observations), "tool_exit": tool_exit, "tool_status": tool_status,
            "container_exit": container_exit, "finished_at": finished_at}


def new_runner_memory(state, peak=None, limit=None, oom_kills=None, oom_kills_test=None):
    """meta.runner_memory: the runner's memory journal read back (docs/model.md, "Runner memory")."""
    if state not in RUNNER_MEMORY_STATES:
        raise ValueError("invalid runner memory state: %s" % state)
    return {"state": state, "peak": peak, "limit": limit, "oom_kills": oom_kills, "oom_kills_test": oom_kills_test}


def new_runner_cpu(state, scope=None, seconds=None, periods=None, throttled=None, throttled_share=None,
                   throttled_seconds=None, pressure=None, host_pressure=None):
    """meta.runner_cpu: the runner's CPU journal read back (docs/model.md, "Runner CPU")."""
    if state not in RUNNER_CPU_STATES:
        raise ValueError("invalid runner cpu state: %s" % state)
    return {"state": state, "scope": scope, "seconds": seconds, "periods": periods, "throttled": throttled,
            "throttled_share": throttled_share, "throttled_seconds": throttled_seconds, "pressure": pressure,
            "host_pressure": host_pressure}


def new_export(declared, server_unsupported=False, marker=None):
    """meta.export: the files the adapter declared out of repo/ for the server's archive (docs/model.md, "Declared
    exports"): `declared` the patterns, `server_unsupported` when the server does not take them (so none were sent),
    `marker` the server's export.json as read, None when it was not in the archive."""
    return {"declared": list(declared), "server_unsupported": bool(server_unsupported), "marker": marker}


def new_stage(name, status, reason=None, log=None, seconds=None):
    stage = {"name": name, "status": status}
    if reason:
        stage["reason"] = reason
    if log:
        stage["log"] = str(log)
    if seconds is not None:
        stage["seconds"] = seconds
    return stage


def is_counted(test):
    """True when the test counts in totals.

    A test with subtests is a container, not a test of its own: only its
    leaves count. It counts by itself only when it failed while none of its
    descendants failed, so a failure reported by the parent is never lost.
    """
    extra = test.get("extra") or {}
    if not extra.get("hasChildren"):
        return True
    return test["status"] == FAILED and not extra.get("descendantFailed")


def suite_key(test):
    return "/".join(test.get("suite") or []) or "(no suite)"


def totals(tests):
    """Per-suite and overall counts of counted tests, in first-seen suite order."""
    order = []
    per_suite = {}
    overall = {status: 0 for status in TEST_STATUSES}
    for test in tests:
        if not is_counted(test):
            continue
        key = suite_key(test)
        if key not in per_suite:
            per_suite[key] = {status: 0 for status in TEST_STATUSES}
            order.append(key)
        per_suite[key][test["status"]] += 1
        overall[test["status"]] += 1
    overall["tests"] = sum(overall[s] for s in TEST_STATUSES)
    return [(key, per_suite[key]) for key in order], overall


def mutation_counts(mutants):
    counts = {status: 0 for status in MUTANT_STATUSES}
    for mutant in mutants:
        counts[mutant["status"]] += 1
    detected = counts["Killed"] + counts["Timeout"]
    undetected = counts["Survived"] + counts["NoCoverage"]
    valid = detected + undetected
    # The mutation-testing-elements definition: detected / (detected + undetected).
    score = (100.0 * detected / valid) if valid else None
    return counts, score


def vm_text(label, host=None):
    """A stable VM label with the host from the run, when recorded."""
    return "%s (%s)" % (label, host) if label and host else label


def new_report(meta):
    return {"schema": SCHEMA, "meta": meta, "stages": [], "results": {"tests": []}, "mutation": None,
            "baseline": None}


def write_report(path, report):
    write_json(path, report)


class LegacyCompletenessError(ValueError):
    """A decoded legacy report whose mutation completeness cannot be inferred."""

    def __init__(self, path, report):
        super().__init__("%s: cannot infer legacy mutation completeness" % path)
        self.report = report


def read_report(path):
    with open(path, encoding="utf-8") as handle:
        try:
            report = json.load(handle)
        except RecursionError as exc:
            raise ValueError("%s: report JSON is nested too deeply" % path) from exc
    if not isinstance(report, dict):
        raise ValueError("%s: not a report (a JSON %s)" % (path, type(report).__name__))
    if report.get("schema") != SCHEMA:
        raise ValueError("%s: unsupported report schema %r" % (path, report.get("schema")))
    if not isinstance(report.get("stages"), list):
        raise ValueError("%s: report stages must be an array" % path)
    results = report.get("results")
    if not isinstance(results, dict) or not isinstance(results.get("tests"), list):
        raise ValueError("%s: report results must contain a tests array" % path)
    mutation = report.get("mutation")
    if mutation is not None:
        if not isinstance(mutation, dict) or not isinstance(mutation.get("mutants"), list):
            raise ValueError("%s: report mutation must contain a mutants array" % path)
        if "completeness" not in mutation:
            try:
                mutation["completeness"] = completeness(mutation)
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
                raise LegacyCompletenessError(path, report) from exc
    return report


def _optional_text(record, *keys):
    return all(record.get(key) is None or isinstance(record[key], str) for key in keys)


def _optional_text_list(value):
    return value is None or (isinstance(value, list) and all(isinstance(item, str) for item in value))


def _optional_number(value):
    return value is None or isinstance(value, (int, float)) and math.isfinite(value)


def _optional_records(value, *required_text):
    return value is None or (isinstance(value, list) and all(
        isinstance(row, dict) and all(isinstance(row.get(key), str) for key in required_text) for row in value))


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def _valid_cached_export(export):
    if not _optional_text_list(export.get("declared")):
        return False
    marker = export.get("marker")
    if marker is None:
        return True
    if not isinstance(marker, dict) or not _optional_text_list(marker.get("unmatched")):
        return False
    skipped = marker.get("skipped")
    total = marker.get("skipped_total")
    changed = marker.get("changed")
    return ((skipped is None or isinstance(skipped, list))
            and (total is None or _nonnegative_int(total))
            and (changed is None or isinstance(changed, list) and all(
                isinstance(entry, str) or isinstance(entry, dict) and isinstance(entry.get("path"), str)
                for entry in changed)))


def _valid_cached_broker(broker):
    if broker and not _nonnegative_int(broker.get("refused")):
        return False
    if broker.get("refused") and (not isinstance(broker.get("by"), list) or type(broker.get("dropped")) is not bool):
        return False
    for key in ("by", "benign"):
        rows = broker.get(key)
        if rows is not None and (not isinstance(rows, list) or any(
                not isinstance(row, list) or len(row) != 3 or not isinstance(row[0], str)
                or not _nonnegative_int(row[2]) for row in rows)):
            return False
    relay = broker.get("relay")
    return (_optional_records(broker.get("latest")) and _optional_records(broker.get("containers"))
            and (relay is None or isinstance(relay, dict) and all(
                _nonnegative_int(relay.get(key)) for key in ("events", "connections"))))


def _validate_report_metadata(meta, path):
    from .dockerfile import FOLDER_PATTERN

    if not _optional_number(meta.get("seconds")):
        raise ValueError("%s: report elapsed time must be a finite number" % path)
    tool = meta.get("tool")
    if tool is not None and (not isinstance(tool, dict)
                             or any(not isinstance(tool.get(key), str) for key in ("name", "version"))):
        raise ValueError("%s: report tool metadata must contain a text name and version" % path)
    if not _optional_text(meta, "run_id", "vm", "vm_host", "memory_advice") or not _optional_text_list(meta.get("warnings")):
        raise ValueError("%s: report run ID, VM, memory advice and warnings must be text" % path)
    for key in ("image", "image_build", "death", "files", "runner_memory", "runner_cpu", "export", "broker"):
        if meta.get(key) is not None and not isinstance(meta[key], dict):
            raise ValueError("%s: report %s metadata must be an object" % (path, key))
    if not _valid_cached_export(meta.get("export") or {}):
        raise ValueError("%s: report adapter export metadata is malformed" % path)
    if not _valid_cached_broker(meta.get("broker") or {}):
        raise ValueError("%s: report broker metadata is malformed" % path)

    image = meta.get("image")
    if image and (not isinstance(image.get("reference"), str) or not _optional_text(image, "digest", "id", "check_failed")):
        raise ValueError("%s: report image references and digests must be text" % path)
    build = meta.get("image_build") or {}
    images = build.get("images")
    error = build.get("error")
    logs = build.get("logs")
    if (not _optional_records(images, "folder")
            or any(not FOLDER_PATTERN.fullmatch(row["folder"]) or not _optional_text(row, "key", "result")
                   or not _optional_number(row.get("seconds"))
                   for row in images or [])
            or not _optional_records(logs, "folder")
            or any(not FOLDER_PATTERN.fullmatch(row["folder"]) or not _nonnegative_int(row.get("kept"))
                   or not _nonnegative_int(row.get("size")) or row["kept"] > row["size"] for row in logs or [])
            or not _optional_text_list(build.get("log_incomplete"))
            or (error is not None and (not isinstance(error, dict) or not _optional_text_list(error.get("tail"))
                                      or not _optional_text(error, "folder")
                                      or (error.get("folder") and not FOLDER_PATTERN.fullmatch(error["folder"]))))
            or not _optional_text(build, "final")):
        raise ValueError("%s: report image build metadata is malformed" % path)
    death = meta.get("death")
    if death and (not isinstance(death.get("cause"), str) or not _optional_text_list(death.get("observations"))):
        raise ValueError("%s: report death metadata must contain a text cause and observations" % path)
    files = meta.get("files") or {}
    total = files.get("total")
    if ((total is not None and type(total) is not int)
            or not _optional_text(files, "dir", "not_placed", "incomplete")
            or not all(_optional_text_list(files.get(key)) for key in ("declared", "unmatched"))
            or not _optional_records(files.get("files"), "path")
            or not _optional_records(files.get("skipped"), "path", "reason")):
        raise ValueError("%s: report file export metadata is malformed" % path)

    memory = meta.get("runner_memory") or {}
    state = memory.get("state")
    if memory and not isinstance(state, str):
        raise ValueError("%s: report runner memory metadata needs a state" % path)
    if state in ("final", "last_known") and (
            not {"peak", "limit"} <= memory.keys()
            or (state == "final" and "oom_kills" not in memory)
            or any(memory.get(key) is not None and type(memory[key]) is not int
                   for key in ("peak", "oom_kills", "oom_kills_test"))
            or (memory["limit"] not in (None, "max") and type(memory["limit"]) is not int)):
        raise ValueError("%s: report runner memory metadata is malformed" % path)
    cpu = meta.get("runner_cpu") or {}
    if cpu and cpu.get("state") not in ("measured", "none", "unavailable"):
        raise ValueError("%s: report runner CPU metadata needs a recognized state" % path)
    shares = ("throttled_share", "pressure", "host_pressure")
    if cpu.get("state") == "measured" and (
            not {"scope", "seconds", *shares} <= cpu.keys()
            or not _optional_text(cpu, "scope")
            or cpu["seconds"] is None or not _optional_number(cpu["seconds"])
            or any(cpu[key] is not None and (not _optional_number(cpu[key]) or not 0 <= cpu[key] <= 1) for key in shares)
            or (cpu["throttled_share"] is not None and (
                any(type(cpu.get(key)) is not int for key in ("periods", "throttled"))
                or "throttled_seconds" not in cpu or not _optional_number(cpu["throttled_seconds"])))):
        raise ValueError("%s: report runner CPU metadata is malformed" % path)


def _valid_mutant_location(mutant):
    location = mutant.get("location")
    start = location.get("start") if isinstance(location, dict) else None
    return isinstance(start, dict) and isinstance(start.get("line"), int)


def validate_report_records(report, path):
    """Reject damaged result records before using a finished group part's report."""
    if any(not isinstance(stage, dict) or not isinstance(stage.get("name"), str)
           or stage.get("status") not in ("ok", "fail") for stage in report["stages"]):
        raise ValueError("%s: report stages must contain named stage records with a valid status" % path)
    for stage in report["stages"]:
        if not _optional_text(stage, "reason"):
            raise ValueError("%s: report stage reasons must be text" % path)
        if not _optional_text(stage, "log"):
            raise ValueError("%s: report stage log paths must be text" % path)
        if not _optional_text_list(stage.get("tail")):
            raise ValueError("%s: report stage log tails must be arrays of text lines" % path)
    if any(not isinstance(test, dict) or not isinstance(test.get("name"), str)
           or test.get("status") not in TEST_STATUSES
           or not isinstance(test.get("extra") or {}, dict)
           or not isinstance(test.get("suite") or [], list)
           or any(not isinstance(name, str) for name in test.get("suite") or [])
           for test in report["results"]["tests"]):
        raise ValueError("%s: report tests must contain named test records with a valid status and suite" % path)
    if any(not _optional_text(test, "message", "trace") or not _optional_text(test.get("extra") or {}, "output")
           for test in report["results"]["tests"]):
        raise ValueError("%s: report test messages, traces and output must be text" % path)
    for test in report["results"]["tests"]:
        if not _optional_number(test.get("duration")):
            raise ValueError("%s: report test duration must be a finite number" % path)
        if not _optional_text(test, "filePath") or not _optional_text_list((test.get("extra") or {}).get("attachments")):
            raise ValueError("%s: report test files and attachments must name text paths" % path)
    meta = report.get("meta")
    if isinstance(meta, dict):
        _validate_report_metadata(meta, path)
    mutation = report.get("mutation")
    validate_comparison_records(mutation, path)
    if mutation is not None:
        for mutant in mutation["mutants"]:
            if not _valid_mutant_location(mutant):
                raise ValueError("%s: report mutants must contain a start line" % path)
            if not _optional_text(mutant, "diff", "statusReason"):
                raise ValueError("%s: report mutant diffs and status reasons must be text" % path)
        if not _optional_text_list(mutation.get("notes")):
            raise ValueError("%s: report mutation notes must be an array of text lines" % path)


def validate_mutation_records(mutation, path):
    """Check mutation data needed to count outcomes and read their historical evidence."""
    if mutation is None:
        return
    if any(not isinstance(mutant, dict) or not isinstance(mutant.get("id"), str)
           or not isinstance(mutant.get("file"), str)
           or (mutant.get("part") is not None and not isinstance(mutant["part"], int))
           or (mutant.get("pendingReason") is not None and not isinstance(mutant["pendingReason"], str))
           or mutant.get("status") not in MUTANT_STATUSES for mutant in mutation["mutants"]):
        raise ValueError("%s: report mutants must contain records with an id, file and valid status" % path)
    if mutation.get("completeness") not in COMPLETENESS:
        raise ValueError("%s: report mutation has invalid completeness" % path)
    for key in ("plan_size", "reused", "done"):
        if mutation.get(key) is not None and not isinstance(mutation[key], int):
            raise ValueError("%s: report mutation %s must be an integer" % (path, key))
    for key in ("unlisted", "unreadable"):
        try:
            int(mutation.get(key) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("%s: report mutation %s must be an integer" % (path, key)) from exc


def validate_comparison_records(mutation, path):
    """Check the previous run's outcomes and the text used to match mutant identities."""
    validate_mutation_records(mutation, path)
    if mutation is not None and any(not isinstance(mutant.get("mutatorName"), str)
                                    or not _optional_text(mutant, "sourceLine", "replacement")
                                    for mutant in mutation["mutants"]):
        raise ValueError("%s: report mutants must contain a mutator name and text for comparison" % path)


IMAGE_RESULTS = ("built", "present", "waited")
IMAGE_TAIL_LINES = 20  # the failure's last lines of build output the report keeps, each at most IMAGE_TAIL_CHARS
IMAGE_TAIL_CHARS = 200


def new_image_build(final, stage, logs):
    """meta.image_build: the project image's stage of a kind with image_build, from its outcome (protocol §3 "Image
    stage") and the logs the client read. `images`: each folder of the chain, neighbours first, `{folder, key,
    result, seconds, image_id, registry_checked}` for folders finished even on failure; `seconds` the whole stage
    (None when absent on an older server); `error` of a failed stage `{code,
    message, folder, step, mode, tail}`, with registry details when supplied; `logs` `{folder, size, kept, complete}`
    and `log_incomplete` the folders
    whose full log did not arrive whole."""
    stage = stage if isinstance(stage, dict) else {}
    images = []
    for image in stage.get("images") or []:
        if not isinstance(image, dict) or not isinstance(image.get("folder"), str):
            continue
        images.append({"folder": image["folder"], "key": image.get("key"),
                       "result": image.get("result") if image.get("result") in IMAGE_RESULTS else None,
                       "seconds": image.get("seconds"), "image_id": image.get("image_id"),
                       "registry_checked": image.get("registry_checked")})
    error = None
    if isinstance(stage.get("error"), dict):
        raw = stage["error"]
        details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
        tail = [str(line)[:IMAGE_TAIL_CHARS] for line in (details.get("tail") or []) if isinstance(line, str)]
        error = {"code": raw.get("code"), "message": raw.get("message"), "folder": details.get("folder"),
                 "step": details.get("step"), "mode": details.get("mode"), "tail": tail[-IMAGE_TAIL_LINES:]}
        for key in ("ref", "registry_message"):
            if isinstance(details.get(key), str) and details[key]:
                error[key] = details[key]
    kept = [{"folder": log["folder"], "size": log["size"], "kept": log["kept"], "complete": log["complete"]}
            for log in logs or []]
    incomplete = [log["folder"] for log in logs or [] if log.get("error") or log["kept"] < log["size"]]
    return {"final": final, "state": stage.get("state"), "seconds": stage.get("seconds"), "images": images,
            "error": error, "logs": kept, "log_incomplete": incomplete}
