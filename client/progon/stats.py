"""`progon stats`: what the pool did in a window, asked of every VM's progon-server (`stats`, protocol §3).

The window is `[start, the moment of the query)`: its start in UTC, each VM placing grants by its own clock.
"""

import calendar
import datetime
import re
from dataclasses import dataclass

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
