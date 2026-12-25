"""The runner's memory journal read back (docs/model.md, "Runner memory"), and the kernel OOM kills during the
mutations that no evidence of the adapter explains (`unbound_oom`).

The journal, `results/progon/memory.tsv`, is the runner's (script.py): its first line `cgroup<TAB>v2` or
`cgroup<TAB>none`, then readings `<label...><TAB>epoch<TAB>peak<TAB>max<TAB>oom_kill<TAB>oom`, labels `periodic`,
`phase<TAB><stage><TAB>begin|end`, `tool<TAB><phase><TAB>begin|end` (a mutation tool's process of that phase
starting and ended) and `final`, the runner's last line, written once every other process of it was
stopped. Only appended to, so a line is whole or absent; a line that is not one of these is not read.
"""

from pathlib import Path

from . import model

JOURNAL = "progon/memory.tsv"
TEST_STAGE = "test"


def _readings(lines):
    """[(label fields, peak, max, oom_kill)] of the well-formed reading lines."""
    rows = []
    for line in lines:
        fields = line.split("\t")
        if len(fields) < 6:
            continue
        label, (_, peak, limit, kills, _) = fields[:-5], fields[-5:]
        try:
            peak, kills = int(peak), int(kills)
            limit = limit if limit == "max" else int(limit)
        except ValueError:
            continue
        if label == ["periodic"] or label == ["final"] or (len(label) == 3 and label[0] == "phase"
                                                         and label[2] in ("begin", "end")) \
                or (len(label) == 3 and label[0] == "tool" and label[2] in ("begin", "end")):
            rows.append((label, peak, limit, kills))
    return rows


def live_kill(text, stage, seen):
    """The latest kill counter and, for a new kill during the currently open stage, its memory limit."""
    lines = (text or "").split("\n")[:-1]  # the live tail can end in a partial write
    if not lines or lines[0] != "cgroup\tv2":
        return seen, None
    rows = _readings(lines[1:])
    if not rows:
        return seen, None
    active, begin = None, 0
    for label, _, _, kills in rows:
        if label[0] == "phase":
            if label[2] == "begin":
                active, begin = label[1], kills
            elif active == label[1]:
                active = None
    label, _, limit, kills = rows[-1]
    fresh = stage is not None and active == stage and label != ["final"] and kills > max(seen, begin)
    return max(seen, kills), limit if fresh else None


def read(results):
    """meta.runner_memory from the journal under `results`, or None when the run has none (a runner of an earlier
    progon, or one that never began its script)."""
    path = Path(results) / JOURNAL
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return None
    if not lines or lines[0] != "cgroup\tv2":
        # `cgroup none`: nothing measured, and that is no error; anything else is no journal of this runner
        return model.new_runner_memory("none") if lines and lines[0] == "cgroup\tnone" else None
    rows = _readings(lines[1:])
    if not rows:
        return model.new_runner_memory("unavailable")
    begin = next((row for row in rows if row[0] == ["phase", TEST_STAGE, "begin"]), None)
    end = None
    if begin is not None:
        after = rows[rows.index(begin) + 1:]
        end = next((row for row in after if row[0] == ["phase", TEST_STAGE, "end"]), None) or (after or [begin])[-1]
    kills_test = end[3] - begin[3] if begin is not None else 0
    final = next((row for row in rows if row[0] == ["final"]), None)
    if final is not None:
        return model.new_runner_memory("final", peak=final[1], limit=final[2], oom_kills=final[3],
                                       oom_kills_test=kills_test)
    # the runner died before its final reading: the last one it wrote, no count of the processes killed
    last = rows[-1]
    return model.new_runner_memory("last_known", peak=last[1], limit=last[2], oom_kills_test=kills_test)


def kills_outside_tool(results, phase="main"):
    """How many OOM kills the runner's cgroup counted outside the test stage's mutation tool of `phase`: the `final`
    count less those between the stage's first `tool <phase> begin` and its last `tool <phase> end` reading. A kill
    before the tool started (a helper, another phase) or after it ended (collection), and one of the baseline's
    invocation, which writes its own readings after the test stage's end, is outside. None without the test stage's
    readings of the tool, or without the final one."""
    try:
        lines = (Path(results) / JOURNAL).read_text(errors="replace").splitlines()
    except OSError:
        return None
    if not lines or lines[0] != "cgroup\tv2":
        return None
    rows = _readings(lines[1:])
    labels = [row[0] for row in rows]
    final = next((row for row in rows if row[0] == ["final"]), None)
    if ["phase", TEST_STAGE, "begin"] not in labels or final is None:
        return None
    first = labels.index(["phase", TEST_STAGE, "begin"])
    last = next((i for i in range(first + 1, len(rows)) if labels[i] == ["phase", TEST_STAGE, "end"]), None)
    if last is None:
        return None
    stage = rows[first + 1:last]
    begins = [row for row in stage if row[0] == ["tool", phase, "begin"]]
    ends = [row for row in stage if row[0] == ["tool", phase, "end"]]
    if not begins or not ends or stage.index(ends[-1]) < stage.index(begins[0]):
        return None
    return final[3] - (ends[-1][3] - begins[0][3])


def oom_stage(results):
    """The stage of every observed kill, when the final reading accounts for them all in one stage."""
    try:
        lines = (Path(results) / JOURNAL).read_text(errors="replace").split("\n")[:-1]
    except OSError:
        return None
    if not lines or lines[0] != "cgroup\tv2":
        return None
    rows = _readings(lines[1:])
    active, previous, stages = None, 0, set()
    for label, _, _, kills in rows:
        if kills < previous:
            return None
        begin = label[0] == "phase" and label[2] == "begin"
        if kills > previous:
            stages.add(None if begin or label == ["final"] else active)
        previous = kills
        if label[0] == "phase":
            active = label[1] if begin else None
    return next(iter(stages)) if len(stages) == 1 and rows[-1][0] == ["final"] else None


def unbound_oom(runner_memory, mutation):
    """Whether the kernel killed for memory during the mutations more often than the adapter's bound evidence explains
    (`bound_kernel_oom`: one kill per attempt with evidence of a kernel OOM kill). Kills outside the test stage (the
    preparation) do not count."""
    kills = (runner_memory or {}).get("oom_kills_test") or 0
    return kills > int((mutation or {}).get("bound_kernel_oom") or 0)


def apply(report, results):
    """meta.runner_memory and meta.unbound_oom, after the adapter's collect and before the verdict and the kept state;
    the decision does not need a mutation part (a run that left test records only keeps no state after such kills
    either), and the mutation part, when there is one, carries it too."""
    runner_memory = read(results)
    if runner_memory is not None:
        report["meta"]["runner_memory"] = runner_memory
    mutation = report.get("mutation")
    unbound = unbound_oom(runner_memory, mutation)
    if unbound:
        report["meta"]["unbound_oom"] = True
    if mutation is not None:
        mutation["unbound_oom"] = unbound
