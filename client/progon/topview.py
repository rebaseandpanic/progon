"""The text of `progon top`: one frame of lines from a `progon.top.Frame`, in colour or plain.

Every number comes from the model; nothing is counted again here, so the text and the `--json` document agree.
Colour only underlines what the text says: every mark (`!`, `OVERLOAD`, `overdue`, `~`, `?`, `unknown`,
`incomplete`, `drained`, `disk refused`) is in the plain text too, which holds no escape sequence at all.
"""

import math
import re
from fractions import Fraction

from . import top

WIDTH = 76  # the width of the header line: the layout is about 100 columns at most
BAR = 20
FULL, EMPTY = "█", "░"
DASH = "—"
GREEN, YELLOW, RED, RESET = "\x1b[32m", "\x1b[33m", "\x1b[31m", "\x1b[0m"
WARN_PERCENT, ALARM_PERCENT = 70, 90
SGR = re.compile(r"\x1b\[[0-9;]*m")
TOKEN = re.compile(r"\x1b\[[0-9;]*m|.", re.S)
# What a VM's failed part or source is called in the text.
STATE_TEXT = {top.NOT_ASKED: "not asked", top.NO_ANSWER: "no answer", top.TOO_OLD: "server too old",
              top.BAD_REPLY: "bad reply"}
# The features `top` needs of a server, in the order they are named.
TOP_FEATURES = ("pool_status", "wait_announce", "stats_week")
FRESH_SECONDS = top.WEEK_FRESH_SECONDS


def half_up(value):
    return int(math.floor(value + 0.5))


def number(value):
    """A number as it is: no fraction for a whole one, else its digits (to 6 decimals) without trailing zeros."""
    if float(value).is_integer():
        return str(int(value))
    return ("%.6f" % value).rstrip("0").rstrip(".")


def gigabytes(mib):
    return number(round(mib / 1024, 1))


def duration(seconds):
    """`<n> s` below a minute, `<m> m` below an hour, `<h> h <m> m` below a day, else `<d> d <h> h`."""
    seconds = int(seconds)
    if seconds < 60:
        return "%d s" % seconds
    if seconds < 3600:
        return "%d m" % (seconds // 60)
    if seconds < 86400:
        return "%d h %d m" % (seconds // 3600, seconds % 3600 // 60)
    return "%d d %d h" % (seconds // 86400, seconds % 86400 // 3600)


def span(pair):
    """A range of durations: `a–b m` when both are in minutes, else `<a>–<b>`; one duration when they are equal."""
    low, high = int(pair[0]), int(pair[1])
    if low == high:
        return duration(low)
    if 60 <= low < 3600 and 60 <= high < 3600:
        return "%d–%d m" % (low // 60, high // 60)
    return "%s–%s" % (duration(low), duration(high))


def level(percent):
    """The colour of a percent of CPU or disk: green below 70, yellow below 90, else red."""
    return GREEN if percent < WARN_PERCENT else YELLOW if percent < ALARM_PERCENT else RED


class Paint:
    def __init__(self, color):
        self.color = color

    def __call__(self, text, code):
        return "%s%s%s" % (code, text, RESET) if self.color and code and text else text


def visible(line):
    return SGR.sub("", line)


def cut(line, width):
    """`line` cut to `width` visible characters, escape sequences kept whole and the colour reset at the end."""
    out, seen, painted = [], 0, False
    for token in TOKEN.findall(line):
        if token.startswith("\x1b"):
            out.append(token)
            painted = True
        elif seen < width:
            out.append(token)
            seen += 1
    text = "".join(out)
    return text + RESET if painted and not text.endswith(RESET) else text


# ---- LOAD --------------------------------------------------------------------------------------------------------

def cpu_percent(load):
    return half_up(load["load1"] / load["cores"] * 100)


def disk_percent(load):
    """The use of the root's filesystem as `df` counts it: used (total − free) over used plus what an unprivileged
    writer may still use, rounded up."""
    used = Fraction(load["disk_total_mib"]) - Fraction(load["disk_free_mib"])
    whole = used + Fraction(load["disk_available_mib"])
    return math.ceil(used * 100 / whole) if whole > 0 else 0


def bar(fill, paint=None, code=None):
    text = FULL * fill + EMPTY * (BAR - fill)
    return paint(text, code) if paint else text


LOAD_PREFIX = 5 + 1 + BAR + 6 + 10 + 14 + 9  # the columns before RUNS


def _runs(active):
    return "%6s" % ("" if active is None else active)


def load_line(entry, vm, paint):
    """One VM's line of LOAD, from the state of its load part."""
    label = "%-5s " % entry["vm"]
    state = entry["parts"]["load"]["state"]
    if state == top.OK:
        load = entry["load"]
        cpu = cpu_percent(load)
        disk = disk_percent(load)
        fill = half_up(min(cpu, 100) / 5)
        used = half_up((load["memory_total_mib"] - load["memory_available_mib"]) / 1024)
        total = half_up(load["memory_total_mib"] / 1024)
        line = (label + bar(fill, paint, level(cpu)) + paint("%5d%%" % cpu, level(cpu))
                + "%10s" % ("%d of %d" % (half_up(load["load1"]), load["cores"]))
                + "%14s" % ("%d of %d GB" % (used, total))
                + " " * (7 - len("%d%%" % disk)) + paint("%d%%" % disk, level(disk))
                + (" " + paint("!", RED) if load["disk_short"] else "  ") + _runs(entry["active_grants"]))
        if cpu > 100:
            line += "   " + paint("OVERLOAD", RED)
        if load["drained"]:
            line += "   drained"
        return line + refusal_text(entry["disk_refusal"], paint)
    source = entry["sources"]["status"]
    if source["state"] == top.NO_ANSWER:
        return label + "no answer: %s" % source["reason"]
    if source["state"] == top.ERROR:
        return label + "error: %s" % source["reason"]
    if source["state"] == top.BAD_REPLY or state == top.BAD_REPLY:
        text = "bad reply"
    else:
        missing = [name for name in TOP_FEATURES if name not in vm.features]
        text = "server too old for top (needs %s)" % ", ".join(missing)
    return label + text.ljust(LOAD_PREFIX - len(label)) + _runs(entry["active_grants"]) \
        + refusal_text(entry["disk_refusal"], paint)


def refusal_text(refusal, paint):
    """`   disk refused <age> ago: <code> on <fs>` while the VM's last refusal for disk is younger than a day."""
    if refusal is None or refusal["age_seconds"] is None or refusal["age_seconds"] >= top.DISK_REFUSAL_SHOWN_SECONDS:
        return ""
    text = "disk refused %s ago: %s" % (duration(refusal["age_seconds"]), refusal["code"])
    if refusal["fs"] is not None:
        text += " on " + refusal["fs"]
    return "   " + paint(text, RED)


# ---- RUNNING NOW -------------------------------------------------------------------------------------------------

def for_text(row, paint):
    """FOR of a row: the range since start of the started grants, `K done`, `K prep` (or `prep a–b` without a
    started one), `K overdue` (or `overdue` alone), in this order."""
    parts = []
    if row["started"]:
        time = paint(span(row["started"]), YELLOW if row["long"] else None)
        if row["done"] and row["count"] == 1:
            time += " done"
        parts.append(time)
    if row["done"] and row["count"] > 1:
        parts.append("%d done" % row["done"])
    if row["prep"]:
        parts.append("%d prep" % row["prep"] if row["started"] else "prep " + span(row["prep_seconds"]))
    if row["overdue"]:
        parts.append(paint("overdue" if not parts else "%d overdue" % row["overdue"], RED))
    text = ", ".join(parts)
    return text + (" " + paint("!", RED) if row["warning"] else "")


def incomplete_line(pairs):
    return "incomplete: " + ", ".join("%s (%s)" % (label, STATE_TEXT.get(part["state"], part["state"]))
                                      for label, part in pairs)


def pad(text, width):
    return text + " " * max(0, width - len(visible(text)))


def running_lines(model, paint):
    lines = ["RUNNING NOW"]
    rows = model.running["rows"]
    if rows is None:
        lines.append("unknown")
    elif not rows:
        lines.append("none")
    else:
        lines.append("VM    PROJECT             KIND          FOR              CPU   MEMORY   REPO            WHOSE")
        for row in rows:
            kind = row["kind"] or DASH
            if row["count"] > 1:
                kind = "%s ×%d" % (kind, row["count"])
            cpu = "?" if row["cpu"] is None else number(row["cpu"])
            memory = "?" if row["memory_mib"] is None else gigabytes(row["memory_mib"]) + " GB"
            lines.append("%-5s %s %s %s%5s %8s   %s %s" % (
                row["vm"], pad(row["project"], 19), pad(kind, 13), pad(for_text(row, paint), 15),
                cpu, memory, pad(row["repo"] or DASH, 15), row["whose"]["text"]))
    if model.running["incomplete"]:
        lines.append(incomplete_line(model.running["incomplete"]))
    return lines


# ---- WAITING FOR QUOTA -------------------------------------------------------------------------------------------

def waiting_lines(model):
    lines = ["WAITING FOR QUOTA"]
    items = model.waiting["items"]
    if items is None:
        lines.append("unknown")
    elif not items and not model.waiting["incomplete"]:
        lines.append("none")
    for item in items or ():
        lines.append("      %s %s %s   %s   %s" % (
            pad(item["project"], 19), pad(item["kind"], 13), pad("waits " + duration(item["waited_seconds"]), 10),
            "needs %s CPU %s GB" % (number(item["cpu"]), gigabytes(item["memory_mib"])), item["whose"]["text"]))
    if model.waiting["incomplete"]:
        lines.append("incomplete: " + ", ".join(model.waiting["incomplete"]))
    return lines


# ---- WEEK and TOP 7 DAYS -----------------------------------------------------------------------------------------

def week_source_text(source):
    if source["state"] == top.ERROR:
        return "error: %s" % source["reason"]
    return STATE_TEXT.get(source["state"], source["state"])


def week_note(model):
    """What the header of WEEK says of an incomplete or old pool: how many VMs, the oldest data, the VMs left out."""
    shown = [entry["vm"] for entry in model.week["vms"]] if model.week else []
    of = len(model.statuses)
    oldest = max((entry["age_seconds"] for entry in model.week["vms"]), default=0) if model.week else 0
    if shown and len(shown) == of and oldest < FRESH_SECONDS:
        return ""
    note = "%d of %d VMs" % (len(shown), of)
    if shown:  # not every VM, or not fresh: the age of the oldest data shown, whichever it is
        note += ", oldest data %s old" % duration(oldest)
    left = ["%s %s" % (vm.label, week_source_text(model.week_sources.get(vm.label, top.source(top.NOT_ASKED))))
            for vm in model.statuses if vm.label not in shown]
    if left:
        note += "; " + ", ".join(left)
    return note


def day_line(entry, capacity):
    date = "%s.%s" % (entry["date"][8:10], entry["date"][5:7])
    mark = "~" if entry["incomplete"] else " "
    wait = DASH if entry["p95"] is None else duration(entry["p95"])
    if entry["cpu_hours"] is None:
        if entry["wait"] is None:
            return "%s   %s   %6s    ?" % (date, " " * BAR, "?")
        return "%s   %s   %6s%s   %s" % (date, " " * BAR, "?", mark, wait)
    if capacity is not None and capacity > 0:
        share = min(Fraction(entry["cpu_hours"]) / (Fraction(capacity) * 24), 1)
        shown = bar(half_up(share * BAR))
    else:
        shown = " " * BAR
    return "%s   %s   %6d%s   %s" % (date, shown, half_up(entry["cpu_hours"]), mark, wait)


def week_lines(model):
    note = week_note(model)
    header = "WEEK            CPU·h (requested)            quota wait, p95"
    lines = [header + ("   (%s)" % note if note else "")]
    if model.week is None:
        lines.append("unknown (0 of %d VMs)" % len(model.statuses))
    else:
        lines.extend(day_line(entry, model.week["capacity_cpu"]) for entry in model.week["days"])
    if model.top is None:
        ranking = "unknown"
    elif not model.top["projects"]:
        ranking = "none"
    else:
        ranking = " · ".join("%s %d" % (entry["project"], half_up(entry["cpu_hours"]))
                             for entry in model.top["projects"])
    if model.top is not None and model.top["incomplete"]:
        ranking += " ~"
    lines.append("")
    lines.append("TOP 7 DAYS, CPU·h    " + ranking)
    return lines


# ---- the frame ---------------------------------------------------------------------------------------------------

def header(model):
    at = model.at  # YYYY-MM-DDTHH:MM:SSZ
    right = "%s.%s · %s UTC" % (at[8:10], at[5:7], at[11:16])
    return "progon top" + " " * max(1, WIDTH - len("progon top") - len(right)) + right


def frame(model, color, width=None):
    """The lines of one frame of `model` (a `progon.top.Frame`): in colour or plain; in colour cut to `width`
    visible characters when it is given. Plain text is never cut."""
    paint = Paint(color)
    entries = {entry["vm"]: entry for entry in top.document(model, "")["vms"]}
    lines = [header(model), "", "LOAD (host)   CPU: load / cores                  MEMORY       DISK     RUNS"]
    lines.extend(load_line(entries[vm.label], vm, paint) for vm in model.statuses)
    lines.append("")
    lines.extend(running_lines(model, paint))
    lines.append("")
    lines.extend(waiting_lines(model))
    lines.append("")
    lines.extend(week_lines(model))
    if color and width is not None:
        lines = [cut(line, width) for line in lines]
    return lines
