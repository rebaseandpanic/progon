"""`stats`: what a root did in a window, from its run history, its grant records and its live grants (protocol §3).

Sources are read in one order: the grant records first (an unreadable one is `state_corrupt`), then host capacity,
then the history lines from the month the window starts in. gc writes a record's facts into the history and
makes them durable before it deletes the record (release.gc), so a grant whose record goes while `stats` reads is in
the lines read after it: each grant is counted once, merged by its id.

Merging a grant: each fact is the value of the highest rank. A `grant` or `update` line ranks with its `fseq`; the
record ranks with the `fseq` of its `history_mark` when its facts equal the mark's, else that `fseq` + 1/2 (it holds
a change no line has yet). At an equal rank the line wins: a record cannot be newer than the line its mark names.
The client outcome is the one with the greatest `(at, oseq)`, wherever it is (the record, inside a `grant` line, an
`outcome` line).

Nothing here takes a lock: records are replaced atomically, history lines are read only up to their newline.
"""

import datetime
import math
import re

from fractions import Fraction

from . import admission, grants as grants_module, history, preparation, store
from .errors import ProgonError

SECONDS_PER_DAY = 86400
DEFAULT_DAYS = 7
SINCE_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
# A session suffix the client appends to the owner's base: `/label=value(,label=value)*` (protocol §3 `stats`).
_NAME = r"[A-Za-z0-9_.:-]{1,64}"
SESSION_SUFFIX = re.compile(r"/%s=%s(?:,%s=%s)*\Z" % (_NAME, _NAME, _NAME, _NAME))
# An owner the client cut to fit: the cut base and `/id-<32 hex>`; its base cannot be told.
CUT_OWNER = re.compile(r"/id-[0-9a-f]{32}\Z")
CONFIRMED, INFERRED, UNKNOWN = "confirmed", "inferred", "unknown"
FORMAT = 1
# A verdict label of the client's summary -> the bucket `stats` counts it in (protocol §3, `report`); any other label
# is `other`, and the full document keeps it as it is.
BUCKETS = ("infra", "timeout", "cancelled", "green", "failed", "configuration", "not_green", "baseline_not_confirmed",
           "other")
VERDICT_BUCKETS = {
    "INFRASTRUCTURE FAILURE": "infra",
    "TIMEOUT": "timeout",
    "CANCELLED": "cancelled",
    "GREEN": "green",
    "FAILED": "failed",
    "CONFIGURATION ERROR": "configuration",
    "NOT GREEN (no test executed)": "not_green",
    "NOT GREEN (no mutant measured)": "not_green",
    "NOT GREEN (incomplete mutants)": "not_green",
    "NOT GREEN (incomplete tests)": "not_green",
    "BASELINE NOT CONFIRMED": "baseline_not_confirmed",
    "BASELINE NOT CONFIRMED (cannot tell)": "baseline_not_confirmed",
}
# The projects of your confirmed grants one VM names; the rest is one sum (protocol §3 `stats`).
PROJECT_LIMIT = 100
# Fewer repositories than projects in the short document: a repository is twice as long, and the two lists together
# keep it within 64 KiB of ASCII names (protocol §3).
REPOSITORY_LIMIT = 20
# A distribution (protocol §3 `stats`): whole seconds up to EXACT_LIMIT, kept exactly; above, geometric buckets
# (EXACT_LIMIT * GROWTH^(k-1), EXACT_LIMIT * GROWTH^k], k >= 1. `n` and `max` are exact.
EXACT_LIMIT = 20
ALPHA = 0.05
GROWTH = 1 + ALPHA
OUTCOME_KEYS = ("at", "oseq", "verdict", "waited_seconds", "base", "passed", "failed", "skipped", "other")


def moment_of(text):
    """Epoch seconds of a moment in a record or a line, None when it is absent or not a moment."""
    if not isinstance(text, str):
        return None
    try:
        return store.epoch(text)
    except ValueError:
        return None


def utc_day(moment):
    """The UTC day (`YYYY-MM-DD`) of epoch seconds, whatever the process's time zone."""
    return datetime.datetime.fromtimestamp(moment, tz=datetime.timezone.utc).date().isoformat()


def in_window(moment, since, now):
    """Whether epoch seconds `moment` lies in the window `[since, now)`."""
    return moment is not None and since <= moment < now


# ---- belonging to a base -------------------------------------------------------

def belonging(owner, outcome_base):
    """(kind, base) of a grant: `confirmed` with the base of its client outcome; else `inferred`, the owner without
    a last segment of the form of a session suffix (the owner itself when it has none); `unknown` for an owner the
    client cut (`/id-<32 hex>`)."""
    if isinstance(outcome_base, str):
        return CONFIRMED, outcome_base
    if not isinstance(owner, str) or CUT_OWNER.search(owner):
        return UNKNOWN, None
    suffix = SESSION_SUFFIX.search(owner)
    return INFERRED, owner[:suffix.start()] if suffix else owner


def is_mine(kind, base, caller_base):
    """Whether a grant of (kind, base) is the caller's: its base is the caller's, whole; an unknown one never."""
    return kind in (CONFIRMED, INFERRED) and caller_base is not None and base == caller_base


# ---- merging --------------------------------------------------------------------

def _outcome(fields, owner):
    """A client outcome in one form, whatever carried it: its keys, the base whole."""
    if not isinstance(fields, dict) or not isinstance(fields.get("oseq"), int) or moment_of(
            fields.get("at")) is None:
        return None
    outcome = {key: fields[key] for key in OUTCOME_KEYS if key in fields and key != "base"}
    if "waited_seconds" in outcome and not _valid_wait(outcome["waited_seconds"]):
        del outcome["waited_seconds"]
    outcome["base"] = history.base_of(owner, fields)
    return outcome


def _quantity(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= (1 << 63) - 1


def _counter(value):
    return type(value) is int and value >= 0


def _valid_wait(value):
    return _counter(value) and value <= grants_module.WAITED_LIMIT


def _valid_outcome(fields):
    return (isinstance(fields, dict) and moment_of(fields.get("at")) is not None
            and _counter(fields.get("oseq")) and fields["oseq"] > 0
            and isinstance(fields.get("verdict"), str)
            and ("waited_seconds" not in fields or _valid_wait(fields["waited_seconds"]))
            and all(_counter(fields[key]) for key in ("base_cut", "passed", "failed", "skipped", "other")
                    if key in fields)
            and ("base" not in fields or isinstance(fields["base"], str)))


def _valid_history_line(line):
    """Check fields used by stats, including partial updates and all version-1 additions readers may ignore."""
    kind = line.get("kind")
    if kind == "refusal":
        return moment_of(line.get("at")) is not None and isinstance(line.get("refusal"), str)
    if kind not in ("grant", "update", "outcome"):
        return isinstance(kind, str)
    if not isinstance(line.get("grant_id"), str):
        return False
    if kind == "outcome":
        return _valid_outcome(line)
    if not _counter(line.get("fseq")) or line["fseq"] == 0:
        return False
    text = ("owner", "project", "repository", "run_kind", "end")
    moments = ("acquired_at", "started_at", "finished_at", "ended_at")
    counters = ("oom_total", "broker_refusals")
    flags = ("started", "oom", "cleanup_pending", "broker_refusals_incomplete")
    prep = line.get("preparation_seconds", {})
    return (all(line.get(key) is None or isinstance(line[key], str) for key in text)
            and all(line.get(key) is None or moment_of(line[key]) is not None for key in moments)
            and all(line.get(key) is None or _quantity(line[key]) for key, _ in RESOURCES)
            and all(_counter(line[key]) for key in counters if key in line)
            and all(isinstance(line[key], bool) for key in flags if key in line)
            and (line.get("exit_code") is None or type(line["exit_code"]) is int)
            and isinstance(prep, dict) and all(_counter(seconds) for seconds in prep.values())
            and ("outcome" not in line or _valid_outcome(line["outcome"])))


def merge(root, records, lines):
    """The grants of `records` and history `lines`, one per id: [{grant_id, live, **facts, outcome}]."""
    parts = {}
    for line in lines:
        if line.get("kind") in ("grant", "update", "outcome") and isinstance(line.get("grant_id"), str):
            parts.setdefault(line["grant_id"], {"lines": [], "record": None})["lines"].append(line)
    for record in records:
        parts.setdefault(record["grant_id"], {"lines": [], "record": None})["record"] = record
    jobs = preparation.JobIndex(root)
    merged = []
    for gid, part in parts.items():
        best = {}  # fact -> (rank, line wins a tie, value)

        def offer(key, rank, from_line, value):
            # lines come in the order they were written: of two lines of one rank, the later one wins
            if key not in best or (rank, from_line) > best[key][:2] or (from_line and (rank, 1) == best[key][:2]):
                best[key] = (rank, from_line, value)

        outcomes = []
        for line in part["lines"]:
            if line["kind"] in ("grant", "update"):
                fseq = line.get("fseq")
                if not isinstance(fseq, int) or isinstance(fseq, bool):
                    continue
                for key in history.FACT_KEYS:
                    if key in line:
                        offer(key, fseq, 1, line[key])
        record = part["record"]
        if record is not None:
            facts = history.facts(root, record, jobs)
            mark = record.get("history_mark") or {}
            mark_fseq = mark.get("fseq") or 0
            rank = mark_fseq if facts == mark.get("facts") else mark_fseq + 0.5
            for key, value in facts.items():
                offer(key, rank, 0, value)
        if "owner" not in best:
            continue  # only an outcome of a grant whose facts are gone: nothing to count it with
        grant = {key: value[2] for key, value in best.items()}
        owner = grant["owner"]
        for line in part["lines"]:
            if line["kind"] == "grant" and isinstance(line.get("outcome"), dict):
                outcomes.append(_outcome(line["outcome"], owner))
            elif line["kind"] == "outcome":
                outcomes.append(_outcome(line, owner))
        if record is not None and isinstance(record.get("client_outcome"), dict):
            outcomes.append(_outcome(record["client_outcome"], owner))
        outcomes = [outcome for outcome in outcomes if outcome is not None]
        grant["outcome"] = max(outcomes, key=lambda o: (moment_of(o["at"]), o["oseq"])) if outcomes else None
        grant["grant_id"] = gid
        grant["live"] = record is not None and record.get("state") not in store.TERMINAL_STATES
        merged.append(grant)
    return merged


# ---- coverage ---------------------------------------------------------------------

def coverage(now, since, meta, retention_days, history_months, missing, unreadable, skipped):
    """What the sources cover of the window `[since, now)` (protocol §3 `stats`): the history from when it was
    enabled on the root (not before the oldest month it keeps), the grant records the last `retention_days`; their
    union starts at `data_since` when that is later than the window. A month the history wrote (`meta.months`) whose
    file is missing or unreadable is incomplete: nothing of it is a measured zero. Refusals are the history's only."""
    records_since = now - retention_days * SECONDS_PER_DAY
    history_since = None
    if meta is not None:
        enabled = moment_of(meta.get("enabled_at"))
        history_since = max(enabled if enabled is not None else now, history.retention_start(now, history_months))
    start = min(moment for moment in (records_since, history_since) if moment is not None)
    written = set(meta["months"]) if meta is not None else set()
    incomplete = sorted([{"month": month, "source": "history", "reason": "missing"}
                         for month in missing if month in written]
                        + [{"month": month, "source": "history", "reason": "unreadable"} for month in unreadable],
                        key=lambda entry: entry["month"])
    return {
        "history": {"enabled_at": meta.get("enabled_at") if meta is not None else None,
                    "since": store.iso(history_since) if history_since is not None else None},
        "records": {"since": store.iso(records_since)},
        "data_since": store.iso(start) if start > since else None,
        "incomplete": incomplete,
        "skipped_lines": skipped,
        "refusals": None if history_since is None else {
            "since": store.iso(max(history_since, since)),
            "incomplete_months": [entry["month"] for entry in incomplete]},
    }


# ---- one pass over the sources --------------------------------------------------

def collect(ctx, since, caller_base, now=None):
    """The merged grants, the refusals and the coverage of the window `[since, now)`, read in the order above.
    Raises `state_corrupt` for an unreadable grant record (as `status` and `acquire` do). `now`: the moment to count
    on, by default the VM's clock read here."""
    if now is None:
        now = ctx.now()
    records = store.list_grants(ctx.root)
    sample = ctx.capacity_sampler(ctx)
    try:
        meta = history.read_meta(ctx.root)
    except (OSError, ValueError):
        meta = None
    missing, unreadable, lines, skipped = [], [], [], 0
    if meta is not None:
        first = max(since, history.retention_start(now, ctx.config.history_months))
        lines, skipped, missing, unreadable = history.read_months(ctx.root, history.month_of(first),
                                                                  history.month_of(now))
        valid = [line for line in lines if _valid_history_line(line)]
        skipped += len(lines) - len(valid)
        lines = valid
    grants = merge(ctx.root, records, lines)
    for grant in grants:
        outcome = grant["outcome"]
        kind, base = belonging(grant.get("owner"), outcome.get("base") if outcome else None)
        grant.update(belonging=kind, base=base, mine=is_mine(kind, base, caller_base))
    refusals = [line for line in lines if line.get("kind") == "refusal"
                and in_window(moment_of(line.get("at")), since, now)]
    return {"now": now, "since": since, "grants": grants, "refusals": refusals, "sample": sample,
            "coverage": coverage(now, since, meta, ctx.config.retention_days, ctx.config.history_months,
                                 missing, unreadable, skipped)}


def ended_in(grant, since, now):
    """Whether the grant ended in the window: by the end of the grant, not of its container."""
    return in_window(moment_of(grant.get("ended_at")), since, now)


# ---- distributions ----------------------------------------------------------------

def bucket_index(value):
    """The geometric bucket of seconds `value` > EXACT_LIMIT: the least k >= 1 with value <= EXACT_LIMIT * GROWTH^k."""
    index = max(1, math.ceil(math.log(value / EXACT_LIMIT) / math.log(GROWTH)))
    while EXACT_LIMIT * GROWTH ** index < value:
        index += 1
    while index > 1 and EXACT_LIMIT * GROWTH ** (index - 1) >= value:
        index -= 1
    return index


def histogram(values):
    """The distribution of `values` (seconds, >= 0): {n, max, exact: [[second, count]], geometric: [[k, count]],
    exact_limit, alpha}; `max` is null without a value."""
    exact, geometric = {}, {}
    measured = [max(0, value) for value in values]
    for value in measured:
        if value <= EXACT_LIMIT:
            second = int(round(value))
            exact[second] = exact.get(second, 0) + 1
        else:
            index = bucket_index(value)
            geometric[index] = geometric.get(index, 0) + 1
    return {"n": len(measured), "max": max(measured) if measured else None,
            "exact": [[key, exact[key]] for key in sorted(exact)],
            "geometric": [[key, geometric[key]] for key in sorted(geometric)],
            "exact_limit": EXACT_LIMIT, "alpha": ALPHA}


def percentile(distribution, fraction):
    """The nearest-rank percentile of a distribution: the value of rank ceil(fraction * n) (at least 1) in order; a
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
    for index, count in distribution["geometric"]:
        seen += count
        if seen >= rank:
            return min(round(EXACT_LIMIT * GROWTH ** index, 3), distribution["max"])
    return distribution["max"]


# ---- holding --------------------------------------------------------------------------

def holding(grant, since, now):
    """The part of the window the grant held its resources: [acquired, end of the grant), a live one to `now`, cut by
    `[since, now)`; None when it held nothing in the window."""
    start = moment_of(grant.get("acquired_at"))
    end = now if grant.get("live") else moment_of(grant.get("ended_at"))
    if start is None or end is None:
        return None
    start, end = max(start, since), min(end, now)
    return (start, end) if start < end else None


RESOURCES = (("cpu", "cpu"), ("memory_mib", "memory_mib"), ("disk_mib", "disk_mib"))


def _amount(grant, key):
    value = grant.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def peaks(grants, since, now):
    """The peak over the moments of the window of what the holding grants requested, per resource, and of their
    number: half-open intervals, so a grant that ends at the moment another is acquired is not held with it."""
    events = []
    for grant in grants:
        held = holding(grant, since, now)
        if held is not None:
            events.append((held[0], 1, grant))
            events.append((held[1], 0, grant))
    events.sort(key=lambda event: (event[0], event[1]))
    current = {key: 0 for key, _ in RESOURCES}
    current["grants"] = 0
    peak = dict(current)
    for _, added, grant in events:
        sign = 1 if added else -1
        for key, field in RESOURCES:
            current[key] += sign * _amount(grant, field)
        current["grants"] += sign
        if added:
            for key in peak:
                peak[key] = max(peak[key], current[key])
    return {key: round(value, 6) if isinstance(value, float) else value for key, value in peak.items()}


def usage(grant, since, now):
    """(CPU·h, GiB·h) the grant requested over its holding in the window."""
    held = holding(grant, since, now)
    if held is None:
        return 0.0, 0.0
    hours = (held[1] - held[0]) / 3600
    return _amount(grant, "cpu") * hours, _amount(grant, "memory_mib") / 1024 * hours


def _add_usage(table, key, cpu_hours, gib_hours):
    entry = table.setdefault(key, [0.0, 0.0])
    entry[0] += cpu_hours
    entry[1] += gib_hours


# ---- the document of one VM --------------------------------------------------------------

def bucket(verdict):
    return VERDICT_BUCKETS.get(verdict, "other")


def _zero_buckets():
    return {name: 0 for name in BUCKETS}


def _verdict_cell():
    return {"verdicts": _zero_buckets(), "other_labels": {}, "no_outcome": 0}


def _count_verdict(cell, grant):
    outcome = grant["outcome"]
    if outcome is None:
        cell["no_outcome"] += 1
        return
    name = bucket(outcome.get("verdict"))
    cell["verdicts"][name] += 1
    if name == "other":
        label = str(outcome.get("verdict"))
        cell["other_labels"][label] = cell["other_labels"].get(label, 0) + 1


def _measures(grants):
    wait, prep, run = [], [], []
    for grant in grants:
        outcome = grant["outcome"]
        if outcome is not None and isinstance(outcome.get("waited_seconds"), int):
            wait.append(outcome["waited_seconds"])
        # preparation: from the grant to its start (spec, terms); a grant that never started has none
        acquired, begun = moment_of(grant.get("acquired_at")), moment_of(grant.get("started_at"))
        if acquired is not None and begun is not None:
            prep.append(int(round(max(0, begun - acquired))))
        finished = moment_of(grant.get("finished_at"))
        if begun is not None and finished is not None:
            run.append(int(round(max(0, finished - begun))))
    return histogram(wait), histogram(prep), histogram(run)


def _projects(ended, key="project", limit=PROJECT_LIMIT):
    """The `key` (project or repository) of the caller's confirmed grants, the `limit` with the most grants."""
    counts = {}
    for grant in ended:
        if grant["mine"] and grant["belonging"] == CONFIRMED and isinstance(grant.get(key), str):
            counts[grant[key]] = counts.get(grant[key], 0) + 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    named = ranked[:limit]
    return {"items": [{key: name, "grants": count} for name, count in named],
            "rest": sum(count for _, count in ranked[limit:]),
            "truncated": len(ranked) > limit}


def document(collected, capacity, full):
    """The `stats` document of one VM (protocol §3): the short one holds aggregates of the pool and yours, with no
    name of another owner or project; the full one adds the grants and the aggregates by name."""
    since, now, grants = collected["since"], collected["now"], collected["grants"]
    ended = sorted((grant for grant in grants if not grant["live"] and ended_in(grant, since, now)),
                   key=lambda grant: (moment_of(grant["ended_at"]), grant["grant_id"]))
    live = [grant for grant in grants if grant["live"]]
    held = ended + live
    verdicts = _zero_buckets()
    for grant in ended:
        if grant["outcome"] is not None:
            verdicts[bucket(grant["outcome"].get("verdict"))] += 1
    mine = [grant for grant in ended if grant["mine"]]
    wait, prep, run = _measures(ended)
    result = {
        "format": FORMAT,
        "window": {"since": store.iso(since), "now": store.iso(now)},
        "coverage": collected["coverage"],
        "ended": len(ended),
        "live": len(live),
        "with_outcome": sum(1 for grant in ended if grant["outcome"] is not None),
        "verdicts": verdicts,
        "oom": sum(1 for grant in ended if grant.get("oom")),
        "expired": {"activation": sum(1 for grant in ended if grant.get("end") == "expired:activation"),
                    "lease": sum(1 for grant in ended if grant.get("end") == "expired:lease")},
        "mine": {"confirmed": sum(1 for grant in mine if grant["belonging"] == CONFIRMED),
                 "inferred": sum(1 for grant in mine if grant["belonging"] == INFERRED),
                 "cpu_hours": round(sum(usage(grant, since, now)[0] for grant in held if grant["mine"]), 6)},
        "projects": _projects(ended),
        "repositories": _projects(ended, "repository", REPOSITORY_LIMIT),
        "wait": wait,
        "preparation": prep,
        "run": run,
        "capacity": capacity,
        "peaks": peaks(grants, since, now),
    }
    if full:
        result.update(_full(collected, ended, held))
    return result


def _full(collected, ended, held):
    since, now = collected["since"], collected["now"]
    days = {}
    by_project, by_repository, by_kind = {}, {}, {}
    expired_project, expired_repository, expired_kind = {}, {}, {}
    for grant in ended:
        day = utc_day(moment_of(grant["ended_at"]))
        days[day] = days.get(day, 0) + 1
        side = "started" if grant.get("started") else "not_started"
        for table, key in ((by_project, grant.get("project")), (by_repository, grant.get("repository")),
                           (by_kind, grant.get("run_kind"))):
            cells = table.setdefault(key, {"started": _verdict_cell(), "not_started": _verdict_cell()})
            _count_verdict(cells[side], grant)
        end = grant.get("end")
        if end in ("expired:activation", "expired:lease"):
            for table, key in ((expired_project, grant.get("project")),
                               (expired_repository, grant.get("repository")), (expired_kind, grant.get("run_kind"))):
                counts = table.setdefault(key, {"activation": 0, "lease": 0})
                counts[end.split(":", 1)[1]] += 1
    by_base, use_project, use_repository, use_kind = {}, {}, {}, {}
    for grant in held:
        cpu_hours, gib_hours = usage(grant, since, now)
        _add_usage(by_base, (grant["base"], grant["belonging"]), cpu_hours, gib_hours)
        _add_usage(use_project, grant.get("project"), cpu_hours, gib_hours)
        _add_usage(use_repository, grant.get("repository"), cpu_hours, gib_hours)
        _add_usage(use_kind, grant.get("run_kind"), cpu_hours, gib_hours)
    refusals = {}
    for line in collected["refusals"]:
        kind = str(line.get("refusal"))
        refusals[kind] = refusals.get(kind, 0) + 1

    def keyed(table, name):
        return [dict({name: key}, **value) for key, value in sorted(table.items(), key=lambda item: _sort_key(item[0]))]

    return {
        "days": [{"day": day, "grants": days[day]} for day in sorted(days)],
        "verdicts_by_project": keyed(by_project, "project"),
        "verdicts_by_repository": keyed(by_repository, "repository"),
        "verdicts_by_kind": keyed(by_kind, "run_kind"),
        "expired_by_project": keyed(expired_project, "project"),
        "expired_by_repository": keyed(expired_repository, "repository"),
        "expired_by_kind": keyed(expired_kind, "run_kind"),
        "usage": {
            "by_base": [{"base": base, "belonging": kind, "cpu_hours": round(value[0], 6),
                         "gib_hours": round(value[1], 6)}
                        for (base, kind), value in sorted(by_base.items(), key=lambda item: (
                            _sort_key(item[0][0]), item[0][1]))],
            "by_project": [{"project": key, "cpu_hours": round(value[0], 6), "gib_hours": round(value[1], 6)}
                           for key, value in sorted(use_project.items(), key=lambda item: _sort_key(item[0]))],
            "by_repository": [{"repository": key, "cpu_hours": round(value[0], 6), "gib_hours": round(value[1], 6)}
                              for key, value in sorted(use_repository.items(),
                                                       key=lambda item: _sort_key(item[0]))],
            "by_kind": [{"run_kind": key, "cpu_hours": round(value[0], 6), "gib_hours": round(value[1], 6)}
                        for key, value in sorted(use_kind.items(), key=lambda item: _sort_key(item[0]))],
        },
        "refusals": [{"refusal": kind, "count": refusals[kind]} for kind in sorted(refusals)],
        "broker_refusals": {"count": sum(_amount(grant, "broker_refusals") for grant in ended),
                            "incomplete": any(grant.get("broker_refusals_incomplete") for grant in ended)},
        "grants": [_record(grant) for grant in ended],
    }


def _sort_key(value):
    return (value is None, "" if value is None else str(value))


def _record(grant):
    record = {key: grant.get(key) for key in history.FACT_KEYS}
    record.update(grant_id=grant["grant_id"], outcome=grant["outcome"], belonging=grant["belonging"],
                  base=grant["base"])
    return record


def build(ctx, since, caller_base, full):
    """The `stats` document of this VM for the window `[since, now)`."""
    collected = collect(ctx, since, caller_base)
    capacity = admission.static_capacity(collected["sample"], ctx.config.reserve)
    return document(collected, capacity, full)


def parse_since(text, now):
    """The start of the window: `YYYY-MM-DDTHH:MM:SSZ`, a moment in UTC whatever the zone of the process; without
    one, DEFAULT_DAYS before `now`."""
    if text is None:
        return now - DEFAULT_DAYS * SECONDS_PER_DAY
    if not isinstance(text, str) or not SINCE_FORMAT.match(text):
        raise ProgonError("invalid_arguments", "--since must be a moment in UTC: YYYY-MM-DDTHH:MM:SSZ",
                          {"field": "since"})
    try:
        moment = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        raise ProgonError("invalid_arguments", "--since is not a moment", {"field": "since"}) from None
    return moment.timestamp()


def parse_week(text):
    """The first day of a week (`--week`): `YYYY-MM-DD`, a real day, as the epoch seconds of its start in UTC."""
    if not isinstance(text, str) or not WEEK_FORMAT.match(text):
        raise ProgonError("invalid_arguments", "--week must be a day: YYYY-MM-DD", {"field": "week"})
    try:
        day = datetime.datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        raise ProgonError("invalid_arguments", "--week is not a day", {"field": "week"}) from None
    if day.date() > datetime.date.max - datetime.timedelta(days=WEEK_DAYS - 1):
        raise ProgonError("invalid_arguments", "--week must start eight representable UTC days", {"field": "week"})
    return day.timestamp()


# ---- the week (`--week`) ------------------------------------------------------------------

WEEK_FORMAT = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
WEEK_DAYS = 8
TOP_SECONDS = 7 * SECONDS_PER_DAY
FULL, PARTIAL, NONE = "full", "partial", "none"


def _months(since, until):
    """The months (`YYYY-MM`) the window `[since, until)` touches, through its last included whole second."""
    if until <= since:
        return []
    first = history.month_of(math.floor(since))
    last = history.month_of(math.ceil(until) - 1)
    return list(history.month_names(first, last))


def window_coverage(collected, since, until, read_months):
    """What the sources cover of the window `[since, until)` of the week (protocol §3 `stats --week`): {state,
    reasons}. `read_months`: the months of history the pass read (`skipped_lines` makes every window of them
    incomplete). `none` when no source covers any of the window."""
    now, cov = collected["now"], collected["coverage"]
    reasons = []
    if since >= now:
        return {"state": NONE, "reasons": ["after_now"]}
    data_since = moment_of(cov["data_since"])  # None: the data start at or before the pass's own window
    if data_since is not None and since < data_since:
        reasons.append("before_data")
        if until <= data_since:
            return {"state": NONE, "reasons": reasons}
    months = set(_months(since, until))
    incomplete = {entry["month"]: entry["reason"] for entry in cov["incomplete"] if entry["month"] in months}
    if "missing" in incomplete.values():
        reasons.append("history_month_missing")
    if "unreadable" in incomplete.values():
        reasons.append("history_month_unreadable")
    if incomplete and until <= moment_of(cov["records"]["since"]):
        history_since = moment_of(cov["history"]["since"])
        available = history_since is not None and set(_months(max(since, history_since), until)) - incomplete.keys()
        if not available and not any(holding(grant, since, until) or ended_in(grant, since, until)
                                     for grant in collected["grants"]):
            return {"state": NONE, "reasons": reasons}
    if cov["skipped_lines"] and months & set(read_months):
        reasons.append("skipped_lines")
    return {"state": PARTIAL if reasons else FULL, "reasons": reasons}


def _cpu_hours(grants, since, until):
    return round(sum(usage(grant, since, until)[0] for grant in grants), 6)


def _top_projects(grants, since, until):
    seconds = {}
    for grant in grants:
        project, cpu = grant.get("project"), _amount(grant, "cpu")
        held = holding(grant, since, until)
        if isinstance(project, str) and held is not None and cpu > 0 and math.isfinite(cpu):
            duration = Fraction(str(held[1])) - Fraction(str(held[0]))
            seconds[project] = seconds.get(project, 0) + Fraction(str(cpu)) * duration
    names = sorted(seconds, key=lambda project: (-seconds[project], project))
    return [{"project": project, "cpu_seconds": str(seconds[project]),
             "cpu_hours": float(round(seconds[project] / 3600, 6))} for project in names]


def week(ctx, first_day):
    """The week of this VM (protocol §3 `stats --week`): the 8 UTC days from `first_day` and the last 7 × 24 h before
    `now`, of every owner's grants, from one pass over the sources; no grant is listed. Everything is counted on one
    whole second, the `now` the answer gives (the VM's clock cut to its second, as `store.iso` writes every moment):
    the windows, the holdings and the grants that ended in a window are those of the moments the answer names."""
    now = math.floor(ctx.now())
    since = min(first_day, now - TOP_SECONDS)
    collected = collect(ctx, since, None, now)
    now, grants = collected["now"], collected["grants"]
    read_months = []
    if collected["coverage"]["history"]["enabled_at"] is not None:
        read_months = _months(max(since, history.retention_start(now, ctx.config.history_months)), now)
    days = []
    for index in range(WEEK_DAYS):
        start = first_day + index * SECONDS_PER_DAY
        until = min(start + SECONDS_PER_DAY, now)
        covered = window_coverage(collected, start, until, read_months)
        known = covered["state"] != NONE
        ended = [grant for grant in grants if not grant["live"] and ended_in(grant, start, until)]
        days.append({"day": utc_day(start), "since": store.iso(start), "until": store.iso(until),
                     "cpu_hours": _cpu_hours(grants, start, until) if known else None,
                     "wait": _measures(ended)[0] if known else None, "coverage": covered})
    top_since = now - TOP_SECONDS
    capacity = admission.static_capacity(collected["sample"], ctx.config.reserve)
    return {"now": store.iso(now), "capacity_cpu": capacity["cpu"], "days": days,
            "top": {"since": store.iso(top_since), "until": store.iso(now),
                    "projects": _top_projects(grants, top_since, now),
                    "coverage": window_coverage(collected, top_since, now, read_months)}}


def command(ctx, since_text, base, full, week_text=None):
    """`stats` (protocol §3): the document of this VM for `[since, now)`; `base` the caller's, for "you"; with
    `week_text`, the week alone (`--week`, never with the others). Takes no lock: not the state lock, a cleanup lock
    or a grant's."""
    if week_text is not None:
        if since_text is not None or base is not None or full:
            raise ProgonError("invalid_arguments", "--week takes no --since, --base or --full", {"field": "week"})
        return {"format": FORMAT, "week": week(ctx, parse_week(week_text))}
    if base is not None:
        grants_module.validate_text("base", base)
    return build(ctx, parse_since(since_text, ctx.now()), base, full)
