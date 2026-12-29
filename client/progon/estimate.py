"""How long a mutation run will take, from the earlier runs of the same kind, and `--split auto`.

Nothing here contacts a VM. Every mutation run records the work it was given in its plan
(`work`: the weight of its units and the basis the weight was counted on); with the seconds the run
took, that is a speed. The estimate for a new selection is the slowest speed of the last few
comparable runs of the same project, kind and basis, times the weight of the selection.

A timeout or cancel with a known plan gives a sample of the fraction measured before it stopped.
The elapsed time is divided by that fraction of the selection's weight. Infrastructure failures
and partial reports without a trustworthy fraction give no sample.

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

import errno
import math
import os
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import model, store, targets

HISTORY = 5            # usable runs the speed is taken from: the slowest of them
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


def _weight_measured(report, plan, work):
    mutation = report.get("mutation") or {}
    if mutation.get("unbound_oom") or mutation.get("unbound_signal") or mutation.get("work_comparable") is False:
        return None
    failed = [stage for stage in report["stages"] if stage["status"] == "fail"]
    if any(stage["name"] != "test" or not (stage.get("timeout") or stage.get("cancelled")) for stage in failed):
        return None
    counts = model.measured_counts(mutation)
    exercised = (counts["killed"] or 0) + (counts["survived"] or 0) + (counts["timeout"] or 0)
    reused = counts["reused"]
    if reused is None and ((plan.get("selection") or {}).get("baseline") or report["meta"].get("resume_restored")):
        return None  # the time cannot be attributed to fresh tests
    if not failed and counts["completeness"] == model.COMPLETE and exercised and not reused:
        return work["weight"]
    total = mutation.get("plan_size")  # must come from the tool for a partial sample
    measured = counts["done"] if counts["completeness"] == model.COUNTER else exercised
    fresh = (measured or 0) - (reused or 0)
    if total and 0 < fresh <= measured <= total:
        return work["weight"] * (fresh / total)
    return None


def _sample(path, key=None):
    """A comparable run's project, kind, basis, date and rate, or None."""
    plan_path, report_path = path / "plan.json", path / "report.json"
    try:
        plan = store.read_json(plan_path)
        work = plan.get("work") or {}
        scope = (plan.get("project"), plan.get("kind"), work.get("basis"))
        if (key is not None and scope != key) or not all(isinstance(part, str) for part in scope) \
                or not work.get("weight") or work.get("comparable") is False:
            return None
        report = model.read_report(report_path)
        ended = plan_path.stat().st_mtime
        seconds = report["meta"].get("mutation_test_seconds") or report["meta"].get("seconds")
        measured_weight = _weight_measured(report, plan, work)
        if not seconds or not measured_weight:
            return None
        rate = seconds / measured_weight
        if rate > 0 and math.isfinite(rate):
            return {"run": path.name, "key": list(scope), "at": ended, "rate": rate}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        pass  # the cache can change while it is being read, or contain an unreadable old run
    return None


def _recent(samples):
    return sorted(samples, key=lambda row: (row["at"], row["rate"], row["run"]), reverse=True)[:HISTORY]


class Archive:
    """Keep the last comparable timings whose run directories the cache retires."""

    def __init__(self, runs_dir):
        self.path = Path(runs_dir).parent / "estimates.json"
        self.samples = None

    def read(self):
        if self.samples is None:
            try:
                if not stat.S_ISREG(self.path.stat().st_mode):
                    raise OSError(errno.EINVAL, "estimate archive is not a regular file", self.path)
                rows = store.read_json(self.path)
            except FileNotFoundError:
                rows = []
            if not isinstance(rows, list) or not all(
                    isinstance(row, dict) and isinstance(row.get("run"), str)
                    and isinstance(row.get("key"), list) and len(row["key"]) == 3
                    and all(isinstance(part, str) for part in row["key"])
                    and all(type(row.get(field)) in (int, float) and abs(row[field]) <= sys.float_info.max
                            for field in ("at", "rate"))
                    and row["rate"] > 0 for row in rows):
                raise ValueError("invalid run estimate archive")
            self.samples = rows
        return self.samples

    def keep(self, paths, checkpoint, dry_run=False):
        """Keep comparable samples, or check whether the archive could be updated without writing it."""
        candidates = []
        for path in paths:
            checkpoint()
            sample = _sample(path)
            if sample:
                candidates.append(sample)
        if not candidates:
            return
        try:
            archived = self.read()
        except (ValueError, RecursionError):
            # Rebuild invalid cache data from readable reports. An I/O error can be transient and must propagate.
            archived = []
        by_key = {}
        for row in archived + candidates:
            by_key.setdefault(tuple(row["key"]), {})[row["run"]] = row
        kept = [row for key, runs in sorted(by_key.items()) for row in _recent(runs.values())]
        if kept != self.samples:
            checkpoint()
            parent = self.path.parent
            if not os.access(parent, os.W_OK | os.X_OK, effective_ids=os.access in os.supports_effective_ids):
                raise PermissionError(errno.EACCES, "cannot replace the estimate archive", self.path)
            if not dry_run:
                store.write_json(self.path, kept)
            self.samples = kept


def speed(runs_dir, project, kind, basis):
    """(seconds per unit of weight, runs used) from the last usable runs, or (None, 0)."""
    runs_dir = Path(runs_dir)
    key = (project, kind, basis)
    rows = {}
    for path in runs_dir.iterdir() if runs_dir.is_dir() else ():
        sample = _sample(path, key)
        if sample:
            rows[sample["run"]] = sample
    try:
        archived = Archive(runs_dir).read()
    except (OSError, ValueError, RecursionError):
        archived = []
    for sample in archived:
        if tuple(sample["key"]) == key:
            rows.setdefault(sample["run"], sample)
    recent = _recent(rows.values())
    return (max(row["rate"] for row in recent), len(recent)) if recent else (None, 0)


def line_history(runs_dir, profile, tool):
    """One location sample per run of the same kind and options, newest first, or None if unusable."""
    root = Path(runs_dir)
    if not root.is_dir():
        return
    for path in sorted(root.iterdir(), reverse=True):
        try:
            plan = store.read_json(path / "plan.json")
            if (plan.get("project"), plan.get("kind"), plan.get("adapter")) != (profile.project, profile.kind, tool):
                continue
            if plan.get("options") is not None and plan["options"] != profile.options:
                continue
        except (OSError, ValueError, AttributeError, RecursionError):
            continue
        yield _line_sample(path, plan)


@dataclass(frozen=True)
class LineTiming:
    """Time per census entry, with separate evidence for the work actually measured or projected."""

    rate: float
    fraction: float
    size: float
    elapsed: float | None
    census: int
    projected_rate: float | None = None  # seconds per scheduled mutant, before normalizing to the census
    density: float = 1  # share of the census that could run tests
    complete_rate: float | None = None  # seconds per tested mutant from a complete measurement


def _line_sample(path, plan):
    """A location census, a timing (rate, fraction and size of the sample, whole run seconds), and setup."""
    try:
        report = model.read_report(path / "report.json")
        mutation = report.get("mutation") or {}
        mutants = [m for m in model.outcomes(mutation.get("mutants") or []) if m["status"] != "Ignored"]
        if (not mutants or (model.completeness(mutation) != model.COMPLETE
                            and mutation.get("plan_size") != len(mutants))
                or mutation.get("unreadable") or mutation.get("unlisted")
                or mutation.get("work_comparable") is False):
            return None
        selection = plan.get("selection") or {}
        targets = selection.get("targets") or []
        checksums = selection.get("split_sources")
        if not targets or not checksums:
            return None
        counts = Counter((m["file"], m["location"]["start"]["line"], m["location"]["end"]["line"]) for m in mutants)
        if any(path == "?" or not first or last < first for path, first, last in counts):
            return None
        uncovered = Counter((m["file"], m["location"]["start"]["line"], m["location"]["end"]["line"])
                            for m in mutants if m["status"] == "NoCoverage")
        weighted = _weight_measured(report, plan, {"weight": len(mutants)})
        setup = mutation.get("mutation_setup_seconds")
        execution = mutation.get("mutation_execution_seconds")
        elapsed = report["meta"].get("seconds")
        whole_seconds = elapsed if type(elapsed) in (float, int) and 0 < elapsed <= sys.float_info.max else None
        overhead = None
        if (type(setup) in (int, float) and math.isfinite(setup) and setup >= 0
                and type(execution) in (int, float) and math.isfinite(execution) and execution > 0):
            seconds, overhead = execution, setup
        else:
            seconds = report["meta"].get("mutation_test_seconds") or elapsed
        timing = None
        if any(stage.get("cause") == "mutation_budget_exceeded" for stage in report["stages"]):
            rate = mutation.get("seconds_per_mutant_estimate")
            if type(rate) in (float, int) and 0 < rate <= sys.float_info.max:
                pending = sum(m["status"] == "Pending" for m in mutants)
                projected = mutation.get("budget_mutants")
                # Older reports retained the pending plan but omitted the reporter's test-filtered count.
                size = projected if type(projected) is int and 0 < projected <= pending else pending
                # The planner multiplies rates by the full census, which can include NoCoverage mutants.
                timing = LineTiming(rate * (size / len(mutants)), 1, size, None, len(mutants), rate) if size else None
                remaining = mutation.get("budget_remaining_seconds")
                timeout = plan.get("timeout_seconds")
                if type(remaining) in (float, int) and type(timeout) is int and 0 <= remaining < timeout:
                    overhead = timeout - remaining
        elif weighted and type(seconds) in (float, int) and 0 < seconds <= sys.float_info.max:
            if overhead is not None and weighted == len(mutants):
                # The generic estimator counts a finished census as work. Separate phase
                # execution time measures the tests, so keep that denominator as well.
                weighted -= uncovered.total()
            rate = seconds / weighted if weighted else 0
            if 0 < rate <= sys.float_info.max:
                # Pending mutants may still run tests. Only explicit NoCoverage
                # outcomes establish that a location contributes no execution time.
                candidates = (max(weighted, len(mutants) - uncovered.total())
                              if weighted < len(mutants) else len(mutants))
                density = candidates / len(mutants)
                fraction = weighted / candidates
                timing = LineTiming(rate * density, fraction, weighted, whole_seconds,
                                    len(mutants), density=density, complete_rate=rate if fraction == 1 else None)
        return targets, counts, uncovered, checksums, timing, overhead, selection.get("split_coverage")
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, RecursionError):
        return None


def duration(seconds):
    if not math.isfinite(seconds):
        return "more than the representable range"
    minutes = max(1, int(round(seconds / 60)))
    return "%dh %02dm" % divmod(minutes, 60) if minutes >= 60 else "%dm" % minutes


def mutation_budget(timeout_seconds, overhead):
    """Keep the partition calculation finite when past setup alone used up the new timeout."""
    return max(1, timeout_seconds - overhead)


def setup_leaves_no_room_for_one_mutant(timeout_seconds, overhead, rate):
    """True when measured setup leaves less time than the estimated cost of one mutant."""
    return overhead > 0 and rate is not None and timeout_seconds - overhead < rate


def auto_part_limit(max_parts, timeout_seconds, overhead):
    """Keep the default part cap when more time would be spent setting up than testing."""
    return min(max_parts, AUTO_MAX_PARTS) if overhead > timeout_seconds - overhead else max_parts


def parts_for(units, rate, timeout_seconds, covers=None, *, max_parts=AUTO_MAX_PARTS, overhead=0):
    """(number of parts, explanation) for `--split auto`. The count is from the units' own weights, the work the parts
    run apart (what two units share runs in each part that has one of them); the figures said are those of the parts
    it plans (group.partition), each weighing what it runs (weight_of), and the warning says when the largest of them
    is estimated over the timeout."""
    from .group import partition
    total = sum(weight for _, weight in units)
    most = min(len(units), auto_part_limit(max_parts, timeout_seconds, overhead))
    if rate is None:
        count = min(len(units), AUTO_PARTS_WITHOUT_ESTIMATE)
        return count, ("no earlier finished run or usable partial progress of this kind to estimate from; %d part(s)"
                       % count)
    need = rate * total / (mutation_budget(timeout_seconds, overhead) * AUTO_FILL)
    count = max(1, math.ceil(min(most, need)))
    weights = dict(units)
    groups = partition(units, count) if count > 1 else [[unit for unit, _ in units]]
    parts = [rate * weight_of([(unit, weights[unit]) for unit in part], covers) for part in groups]
    text = "estimated %s in total" % duration(sum(parts))
    if count > 1:
        text += ", the largest part about %s" % duration(max(parts))
    if overhead:
        text += ", with about %s of setup per run" % duration(overhead)
    if max(parts) + overhead > timeout_seconds:
        text += "; even %d part(s) do not fit into timeout_seconds=%d" % (count, timeout_seconds)
    return count, text


def warnings(works, rate, runs, profile, labels, overhead=0):
    """Lines that say which run is estimated beyond timeout_seconds. `labels`: how each run is named."""
    if rate is None:
        return []
    lines = []
    ceiling = profile.limits["max_timeout_seconds"]
    for work, label in zip(works, labels):
        if not work or not work.get("weight"):
            continue
        seconds = rate * work["weight"] + overhead
        if seconds <= profile.timeout_seconds:
            continue
        advice = ("narrow the targets" if label == "the run" else "raise the number of parts (--split auto picks it)")
        if overhead:
            evidence = "from %d run(s) of this kind, including setup" % runs
        elif work.get("basis") == "mutants":
            evidence = "from %d run(s) of this kind" % runs
        else:
            evidence = "the slowest of the last %d run(s) of this kind" % runs
        lines.append("warning: %s is estimated at %s (%s), over "
                     "timeout_seconds=%d (limit %d): it will not finish in time; %s, or raise --timeout"
                     % (label, duration(seconds), evidence, profile.timeout_seconds, ceiling, advice))
    return lines

