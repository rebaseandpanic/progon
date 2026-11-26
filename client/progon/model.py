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
               source_line=None):
    if status not in MUTANT_STATUSES:
        raise ValueError("invalid mutant status: %s" % status)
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
    return mutant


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


def new_report(meta):
    return {"schema": SCHEMA, "meta": meta, "stages": [], "results": {"tests": []}, "mutation": None,
            "baseline": None}


def write_report(path, report):
    write_json(path, report)


def read_report(path):
    with open(path, encoding="utf-8") as handle:
        report = json.load(handle)
    if report.get("schema") != SCHEMA:
        raise ValueError("%s: unsupported report schema %r" % (path, report.get("schema")))
    return report
