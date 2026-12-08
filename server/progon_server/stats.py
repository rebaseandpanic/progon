"""`stats`: what a root did in a window, from its run history, its grant records and its live grants (protocol §3).

Sources are read in one order: the grant records first (an unreadable one is `state_corrupt`), then the host is
sampled, then the history lines from the month the window starts in. gc writes a record's facts into the history and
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
import re

from . import history, preparation, store

SECONDS_PER_DAY = 86400
# A session suffix the client appends to the owner's base: `/label=value(,label=value)*` (protocol §3 `stats`).
_NAME = r"[A-Za-z0-9_.:-]{1,64}"
SESSION_SUFFIX = re.compile(r"/%s=%s(?:,%s=%s)*\Z" % (_NAME, _NAME, _NAME, _NAME))
# An owner the client cut to fit: the cut base and `/id-<32 hex>`; its base cannot be told.
CUT_OWNER = re.compile(r"/id-[0-9a-f]{32}\Z")
CONFIRMED, INFERRED, UNKNOWN = "confirmed", "inferred", "unknown"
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
    return datetime.datetime.fromtimestamp(moment, tz=datetime.timezone.utc).strftime("%Y-%m-%d")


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

def _jobs_by_grant(root):
    jobs = {}
    for job in preparation.list_jobs(root):
        jobs.setdefault(job.get("grant_id"), []).append(job)
    return jobs


def _outcome(fields, owner):
    """A client outcome in one form, whatever carried it: its keys, the base whole."""
    if not isinstance(fields, dict) or not isinstance(fields.get("oseq"), int) or moment_of(
            fields.get("at")) is None:
        return None
    outcome = {key: fields[key] for key in OUTCOME_KEYS if key in fields and key != "base"}
    outcome["base"] = history.base_of(owner, fields)
    return outcome


def merge(root, records, lines):
    """The grants of `records` and history `lines`, one per id: [{grant_id, live, **facts, outcome}]."""
    parts = {}
    for line in lines:
        if line.get("kind") in ("grant", "update", "outcome") and isinstance(line.get("grant_id"), str):
            parts.setdefault(line["grant_id"], {"lines": [], "record": None})["lines"].append(line)
    for record in records:
        parts.setdefault(record["grant_id"], {"lines": [], "record": None})["record"] = record
    jobs = _jobs_by_grant(root) if records else {}
    merged = []
    for gid, part in parts.items():
        best = {}  # fact -> (rank, line wins a tie, value)

        def offer(key, rank, from_line, value):
            if key not in best or (rank, from_line) > best[key][:2]:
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

def collect(ctx, since, caller_base):
    """The merged grants, the refusals and the coverage of the window `[since, now)`, read in the order above.
    Raises `state_corrupt` for an unreadable grant record (as `status` and `acquire` do)."""
    now = ctx.now()
    records = store.list_grants(ctx.root)
    sample = ctx.sampler(ctx, records)
    try:
        meta = history.read_meta(ctx.root)
    except (OSError, ValueError):
        meta = None
    missing, unreadable, lines, skipped = [], [], [], 0
    if meta is not None:
        first = max(since, history.retention_start(now, ctx.config.history_months))
        lines, skipped, missing, unreadable = history.read_months(ctx.root, history.month_of(first),
                                                                  history.month_of(now))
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
