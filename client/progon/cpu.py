"""The runner's CPU journal read back (docs/model.md, "Runner CPU"): how often the run hit its own CPU limit, and how
long tasks waited for a core, in its cgroup and on the whole VM.

The journal, `results/progon/cpu.tsv`, is the runner's (script.py): its first line `cgroup<TAB>v2` or
`cgroup<TAB>none`, then readings `<label...><TAB>epoch<TAB>usage_usec<TAB>nr_periods<TAB>nr_throttled<TAB>
throttled_usec<TAB>pressure<TAB>host_pressure` (`-` for a value the runner could not read), labels
`phase<TAB><stage><TAB>begin|end` and `final`. Only appended to, so a line is whole or absent; a line that is not one
of these is not read. The counters only grow: what a span did is the difference of its two readings.

The journal is in the project's results, so the run's own code can write it: a journal larger than any runner writes,
or a value outside what the kernel counts, leaves the measurement unavailable and nothing else of the run changes.
"""

import re
from pathlib import Path

from . import model

JOURNAL = "progon/cpu.tsv"
TEST_STAGE = "test"
# The runner's stages (script.py) a span may be read over; a stage's name comes from the project's results, so no
# other name is taken.
STAGES = ("fixture", "since-repo", "since", "preparation", TEST_STAGE, "finalize", "baseline")
# A PSI share needs a span this long: the readings carry whole seconds, so a shorter one is off by too much.
MIN_PRESSURE_SECONDS = 10
# The summary names the run's own CPU limit only over a span of MIN_PRESSURE_SECONDS with this many CPU periods (100 ms
# each) in which it had work: a few periods held say nothing of the run.
MIN_DIAGNOSIS_PERIODS = 100
COUNTERS = 6  # usage_usec, nr_periods, nr_throttled, throttled_usec, pressure, host_pressure
# A runner writes a few lines per stage; a journal larger than this is not one it wrote.
MAX_JOURNAL_BYTES = 64 * 1024
# The kernel's counters are 64-bit; an epoch is seconds since 1970 for the next millennia.
MAX_COUNTER = 2 ** 64 - 1
MAX_EPOCH = 2 ** 40
NUMBER = re.compile(r"[0-9]{1,20}")


def _number(text, maximum):
    if not NUMBER.fullmatch(text):
        raise ValueError(text)
    value = int(text)
    if value > maximum:
        raise ValueError(text)
    return value


def _counter(text):
    return None if text == "-" else _number(text, MAX_COUNTER)


def _readings(lines):
    """[(label fields, epoch, counters)] of the well-formed reading lines; a counter the runner could not read is None,
    usage_usec never is."""
    rows = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) < COUNTERS + 2:
            continue
        label, epoch, values = fields[:-COUNTERS - 1], fields[-COUNTERS - 1], fields[-COUNTERS:]
        try:
            epoch = _number(epoch, MAX_EPOCH)
            counters = [_counter(value) for value in values]
        except ValueError:
            continue
        if counters[0] is None:
            continue
        if label == ["final"] or (len(label) == 3 and label[0] == "phase" and label[2] in ("begin", "end")):
            rows.append((label, epoch, counters))
    return rows


def _span(rows, stage):
    """(scope, first, last): the stage (its begin to its end, else to the last reading after it) when the runner
    began it, else the whole runner; None when there are not two readings to take a difference of."""
    begin = next((row for row in rows if row[0] == ["phase", stage, "begin"]), None) if stage in STAGES else None
    if begin is not None:
        after = rows[rows.index(begin) + 1:]
        end = next((row for row in after if row[0] == ["phase", stage, "end"]), None) or (after[-1] if after
                                                                                          else None)
        return (stage, begin, end) if end is not None else None
    return ("runner", rows[0], rows[-1]) if len(rows) > 1 else None


def _delta(first, last, index):
    a, b = first[2][index], last[2][index]
    return None if a is None or b is None or b < a else b - a


def _share(part, whole):
    return None if part is None or not whole else round(min(1.0, part / whole), 4)


def read(results, stage=TEST_STAGE):
    """meta.runner_cpu over `stage` from the journal under `results`, or None when the run has none (a runner of an
    earlier progon, or one that never began its script). A journal there that does not begin with the runner's
    header, an empty one included, is a damaged one: `unavailable`."""
    path = Path(results) / JOURNAL
    try:
        with path.open("rb") as journal:
            data = journal.read(MAX_JOURNAL_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_JOURNAL_BYTES:
        return model.new_runner_cpu("unavailable")
    lines = data.decode(errors="replace").splitlines()
    if lines and lines[0] == "cgroup\tnone":
        return model.new_runner_cpu("none")
    if not lines or lines[0] != "cgroup\tv2":
        return model.new_runner_cpu("unavailable")
    span = _span(_readings(lines[1:]), stage)
    if span is None:
        return model.new_runner_cpu("unavailable")
    scope, first, last = span
    seconds = max(0, last[1] - first[1])
    periods, throttled, throttled_usec = (_delta(first, last, index) for index in (1, 2, 3))
    wall_usec = seconds * 1_000_000 if seconds >= MIN_PRESSURE_SECONDS else None
    return model.new_runner_cpu(
        "measured", scope=scope, seconds=seconds, periods=periods, throttled=throttled,
        throttled_share=_share(throttled, periods),
        throttled_seconds=None if throttled_usec is None or not periods else round(throttled_usec / 1_000_000, 1),
        pressure=_share(_delta(first, last, 4), wall_usec), host_pressure=_share(_delta(first, last, 5), wall_usec))


def stage_of(report):
    """The stage the CPU is read over: the one that timed out, else the tests; None for a name not of the runner's
    stages (no stage is read: the whole runner)."""
    name = next((s["name"] for s in report["stages"] if s.get("timeout")), TEST_STAGE)
    return name if name in STAGES else None


def apply(report, results):
    """meta.runner_cpu, when the run has a journal: over the stage that timed out, else over the tests."""
    runner_cpu = read(results, stage_of(report))
    if runner_cpu is not None:
        report["meta"]["runner_cpu"] = runner_cpu
