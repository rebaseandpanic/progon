"""`progon stats`: what the pool did in a window, asked of every VM's progon-server (`stats`, protocol §3).

The window is `[start, the moment of the query)`: its start in UTC, each VM placing grants by its own clock.
"""

import calendar
import datetime
import math
import numbers
import re
import threading
import time
from dataclasses import dataclass

from . import server
from .errors import UsageError

DEFAULT_SINCE = "7d"
_SPAN = re.compile(r"([1-9][0-9]*)([hdw])\Z")
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})\Z")
_UNIT_SECONDS = {"h": 3600, "d": 86400, "w": 7 * 86400}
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
        start = now - int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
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
    if start < 0:
        raise UsageError("--since %s starts before 1970\n%s" % (text, USAGE))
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
            raise UsageError("progon stats does not take %r\n%s" % (argument, USAGE))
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
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _number(value):
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and value >= 0


def _keys(document, keys, check):
    return isinstance(document, dict) and all(key in document and check(document[key]) for key in keys)


def _distribution(value):
    def cells(entries):
        return isinstance(entries, list) and all(
            isinstance(entry, list) and len(entry) == 2 and all(_count(part) for part in entry) for entry in entries)

    return (isinstance(value, dict) and _count(value.get("n")) and "max" in value
            and (value["max"] is None or _number(value["max"])) and cells(value.get("exact"))
            and cells(value.get("geometric")))


def _coverage(value):
    if not isinstance(value, dict) or not all(key in value for key in ("history", "records", "data_since",
                                                                         "incomplete", "skipped_lines", "refusals")):
        return False
    return (isinstance(value["history"], dict) and isinstance(value["records"], dict)
            and (value["data_since"] is None or isinstance(value["data_since"], str))
            and isinstance(value["incomplete"], list) and _count(value["skipped_lines"])
            and (value["refusals"] is None or isinstance(value["refusals"], dict)))


def _projects(value):
    return (isinstance(value, dict) and isinstance(value.get("items"), list)
            and all(isinstance(item, dict) and isinstance(item.get("project"), str) and _count(item.get("grants"))
                    for item in value["items"])
            and _count(value.get("rest")) and isinstance(value.get("truncated"), bool))


def valid_document(document):
    """Whether `document` holds every part of the `stats` skeleton of format 1 (protocol §3): a VM's answer without
    one is no answer, and nothing of it is taken. Fields it does not know are allowed."""
    if not isinstance(document, dict) or document.get("format") != FORMAT:
        return False
    window = document.get("window")
    return (isinstance(window, dict) and isinstance(window.get("since"), str) and isinstance(window.get("now"), str)
            and _coverage(document.get("coverage"))
            and _keys(document, ("ended", "live", "with_outcome", "oom"), _count)
            and _keys(document.get("verdicts"), BUCKETS, _count)
            and _keys(document.get("expired"), ("activation", "lease"), _count)
            and _keys(document.get("mine"), ("confirmed", "inferred"), _count)
            and _number((document.get("mine") or {}).get("cpu_hours"))
            and _projects(document.get("projects"))
            and all(_distribution(document.get(name)) for name in ("wait", "preparation", "run"))
            and _keys(document.get("capacity"), ("cpu", "memory_mib", "disk_mib"), lambda v: isinstance(
                v, numbers.Real) and not isinstance(v, bool))
            and _keys(document.get("peaks"), ("cpu", "memory_mib", "disk_mib", "grants"), _number))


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
    if not valid_document(document):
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
    rank = max(1, math.ceil(fraction * total))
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
    projects, refusals_by_vm, refusals = {}, {}, {}
    for result in valid:
        for item in result.document["projects"]["items"]:
            projects[item["project"]] = projects.get(item["project"], 0) + item["grants"]
        kinds = {}
        for entry in result.document.get("refusals") or ():
            kinds[entry["refusal"]] = kinds.get(entry["refusal"], 0) + entry["count"]
            refusals[entry["refusal"]] = refusals.get(entry["refusal"], 0) + entry["count"]
        refusals_by_vm[result.label] = kinds

    def total(key):
        return sum(document[key] for document in documents)

    def field_total(part, key):
        return sum(document[part][key] for document in documents)

    return {
        "vms": [result.label for result in valid],
        "ended_by_vm": {result.label: result.document["ended"] for result in valid},
        "ended": total("ended"), "live": total("live"), "with_outcome": total("with_outcome"), "oom": total("oom"),
        "verdicts": {name: field_total("verdicts", name) for name in BUCKETS},
        "expired": {name: field_total("expired", name) for name in ("activation", "lease")},
        "mine": {"confirmed": field_total("mine", "confirmed"), "inferred": field_total("mine", "inferred"),
                 "cpu_hours": round(sum(document["mine"]["cpu_hours"] for document in documents), 6)},
        "projects": {"counts": projects, "rest": sum(document["projects"]["rest"] for document in documents),
                     "truncated": any(document["projects"]["truncated"] for document in documents)},
        "wait": merge_distributions(document["wait"] for document in documents),
        "preparation": merge_distributions(document["preparation"] for document in documents),
        "run": merge_distributions(document["run"] for document in documents),
        "refusals": {"by_vm": refusals_by_vm, "total": refusals},
    }


# ---- the short output (US-1): at most 6 lines -------------------------------------------------------

def percent(part, whole):
    """`41%`, `1.8%`, `<0.1%` for a share that is not zero but would print as one; `-` without a whole."""
    if not whole:
        return NO_VALUE
    value = 100.0 * part / whole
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
    line = "pool %s: %d runs" % (period, total["ended"])
    if total["ended"]:
        line += "  " + " ".join("%s %s" % (label, percent(total["ended_by_vm"][label], total["ended"]))
                                for label in total["vms"])
    if total["ended"] or total["live"]:
        line += "  now: %d running" % total["live"]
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
    line = "you (%s): %d runs %s, %s cpu·h" % (base, runs, percent(runs, total["ended"]), hours(mine["cpu_hours"]))
    confirmed = mine["confirmed"]
    if not confirmed:
        return line
    approximate = "~" if total["projects"]["truncated"] else ""
    ranked = sorted(total["projects"]["counts"].items(), key=lambda item: (-item[1], item[0]))[:2]
    shares = ["%s %s%s" % (name, approximate, percent(count, confirmed)) for name, count in ranked]
    others = confirmed - sum(count for _, count in ranked)
    if others > 0:
        shares.append("others %s%s" % (approximate, percent(others, confirmed)))
    return line + "; top projects (of %d confirmed): %s" % (confirmed, ", ".join(shares))
