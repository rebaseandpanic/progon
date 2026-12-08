"""`progon stats`: what the pool did in a window, asked of every VM's progon-server (`stats`, protocol §3).

The window is `[start, the moment of the query)`: its start in UTC, each VM placing grants by its own clock.
"""

import calendar
import datetime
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
