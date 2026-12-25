"""The model of `progon top`: one poll of the pool, what each VM's sources gave, and the summary built from it.

A cycle asks every configured VM for `status` at once and, from the VMs whose `status` answered with `stats_week`,
the week when theirs is due (`WeekCache`). Each source of a VM, and each part of a `status` answer, is good or failed
on its own; every block of the summary is built from the VMs that gave its source. Nothing here prints or colours;
`document` is the `--json` document, built from the same data the text is.

`top` changes nothing on a VM and never reads or writes the host memory of `progon.reach`: it announces no wait,
withdraws none and asks for no grant.
"""

import calendar
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from fractions import Fraction

from . import config, server, stats
from .errors import UsageError

# The owner `top` sends in `status --owner`; the `own` part of the answer, which it names, is never read.
TOP_OWNER = "progon-top"
FORMAT = 1
# A VM's week is asked again once its data are this old, or on a new UTC day of the client.
WEEK_FRESH_SECONDS = 300
DISK_REFUSAL_SHOWN_SECONDS = 86400  # the text names a VM's last refusal for disk while it is younger than a day
WEEK_DAYS = 8
TOP_PROJECTS = 5
# A running grant past this many seconds since its start is a long one.
LONG_SECONDS = 3600
# `!` of a running grant: at least WARN_NUMERATOR / WARN_DENOMINATOR of its timeout gone since its start.
WARN_NUMERATOR, WARN_DENOMINATOR = 4, 5
P95 = 0.95

# The state of a source of a VM, or of a part of its `status` answer (the `--json` document's `state`).
OK, NOT_ASKED, NO_ANSWER, TOO_OLD, BAD_REPLY, ERROR = "ok", "not_asked", "no_answer", "too_old", "bad_reply", "error"
PARTS = ("load", "grants", "waiting")
# The feature a part of `status` comes with (protocol §3 `status`).
PART_FEATURES = {"load": server.POOL_STATUS, "grants": server.POOL_STATUS, "waiting": server.WAIT_ANNOUNCE}
GRANT_STATES = {"offered": "prep", "running": "running", "exited": "done"}
OVERDUE = "overdue"
COVERAGE_STATES = ("full", "partial", "none")
MOMENT = "%Y-%m-%dT%H:%M:%SZ"
DAY = "%Y-%m-%d"
FINGERPRINT = re.compile(r"id-([0-9a-f]{%d})" % config.FINGERPRINT_LENGTH)
PAIR_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
AGENT_SHOWN = 8


def moment(text):
    """The epoch of a moment `YYYY-MM-DDTHH:MM:SSZ`, None for anything else."""
    if not isinstance(text, str):
        return None
    try:
        return calendar.timegm(time.strptime(text, MOMENT))
    except ValueError:
        return None


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _text(value):
    return isinstance(value, str) and value != ""


def _optional(check):
    return lambda value: value is None or check(value)


def _fault(record, checks):
    """The first key of `record` its check refuses (absent included), None when all hold."""
    if not isinstance(record, dict):
        return "not an object"
    for key, check in checks:
        if key not in record or not check(record[key]):
            return key
    return None


# ---- one VM's `status` -------------------------------------------------------------------------------------------

def source(state, reason=None, at=None):
    return {"state": state, "reason": reason, "at": at}


def failure(error):
    """The source of a call that failed: no answer (the network, no reply in time), an answer that cannot be read,
    or the server's error code."""
    if error.code == server.BAD_REPLY:
        return source(BAD_REPLY, server._one_line(error.message))
    if error.transport:
        return source(NO_ANSWER, server._one_line(error.message))
    return source(ERROR, error.code)


HOST_CHECKS = (("load1", lambda v: _number(v) and v >= 0), ("cores", lambda v: _whole(v) and _number(v) and v > 0),
               ("memory_total_mib", lambda v: _number(v) and v >= 0),
               ("memory_available_mib", lambda v: _number(v) and v >= 0),
               ("disk_total_mib", lambda v: _number(v) and v >= 0), ("disk_free_mib", lambda v: _number(v) and v >= 0),
               ("disk_available_mib", lambda v: _number(v) and v >= 0))
GRANT_CHECKS = (("grant_id", _text), ("owner", _text), ("project", _text), ("repository", _optional(_text)),
                ("kind", _optional(_text)), ("state", lambda v: isinstance(v, str) and v in GRANT_STATES),
                ("overdue", lambda v: v in (None, "activation", "lease")), ("request_key_hash", _text),
                ("cpu", lambda v: _number(v) and v > 0), ("memory_mib", lambda v: _number(v) and v >= 0),
                ("disk_mib", lambda v: _number(v) and v >= 0), ("created_at", lambda v: moment(v) is not None),
                ("started_at", lambda v: v is None or moment(v) is not None),
                ("finished_at", lambda v: v is None or moment(v) is not None),
                ("timeout_seconds", _optional(lambda v: _whole(v) and v > 0)))
WAITING_CHECKS = (("owner", _text), ("project", _text), ("kind", _text), ("request_key_hash", _text),
                  ("cpu", lambda v: _number(v) and v > 0), ("memory_mib", lambda v: _number(v) and v >= 0),
                  ("disk_mib", lambda v: _number(v) and v >= 0), ("waited_seconds", lambda v: _whole(v) and v >= 0))


def _load_fault(reply):
    if moment(reply.get("now")) is None:
        return "now"
    if reply.get("host") is None:
        return "host: null"
    key = _fault(reply["host"], HOST_CHECKS)
    if key is not None:
        return "host.%s" % key
    host = reply["host"]
    if not math.isfinite(host["load1"] / host["cores"] * 100):
        return "host.load1"
    if _fault(reply.get("room"), (("disk_mib", _number),)) is not None:
        return "room.disk_mib"
    return None


def _grants_fault(reply):
    if moment(reply.get("now")) is None:
        return "now"
    grants = reply.get("grants")
    if not isinstance(grants, list):
        return "grants"
    for index, grant in enumerate(grants):
        key = _fault(grant, GRANT_CHECKS)
        if key is None and grant["state"] != "offered" and grant["started_at"] is None:
            key = "started_at"
        if key is not None:
            return "grants[%d].%s" % (index, key)
    return None


def _waiting_fault(reply):
    waiting = reply.get("waiting")
    if not isinstance(waiting, list):
        return "waiting"
    for index, entry in enumerate(waiting):
        key = _fault(entry, WAITING_CHECKS)
        if key is not None:
            return "waiting[%d].%s" % (index, key)
    if not isinstance(reply.get("waiting_incomplete"), bool):
        return "waiting_incomplete"
    return None


FAULTS = {"load": _load_fault, "grants": _grants_fault, "waiting": _waiting_fault}


@dataclass
class VmStatus:
    """What one VM's `status` gave: the source `{state, reason, at}`, the answer (None without one), each part of it
    `{state, reason}` judged apart from the success of the whole call, and the features the answer named."""
    label: str
    source: dict
    reply: dict = None
    parts: dict = field(default_factory=dict)
    features: tuple = ()

    @property
    def answered(self):
        """`status` answered `ok`: what the exit code, the right to new arguments and the week's request count by."""
        return self.source["state"] == OK

    def good(self, part):
        return self.parts[part]["state"] == OK


def vm_status(label, outcome):
    """The VmStatus of one VM from its `status` outcome: the answer or the ServerError."""
    if isinstance(outcome, server.ServerError):
        failed = failure(outcome)
        return VmStatus(label, failed, parts={part: {"state": failed["state"], "reason": failed["reason"]}
                                              for part in PARTS})
    features = outcome.get("features")
    features = tuple(name for name in features if isinstance(name, str)) if isinstance(features, list) else ()
    now = outcome.get("now") if moment(outcome.get("now")) is not None else None
    parts = {}
    for part in PARTS:
        if PART_FEATURES[part] not in features:
            parts[part] = {"state": TOO_OLD, "reason": PART_FEATURES[part]}
            continue
        fault = FAULTS[part](outcome)
        parts[part] = {"state": BAD_REPLY, "reason": fault} if fault else {"state": OK, "reason": None}
    return VmStatus(label, source(OK, at=now), outcome, parts, features)


def poll_status(servers):
    """`status` of every VM at once, without the host memory (the servers have none: every VM is asked, each within
    the call's own limit); [VmStatus] in the order of `servers`."""
    asked, probed, _ = server.call_all(servers, lambda srv, timeout: srv.status(TOP_OWNER, timeout=timeout))
    outcomes = {}
    for srv, future in asked + probed:
        try:
            outcomes[srv.label] = future.result()
        except Exception as exc:  # noqa: BLE001 - one VM's defect is its state, never the others' answers
            outcomes[srv.label] = server.ServerError(srv.label, "status", type(exc).__name__, str(exc))
    return [vm_status(srv.label, outcomes[srv.label]) for srv in servers]


# ---- the week of each VM -----------------------------------------------------------------------------------------

def utc_day(epoch):
    return time.strftime(DAY, time.gmtime(epoch))


def week_dates(today):
    """The 8 UTC dates the week shows, the oldest first, `today` last."""
    start = calendar.timegm(time.strptime(today, DAY))
    return [utc_day(start - (WEEK_DAYS - 1 - index) * 86400) for index in range(WEEK_DAYS)]


def _distribution(value):
    return value is None or stats._distribution(value)


def _coverage(value):
    return (_fault(value, (("state", lambda v: v in COVERAGE_STATES),
                           ("reasons", lambda v: isinstance(v, list) and all(_text(r) for r in v)))) is None)


DAY_CHECKS = (("day", _text), ("since", lambda v: moment(v) is not None), ("until", lambda v: moment(v) is not None),
              ("cpu_hours", _optional(lambda v: _number(v) and v >= 0)), ("wait", _distribution),
              ("coverage", _coverage))
PROJECT_CHECKS = (("project", _text), ("cpu_hours", lambda v: _number(v) and v >= 0))
CPU_SECONDS = re.compile(r"[1-9][0-9]*(?:/[1-9][0-9]*)?")
MAX_CPU_SECONDS = int(sys.float_info.max) * 3600


def week_fault(week, dates):
    """What of the week part of a `stats --week` answer cannot be read, None when it all can (protocol §3)."""
    key = _fault(week, (("now", lambda v: moment(v) is not None), ("capacity_cpu", _number),
                        ("days", lambda v: isinstance(v, list)), ("top", lambda v: isinstance(v, dict))))
    if key is not None:
        return key
    if [day.get("day") if isinstance(day, dict) else None for day in week["days"]] != dates:
        return "days"
    for index, day in enumerate(week["days"]):
        key = _fault(day, DAY_CHECKS)
        if key is not None:
            return "days[%d].%s" % (index, key)
        # a day the sources cover at all has its CPU·h and its wait (0 and an empty one without a grant); only a day
        # they do not cover has neither (protocol §3): a null measured value is not a measured zero
        covered = day["coverage"]["state"] != "none"
        for name in ("cpu_hours", "wait"):
            if (day[name] is not None) != covered:
                return "days[%d].%s" % (index, name)
    top = week["top"]
    key = _fault(top, (("since", lambda v: moment(v) is not None), ("until", lambda v: moment(v) is not None),
                       ("projects", lambda v: isinstance(v, list)), ("coverage", _coverage)))
    if key is not None:
        return "top.%s" % key
    for index, project in enumerate(top["projects"]):
        key = _fault(project, PROJECT_CHECKS)
        if key is not None:
            return "top.projects[%d].%s" % (index, key)
        if "cpu_seconds" in project:
            seconds = project["cpu_seconds"]
            if (not isinstance(seconds, str) or len(seconds) > 1024 or not CPU_SECONDS.fullmatch(seconds)
                    or Fraction(seconds) > MAX_CPU_SECONDS):
                return "top.projects[%d].cpu_seconds" % index
    return None


@dataclass
class WeekData:
    """A VM's week as it came: the answer's `week`, the client's UTC date it was asked for and the client's
    monotonic moment it came at."""
    week: dict
    day: str
    received: float


class WeekCache:
    """The week of each VM, each with its own moment (the rule «Week»).

    A VM's week is asked in a cycle whose `status` of that VM answered with `stats_week`, when it has none, when
    its data are WEEK_FRESH_SECONDS old or older at the start of the cycle, or when the client's UTC date is not
    the one they were asked for. A `status` without the feature drops the VM's data (`too_old`); a `status` that
    did not answer asks nothing and keeps them (`not_asked`). A failed request keeps them, and the next cycle asks
    again. Data of another date are never shown."""

    def __init__(self):
        self.data = {}  # label -> WeekData
        self.sources = {}  # label -> the source of the week in the last cycle

    def due(self, label, today, now):
        data = self.data.get(label)
        return data is None or data.day != today or now - data.received >= WEEK_FRESH_SECONDS

    def plan(self, statuses, today, now):
        """The labels to ask this cycle; the source of every other VM is set."""
        asked = []
        for vm in statuses:
            data = self.data.get(vm.label)
            if data is not None and data.day != today:
                del self.data[vm.label]
            if not vm.answered:
                self.sources[vm.label] = source(NOT_ASKED)
            elif server.STATS_WEEK not in vm.features:
                self.sources[vm.label] = source(TOO_OLD, server.STATS_WEEK)
                self.data.pop(vm.label, None)
            elif self.due(vm.label, today, now):
                asked.append(vm.label)
            else:
                self.sources[vm.label] = source(OK, at=self.data[vm.label].week["now"])
        return asked

    def update(self, label, outcome, today, now):
        """Take the outcome of a VM's `stats --week`: the answer or the ServerError."""
        if isinstance(outcome, server.ServerError):
            self.sources[label] = failure(outcome)
            return
        if "week" not in outcome:  # a server that does not know the week part: its earlier data go
            self.sources[label] = source(TOO_OLD, server.STATS_WEEK)
            self.data.pop(label, None)
            return
        week = outcome["week"]
        # a week part present but unreadable (null included) is a bad reply: the data of an earlier answer stay
        fault = "week" if week is None else week_fault(week, week_dates(today))
        if fault is not None:
            self.sources[label] = source(BAD_REPLY, fault)
            return
        self.data[label] = WeekData(week, today, now)
        self.sources[label] = source(OK, at=week["now"])

    def shown(self, labels, today):
        """[(label, WeekData)] of the VMs whose data are of `today`, in the order of `labels`."""
        return [(label, self.data[label]) for label in labels
                if label in self.data and self.data[label].day == today]


def poll_week(servers, statuses, cache, today, started, clock=time):
    """Ask the week of the VMs it is due to, at once, for the 8 dates that end on `today`."""
    asked = set(cache.plan(statuses, today, started))
    first_day = week_dates(today)[0]
    chosen = [srv for srv in servers if srv.label in asked]
    if not chosen:
        return
    def read_week(srv, timeout):
        answer = srv.week(first_day, timeout=timeout)
        return answer, clock.monotonic()

    futures, probed, _ = server.call_all(chosen, read_week)
    for srv, future in futures + probed:
        try:
            outcome = future.result()
        except Exception as exc:  # noqa: BLE001 - one VM's defect is its state, never the others' answers
            outcome = server.ServerError(srv.label, "stats", type(exc).__name__, str(exc))
        answer, received = (outcome, None) if isinstance(outcome, server.ServerError) else outcome
        cache.update(srv.label, answer, today, received)


# ---- who: WHOSE from the owner -----------------------------------------------------------------------------------

def _pairs(text):
    pairs = []
    for item in text.split(","):
        label, equals, value = item.partition("=")
        if not equals or not PAIR_LABEL.fullmatch(label) or not config.IDENTITY_VALUE.fullmatch(value):
            return None
        pairs.append([label, value])
    return pairs


def whose(owner):
    """The parts of an owner and the agent shown for it: `{base, pairs, agent, text}`.

    The session pairs are the last `/` segment when it is `label=value(,label=value)*`; the agent is the last pair:
    an agent CLI's label shows the first 8 characters of its value and `(<label>)`, any other label (a name of
    `run.owner_env`) its whole value. Without pairs the text is the owner itself; an owner ending in `/id-<32 hex>`
    (its pairs were too long, `config.compose_owner`) shows `id-` and the first 8 of them, its pairs unknown."""
    base, slash, last = owner.rpartition("/")
    if slash:
        match = FINGERPRINT.fullmatch(last)
        if match:
            return {"base": base, "pairs": None, "agent": None, "text": "id-" + match.group(1)[:AGENT_SHOWN]}
        pairs = _pairs(last)
        if pairs:
            label, value = pairs[-1]
            text = "%s (%s)" % (value[:AGENT_SHOWN], label) if label in config.IDENTITY_LABELS else value
            return {"base": base, "pairs": pairs, "agent": [label, value], "text": text}
    return {"base": owner, "pairs": [], "agent": None, "text": owner}


# ---- RUNNING NOW -------------------------------------------------------------------------------------------------

def short_repository(repository):
    """The last part of a repository without `.git`; None without a repository."""
    if repository is None:
        return None
    name = repository.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return name[:-len(".git")] if name.endswith(".git") and len(name) > len(".git") else name


def grant_entry(label, grant, now):
    """One live grant as `top` sees it, its durations by the clock of its own VM (`now` of the same answer)."""
    state = OVERDUE if grant["overdue"] else GRANT_STATES[grant["state"]]
    if state == OVERDUE:
        seconds = None
    elif state == "prep":
        seconds = max(0, now - moment(grant["created_at"]))
    else:
        seconds = max(0, now - moment(grant["started_at"]))
    timeout = grant["timeout_seconds"]
    return {"vm": label, "owner": grant["owner"], "whose": whose(grant["owner"]), "grant_id": grant["grant_id"],
            "project": grant["project"], "repository": grant["repository"], "kind": grant["kind"], "state": state,
            "overdue": grant["overdue"],
            "timeout_warning": state == "running" and timeout is not None
            and seconds * WARN_DENOMINATOR >= timeout * WARN_NUMERATOR,
            "cpu": grant["cpu"], "memory_mib": grant["memory_mib"], "created_at": grant["created_at"],
            "started_at": grant["started_at"], "seconds": seconds,
            "request_key_hash": grant["request_key_hash"]}


def grant_entries(statuses):
    """Every live grant of the VMs whose grants are good, by VM in config order; None when no VM gave them."""
    good = [vm for vm in statuses if vm.answered and vm.good("grants")]
    if not good:
        return None
    return [grant_entry(vm.label, grant, moment(vm.reply["now"])) for vm in good for grant in vm.reply["grants"]]


def _span(seconds):
    return [min(seconds), max(seconds)] if seconds else None


def fold(entries):
    """One row of RUNNING NOW from the grants of one key: the counts, sums and the parts of FOR, in their order:
    `started` the range since start of the grants that started (running and done), `done` how many of them are
    done, `prep` how many are in preparation and `prep_seconds` their range since acquisition, `overdue` how many
    are past a deadline."""
    started = [entry["seconds"] for entry in entries if entry["state"] in ("running", "done")]
    prep = [entry["seconds"] for entry in entries if entry["state"] == "prep"]
    running = [entry for entry in entries if entry["state"] == "running"]
    first = entries[0]
    return {"vm": first["vm"], "owner": first["owner"], "whose": first["whose"], "project": first["project"],
            "kind": first["kind"], "repository": first["repository"],
            "repo": short_repository(first["repository"]), "count": len(entries),
            "cpu": stats.finite_sum(entry["cpu"] for entry in entries),
            "memory_mib": stats.finite_sum(entry["memory_mib"] for entry in entries),
            "started": _span(started), "done": sum(1 for entry in entries if entry["state"] == "done"),
            "prep": len(prep), "prep_seconds": _span(prep),
            "overdue": sum(1 for entry in entries if entry["state"] == OVERDUE),
            "long": any(entry["seconds"] > LONG_SECONDS for entry in running),
            "warning": any(entry["timeout_warning"] for entry in running)}


def _order_text(value):
    return (value is not None, value or "")


def running(statuses):
    """RUNNING NOW: `{rows, incomplete}`. `rows` the grants folded by (VM, owner, project, kind, repository): CPU
    the most first (unknown CPU last), then the VM in config order, then the longest duration of the row (a grant in preparation since
    its acquisition) the most first, rows of overdue grants alone last, then project, kind, repository and owner;
    None when no VM gave good grants. `incomplete`: [(label, part)] of the VMs that answered with grants not good."""
    order = {vm.label: index for index, vm in enumerate(statuses)}
    incomplete = [(vm.label, vm.parts["grants"]) for vm in statuses if vm.answered and not vm.good("grants")]
    entries = grant_entries(statuses)
    if entries is None:
        return {"rows": None, "incomplete": incomplete}
    groups = {}
    for entry in entries:
        groups.setdefault((entry["vm"], entry["owner"], entry["project"], entry["kind"], entry["repository"]),
                          []).append(entry)
    rows = [fold(group) for group in groups.values()]

    def order_key(row):
        durations = [second for span in (row["started"], row["prep_seconds"]) if span for second in span]
        timed = bool(durations)
        cpu = row["cpu"]
        return (cpu is None, -(cpu or 0), order[row["vm"]], not timed, -max(durations) if timed else 0,
                row["project"], _order_text(row["kind"]), _order_text(row["repository"]), row["owner"])
    return {"rows": sorted(rows, key=order_key), "incomplete": incomplete}


# ---- WAITING FOR QUOTA -------------------------------------------------------------------------------------------

def waiting(statuses, entries):
    """WAITING FOR QUOTA: `{items, incomplete}`.

    One item per (owner, request key hash) over the VMs whose announcements are good, `waited_seconds` the most of
    them and `vms` the VMs that hold it; a pair with a live grant anywhere in the pool (`entries`, the grants of the
    VMs that gave them) is not shown. Items the longest wait first; None when no VM gave good announcements.
    `incomplete`: the labels of the VMs that answered and whose announcements may lack some: `waiting_incomplete`,
    announcements or grants not good (the hiding is unknown then), or a server without `wait_announce`."""
    incomplete = [vm.label for vm in statuses if vm.answered and (
        not vm.good("waiting") or not vm.good("grants") or vm.reply["waiting_incomplete"])]
    good = [vm for vm in statuses if vm.answered and vm.good("waiting")]
    if not good:
        return {"items": None, "incomplete": incomplete}
    granted = {(entry["owner"], entry["request_key_hash"]) for entry in entries or ()}
    items = {}
    for vm in good:
        for announced in vm.reply["waiting"]:
            pair = (announced["owner"], announced["request_key_hash"])
            if pair in granted:
                continue
            item = items.get(pair)
            if item is None or announced["waited_seconds"] > item["waited_seconds"]:
                seen = item["vms"] if item is not None else []
                item = {"owner": announced["owner"], "whose": whose(announced["owner"]),
                        "project": announced["project"], "kind": announced["kind"],
                        "request_key_hash": announced["request_key_hash"], "cpu": announced["cpu"],
                        "memory_mib": announced["memory_mib"], "disk_mib": announced["disk_mib"],
                        "waited_seconds": announced["waited_seconds"], "vms": seen}
                items[pair] = item
            if vm.label not in item["vms"]:
                item["vms"].append(vm.label)
    ordered = sorted(items.values(), key=lambda item: (-item["waited_seconds"], item["owner"],
                                                       item["request_key_hash"]))
    return {"items": ordered, "incomplete": incomplete}


# ---- WEEK and TOP 7 DAYS -----------------------------------------------------------------------------------------

def week_view(shown, today, of):
    """(week, top) of the VMs in `shown` ([(label, WeekData)], those with data of `today`); (None, None) without
    one. A day no shown VM covered at all is unknown (`cpu_hours` and `p95` None); a day any of them did not cover
    fully is `incomplete`; the capacity is that of the shown VMs alone. Out-of-range hour and capacity totals
    are unknown."""
    if not shown:
        return None, None
    days = []
    for index, date in enumerate(week_dates(today)):
        records = [data.week["days"][index] for _, data in shown]
        known = [record for record in records if record["coverage"]["state"] != "none"]
        waits = [record["wait"] for record in known if record["wait"] is not None]
        merged = stats.merge_distributions(waits) if waits else None
        hours = stats.finite_sum(record["cpu_hours"] for record in known) if known else None
        days.append({"date": date, "cpu_hours": round(hours, 6) if hours is not None else None,
                     "incomplete": any(record["coverage"]["state"] != "full" for record in records),
                     "wait": merged, "p95": stats.percentile(merged, P95) if merged else None})
    week = {"days": days, "capacity_cpu": stats.finite_sum(data.week["capacity_cpu"] for _, data in shown),
            "vms": [{"vm": label, "at": data.week["now"]} for label, data in shown], "of": of}
    totals = {}
    for _, data in shown:
        for project in data.week["top"]["projects"]:
            seconds = project.get("cpu_seconds")
            contribution = Fraction(seconds) if seconds is not None else Fraction(str(project["cpu_hours"])) * 3600
            totals[project["project"]] = totals.get(project["project"], 0) + contribution
    out_of_range = False
    leaders = []
    for name, seconds in totals.items():
        if seconds > MAX_CPU_SECONDS:
            out_of_range = True
        elif seconds > 0:
            leaders.append(name)
    leaders.sort(key=lambda name: (-totals[name], name))
    leaders = leaders[:TOP_PROJECTS]
    contributions = []
    for label, data in shown:
        own = {project["project"]: project["cpu_hours"] for project in data.week["top"]["projects"]}
        contributions.append({"vm": label, "since": data.week["top"]["since"], "until": data.week["top"]["until"],
                              "projects": [{"project": name, "cpu_hours": own[name]} for name in leaders
                                           if name in own]})
    top = {"projects": [{"project": name, "cpu_hours": float(round(totals[name] / 3600, 6))} for name in leaders],
           "incomplete": out_of_range or any(data.week["top"]["coverage"]["state"] != "full" for _, data in shown),
           "vms": contributions}
    return week, top


# ---- one cycle and its document ----------------------------------------------------------------------------------

@dataclass
class Frame:
    """One cycle of `top`: the client's moment `at` (UTC), the VMs' statuses, the week's sources and data as they
    stood after the cycle, and the blocks built from them."""
    at: str
    statuses: list
    week_sources: dict
    week_data: dict
    ages: dict
    entries: list
    running: dict
    waiting: dict
    week: dict
    top: dict

    @property
    def answered(self):
        """Whether any VM's `status` answered: else a one-shot run prints no screen."""
        return any(vm.answered for vm in self.statuses)


def frame(statuses, cache, wall, now):
    """The Frame of a cycle whose statuses are `statuses` and whose week cache is `cache`, by the client's wall
    clock `wall` and monotonic `now`."""
    today = utc_day(wall)
    labels = [vm.label for vm in statuses]
    shown = cache.shown(labels, today)
    entries = grant_entries(statuses)
    week, top = week_view(shown, today, len(statuses))
    ages = {label: max(0.0, now - data.received) for label, data in shown}
    if week is not None:
        for entry in week["vms"]:
            entry["age_seconds"] = ages[entry["vm"]]
    return Frame(time.strftime(MOMENT, time.gmtime(wall)), statuses, dict(cache.sources), dict(shown), ages,
                 entries, running(statuses), waiting(statuses, entries), week, top)


def cycle(servers, cache, clock=time):
    """One cycle: `status` of every VM, then the week of those it is due to; the Frame."""
    started = clock.monotonic()
    statuses = poll_status(servers)
    poll_week(servers, statuses, cache, utc_day(clock.time()), started, clock)
    return frame(statuses, cache, clock.time(), clock.monotonic())


def _load(vm):
    if not (vm.answered and vm.good("load")):
        return None
    host, room = vm.reply["host"], vm.reply["room"]
    return {"load1": host["load1"], "cores": host["cores"], "cpu": host["load1"] / host["cores"],
            "memory_total_mib": host["memory_total_mib"], "memory_available_mib": host["memory_available_mib"],
            "disk_total_mib": host["disk_total_mib"], "disk_free_mib": host["disk_free_mib"],
            "disk_available_mib": host["disk_available_mib"], "disk_room_mib": room["disk_mib"],
            "disk_short": room["disk_mib"] <= 0, "drained": vm.reply.get("draining") is not None}


def _disk_refusal(vm):
    """The VM's last refusal for disk (`status.disk_refusal`, protocol §3) with its age by the VM's clock, or None:
    none, an older server, or a field that cannot be read."""
    record = vm.reply.get("disk_refusal") if vm.answered else None
    if not isinstance(record, dict) or not _text(record.get("code")) or moment(record.get("at")) is None:
        return None
    now = moment(vm.reply.get("now"))
    return {"code": record["code"], "at": record["at"],
            "fs": record.get("fs") if _text(record.get("fs")) else None,
            "available_mib": record.get("available_mib") if _whole(record.get("available_mib")) else None,
            "required_mib": record.get("required_mib") if _whole(record.get("required_mib")) else None,
            "alert": record.get("alert") if _text(record.get("alert")) else None,
            "age_seconds": None if now is None else max(0, now - moment(record["at"]))}


def _week_coverage(data):
    if data is None:
        return None
    week = data.week
    return {"days": {day["day"]: list(day["coverage"]["reasons"]) for day in week["days"]
                     if day["coverage"]["state"] != "full"},
            "top": list(week["top"]["coverage"]["reasons"])}


def _vm_entry(vm, shot):
    week_source = shot.week_sources.get(vm.label, source(NOT_ASKED))
    parts = {part: dict(vm.parts[part]) for part in PARTS}
    parts["week"] = {"state": week_source["state"], "reason": week_source["reason"]}
    active = vm.reply.get("active_grants") if vm.reply is not None else None
    data = shot.week_data.get(vm.label)
    return {"vm": vm.label, "sources": {"status": dict(vm.source), "week": dict(week_source)}, "parts": parts,
            "active_grants": active if _whole(active) and active >= 0 else None, "load": _load(vm),
            "waiting_incomplete": vm.reply["waiting_incomplete"] if vm.answered and vm.good("waiting") else None,
            "week_age_seconds": shot.ages.get(vm.label), "week_coverage": _week_coverage(data),
            "disk_refusal": _disk_refusal(vm)}


GRANT_KEYS = ("vm", "owner", "whose", "grant_id", "project", "repository", "kind", "state", "overdue",
              "timeout_warning", "cpu", "memory_mib", "created_at", "started_at", "seconds")


def document(shot, root, one_shot_lost=False):
    """The `--json` document of a Frame (format 1): what the text shows, from the same data.

    Unknown is null, a measured zero 0, an empty list [] and an unknown list null. `one_shot_lost`: the one form
    apart, of a one-shot run where no VM's `status` answered: `grants`, `waiting`, `week` and `top` null."""
    vms = [_vm_entry(vm, shot) for vm in shot.statuses]
    if one_shot_lost:
        return {"format": FORMAT, "at": shot.at, "root": root, "vms": vms, "grants": None, "waiting": None,
                "week": None, "top": None}
    grants = None if shot.entries is None else [{key: entry[key] for key in GRANT_KEYS} for entry in shot.entries]
    items = shot.waiting["items"]
    return {"format": FORMAT, "at": shot.at, "root": root, "vms": vms, "grants": grants,
            "waiting": {"items": None if items is None else [dict(item, vms=list(item["vms"])) for item in items],
                        "incomplete": list(shot.waiting["incomplete"])},
            "week": shot.week, "top": shot.top}


# ---- the command -------------------------------------------------------------------------------------------------

USAGE = "usage: progon top [--plain] [--json] [--watch [N]]"
WATCH_DEFAULT = 10
WATCH_MIN = 5
CLEAR = "\x1b[H\x1b[2J"


@dataclass
class Options:
    """`--plain`, `--json`, and the seconds between the starts of the cycles of `--watch` (None for one cycle)."""
    plain: bool = False
    json: bool = False
    watch: int = None


def _seconds(text):
    if not text.isdigit() or not text.isascii():
        raise UsageError("--watch takes whole seconds, at least %d, not %r\n%s" % (WATCH_MIN, text, USAGE))
    value = int(text)
    if value < WATCH_MIN:
        raise UsageError("--watch takes whole seconds, at least %d, not %r\n%s" % (WATCH_MIN, text, USAGE))
    return value


def parse_args(argv):
    """The options of `progon top` (`argv` without the command), checked before the configuration of any VM."""
    options = Options()
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--plain":
            options.plain = True
        elif argument == "--json":
            options.json = True
        elif argument == "--watch" or argument.startswith("--watch="):
            if options.watch is not None:
                raise UsageError("--watch is given twice\n%s" % USAGE)
            if argument.startswith("--watch="):
                options.watch = _seconds(argument[len("--watch="):])
            elif index + 1 < len(argv) and not argv[index + 1].startswith("--"):
                index += 1
                options.watch = _seconds(argv[index])
            else:
                options.watch = WATCH_DEFAULT
        else:
            raise UsageError("top does not take %r\n%s" % (argument, USAGE))
        index += 1
    if options.plain and options.json:
        raise UsageError("--plain and --json do not go together\n%s" % USAGE)
    return options


def _isatty(stream):
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def _width(stream):
    try:
        return os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, ValueError, OSError):
        return None


def lost_line(statuses):
    """The stderr line of a one-shot run no VM answered: each VM's reason."""
    reasons = []
    for vm in statuses:
        state, reason = vm.source["state"], vm.source["reason"]
        reasons.append("%s %s" % (vm.label, "error: %s" % reason if state == ERROR else
                                  "%s: %s" % (state.replace("_", " "), reason) if reason else state))
    return "progon top: no VM answered: " + "; ".join(reasons)


def run(config, transport, options, out, err, clock=time, environ=None):
    """`progon top`: one cycle, or one every `options.watch` seconds from the start of the last until Ctrl-C.

    The servers have no host memory: every VM is asked, and `progon.reach` is neither read nor written. The exit
    code of one cycle is 0 when any VM's `status` answered, else that of `progon stats` without an answer (the
    reasons on stderr; `--json` prints its document of the lost pool). A cycle of `--watch` that no VM answered is
    a whole frame, nothing on stderr, and the command goes on; Ctrl-C ends it with 0."""
    from . import topview
    environ = os.environ if environ is None else environ
    tty = _isatty(out)
    color = tty and not options.plain and not options.json and not environ.get("NO_COLOR")
    clear = tty and not options.plain and not options.json
    servers = server.servers_from(config, transport)
    cache = WeekCache()
    first = True
    try:
        while True:
            started = clock.monotonic()
            shot = cycle(servers, cache, clock)
            if options.json:
                lost = options.watch is None and not shot.answered
                out.write(json.dumps(document(shot, config.root, one_shot_lost=lost), ensure_ascii=False) + "\n")
            elif options.watch is None and not shot.answered:
                err.write(lost_line(shot.statuses) + "\n")
            else:
                lines = topview.frame(shot, color, _width(out) if color else None)
                out.write((CLEAR if clear else "" if first else "\n") + "\n".join(lines) + "\n")
            out.flush()
            first = False
            if options.watch is None:
                return 0 if shot.answered else stats.EXIT_NO_ANSWER
            left = started + options.watch - clock.monotonic()
            if left > 0:
                clock.sleep(left)
    except KeyboardInterrupt:
        if options.watch is None:
            raise
        return 0
