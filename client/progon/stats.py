"""`progon stats`: what the pool did in a window, asked of every VM's progon-server (`stats`, protocol §3).

The window is `[start, the moment of the query)`: its start in UTC, each VM placing grants by its own clock.
"""

import calendar
import datetime
import json
import math
import numbers
import re
import sys
import threading
import time
from dataclasses import dataclass
from fractions import Fraction

from . import server
from .errors import UsageError

DEFAULT_SINCE = "7d"
_SPAN = re.compile(r"([0-9]+)([hdw])\Z")
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})\Z")
_UNIT_SECONDS = {"h": 3600, "d": 86400, "w": 7 * 86400}
_EARLIEST_UTC = calendar.timegm((1, 1, 1, 0, 0, 0))
USAGE = "usage: progon stats [--since <N>h|<N>d|<N>w|YYYY-MM-DD] [--full] [--json]"


@dataclass(frozen=True)
class Options:
    since: float  # the window's start, epoch seconds (UTC)
    period: str  # the window as the command line gave it (`7d` by default): the summary's label
    full: bool  # --full: the aggregates by name and the grants, as text
    json: bool  # --json: one JSON object (wins over --full)


def window_start(text, now):
    """The start of the window `text` names: `<N>h`, `<N>d` or `<N>w` before `now` (N a whole number from 1), or
    `YYYY-MM-DD`, the start of that day in UTC. Anything else (a git ref, `0d`, `1.5d`) is a UsageError."""
    match = _SPAN.match(text)
    if match:
        digits = match.group(1).lstrip("0")
        if not digits:
            raise UsageError("--since requires a positive duration\n%s" % USAGE)
        try:
            start = now - int(digits) * _UNIT_SECONDS[match.group(2)]
        except (ValueError, OverflowError):
            raise UsageError("--since duration is outside the UTC date range\n%s" % USAGE) from None
    else:
        match = _DATE.match(text)
        if not match:
            raise UsageError("--since takes <N>h, <N>d, <N>w (N from 1) or YYYY-MM-DD, not %r\n%s" % (text, USAGE))
        year, month, day = (int(part) for part in match.groups())
        try:
            datetime.date(year, month, day)  # 2026-13-01 and 2026-02-30 are no dates
        except ValueError:
            raise UsageError("--since %s is not a date\n%s" % (text, USAGE)) from None
        start = calendar.timegm((year, month, day, 0, 0, 0))
    if start < _EARLIEST_UTC:
        raise UsageError("--since duration is outside the UTC date range\n%s" % USAGE)
    return float(start)


def parse_args(argv, now):
    """The options of `progon stats` (`argv` without the command), checked before any VM is asked."""
    since_text, full, as_json = None, False, False
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--full":
            full = True
        elif argument == "--json":
            as_json = True
        elif argument == "--since" or argument.startswith("--since="):
            if since_text is not None:
                raise UsageError("--since is given twice\n%s" % USAGE)
            if argument == "--since":
                index += 1
                if index == len(argv):
                    raise UsageError("--since needs a value\n%s" % USAGE)
                since_text = argv[index]
            else:
                since_text = argument[len("--since="):]
        else:
            raise UsageError("stats does not take %r\n%s" % (argument, USAGE))
        index += 1
    period = DEFAULT_SINCE if since_text is None else since_text
    return Options(since=window_start(period, now), period=period, full=full and not as_json, json=as_json)


# ---- the poll of the VMs ------------------------------------------------------------------

# Each VM's own budget, from the start of its request: `stats` and, after an error, the `hello` that tells an older
# server from a failing one share it.
POLL_SECONDS = 15
# Less than this left of a VM's budget: no `hello` (a call cannot be made in it).
MIN_CALL_SECONDS = 1
STATE_CORRUPT = "state_corrupt"
# What became of each VM's poll: one of these (protocol §3 `stats`, the summary's marks).
VALID, UNREACHABLE, TOO_OLD, FAILED, CORRUPT = "valid", "unreachable", "too_old", "failed", "state_corrupt"
BUCKETS = ("infra", "timeout", "cancelled", "green", "failed", "configuration", "not_green", "baseline_not_confirmed",
           "other")
FORMAT = 1


@dataclass
class Poll:
    """One VM's answer: `status` (VALID, UNREACHABLE, TOO_OLD, FAILED, CORRUPT), the error `code` of FAILED, the
    document of VALID."""
    label: str
    status: str
    code: str = None
    document: dict = None


def _count(value):
    return type(value) is int and value >= 0


def _number(value):
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and value >= 0


def _finite_number(value):
    return _number(value) and value <= sys.float_info.max


def _measurement(value):
    """A numeric capacity or peak as received, including integers the text formatter cannot show."""
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def finite_sum(values):
    """Sum finite numbers exactly before converting a float result to the display range."""
    values = tuple(values)
    fractional = any(isinstance(value, float) for value in values)
    total = sum(map(Fraction, values) if fractional else values)
    if not -sys.float_info.max <= total <= sys.float_info.max:
        return None
    return float(total) if fractional else total


def _keys(document, keys, check):
    return isinstance(document, dict) and all(key in document and check(document[key]) for key in keys)


def _distribution(value):
    def cells(entries, lower, upper):
        return isinstance(entries, list) and all(
            isinstance(entry, list) and len(entry) == 2 and _count(entry[0]) and lower <= entry[0] <= upper
            and _count(entry[1]) for entry in entries)

    return (isinstance(value, dict) and _count(value.get("n")) and "max" in value
            and (value["max"] is None if value["n"] == 0 else _finite_number(value["max"]))
            and value.get("exact_limit", EXACT_LIMIT) == EXACT_LIMIT and value.get("alpha", ALPHA) == ALPHA
            and cells(value.get("exact"), 0, EXACT_LIMIT)
            and cells(value.get("geometric"), 1, MAX_GEOMETRIC_INDEX))


def _coverage(value):
    if not isinstance(value, dict) or not all(key in value for key in ("history", "records", "data_since",
                                                                         "incomplete", "skipped_lines", "refusals")):
        return False
    history, records, refusals = value["history"], value["records"], value["refusals"]
    return (_keys(history, ("enabled_at", "since"), lambda field: field is None or isinstance(field, str))
            and _keys(records, ("since",), lambda field: isinstance(field, str))
            and (value["data_since"] is None or isinstance(value["data_since"], str))
            and isinstance(value["incomplete"], list)
            and all(_keys(row, ("month", "source", "reason"), lambda field: isinstance(field, str))
                    for row in value["incomplete"])
            and _count(value["skipped_lines"])
            and (refusals is None or (_keys(refusals, ("since",), lambda field: isinstance(field, str))
                 and isinstance(refusals.get("incomplete_months"), list)
                 and all(isinstance(month, str) for month in refusals["incomplete_months"]))))


def _projects(value, key="project"):
    return (isinstance(value, dict) and isinstance(value.get("items"), list)
            and all(isinstance(item, dict) and isinstance(item.get(key), str) and _count(item.get("grants"))
                    for item in value["items"])
            and _count(value.get("rest")) and isinstance(value.get("truncated"), bool))


def _repositories(document):
    """The caller's repositories of a VM's answer; an empty part from a server before them (or one not well formed:
    it is optional, so the rest of the answer stands)."""
    value = document.get("repositories")
    return value if _projects(value, "repository") else {"items": [], "rest": 0, "truncated": False}


def _name_of(row, key):
    return isinstance(row, dict) and key in row and (row[key] is None or isinstance(row[key], str))


def _counts(value, required=()):
    return (isinstance(value, dict) and all(name in value for name in required)
            and all(isinstance(name, str) and _count(count) for name, count in value.items()))


def _verdict_row(row, key):
    return _name_of(row, key) and all(
        isinstance(row.get(side), dict) and _counts(row[side].get("verdicts"), BUCKETS)
        and _counts(row[side].get("other_labels")) and _count(row[side].get("no_outcome"))
        for side in ("started", "not_started"))


def _expired_row(row, key):
    return _name_of(row, key) and _count(row.get("activation")) and _count(row.get("lease"))


def _usage_rows(rows, keys, *, allow_missing=False):
    def valid(row, keys):
        return (isinstance(row, dict)
                and all(_name_of(row, key) or (allow_missing and key not in row) for key in keys)
                and all(_finite_number(row.get(metric, 0 if allow_missing else None))
                        for metric in ("cpu_hours", "gib_hours")))

    return _optional_rows(rows, valid, keys)


def _optional_rows(rows, check, key):
    """The rows of an optional part of a full document (one an older server does not send): all of them when each is
    well formed, else none, so the rest of the answer stands."""
    return rows if isinstance(rows, list) and all(check(row, key) for row in rows) else []


def _rows(document, key, check):
    rows = document.get(key)
    return isinstance(rows, list) and all(check(row) for row in rows)


def _grant_row(row):
    if not isinstance(row, dict) or not isinstance(row.get("grant_id"), str):
        return False
    if not all(row.get(key) is None or _finite_number(row[key]) for key in ("cpu", "memory_mib", "disk_mib")):
        return False
    outcome = row.get("outcome")
    if outcome is None:
        return True
    if not isinstance(outcome, dict):
        return False
    waited = outcome.get("waited_seconds")
    return waited is None or (_count(waited) and waited <= (1 << 63) - 1)


def _full_document(document):
    return (_rows(document, "days", lambda row: _keys(row, ("day",), lambda day: isinstance(day, str))
                  and _count(row.get("grants")))
            and all(_rows(document, "verdicts_by_" + section, lambda row: _verdict_row(row, name))
                    and _rows(document, "expired_by_" + section, lambda row: _expired_row(row, name))
                    for section, name in (("project", "project"), ("kind", "run_kind")))
            and _keys(document.get("broker_refusals"), ("count",), _count)
            and isinstance(document["broker_refusals"].get("incomplete"), bool)
            and _rows(document, "grants", _grant_row))


def valid_document(document, full=False):
    """Whether `document` holds every part of the `stats` skeleton of format 1 (protocol §3): a VM's answer without
    one is no answer, and nothing of it is taken. Fields it does not know are allowed."""
    if not isinstance(document, dict) or type(document.get("format")) is not int or document["format"] != FORMAT:
        return False
    window = document.get("window")
    return (isinstance(window, dict) and isinstance(window.get("since"), str) and isinstance(window.get("now"), str)
            and _coverage(document.get("coverage"))
            and _keys(document, ("ended", "live", "with_outcome", "oom"), _count)
            and _keys(document.get("verdicts"), BUCKETS, _count)
            and _keys(document.get("expired"), ("activation", "lease"), _count)
            and _keys(document.get("mine"), ("confirmed", "inferred"), _count)
            and _finite_number(document["mine"].get("cpu_hours"))
            and _projects(document.get("projects"))
            and all(_distribution(document.get(name)) for name in ("wait", "preparation", "run"))
            and _keys(document.get("capacity"), ("cpu", "memory_mib", "disk_mib"), _measurement)
            and _keys(document.get("peaks"), ("cpu", "memory_mib", "disk_mib"),
                      lambda value: _measurement(value) and value >= 0)
            and _count(document["peaks"].get("grants"))
            and (not (full or "refusals" in document) or _rows(
                document, "refusals", lambda row: _keys(row, ("refusal",), lambda kind: isinstance(kind, str))
                and _count(row.get("count"))))
            and (not full or _full_document(document)))


def ask(srv, since, base, full, clock=time):
    """Poll one VM within its own POLL_SECONDS from the start of its request. An error other than the network's, a
    damaged record's or an unreadable answer is told apart by `hello` in what is left of that budget: a server
    without `stats` in its features is too old; one with it, or a `hello` that fails or has no time, failed."""
    deadline = clock.monotonic() + POLL_SECONDS
    try:
        document = srv.stats(since, base, full, timeout=POLL_SECONDS)
    except server.ServerError as exc:
        if exc.code == server.SSH_FAILED:
            return Poll(srv.label, UNREACHABLE)
        if exc.code == STATE_CORRUPT:
            return Poll(srv.label, CORRUPT)
        if exc.code == server.BAD_REPLY:
            return Poll(srv.label, FAILED, server.BAD_REPLY)
        left = deadline - clock.monotonic()
        if left >= MIN_CALL_SECONDS:
            try:
                features = srv.hello(timeout=left).get("features") or ()
            except server.ServerError:
                features = (server.STATS,)  # no answer to tell by: the failure of `stats` stands
            if server.STATS not in features:
                return Poll(srv.label, TOO_OLD)
        return Poll(srv.label, FAILED, exc.code)
    if not valid_document(document, full):
        return Poll(srv.label, FAILED, server.BAD_REPLY)
    return Poll(srv.label, VALID, document=document)


def poll(servers, since, base, full, clock=time):
    """Every VM at once, each on its own thread and budget; [Poll] in the order of `servers`. The host memory of
    `progon.reach` is neither asked nor told: every VM is polled, and a VM that does not answer only gets its mark."""
    results = [None] * len(servers)

    def work(index, srv):
        try:
            results[index] = ask(srv, since, base, full, clock)
        except Exception as exc:  # noqa: BLE001 - one VM's defect is its mark, never the others' answers
            results[index] = Poll(srv.label, FAILED, type(exc).__name__)

    threads = [threading.Thread(target=work, args=(index, srv), name="progon-stats-%s" % srv.label, daemon=True)
               for index, srv in enumerate(servers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


def ask_pool(config, transport, options, clock=time):
    """Poll the configured VMs with the caller's base (`Config.owner_base`, never the owner with its session)."""
    servers = server.servers_from(config, transport)
    return poll(servers, options.since, config.owner_base, options.full or options.json, clock)


# ---- the pool: the valid answers brought together (protocol §3 `stats`) -------------------------------------

# The distributions of format 1: whole seconds up to `exact_limit` exactly, above it geometric buckets
# (limit * (1 + alpha)^(k-1), limit * (1 + alpha)^k]; `n` and `max` exact.
EXACT_LIMIT = 20
ALPHA = 0.05
MAX_GEOMETRIC_INDEX = math.floor(math.log(sys.float_info.max / EXACT_LIMIT, 1 + ALPHA))
EXIT_NO_ANSWER = 2
# The buckets the verdict line shows, under the labels of the client's summary (decision 9).
SHOWN_VERDICTS = (("infra", "INFRA"), ("timeout", "TIMEOUT"), ("cancelled", "CANCELLED"))
NO_VALUE = "-"


def merge_distributions(distributions):
    """One distribution of the values of all: counts added per second and per bucket, `n` summed and `max` the
    largest, both exact."""
    exact, geometric, total, largest = {}, {}, 0, None
    limit, alpha = EXACT_LIMIT, ALPHA
    for distribution in distributions:
        limit, alpha = distribution.get("exact_limit", limit), distribution.get("alpha", alpha)
        total += distribution["n"]
        if distribution["max"] is not None:
            largest = distribution["max"] if largest is None else max(largest, distribution["max"])
        for table, cells in ((exact, distribution["exact"]), (geometric, distribution["geometric"])):
            for key, count in cells:
                table[key] = table.get(key, 0) + count
    return {"n": total, "max": largest, "exact": [[key, exact[key]] for key in sorted(exact)],
            "geometric": [[key, geometric[key]] for key in sorted(geometric)], "exact_limit": limit, "alpha": alpha}


def percentile(distribution, fraction):
    """The nearest-rank percentile, as the server defines it: the value of rank ceil(fraction * n) (at least 1); a
    geometric bucket stands for its upper bound, never above `max`. None without a value."""
    total = distribution["n"]
    if not total:
        return None
    rank = max(1, math.ceil(Fraction(str(fraction)) * total))
    seen = 0
    for second, count in distribution["exact"]:
        seen += count
        if seen >= rank:
            return second
    growth = 1 + distribution.get("alpha", ALPHA)
    for index, count in distribution["geometric"]:
        seen += count
        if seen >= rank:
            return min(round(distribution.get("exact_limit", EXACT_LIMIT) * growth ** index, 3), distribution["max"])
    return distribution["max"]


def pool(polls):
    """The valid answers of `polls` brought together: exact sums, merged distributions, your projects summed over the
    VMs, the refusals of each VM kept under its label and summed by kind. Nothing of an invalid answer is taken."""
    valid = [result for result in polls if result.status == VALID]
    documents = [result.document for result in valid]
    projects, repositories, refusals_by_vm, refusals = {}, {}, {}, {}
    for result in valid:
        for item in result.document["projects"]["items"]:
            projects[item["project"]] = projects.get(item["project"], 0) + item["grants"]
        for item in _repositories(result.document)["items"]:
            repositories[item["repository"]] = repositories.get(item["repository"], 0) + item["grants"]
        kinds = {}
        for entry in result.document.get("refusals") or ():
            kinds[entry["refusal"]] = kinds.get(entry["refusal"], 0) + entry["count"]
            refusals[entry["refusal"]] = refusals.get(entry["refusal"], 0) + entry["count"]
        refusals_by_vm[result.label] = kinds

    def total(key):
        return sum(document[key] for document in documents)

    def field_total(part, key):
        return sum(document[part][key] for document in documents)

    mine_hours = finite_sum(document["mine"]["cpu_hours"] for document in documents)
    return {
        "vms": [result.label for result in valid],
        "ended_by_vm": {result.label: result.document["ended"] for result in valid},
        "ended": total("ended"), "live": total("live"), "with_outcome": total("with_outcome"), "oom": total("oom"),
        "verdicts": {name: field_total("verdicts", name) for name in BUCKETS},
        "expired": {name: field_total("expired", name) for name in ("activation", "lease")},
        "mine": {"confirmed": field_total("mine", "confirmed"), "inferred": field_total("mine", "inferred"),
                 "cpu_hours": round(mine_hours, 6) if mine_hours is not None else None},
        "projects": {"counts": projects, "rest": sum(document["projects"]["rest"] for document in documents),
                     "truncated": any(document["projects"]["truncated"] for document in documents)},
        "repositories": {"counts": repositories,
                         "rest": sum(_repositories(document)["rest"] for document in documents),
                         "truncated": any(_repositories(document)["truncated"] for document in documents)},
        "wait": merge_distributions(document["wait"] for document in documents),
        "preparation": merge_distributions(document["preparation"] for document in documents),
        "run": merge_distributions(document["run"] for document in documents),
        "refusals": {"by_vm": refusals_by_vm, "total": refusals},
    }


# ---- the short output (US-1): at most 6 lines -------------------------------------------------------

def percent(part, whole):
    """`41%`, `1.8%`, `<0.1%` for a positive share that would print as zero; `-` for an unavailable share."""
    if not whole:
        return NO_VALUE
    try:
        value = (100 * part) / whole
    except OverflowError:
        return NO_VALUE
    if value >= 10:
        text = "%d" % round(value)
    elif part and value < 0.05:
        return "<0.1%"
    else:
        text = ("%.1f" % value).rstrip("0").rstrip(".")
    return text + "%"


def duration(seconds):
    """`0s`, `4m12s`, `2h05m`; `-` without a measure."""
    if seconds is None:
        return NO_VALUE
    whole = int(round(seconds))
    if whole < 60:
        return "%ds" % whole
    if whole < 3600:
        return "%dm%02ds" % divmod(whole, 60)
    hours, rest = divmod(whole, 3600)
    return "%dh%02dm" % (hours, rest // 60)


def hours(value):
    if value is None:
        return NO_VALUE
    return "%d" % round(value) if value >= 10 else ("%.1f" % value).rstrip("0").rstrip(".")


def marks(polls):
    """Every VM's mark, in label order: the failures of the poll, and of a valid answer its incomplete history and a
    coverage that starts later than the window."""
    entries = []
    for result in polls:
        if result.status == UNREACHABLE:
            entries.append("%s unreachable" % result.label)
        elif result.status == TOO_OLD:
            entries.append("%s: server too old for stats, update it" % result.label)
        elif result.status == FAILED:
            entries.append("%s: stats failed (%s)" % (result.label, result.code))
        elif result.status == CORRUPT:
            entries.append("%s: state corrupt, admission closed" % result.label)
        else:
            coverage = result.document["coverage"]
            if coverage["incomplete"]:
                entries.append("%s: history incomplete" % result.label)
            if coverage["data_since"]:
                entries.append("%s: data since %s" % (result.label, coverage["data_since"][:10]))
    return entries


def short_lines(polls, period, base):
    """(exit code, lines) of `progon stats`: the pool over the valid answers and one line of marks; with no valid
    answer, the marks of every VM and EXIT_NO_ANSWER."""
    noted = marks(polls)
    if not any(result.status == VALID for result in polls):
        return EXIT_NO_ANSWER, ["progon stats: no VM answered: " + "; ".join(noted)]
    total = pool(polls)
    lines = [_pool_line(total, period)]
    if total["ended"] == 0 and total["live"] == 0:
        lines += ["wait: " + NO_VALUE, "verdicts: " + NO_VALUE, "you (%s): %s" % (base, NO_VALUE)]
    else:
        lines += [_wait_line(total), _verdict_line(total), _you_line(total, base)]
    if noted:
        lines.append("; ".join(noted))
    return 0, lines


def _pool_line(total, period):
    line = "pool %s: %s runs" % (period, _count_text(total["ended"]))
    if total["ended"]:
        line += "  " + " ".join("%s %s" % (label, percent(total["ended_by_vm"][label], total["ended"]))
                                for label in total["vms"])
    if total["ended"] or total["live"]:
        line += "  now: %s running" % _count_text(total["live"])
    return line


def _wait_line(total):
    return "wait: p50 %s p95 %s | prep p50 %s | run p50 %s" % (
        duration(percentile(total["wait"], 0.5)), duration(percentile(total["wait"], 0.95)),
        duration(percentile(total["preparation"], 0.5)), duration(percentile(total["run"], 0.5)))


def _verdict_line(total):
    parts = ["%s %s" % (label, percent(total["verdicts"][name], total["with_outcome"]))
             for name, label in SHOWN_VERDICTS]
    parts.append("OOM %s" % percent(total["oom"], total["ended"]))
    parts.append("expired %s" % percent(sum(total["expired"].values()), total["ended"]))
    line = "verdicts: " + " ".join(parts)
    missing = total["ended"] - total["with_outcome"]
    if missing > 0:
        line += " (no verdict: %s)" % percent(missing, total["ended"])
    return line


def _you_line(total, base):
    mine = total["mine"]
    runs = mine["confirmed"] + mine["inferred"]
    line = "you (%s): %s runs %s, %s cpu·h" % (
        base, _count_text(runs), percent(runs, total["ended"]), hours(mine["cpu_hours"]))
    confirmed = mine["confirmed"]
    if not confirmed:
        return line
    approximate = "~" if total["projects"]["truncated"] else ""
    ranked = sorted(total["projects"]["counts"].items(), key=lambda item: (-item[1], item[0]))[:2]
    shares = ["%s %s%s" % (name, approximate, percent(count, confirmed)) for name, count in ranked]
    others = confirmed - sum(count for _, count in ranked)
    if others > 0:
        shares.append("others %s%s" % (approximate, percent(others, confirmed)))
    line += "; top projects (of %s confirmed): %s" % (_count_text(confirmed), ", ".join(shares))
    repositories = total["repositories"]
    named = sum(repositories["counts"].values()) + repositories["rest"]
    if not named:  # none from an older server or client: the line stays as it was
        return line
    # shares of the confirmed grants, as in --full: a grant that names no repository is in none of them
    approximate = "~" if repositories["truncated"] else ""
    ranked = sorted(repositories["counts"].items(), key=lambda item: (-item[1], item[0]))[:2]
    shares = ["%s %s%s" % (name, approximate, percent(count, confirmed)) for name, count in ranked]
    others = named - sum(count for _, count in ranked)
    if others > 0:
        shares.append("others %s%s" % (approximate, percent(others, confirmed)))
    return line + "; top repositories: " + ", ".join(shares)



# ---- --json and --full (US-2): the polls, the aggregates of the pool and of each VM, the grants ----------------

LABELS = {"infra": "INFRA", "timeout": "TIMEOUT", "cancelled": "CANCELLED", "green": "GREEN", "failed": "FAILED",
          "configuration": "CONFIGURATION ERROR", "not_green": "NOT GREEN", "baseline_not_confirmed":
          "BASELINE NOT CONFIRMED", "other": "other"}
# Why the requested sum held at a moment can exceed the static capacity, per resource: what admission holds instead.
CAPACITY_NOTES = (
    ("cpu", "cpu", "", "admission counts the measured load and, after a grant's start window, holds only its "
                       "cpu_floor"),
    ("memory_mib", "memory", " MiB", "after a grant's start window admission holds its measured memory, not what it "
                                     "requested"),
    ("disk_mib", "disk", " MiB", "admission holds only the part of a grant's request not yet used"),
)


def share(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator}


def _measure(distribution):
    return {"n": distribution["n"], "max": distribution["max"], "p50": percentile(distribution, 0.5),
            "p95": percentile(distribution, 0.95)}


def _add_cells(target, cells):
    for side in ("started", "not_started"):
        cell = cells.get(side) or {}
        into = target.setdefault(side, {"verdicts": {name: 0 for name in BUCKETS}, "other_labels": {},
                                        "no_outcome": 0})
        for name, count in (cell.get("verdicts") or {}).items():
            into["verdicts"][name] = into["verdicts"].get(name, 0) + count
        for label, count in (cell.get("other_labels") or {}).items():
            into["other_labels"][label] = into["other_labels"].get(label, 0) + count
        into["no_outcome"] += cell.get("no_outcome", 0)


def _keyed(rows, name):
    """Rows by their `name` (None last), each a dict with that key first."""
    return [dict({name: key}, **value) for key, value in sorted(rows.items(), key=lambda item: (
        item[0] is None, "" if item[0] is None else str(item[0])))]


def _finite_usage(totals):
    """Keep usage rows whose CPU and memory totals both fit in the output."""
    return {name: amounts for name, amounts in totals.items() if all(map(_finite_number, amounts.values()))}


def aggregates(valid):
    """The aggregates of the valid answers `valid` (one VM's, or the pool's): counts, shares as numerator and
    denominator, distributions, yours, and, from the full documents, the aggregates by name."""
    total = pool(valid)
    ended, with_outcome = total["ended"], total["with_outcome"]
    mine = total["mine"]
    days, by_project, by_repository, by_kind = {}, {}, {}, {}
    expired_project, expired_repository, expired_kind = {}, {}, {}
    by_base, use_project, use_repository, use_kind = {}, {}, {}, {}
    broker = {"count": 0, "incomplete": False}
    for result in valid:
        document = result.document
        for row in document.get("days") or ():
            days[row["day"]] = days.get(row["day"], 0) + row["grants"]
        for rows, table, key in ((document.get("verdicts_by_project"), by_project, "project"),
                                 (_optional_rows(document.get("verdicts_by_repository"), _verdict_row,
                                                 "repository"), by_repository, "repository"),
                                 (document.get("verdicts_by_kind"), by_kind, "run_kind")):
            for row in rows or ():
                _add_cells(table.setdefault(row.get(key), {}), row)
        for rows, table, key in ((document.get("expired_by_project"), expired_project, "project"),
                                 (_optional_rows(document.get("expired_by_repository"), _expired_row,
                                                 "repository"), expired_repository, "repository"),
                                 (document.get("expired_by_kind"), expired_kind, "run_kind")):
            for row in rows or ():
                counts = table.setdefault(row.get(key), {"activation": 0, "lease": 0})
                for reason in counts:
                    counts[reason] += row.get(reason, 0)
        usage = document.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        for breakdown, table, key in (("by_base", by_base, ("base", "belonging")),
                                      ("by_project", use_project, ("project",)),
                                      ("by_repository", use_repository, ("repository",)),
                                      ("by_kind", use_kind, ("run_kind",))):
            optional = breakdown != "by_repository"
            for row in _usage_rows(usage.get(breakdown), key, allow_missing=optional):
                name = tuple(row.get(part) for part in key)
                held = table.setdefault(name if len(name) > 1 else name[0], {"cpu_hours": 0, "gib_hours": 0})
                # All contributions are nonnegative, so an overflowed row stays out of range.
                if not all(_finite_number(value) for value in held.values()):
                    continue
                held["cpu_hours"] = round(held["cpu_hours"] + row.get("cpu_hours", 0), 6)
                held["gib_hours"] = round(held["gib_hours"] + row.get("gib_hours", 0), 6)
        refused = document.get("broker_refusals") or {}
        broker["count"] += refused.get("count", 0)
        broker["incomplete"] = broker["incomplete"] or bool(refused.get("incomplete"))
    ranked = sorted(total["projects"]["counts"].items(), key=lambda item: (-item[1], item[0]))
    repositories = sorted(total["repositories"]["counts"].items(), key=lambda item: (-item[1], item[0]))
    return {
        "ended": ended, "live": total["live"], "with_outcome": with_outcome,
        "vms": [{"label": label, "ended": share(total["ended_by_vm"][label], ended)} for label in total["vms"]],
        "verdicts": {name: share(total["verdicts"][name], with_outcome) for name in BUCKETS},
        "no_verdict": share(ended - with_outcome, ended),
        "oom": share(total["oom"], ended),
        "expired": {reason: share(total["expired"][reason], ended) for reason in ("activation", "lease")},
        "wait": _measure(total["wait"]), "preparation": _measure(total["preparation"]), "run": _measure(total["run"]),
        "mine": {"confirmed": mine["confirmed"], "inferred": mine["inferred"], "cpu_hours": mine["cpu_hours"],
                 "runs": share(mine["confirmed"] + mine["inferred"], ended),
                 "projects": [{"project": name, "grants": share(count, mine["confirmed"])} for name, count in ranked],
                 "projects_rest": share(total["projects"]["rest"], mine["confirmed"]),
                 "projects_approximate": total["projects"]["truncated"],
                 "repositories": [{"repository": name, "grants": share(count, mine["confirmed"])}
                                  for name, count in repositories],
                 "repositories_rest": share(total["repositories"]["rest"], mine["confirmed"]),
                 "repositories_approximate": total["repositories"]["truncated"]},
        "days": [{"day": day, "grants": days[day]} for day in sorted(days)],
        "verdicts_by_project": _keyed(by_project, "project"),
        "verdicts_by_repository": _keyed(by_repository, "repository"),
        "verdicts_by_kind": _keyed(by_kind, "run_kind"),
        "expired_by_project": _keyed(expired_project, "project"),
        "expired_by_repository": _keyed(expired_repository, "repository"),
        "expired_by_kind": _keyed(expired_kind, "run_kind"),
        "usage": {
            "by_base": [{"base": base, "belonging": kind, **value} for (base, kind), value in sorted(
                _finite_usage(by_base).items(),
                key=lambda item: (item[0][0] is None, str(item[0][0] or ""), str(item[0][1])))],
            "by_project": _keyed(_finite_usage(use_project), "project"),
            "by_repository": _keyed(_finite_usage(use_repository), "repository"),
            "by_kind": _keyed(_finite_usage(use_kind), "run_kind"),
        },
        "refusals": {"by_vm": [{"label": label, "refusals": [{"refusal": kind, "count": count}
                                                             for kind, count in sorted(kinds.items())]}
                               for label, kinds in total["refusals"]["by_vm"].items()],
                     "total": [{"refusal": kind, "count": count}
                               for kind, count in sorted(total["refusals"]["total"].items())]},
        "broker_refusals": broker,
    }


def _vm_entry(result):
    document = result.document or {}
    return {"label": result.label, "outcome": result.status, "code": result.code,
            "window": document.get("window"), "capacity": document.get("capacity"),
            "coverage": document.get("coverage"), "peaks": document.get("peaks"),
            "ended": document.get("ended"), "live": document.get("live")}


def grants_in_end_order(valid):
    """Every grant of the window, each with the label of its VM, in the order of their end."""
    records = [dict(record, vm=result.label) for result in valid for record in result.document.get("grants") or ()]
    return sorted(records, key=lambda record: (str(record.get("ended_at") or ""), record["vm"],
                                               str(record.get("grant_id"))))


def json_document(polls, options, base):
    """The object of `--json` (format 1): the poll of every VM; with a valid answer, the aggregates of the pool and
    of each VM and the grants. Units: seconds, CPU, MiB, CPU·h, GiB·h; null for what is not known."""
    document = {"format": FORMAT, "window": {"period": options.period, "since": server.utc_moment(options.since)},
                "base": base, "vms": [_vm_entry(result) for result in polls]}
    valid = [result for result in polls if result.status == VALID]
    if valid:
        document["pool"] = aggregates(valid)
        document["by_vm"] = [dict({"label": result.label}, **aggregates([result])) for result in valid]
        document["grants"] = grants_in_end_order(valid)
    return document


def _decimal_count(value):
    if value is None:
        return None
    try:
        return str(value)
    except ValueError:  # Python's configured decimal integer conversion limit
        return None


def _count_text(value):
    shown = _decimal_count(value)
    return NO_VALUE if shown is None else shown


def _json_safe_counts(value):
    """Keep JSON's numeric types and mark integers beyond the decimal limit unavailable."""
    if type(value) is int and _decimal_count(value) is None:
        return None
    if isinstance(value, dict):
        return {key: _json_safe_counts(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe_counts(item) for item in value]
    return value


def dump_counts_json(document, *, sort_keys=False):
    """Encode the statistics, replacing only integers beyond the decimal limit with null."""
    settings = {"ensure_ascii": False, "sort_keys": sort_keys}
    try:
        return json.dumps(document, **settings)
    except ValueError:
        return json.dumps(_json_safe_counts(document), **settings)


def _cell_text(cell):
    # a bucket of a newer server is printed by its name in the document (format 1 only adds fields)
    parts = ["%s %s" % (LABELS.get(name, name), _count_text(count)) for name, count in cell["verdicts"].items()
             if count and name != "other"]
    parts += ["%s %s" % (label, _count_text(count)) for label, count in sorted(cell["other_labels"].items())]
    if cell["no_outcome"]:
        parts.append("no verdict %s" % _count_text(cell["no_outcome"]))
    return ", ".join(parts) or NO_VALUE


def _name(value):
    return NO_VALUE if value is None else str(value)


def full_lines(polls, options, base):
    """`--full`: the poll of every VM with its capacity and peaks, the aggregates of the pool by name, then one line
    per grant in the order of their end."""
    lines = ["progon stats %s (since %s), base %s" % (options.period, server.utc_moment(options.since), base)]
    for result in polls:
        if result.status != VALID:
            lines.append(next(mark for mark in marks([result])))
            continue
        document = result.document
        capacity, peak = document["capacity"], document["peaks"]
        lines.append("%s: answered, %s ended, %s live; peak %s grants at once" % (
            result.label, _count_text(document["ended"]), _count_text(document["live"]), _count_text(peak["grants"])))
        for key, name, unit, note in CAPACITY_NOTES:
            lines.append("  %s: capacity %s%s, peak requested %s%s (%s)" % (
                name, _number_text(capacity[key]), unit, _number_text(peak[key]), unit, note))
        lines += ["  " + mark for mark in marks([result])]
    valid = [result for result in polls if result.status == VALID]
    _, summary = short_lines(valid, options.period, base)
    lines += summary
    total = aggregates(valid)
    wait = total["wait"]
    lines.append("wait for quota: %s measured, p50 %s, p95 %s, max %s" % (
        _count_text(wait["n"]), duration(wait["p50"]), duration(wait["p95"]), duration(wait["max"])))
    mine = total["mine"]
    approximate = "~" if mine["repositories_approximate"] else ""
    shares = ["%s %s%s" % (row["repository"], approximate, percent(row["grants"]["numerator"], mine["confirmed"]))
              for row in mine["repositories"]]
    if mine["repositories_rest"]["numerator"]:
        shares.append("others %s%s" % (approximate, percent(mine["repositories_rest"]["numerator"],
                                                            mine["confirmed"])))
    lines.append("your repositories (of %s confirmed): %s" % (_count_text(mine["confirmed"]), ", ".join(shares) or NO_VALUE))
    lines.append("grants a day: " + (", ".join("%s %s" % (row["day"], _count_text(row["grants"])) for row in total["days"])
                                     or NO_VALUE))
    for title, rows, key in (("verdicts by project", total["verdicts_by_project"], "project"),
                             ("verdicts by repository", total["verdicts_by_repository"], "repository"),
                             ("verdicts by kind", total["verdicts_by_kind"], "run_kind")):
        lines.append(title + ":" + ("" if rows else " " + NO_VALUE))
        for row in rows:
            lines.append("  %s: started: %s; not started: %s" % (
                _name(row[key]), _cell_text(row["started"]), _cell_text(row["not_started"])))
    for title, rows, key in (("expired by project", total["expired_by_project"], "project"),
                             ("expired by repository", total["expired_by_repository"], "repository"),
                             ("expired by kind", total["expired_by_kind"], "run_kind")):
        lines.append("%s: %s" % (title, ", ".join("%s activation %s lease %s" % (
            _name(row[key]), _count_text(row["activation"]), _count_text(row["lease"])) for row in rows) or NO_VALUE))
    lines.append("OOM: %s" % _count_text(total["oom"]["numerator"]))
    usage = total["usage"]
    lines.append("usage by base: " + (", ".join("%s (%s) %s cpu·h %s GiB·h" % (
        _name(row["base"]), row["belonging"], hours(row["cpu_hours"]), hours(row["gib_hours"]))
        for row in usage["by_base"]) or NO_VALUE))
    for title, rows, key in (("usage by project", usage["by_project"], "project"),
                             ("usage by repository", usage["by_repository"], "repository"),
                             ("usage by kind", usage["by_kind"], "run_kind")):
        lines.append("%s: %s" % (title, ", ".join("%s %s cpu·h %s GiB·h" % (
            _name(row[key]), hours(row["cpu_hours"]), hours(row["gib_hours"])) for row in rows) or NO_VALUE))
    counted = {entry["label"]: entry["refusals"] for entry in total["refusals"]["by_vm"]}
    lines.append("refusals: " + ("; ".join(_refusals_text(result, counted.get(result.label) or [])
                                           for result in valid) or NO_VALUE))
    broker = total["broker_refusals"]
    lines.append("broker refusals: %s%s" % (_count_text(broker["count"]), " (incomplete)" if broker["incomplete"] else ""))
    records = grants_in_end_order(valid)
    lines.append("grants (%d):" % len(records))
    lines += [grant_line(record) for record in records]
    return lines


def refusal_coverage(document):
    """How much of the window a VM's refusals cover (only its history keeps them): `full`, `partial` (the history
    starts later than the window, or months of it are incomplete) or `none` (no history to read)."""
    refusals = document["coverage"].get("refusals")
    if not isinstance(refusals, dict):
        return "none"
    if refusals.get("incomplete_months") or (refusals.get("since") or "") > document["window"]["since"]:
        return "partial"
    return "full"


def _refusals_text(result, counted):
    """One VM's refusals by kind: a measured 0 only over a covered window; otherwise what is known and what is not."""
    coverage = refusal_coverage(result.document)
    if coverage == "none":
        return "%s not measured (no history)" % result.label
    text = "%s %s" % (result.label, ", ".join("%s %s" % (item["refusal"], _count_text(item["count"]))
                                            for item in counted) or "0")
    if coverage == "partial":
        refusals = result.document["coverage"]["refusals"]
        known = ["since %s" % refusals["since"]] if refusals["since"] > result.document["window"]["since"] else []
        if refusals.get("incomplete_months"):
            known.append("months incomplete %s" % " ".join(refusals["incomplete_months"]))
        text += " (partial: %s)" % ", ".join(known)
    return text


def _number_text(value):
    if value is None or not -sys.float_info.max <= value <= sys.float_info.max:
        return NO_VALUE
    return "%d" % value if float(value).is_integer() else str(round(value, 3))


def _flag(value):
    return NO_VALUE if value is None else ("yes" if value else "no")


def grant_line(record):
    """One grant: its VM, id, owner and base, what it requested, its moments, its end and the client's outcome."""
    outcome = record.get("outcome") or {}
    tests = NO_VALUE
    if any(outcome.get(name) is not None for name in ("passed", "failed", "skipped", "other")):
        tests = "/".join(_count_text(outcome.get(name)) for name in ("passed", "failed", "skipped", "other"))
    waited = outcome.get("waited_seconds")
    return ("%s %s %s owner %s base %s (%s) project %s repository %s kind %s cpu %s memory %s MiB disk %s MiB "
            "acquired %s started %s container ended %s ended %s end %s exit %s oom %s cleanup pending %s verdict %s "
            "waited %s tests %s") % (
        _name(record.get("ended_at")), record["vm"], _name(record.get("grant_id")), _name(record.get("owner")),
        _name(record.get("base")), _name(record.get("belonging")), _name(record.get("project")),
        _name(record.get("repository")), _name(record.get("run_kind")), _number_text(record.get("cpu")), _number_text(record.get("memory_mib")),
        _number_text(record.get("disk_mib")), _name(record.get("acquired_at")), _name(record.get("started_at")),
        _name(record.get("finished_at")), _name(record.get("ended_at")), _name(record.get("end") or "unknown"),
        _name(record.get("exit_code")), _flag(record.get("oom")), _flag(record.get("cleanup_pending")),
        _name(outcome.get("verdict")), NO_VALUE if waited is None else duration(waited), tests)


def output(polls, options, base):
    """(exit code, stdout lines, stderr lines) of `progon stats` in the mode `options` gives. With no valid answer the
    marks of every VM go to stderr, exit EXIT_NO_ANSWER; `--json` still prints its object, the polls only."""
    valid = any(result.status == VALID for result in polls)
    error = [] if valid else ["progon stats: no VM answered: " + "; ".join(marks(polls))]
    if options.json:
        document = json_document(polls, options, base)
        serialized = dump_counts_json(document, sort_keys=True)
        return (0 if valid else EXIT_NO_ANSWER), [serialized], error
    if not valid:
        return EXIT_NO_ANSWER, [], error
    if options.full:
        return 0, full_lines(polls, options, base), []
    code, lines = short_lines(polls, options.period, base)
    return code, lines, []
