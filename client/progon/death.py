"""Why a mutation run ended before its tool (docs/model.md, "Cause of death").

A closed list of causes and one rule to pick the main one; what else is known goes into `observations`. Only facts
count: the client's own stop (asked, and whether the server confirmed it), what the runner wrote when the stop reached
it (`progon/stop.txt`: when, and whether the tool's process had ended), the raw status of the tool's process
(`<exit file>.status`), and the exit codes. A second-resolution time never orders two events, and 128+N is no signal.
The verdict and the exit code stay as `summary.verdict` decides them.
"""

from pathlib import Path

from . import model

TIMEOUT = "timeout"
CANCELLED = "cancelled"
BROKER = "stopped by the broker"
MEMORY = "stopped after an OOM kill during mutation startup"
STOP_CAUSES = {"timeout": TIMEOUT, "stalled": TIMEOUT, "interrupted": CANCELLED, "broker_refused": BROKER,
               "mutation_oom": MEMORY}
MEMORY_OBSERVATION = "processes killed for memory"

STOP_FILE = "stop.txt"  # under results/progon: `<epoch>\t<running|exited|unknown>`, the runner's stop trap's first
EXIT_FILE = "test-exit"  # under results/progon: the tool's exit code; `.status`: its process's raw status per phase
STATUS_SUFFIX = ".status"
MAIN_PHASE = "main"


RUNNING = "running"
EXITED = "exited"
UNKNOWN = "unknown"


def read_stop(progon_dir):
    """(epoch, what the stop found of the tool's process: RUNNING, EXITED or UNKNOWN) from stop.txt, or None when the
    runner wrote none (the stop did not reach it)."""
    try:
        fields = (Path(progon_dir) / STOP_FILE).read_text(errors="replace").split()
    except OSError:
        return None
    if len(fields) != 2 or fields[1] not in (RUNNING, EXITED, UNKNOWN):
        return None
    return fields[0], fields[1]


def read_tool_status(progon_dir):
    """The raw status of the tool's process: (kind, value) of the last `main` line, else of the last line of an
    earlier phase that did not end with 0 (one that did says nothing of the tool's end); kind is
    `exit`, `signal` or `unknown`. None without a status file."""
    try:
        lines = (Path(progon_dir) / (EXIT_FILE + STATUS_SUFFIX)).read_text(errors="replace").splitlines()
    except OSError:
        return None
    rows = [line.split("\t") for line in lines]
    rows = [row for row in rows if len(row) >= 3 and row[1] in ("exit", "signal", "unknown")]
    main = [row for row in rows if row[0] == MAIN_PHASE]
    # without a `main` line, an earlier phase that ended with 0 (Cosmic Ray's baseline) says nothing of how the tool
    # ended: the main phase may have been running when the runner died
    rows = main or [row for row in rows if (row[1], row[2]) != ("exit", "0")]
    if not rows:
        return None
    row = rows[-1]
    return row[1], row[2]


def read_tool_exit(progon_dir):
    try:
        value = (Path(progon_dir) / EXIT_FILE).read_text(errors="replace").strip()
    except OSError:
        return None
    return value or None


def decide(run_state, stop_confirmed, stop, tool_status, tool_exit, container_exit, test_done, oom_seen,
           finished_at=None, open_stage=False):
    """meta.death, or None when the run did not end before its tool.

    `run_state`: how the client's wait ended (`timeout`, `stalled`, `interrupted`, `broker_refused`, `mutation_oom`,
    `exited`); `stop_confirmed`:
    the server answered the stop (False: the answer was lost or refused); `stop`: read_stop; `tool_status`:
    read_tool_status; `tool_exit`: read_tool_exit; `test_done`: the test stage ended (None: it never began); `oom_seen`:
    a kernel OOM kill was seen in the run (no victim proven); `open_stage`: the runner exited in a stage it had begun
    and not ended (it died there, before the test stage when that never began)."""
    requested = STOP_CAUSES.get(run_state)
    killed = tool_status is not None and tool_status[0] == "signal"
    if requested is None:
        if run_state != "exited":
            return None
        # A death: the runner died during the tests or before them, or the tool's process died of a signal (the
        # runner then went on and ended the stage, so test_done is no proof the tool finished)
        if not (test_done is False or killed or (test_done is None and open_stage)):
            return None
    observations = []
    tool_death = _tool_death(tool_status, tool_exit, container_exit)
    if requested is not None:
        # the stop came first only on evidence: the tests had ended, the stop found the tool's process alive, or it
        # found it ended with 0; `unknown` orders nothing
        stop_first = stop_confirmed and (
            test_done or (stop is not None and stop[1] == RUNNING)
            or (stop is not None and stop[1] == EXITED and tool_status == ("exit", "0")))
        if stop_first:
            cause = requested
        else:
            cause = tool_death
            observations.append("stop requested (%s)%s" % (requested, "" if stop_confirmed else ", its outcome unknown"))
    else:
        cause = tool_death
    if oom_seen:
        observations.append(MEMORY_OBSERVATION)
    return model.new_death(
        cause, observations,
        tool_exit=tool_exit if tool_exit is not None else model.UNKNOWN,
        tool_status="%s %s" % tool_status if tool_status and tool_status[0] != "unknown" else model.UNKNOWN,
        container_exit=container_exit if container_exit is not None else model.UNKNOWN,
        finished_at=finished_at or model.UNKNOWN)


UNRUN_REASONS = ("not reached", "result lost")


def ended_short(tool_status, tool_exit, container_exit, mutation, oom_seen, finished_at=None, initial_failed=False):
    """meta.death of a run whose test stage ended while its tool had not run its plan: the tool exited with a code
    other than 0 and mutants of the plan were not run (Pending as not reached or result lost, or unlisted). Its process
    died of no signal it reported (a launcher passes its child's end on as an exit code), so the cause is undetermined
    (SC-001). None otherwise: `decide` goes first (a signal, a stop, a runner that died); a code that is not a whole
    number is no evidence; and failed initial tests (`initial_failed`, the tool's own reason to stop before its
    mutants) are the tool's ordinary end, not an early one."""
    if initial_failed or not mutation:
        return None
    code = tool_status[1] if tool_status is not None and tool_status[0] == "exit" else tool_exit
    try:
        code = int(str(code).strip())
    except ValueError:
        return None
    if code == 0:
        return None
    unrun = int(mutation.get("unlisted") or 0) + sum(
        1 for m in mutation.get("mutants") or () if m.get("status") == "Pending"
        and m.get("pendingReason") in UNRUN_REASONS)
    if not unrun:
        return None
    return model.new_death(
        "undetermined (exit %s)" % code, [MEMORY_OBSERVATION] if oom_seen else [],
        tool_exit=tool_exit if tool_exit is not None else model.UNKNOWN,
        tool_status="%s %s" % tool_status if tool_status and tool_status[0] != "unknown" else model.UNKNOWN,
        container_exit=container_exit if container_exit is not None else model.UNKNOWN,
        finished_at=finished_at or model.UNKNOWN)


def _tool_death(tool_status, tool_exit, container_exit):
    """The cause by the tool's own end: a signal only from its process's wait status, never from 128+N."""
    if tool_status is not None and tool_status[0] == "signal":
        return "tool killed by signal %s" % tool_status[1]
    if tool_status is not None and tool_status[0] == "exit":
        return "undetermined (exit %s)" % tool_status[1]
    code = tool_exit if tool_exit is not None else container_exit
    return "undetermined (exit %s)" % (code if code is not None else model.UNKNOWN)
