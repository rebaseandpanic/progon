"""Live progress: periodic snapshots through the server's `live` and short progress lines.

The runner's progress filter keeps small files under /work/results/progon/
(counts, failures, phase; see adapters/base.py). Each poll reads only those.
A failure is printed on the first poll that sees it; counts are aggregated
into one line, printed when they change, at most once per interval.
"""

import re
import time

from . import diagnostics, memory
from .adapters.base import COUNTS_FILE, FAILURES_FILE, MUTANTS_FILE, SURVIVORS_FILE, TOTAL_FILE
from .server import EXIT_CREDENTIAL, EXIT_STATE, EXIT_USAGE, ServerError

PHASE_FILE = "progon/phase.txt"
ACTIVITY_FILE = "progon/activity.txt"
ACTIVITY_SIZE_FILE = "progon/activity.size"  # the size of the log activity.txt is taken from: it grows as output comes
STAGES_FILE = "progon/stages.tsv"
# The tail of each file a live read returns; the runner keeps these files small.
LIVE_MAX_BYTES = 4 * 1024 * 1024
SUFFIXES = ("", "-baseline")


def live_files(mutation=False):
    files = [memory.JOURNAL] if mutation else []
    files.extend([PHASE_FILE, ACTIVITY_FILE, ACTIVITY_SIZE_FILE, STAGES_FILE, MUTANTS_FILE, SURVIVORS_FILE])
    for suffix in SUFFIXES:
        files.append(COUNTS_FILE.replace(".tsv", suffix + ".tsv"))
        files.append(FAILURES_FILE.replace(".tsv", suffix + ".tsv"))
        files.append(TOTAL_FILE.replace(".tsv", suffix + ".tsv"))
    return files


def snapshot(grant, mutation=False):
    """One live read through the server's `live`. Returns ({relative path: text}, None) or (None, one-line reason)."""
    try:
        return grant.live(live_files(mutation), LIVE_MAX_BYTES), None
    except ServerError as exc:
        return None, exc.line()


def broker_snapshot(grant):
    """The broker diagnostics of the open grant: (digest, None, True), or (None, reason, still worth asking).

    `diagnostics` is read-only and reads only this grant. A refusal of the
    call itself (usage, credential, state) will not change during the run, so
    the third value is False and the caller stops asking. Other failures may pass.
    """
    try:
        data = grant.diagnostics()
    except ServerError as exc:
        return None, exc.line(), exc.exit_code not in (EXIT_USAGE, EXIT_CREDENTIAL, EXIT_STATE)
    return diagnostics.digest_data(data), None, True


def parse_counts(text):
    """counts.tsv → [(suite, passed, failed, skipped, finished)]; partial lines are skipped.

    The fifth column is 1 (finished), 0 (running) or `-` (the tool does not
    report when a suite finishes; finished is None).
    """
    rows = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 5:
            continue
        try:
            finished = True if parts[4] == "1" else False if parts[4] == "0" else None  # "-": not reported
            rows.append((parts[0], int(parts[1]), int(parts[2]), int(parts[3]), finished))
        except ValueError:
            continue
    return rows


def parse_stages(text):
    """stages.tsv → [(stage, status, epoch seconds or None)]; partial lines are skipped.

    A line is `stage<TAB>start|ok|fail|done|stopped|skipped<TAB>detail<TAB>epoch`; a read can cut the last line.
    """
    rows = []
    for line in (text or "").split("\n")[:-1]:  # only lines the runner finished writing
        parts = line.split("\t")
        if len(parts) != 4 or not parts[0]:
            continue
        rows.append((parts[0], parts[1], int(parts[3]) if parts[3].isdigit() else None))
    return rows


def parse_total(text):
    """total.tsv → the number of tests the tool said it will run, or None (absent, partial or not a number)."""
    lines = [line for line in (text or "").split("\n")[:-1] if line.strip()]  # only a line the filter finished
    return int(lines[-1]) if lines and lines[-1].strip().isdigit() else None


def parse_failures(text):
    rows = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1]:
            rows.append((parts[0], parts[1]))
    return rows


def parse_survivors(text):
    rows = []
    for line in (text or "").split("\n")[:-1]:  # only a row the filter finished (a write may stop half-way)
        parts = line.split("\t")
        if len(parts) == 4 and parts[0]:
            rows.append({"file": parts[0], "line": parts[1], "mutator": parts[2], "replacement": parts[3]})
    return rows


ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def activity_of(files):
    """The runner's one line on what the current stage is doing, or None.

    The line is a tool's last output line: colour codes go, and of a line redrawn with
    carriage returns (a spinner) only the last drawing stays.
    """
    text = ANSI_RE.sub("", files.get(ACTIVITY_FILE) or "")
    lines = []
    for line in text.split("\n"):
        drawings = [piece.strip() for piece in line.split("\r") if piece.strip()]
        if drawings:
            lines.append(drawings[-1])
    return lines[-1] if lines else None


def live_state(files, now_text):
    """What `progon show` and `progon status` can tell about a run that is still going."""
    state = {"updated": now_text, "phase": ((files.get(PHASE_FILE) or "").strip().splitlines() or [None])[-1],
             "activity": activity_of(files),
             "failures": [{"suite": s, "test": t} for s, t in parse_failures(files.get(FAILURES_FILE))],
             "survivors": parse_survivors(files.get(SURVIVORS_FILE))}
    rows = parse_counts(files.get(COUNTS_FILE))
    # A known total with no test finished yet is `0/N` already (a first test that takes long).
    total = parse_total(files.get(TOTAL_FILE))
    if rows or total is not None:
        state["tests"] = {"done": sum(r[1] + r[2] + r[3] for r in rows), "failed": sum(r[2] for r in rows),
                          "skipped": sum(r[3] for r in rows)}
        if total is not None:
            state["tests"]["total"] = total
    mutants = parse_mutants(files.get(MUTANTS_FILE))
    if mutants:
        state["mutants"] = {"done": mutants[0], "total": mutants[1], "survived": mutants[2]}
    return state


class RateEstimator:
    """Remaining time of a counter, from its average rate since the first observation that moved.

    Mutation tools test mutants at an uneven pace, so this is an estimate: it
    is shown only after the counter has moved, and it is the average rate since
    then, not the last interval's.
    """

    def __init__(self):
        self.first = None

    def remaining_seconds(self, done, total, now):
        if total is None or done >= total:
            return None
        if self.first is None:
            self.first = (now, done)
            return None
        start, start_done = self.first
        if done <= start_done or now <= start:
            return None
        rate = (done - start_done) / (now - start)
        return (total - done) / rate


def format_remaining(seconds):
    if seconds is None:
        return None
    if seconds < 90:
        return "~%ds left" % max(1, round(seconds))
    if seconds < 5400:
        return "~%dm left" % round(seconds / 60)
    return "~%.1fh left" % (seconds / 3600)


QUIET_SHOWN_SECONDS = 300  # a run quiet this long says so in `progon status` and in its heartbeat lines


class Quiet:
    """How long the run has made no progress: the time since the files of a live read last changed (a stage, the
    phase, the activity line or the size of its log, a counter, a failure, a mutant, a survivor), each adapter's
    progress as its runner writes it. Measured on the client's clock between live reads that came: a read that
    failed tells nothing, and is no progress either."""

    def __init__(self, now):
        self.signature = None
        self.changed = now
        self.seconds = 0

    def see(self, files, now):
        """The quiet seconds after the live read `files` ({path: text}) at `now`."""
        signature = tuple(sorted(files.items()))
        if signature != self.signature:
            self.signature = signature
            self.changed = now
        self.seconds = max(0, now - self.changed)
        return self.seconds


def _minutes_text(seconds):
    minutes = int(seconds // 60)
    return "%dh %02dm" % divmod(minutes, 60) if minutes >= 60 else "%dm" % minutes


def quiet_text(seconds, phase=None):
    """`no progress for 12m` (`1h 05m`), the minutes rounded down; in a phase the tool logs nothing in (the adapter's
    `quiet_phase`), `in <phase> for 12m, which logs no progress`."""
    if phase:
        return "in %s for %s, which logs no progress" % (phase, _minutes_text(seconds))
    return "no progress for %s" % _minutes_text(seconds)


def status_text(state):
    """`as of <time> UTC: stage <stage>; tests: ...; mutants: ...` from a live state, or "" without one."""
    if not state:
        return ""
    parts = ["stage %s" % (state.get("phase") or "starting")]
    if (state.get("idle_seconds") or 0) >= QUIET_SHOWN_SECONDS:
        parts.append(quiet_text(state["idle_seconds"], state.get("quiet_phase")))
    if state.get("activity"):
        parts.append(state["activity"])
    if state.get("tests"):
        tests = state["tests"]
        done = "%d/%d" % (tests["done"], tests["total"]) if tests.get("total") is not None else "%d" % tests["done"]
        parts.append("tests: %s done, %d failed, %d skipped" % (done, tests["failed"], tests["skipped"]))
    if state.get("mutants"):
        m = state["mutants"]
        parts.append("mutants: %s/%s" % (m["done"], m["total"] if m["total"] is not None else "?")
                     + (", %s survived" % m["survived"] if m["survived"] is not None else "")
                     + (", %s" % m["remaining"] if m.get("remaining") else ""))
    broker = diagnostics.live_line(state.get("broker"))
    if broker:
        parts.append(broker)
    return "as of %s UTC: %s" % (state.get("updated"), "; ".join(parts))


def parse_mutants(text):
    """mutants.tsv: one line `done<TAB>total<TAB>survived`; an empty total or survived is unknown (None)."""
    for line in reversed((text or "").splitlines()):
        parts = line.split("\t")
        if len(parts) == 3:
            try:
                return (int(parts[0]), int(parts[1]) if parts[1] else None,
                        int(parts[2]) if parts[2] else None)
            except ValueError:
                continue
    return None


class ProgressPrinter:
    """Turns snapshots into few lines.

    - `stage: <name>` when the runner's stage changes, and `stage <name>: ok in N s` when it ends ok
      (from stages.tsv, so a stage shorter than a poll is named too);
    - `FAIL <suite> <test>` once per failed test, on the first poll that sees it;
    - one aggregate line per interval while counts change:
      `tests: 120 done, 2 failed, 5 skipped; suites: 3 finished, 4 running`
      (suites are counted as they start; the total is not known in advance);
    - `<suite> finished: ...` once for a suite that finished with failures;
    - `mutation: 120/800 mutants, 9 survived` for mutation runs;
    - `broker refused N request(s) so far: ...` when that count grows (`broker_update`).
    """

    def __init__(self, emit, interval):
        self.emit = emit
        self.interval = interval
        self.phase = None
        self.seen_failures = set()
        self.reported_suites = set()
        self.last_totals = {}
        self.last_totals_print = {}
        self.last_mutants = None
        self.last_mutants_print = -1e9
        self.mutant_rate = RateEstimator()
        self.remaining = None
        self.heartbeat_at = time.monotonic()
        self.activity = None
        self.quiet = 0  # seconds without progress (Quiet), shown in the heartbeat from QUIET_SHOWN_SECONDS
        self.quiet_phase = None  # the adapter's quiet_phase of the last live read: named in place of no progress
        self.broker = None
        self.stage_rows = 0
        self.stage_started = {}

    def broker_update(self, info, now=None):
        """A line when the count of reported broker refusals grows; routine ones are not counted."""
        now = time.monotonic() if now is None else now
        if not info:
            return False
        before = (self.broker or {}).get("refused", 0)
        self.broker = info
        if info["refused"] <= before:
            return False
        self.emit(diagnostics.live_line(info))
        self.heartbeat_at = now
        return True

    def update(self, files, now=None):
        now = time.monotonic() if now is None else now
        printed = False
        # stages.tsv has every stage, also one that began and ended between two reads.
        rows = parse_stages(files.get(STAGES_FILE))
        for name, status, stamp in rows[self.stage_rows:]:
            if status == "start":
                self.stage_started[name] = stamp
                if name != self.phase:
                    self.phase = name
                    self.emit("stage: %s" % name)
                    printed = True
            elif status == "ok" and self.stage_started.get(name) is not None and stamp is not None:
                self.emit("stage %s: ok in %d s" % (name, max(0, stamp - self.stage_started[name])))
                printed = True
        self.stage_rows = max(self.stage_rows, len(rows))
        phase = (files.get(PHASE_FILE) or "").strip().splitlines()
        phase = phase[-1] if phase else None
        if phase and phase != self.phase:
            self.phase = phase
            self.emit("stage: %s" % phase)
            printed = True
        if ACTIVITY_FILE in files:  # absent from a read taken while the runner stops: keep the last one
            self.activity = activity_of(files)
        for suffix in SUFFIXES:
            label = "baseline " if suffix else ""
            for suite, test in parse_failures(files.get(FAILURES_FILE.replace(".tsv", suffix + ".tsv"))):
                key = (suffix, suite, test)
                if key not in self.seen_failures:
                    self.seen_failures.add(key)
                    self.emit("%sFAIL %s %s" % (label, suite, test))
                    printed = True
            # A suite that finished without a test (a Go package without tests) is not a suite of the
            # summary either; leaving it out keeps the two counts the same.
            rows = [r for r in parse_counts(files.get(COUNTS_FILE.replace(".tsv", suffix + ".tsv")))
                    if r[1] + r[2] + r[3] or not r[4]]
            total = parse_total(files.get(TOTAL_FILE.replace(".tsv", suffix + ".tsv")))
            if not rows and total is None:
                continue
            for suite, passed, failed, skipped, finished in rows:
                if finished and failed and (suffix, suite) not in self.reported_suites:
                    self.reported_suites.add((suffix, suite))
                    self.emit("%s%s finished: %d passed, %d failed, %d skipped" % (label, suite, passed, failed, skipped))
                    printed = True
            done = sum(r[1] + r[2] + r[3] for r in rows)
            failed = sum(r[2] for r in rows)
            skipped = sum(r[3] for r in rows)
            finished = sum(1 for r in rows if r[4])
            totals = (done, failed, skipped, finished, len(rows), total)
            if totals != self.last_totals.get(suffix) and now - self.last_totals_print.get(suffix, -1e9) >= self.interval:
                self.last_totals[suffix] = totals
                self.last_totals_print[suffix] = now
                text = "%stests: %s done, %d failed" % (label, "%d/%d" % (done, total) if total is not None else done,
                                                       failed)
                if skipped:
                    text += ", %d skipped" % skipped
                if any(r[4] is None for r in rows):
                    text += "; %d suite(s)" % len(rows)
                else:
                    text += "; suites: %d finished, %d running" % (finished, len(rows) - finished)
                self.emit(text)
                printed = True
        mutants = parse_mutants(files.get(MUTANTS_FILE))
        if mutants:
            self.remaining = format_remaining(self.mutant_rate.remaining_seconds(mutants[0], mutants[1], now))
        if mutants and mutants != self.last_mutants and now - self.last_mutants_print >= self.interval:
            done, total, survived = mutants
            text = "mutation: %d/%s mutants" % (done, total if total is not None else "?")
            if survived is not None:
                text += ", %d survived" % survived
            if self.remaining:
                text += ", " + self.remaining
            self.emit(text)
            self.last_mutants = mutants
            self.last_mutants_print = now
            printed = True
        if printed:
            self.heartbeat_at = now
        return printed

    def heartbeat(self, elapsed, now=None):
        """A line at least every interval, so a quiet run is visibly alive."""
        now = time.monotonic() if now is None else now
        if now - self.heartbeat_at >= self.interval:
            self.heartbeat_at = now
            text = "running: %s, %ds" % (self.phase or "starting", elapsed)
            if self.quiet >= QUIET_SHOWN_SECONDS:
                text += ", " + quiet_text(self.quiet, self.quiet_phase)
            self.emit(text + ("; " + self.activity if self.activity else ""))
