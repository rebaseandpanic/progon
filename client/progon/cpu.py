"""The runner's CPU journal read back (docs/model.md, "Runner CPU"): how often the run hit its own CPU limit, and how
long tasks waited for a core, in its cgroup and on the whole VM.

The journal, `results/progon/cpu.tsv`, is the runner's (script.py): its first line `cgroup<TAB>v2` or
`cgroup<TAB>none`, then readings `<label...><TAB>epoch<TAB>usage_usec<TAB>nr_periods<TAB>nr_throttled<TAB>
throttled_usec<TAB>pressure<TAB>host_pressure` (`-` for a value the runner could not read), labels
`phase<TAB><stage><TAB>begin|end` and `final`. Only appended to, so a line is whole or absent; a line that is not one
of these is not read. The counters only grow: what a span did is the difference of its two readings.
"""

from pathlib import Path

from . import model

JOURNAL = "progon/cpu.tsv"
TEST_STAGE = "test"
# A PSI share needs a span this long: the readings carry whole seconds, so a shorter one is off by too much.
MIN_PRESSURE_SECONDS = 10
COUNTERS = 6  # usage_usec, nr_periods, nr_throttled, throttled_usec, pressure, host_pressure


def _counter(text):
    if text == "-":
        return None
    value = int(text)
    if value < 0:
        raise ValueError(text)
    return value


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
            epoch = int(epoch)
            counters = [_counter(value) for value in values]
        except ValueError:
            continue
        if counters[0] is None:
            continue
        if label == ["final"] or (len(label) == 3 and label[0] == "phase" and label[2] in ("begin", "end")):
            rows.append((label, epoch, counters))
    return rows


def _span(rows):
    """(scope, first, last): the test stage (its begin to its end, else to the last reading after it) when the runner
    began it, else the whole runner; None when there are not two readings to take a difference of."""
    begin = next((row for row in rows if row[0] == ["phase", TEST_STAGE, "begin"]), None)
    if begin is not None:
        after = rows[rows.index(begin) + 1:]
        end = next((row for row in after if row[0] == ["phase", TEST_STAGE, "end"]), None) or (after[-1] if after
                                                                                               else None)
        return ("test", begin, end) if end is not None else None
    return ("runner", rows[0], rows[-1]) if len(rows) > 1 else None


def _delta(first, last, index):
    a, b = first[2][index], last[2][index]
    return None if a is None or b is None or b < a else b - a


def _share(part, whole):
    return None if part is None or not whole else round(min(1.0, part / whole), 4)


def read(results):
    """meta.runner_cpu from the journal under `results`, or None when the run has none (a runner of an earlier progon,
    or one that never began its script)."""
    path = Path(results) / JOURNAL
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return None
    if not lines or lines[0] != "cgroup\tv2":
        return model.new_runner_cpu("none") if lines and lines[0] == "cgroup\tnone" else None
    span = _span(_readings(lines[1:]))
    if span is None:
        return model.new_runner_cpu("unavailable")
    scope, first, last = span
    seconds = max(0, last[1] - first[1])
    periods, throttled, throttled_usec = (_delta(first, last, index) for index in (1, 2, 3))
    wall_usec = seconds * 1_000_000 if seconds >= MIN_PRESSURE_SECONDS else None
    return model.new_runner_cpu(
        "measured", scope=scope, seconds=seconds, periods=periods, throttled=throttled,
        throttled_share=_share(throttled, periods),
        throttled_seconds=None if throttled_usec is None else round(throttled_usec / 1_000_000, 1),
        pressure=_share(_delta(first, last, 4), wall_usec), host_pressure=_share(_delta(first, last, 5), wall_usec))


def apply(report, results):
    """meta.runner_cpu, when the run has a journal."""
    runner_cpu = read(results)
    if runner_cpu is not None:
        report["meta"]["runner_cpu"] = runner_cpu
