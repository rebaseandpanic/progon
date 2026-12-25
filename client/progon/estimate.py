"""How long a mutation run will take, from the earlier runs of the same kind, and `--split auto`.

Nothing here contacts a VM. Every mutation run records the work it was given in its plan
(`work`: the weight of its units and the basis the weight was counted on); with the seconds the run
took, that is a speed. The estimate for a new selection is the slowest speed of the last few
finished runs of the same project, kind and basis, times the weight of the selection. Without such
a run there is no estimate, and progon says so instead of inventing one.

A finished run is one that reached its end: no failed stage. A run stopped by its timeout, cancelled, or
ended by the infrastructure (an OOM, a lost VM) took the ceiling or the moment it died, not the time its
work takes, and says nothing of the speed, whatever it measured before.

The weight is what the adapter's `split_units` gives: source lines of a package or the changed lines
(Go, `--since`), the selected lines (Go, `file.go:first-last`), changed lines of a file, the lines of the functions a
mutmut name pattern takes, the lines of the packages or files a named target takes, or 1 per named target. Weights of
different bases are not comparable, so only runs of the same basis are used: `since`, `lines`, the adapter's basis of
named targets (`function-lines` for mutmut, `package-lines` for gomutants, `file-lines` for Stryker.NET and StrykerJS,
else `explicit`) or `default`.
A weight the adapter cannot count (None: mutmut's pattern whose functions could not be read, a target that takes no
file it can count) counts as 1 for the
split and the estimate, and the run that holds it is kept out of the history (`comparable: false`): its seconds
per weight would be no speed of that basis. A unit may also say what its weight covers ({item: weight}: the functions
a mutmut pattern takes, with their lines): a run's weight counts each item its units cover once, as the tool selects
each mutant once whatever number of its patterns take it; each unit keeps its whole weight for the split, whose parts
run their units apart. A unit whose weight covers more than it runs (a mutmut pattern of some of a function's mutant
numbers, weighed by the whole function) says so (a fourth element, False): its weight counts, its run stays out of the
history.
"""

import math
from pathlib import Path

from . import model, store, targets

HISTORY = 5            # finished runs the speed is taken from: the slowest of them
AUTO_FILL = 0.6        # `--split auto` aims each part at this share of timeout_seconds; the rest is margin
AUTO_MAX_PARTS = 4     # the most parts `--split auto` starts
AUTO_PARTS_WITHOUT_ESTIMATE = 2  # parts when there is nothing to estimate from


def basis_of(explicit, since, lines=False, explicit_basis="explicit"):
    """`lines`: the selection names lines (gomutants `file.go:first-last`); its weight is the selected lines.
    `explicit_basis`: the adapter's basis of named targets (`explicit`, 1 per target; mutmut's `function-lines`,
    gomutants' `package-lines`, Stryker.NET's and StrykerJS's `file-lines`)."""
    return "since" if since is not None else "lines" if lines else explicit_basis if explicit else "default"


def known(units):
    """(units, the units that keep a run out of the history, what each unit's weight covers): a weight the adapter gave
    as None counts as 1 here; an adapter's (unit, weight, {item: weight}) says what its weight covers, and
    (unit, weight, covers, False) that the weight is no speed's measure (comparable only to itself)."""
    pairs = [(item[0], 1 if item[1] is None else item[1]) for item in units]
    return (pairs, {item[0] for item in units if item[1] is None or (len(item) > 3 and item[3] is False)},
            {item[0]: item[2] for item in units if len(item) > 2 and item[2]})


def weight_of(units, covers=None):
    """Count each covered item once; for a file with line ranges, count the union of the covered lines."""
    covers = covers or {}
    items = {}
    ranges = {}
    total = 0
    for unit, weight in units:
        if unit not in covers:
            total += weight
            continue
        for item, coverage in covers[unit].items():
            if isinstance(coverage, int):  # whole item (for a file, every line)
                items[item] = coverage
            else:
                ranges.setdefault(item, []).extend(coverage)
    for path, spans in ranges.items():
        if path not in items:
            total += sum(last - first + 1 for first, last in targets.merge_ranges(spans))
    return total + sum(items.values())


def work_of(units, basis, unknown=(), covers=None):
    """The work a run records: its weight (weight_of) and basis; `comparable: false` when a unit keeps the run out of
    the history (its weight not known, or the adapter's fourth element False: known)."""
    work = {"weight": weight_of(units, covers), "basis": basis}
    if any(unit in unknown for unit, _ in units):
        work["comparable"] = False
    return work


def speed(runs_dir, project, kind, basis):
    """(seconds per unit of weight, runs used) from the last finished runs, or (None, 0)."""
    runs_dir = Path(runs_dir)
    if not runs_dir.is_dir():
        return None, 0
    rows = []
    for path in runs_dir.iterdir():
        plan_path, report_path = path / "plan.json", path / "report.json"
        if not plan_path.is_file() or not report_path.is_file():
            continue
        try:
            plan = store.read_json(plan_path)
            work = plan.get("work") or {}
            if plan.get("project") != project or plan.get("kind") != kind or work.get("basis") != basis \
                    or not work.get("weight") or work.get("comparable") is False:
                continue
            report = model.read_report(report_path)
            ended = plan_path.stat().st_mtime  # in the try: the run cache's cleanup may have removed the run since
        except (OSError, ValueError, KeyError):
            continue
        seconds = report["meta"].get("seconds")
        mutation = report.get("mutation") or {}
        mutants = mutation.get("mutants") or []
        # a run whose data is not complete (a mutant whose tests died, Pending), or with a kill no mutant explains
        # (the mutant it hit is not known: its work may be missing), did not do the work it weighs
        if not seconds or any(s["status"] == "fail" for s in report["stages"]) \
                or not any(m["status"] in ("Killed", "Survived", "Timeout") for m in mutants) \
                or model.completeness(mutation) != model.COMPLETE \
                or mutation.get("unbound_oom") or mutation.get("unbound_signal") \
                or mutation.get("work_comparable") is False:
            continue  # a run that did not measure anything says nothing about the speed
        rows.append((ended, seconds / work["weight"]))
    recent = sorted(rows, reverse=True)[:HISTORY]
    return (max(rate for _, rate in recent), len(recent)) if recent else (None, 0)


def duration(seconds):
    minutes = max(1, int(round(seconds / 60)))
    return "%dh %02dm" % divmod(minutes, 60) if minutes >= 60 else "%dm" % minutes


def parts_for(units, rate, timeout_seconds, covers=None):
    """(number of parts, explanation) for `--split auto`. The count is from the units' own weights, the work the parts
    run apart (what two units share runs in each part that has one of them); the figures said are those of the parts
    it plans (group.partition), each weighing what it runs (weight_of), and the warning says when the largest of them
    is estimated over the timeout."""
    from .group import partition
    total = sum(weight for _, weight in units)
    most = min(len(units), AUTO_MAX_PARTS)
    if rate is None:
        count = min(len(units), AUTO_PARTS_WITHOUT_ESTIMATE)
        return count, ("no earlier finished run of this kind with the same selection to estimate from; %d part(s)"
                       % count)
    need = math.ceil(rate * total / (timeout_seconds * AUTO_FILL))
    count = max(1, min(most, need))
    weights = dict(units)
    groups = partition(units, count) if count > 1 else [[unit for unit, _ in units]]
    parts = [rate * weight_of([(unit, weights[unit]) for unit in part], covers) for part in groups]
    text = "estimated %s in total" % duration(sum(parts))
    if count > 1:
        text += ", the largest part about %s" % duration(max(parts))
    if max(parts) > timeout_seconds:
        text += "; even %d part(s) do not fit into timeout_seconds=%d" % (count, timeout_seconds)
    return count, text


def warnings(works, rate, runs, profile, labels):
    """Lines that say which run is estimated beyond timeout_seconds. `labels`: how each run is named."""
    if rate is None:
        return []
    lines = []
    ceiling = profile.limits["max_timeout_seconds"]
    for work, label in zip(works, labels):
        if not work or not work.get("weight"):
            continue
        seconds = rate * work["weight"]
        if seconds <= profile.timeout_seconds:
            continue
        advice = ("narrow the targets" if label == "the run" else "raise the number of parts (--split auto picks it)")
        lines.append("warning: %s is estimated at %s (the slowest of the last %d run(s) of this kind), over "
                     "timeout_seconds=%d (limit %d): it will not finish in time; %s, or raise --timeout"
                     % (label, duration(seconds), runs, profile.timeout_seconds, ceiling, advice))
    return lines

