"""A short digest of the grant diagnostics progon-server keeps for a grant.

progon reads them with the server's `diagnostics` command: during the run
(at most every 30 seconds) and once more after it releases the grant, when
it keeps them in the run directory as `server/diagnostics.json`. Their
`events` are `{at, kind, code, http_status, message}`; the broker records each
Docker request of the runner it refused as `kind: broker_refusal`, with the
error `code`, the `http_status` and `<method> <route>: <reason>` as message.
A newer server adds the refusal's `details` when it has them, e.g. the used,
requested and limit CPU and memory of `budget_exceeded`; an older one has none.
A `relay_busy` event of the mapped-port relay is not one request: it stands for a
burst of refused connections, `details.refused` of them, which are counted apart.
The server keeps a bounded number of events per grant; `refusal_digest.dropped`
says that older ones are gone. `containers` is the last state of each container
of the grant (`name`, `image`, `state`, `exit_code`, `oom_killed`, `removed`):
live while it exists, else as the server recorded it when it last reconciled the
grant, when the broker removed it or when the release did. A newer server also
keeps `oom_killed_total` (how many containers of the grant were OOM-killed, never
lowered when records are dropped) and `last_oom_container` (the latest one's name).

Some refusals are routine and are counted apart as `benign`: a request whose
own client went away (`client_disconnected`), the Docker CLI's `ping`, and
`not_found`, which the Docker CLI meets on every `docker run` of an image the
grant has not used yet (it then pulls) and before it creates a network or
volume. The others are what the summary reports; `show --infra` also names the message of
the latest one of each code, which says what was refused and why (a failed
`docker build` through the broker, for one, is `image_build_failed` with the
build's error).
"""

import json
from datetime import datetime, timezone

REFUSAL_KIND = "broker_refusal"
RELAY_CODE = "relay_busy"
ROUTINE_CODES = ("client_disconnected", "not_found")


def digest(path):
    """The digest of a diagnostics file, or None when it is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return digest_data(data)


def digest_data(data):
    """{refused, by: [[code, http_status, count]], relay, benign: [...], last, first, latest, dropped,
    containers: [...]}, or None.

    `refused` and `by` count events; `relay` is {events, connections} of the relay's among them, None without one.
    `last` is the time (`at`) of the latest reported refusal, or None. `first` is the earliest reported
    refusal itself, {code, http_status, message, details, at}, or None (`broker_refusal = "fail"` names it). `latest` is the
    latest reported refusal of each row of `by`, in its order, in the same form.
    """
    if not isinstance(data, dict):
        return None
    counts = {}
    benign = {}
    last = None
    first = None
    latest = {}
    relay = None
    for event in data.get("events") or []:
        if isinstance(event, dict) and event.get("kind") == REFUSAL_KIND:
            key = (str(event.get("code") or "unknown"), event.get("http_status"))
            target = benign if _benign(event) else counts
            target[key] = target.get(key, 0) + 1
            if target is not counts:
                continue
            if key[0] == RELAY_CODE:
                relay = relay or {"events": 0, "connections": 0}
                relay["events"] += 1
                # an event without its number is of one connection at least
                relay["connections"] += _count((_details(event.get("details")) or {}).get("refused")) or 1
            at = event.get("at") if isinstance(event.get("at"), str) else None
            if at is not None and (last is None or _later(at, last)):
                last = at
            item = {"code": key[0], "http_status": key[1], "message": _text(event.get("message")),
                    "details": _details(event.get("details")), "at": at}
            if first is None or (at is not None and first["at"] is not None and _later(first["at"], at)):
                first = item
            known = latest.get(key)
            if known is None or at is None or known["at"] is None or not _later(known["at"], at):
                latest[key] = item
    containers = []
    for info in data.get("containers") if isinstance(data.get("containers"), list) else []:
        if isinstance(info, dict):
            containers.append({"name": _text(info.get("name")), "image": _text(info.get("image")),
                               "state": _text(info.get("state")), "exit_code": info.get("exit_code"),
                               "oom_killed": bool(info.get("oom_killed")), "removed": bool(info.get("removed"))})
    digest_part = data.get("refusal_digest") if isinstance(data.get("refusal_digest"), dict) else {}
    rows = _rows(counts)
    return {"refused": sum(counts.values()), "by": rows, "relay": relay, "benign": _rows(benign), "last": last,
            "first": first,
            "latest": [latest[(code, status)] for code, status, _ in rows],
            "dropped": bool(digest_part.get("dropped")), "containers": containers,
            "containers_dropped": bool(data.get("containers_dropped")),
            # Kept over the whole grant, also when container records are dropped; None from a server without them.
            "oom_killed_total": _count(data.get("oom_killed_total")),
            "last_oom_container": _text(data.get("last_oom_container"))}


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _text(value):
    return value if isinstance(value, str) and value else None


def _details(value):
    return value if isinstance(value, dict) and value else None


def _details_text(details):
    """`used_cpu=1.5, limit_cpu=2.0, ...` of a refusal's details, in their order, as one line; "" when there are none.

    Names and values are the run's (an archive entry, a create field): what is not printable in them (line breaks,
    control characters, the surrogates of bytes that were not UTF-8) is shown as a space, runs of spaces as one, so
    the text stays one line that any encoding writes. The details themselves are kept as they came."""
    return ", ".join("%s=%s" % (_one_line(str(key)), _one_line(
        value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), ensure_ascii=False)))
        for key, value in (details or {}).items())


def _one_line(text):
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def registry_line(error):
    """The image stage's registry diagnostic, on one line for terminals."""
    message = _one_line(_text(error.get("registry_message")) or "")
    if not message:
        return None
    reference = _one_line(_text(error.get("ref")) or "")
    return "registry%s: %s" % (" " + reference if reference else "", message)


def _benign(event):
    if event.get("code") in ROUTINE_CODES:
        return True
    # message: `<METHOD> <route>: <reason>`; the route has no API version prefix.
    request = str(event.get("message") or "").split(":", 1)[0].split()
    return len(request) == 2 and request[1] == "/_ping"


def _later(stamp, other):
    """Whether ISO time `stamp` is after `other` (the server writes `Z` and `+00:00` forms)."""
    try:
        return _moment(stamp) > _moment(other)
    except (TypeError, ValueError):
        return stamp > other


def _moment(stamp):
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def epoch(stamp):
    """Seconds since the epoch of an ISO time stamp (UTC when it names no zone), or None."""
    try:
        return _moment(stamp).timestamp()
    except (TypeError, ValueError, AttributeError):
        return None


def _rows(counts):
    return sorted(([code, status, n] for (code, status), n in counts.items()), key=lambda row: (-row[2], row[0]))


def _parts(rows):
    return ", ".join("%s%s \u00d7%d" % (code, "" if status is None else " %s" % status, n) for code, status, n in rows)


def refused_line(info):
    """`broker refused 58 request(s): docker_api_error 409 ×57, broker_error 503 ×1`, with the relay's connections apart
    (`...; 340 relay connection(s) in 3 relay_busy event(s)`), or None when none was refused."""
    return _refused_line(info)


def _refused_line(info, so_far=""):
    if not info or not info["refused"]:
        return None
    relay = info.get("relay")  # absent from a digest of an older client: its relay events are among the requests
    parts = []
    requests = info["refused"] - (relay["events"] if relay else 0)
    if requests:
        parts.append("%d request(s)%s: %s" % (requests, so_far, _parts(
            [row for row in info["by"] if not relay or row[0] != RELAY_CODE])))
    if relay:
        parts.append("%s%d relay connection(s)%s in %d %s event(s)" % (
            "at least " if info["dropped"] else "", relay["connections"], "" if requests else so_far, relay["events"],
            RELAY_CODE))
    text = "broker refused " + "; ".join(parts)
    if info["dropped"]:
        text += " (older diagnostic events were dropped)"
    if info.get("live"):
        text += " (as of the last read during the run; the release export is missing)"
    return text


def latest_lines(info):
    """The message of the latest reported refusal of each code, and its details, one line each:
    `  image_build_failed 503, latest: POST /build: Image build failed: ...`; [] when none is known."""
    lines = []
    for refusal in (info or {}).get("latest") or []:
        if refusal.get("message"):
            status = refusal.get("http_status")
            lines.append("  %s%s, latest: %s%s" % (refusal.get("code") or "unknown",
                                                   "" if status is None else " %s" % status, refusal["message"],
                                                   _details_part(refusal)))
    return lines


def _details_part(refusal):
    text = _details_text(_details(refusal.get("details")))
    return " (%s)" % text if text else ""


def refusal_text(refusal, limit=None):
    """`broker refused unsafe_network 403: POST /containers/create: Host networking is forbidden`, and the
    refusal's details in parentheses when it has them (`... CPU or memory (used_cpu=1.5, ...)`).

    `limit`: at most that many characters; the message is shortened first (ending in `...`), so the details stay
    whole while they fit."""
    status = refusal.get("http_status")
    head = "broker refused %s%s" % (refusal.get("code") or "unknown", "" if status is None else " %s" % status)
    message = ": %s" % refusal["message"] if refusal.get("message") else ""
    tail = _details_part(refusal)
    if limit is not None and len(head) + len(message) + len(tail) > limit:
        room = limit - len(head) - len(tail)
        message = message[:room - 3] + "..." if room > len(": ...") else ""
    text = head + message + tail
    return text if limit is None else text[:limit]


def live_line(info):
    """`broker refused 2 request(s) so far: docker_api_error 409 ×2; last at 23:41:06 UTC`, or None."""
    text = _refused_line(info, " so far")
    if not text:
        return None
    clock = _clock(info.get("last"))
    return text + ("; last at %s UTC" % clock if clock else "")


def _clock(stamp):
    """`HH:MM:SS` of an ISO time stamp in UTC, or None."""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime("%H:%M:%S")


def benign_line(info):
    """`routine refusals: broker_error 503 ×2, ...` (ping, client gone), or None."""
    rows = (info or {}).get("benign") or []
    return "routine broker refusals (ping, client gone, not found): %s" % _parts(rows) if rows else None


def containers_lines(info):
    """The last recorded state of each container of the grant, one line each after a heading, e.g.
    `  pg (postgres:17): exited 137, OOM-killed, removed`; [] when none was recorded.

    A removed container shows the state the server recorded last, which may predate its removal.
    """
    if not info or not info.get("containers"):
        return []
    lines = ["containers of the grant, last recorded state: %d%s" % (
        len(info["containers"]), " (older ones were dropped)" if info.get("containers_dropped") else "")]
    for c in info["containers"]:
        text = str(c.get("state") or "unknown")
        if c.get("exit_code") is not None:
            text += " %s" % c["exit_code"]
        if c.get("oom_killed"):
            text += ", OOM-killed"
        if c.get("removed"):
            text += ", removed"
        lines.append("  %s%s: %s" % (c.get("name") or "?", " (%s)" % c["image"] if c.get("image") else "", text))
    return lines
