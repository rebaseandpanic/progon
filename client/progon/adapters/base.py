"""The adapter contract.

An adapter knows one stack or one mutation tool. The core gives it the
resolved profile and the caller's narrowing arguments; the adapter returns
POSIX shell for the runner, an optional awk progress filter, and a parser that
turns the exported reports into the normalized model (progon.model).

The core never looks inside a stack's reports, and an adapter never talks to
a VM. See docs/adapters.md.
"""

import posixpath
import shlex
from importlib import resources
from pathlib import Path

from ..errors import UsageError


# What the runner's background loops say on stderr: `progon/loop-<name>.log`, one file per loop (loop_output), never
# the runner's own output, which a loop's `sleep` would hold open after the runner ended. A loop calls progon_loop_bound
# with its file at each turn: over LOOP_LOG_MAX bytes its stderr goes nowhere from then on.
LOOP_LOG_MAX = 65536
LOOP_LINES = [
    "progon_loop_bound() {",
    '  [ ! -s "$1" ] || { [ "$(wc -c < "$1")" -le %d ]; } 2>/dev/null || exec 2>/dev/null' % LOOP_LOG_MAX,
    "}",
]


def loop_log(name):
    """The file of the background loop `name`'s errors, as the script writes it."""
    return '"$P/loop-%s.log"' % name


def loop_output(name):
    """The redirections of the background loop `name`."""
    return "> /dev/null 2>> %s" % loop_log(name)


def resource_text(name):
    """A file shipped next to the adapters (awk filters, helper scripts), from a checkout or from the pyz."""
    return resources.files(__package__).joinpath(name).read_text(encoding="utf-8")

def wrapper_option(value, fail, key):
    """`wrapper`: the command that launches the tool; progon passes the original tool argv after `--`."""
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        fail(key, "must be a non-empty command, e.g. [\"sh\", \"scripts/guard.sh\"]")
    return list(value)


# The `finalize` stage of a fenced wrapper run: the wrapper itself closes the broker's end-of-run fence, drains,
# waits and attests (`progon-quiesce close`, `wait`, `verified`); progon checks the broker's own record of it.
# Exit codes of the wrapper: 70 the guard stopped the tool, 71 the project's final verification failed.
# Seconds `progon-quiesce status` may take to answer in the finalize stage.
FENCE_STATUS_SECONDS = 120
FENCE_FINALIZE = (
    "stage_begin finalize",
    'fin_log="$P/finalize.log"; : > "$fin_log"',
    'case "$test_exit" in',
    '  70) echo "the wrapper reported a fatal guard (exit 70): the tool was stopped; its raw reports are kept" >> "$fin_log"; stage_fail 70 ;;',
    '  71) echo "the wrapper reported that the final verification failed (exit 71)" >> "$fin_log"; stage_fail 71 ;;',
    "esac",
    # Bounded and waited for in the background (script.py, progon_bounded), read from a file: a stop acts while the
    # broker answers, and a broker that does not answer fails the stage.
    'progon_bounded "$(( $(date +%%s) + %d ))" progon-quiesce status > "$W/fence-status" 2>> "$fin_log" || { echo "progon-quiesce status failed or did not answer within %d s" >> "$fin_log"; stage_fail 1; }' % (FENCE_STATUS_SECONDS, FENCE_STATUS_SECONDS),
    'fence_status=$(cat "$W/fence-status")',
    "for fence_key in closed_at waited_ok_at verified_at; do",
    '  case "$fence_status" in',
    '    *\\"$fence_key\\":\\ \\"*) ;;',
    '    *) echo "the wrapper did not complete the end-of-run fence: $fence_key is missing" >> "$fin_log"; stage_fail 1 ;;',
    "  esac",
    "done",
    'case "$fence_status" in',
    '  *\\"uncertain\\":\\ null*) ;;',
    '  *) echo "the end-of-run fence is uncertain: an effect of a request cannot be classified" >> "$fin_log"; stage_fail 1 ;;',
    "esac",
    "stage_ok",
)

# The live-progress files every progress filter writes, relative to /work/results.
COUNTS_FILE = "progon/counts.tsv"
FAILURES_FILE = "progon/failures.tsv"
# Optional: how many tests the tool said it will run (a number, rewritten as the count grows), for `done/total`.
TOTAL_FILE = "progon/total.tsv"
MUTANTS_FILE = "progon/mutants.tsv"
# Survivors known while a mutation run is going: `file<TAB>line<TAB>mutator<TAB>replacement`, appended.
SURVIVORS_FILE = "progon/survivors.tsv"


# `drop_unmeasured_state` answers: the entry may be kept, or it must not be.
STATE_OK = "ok"
STATE_FAILED = "failed"
# The runner's decision on a mutation tool's channel of results written on the way, in the report directory: one line,
# `enabled` or `disabled: <reason>` (docs/adapters.md, "Partial results").
CHANNEL_FILE = "progon-channel.txt"
ENABLED = "enabled"
DISABLED = "disabled"


def channel_decision(report_dir):
    """The channel decision the test fragment wrote: (ENABLED, None), (DISABLED, reason), or (None, None) when there
    is none (the fragment did not get so far, or the adapter has no channel)."""
    path = Path(report_dir) / CHANNEL_FILE
    try:
        line = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None, None
    if line == ENABLED:
        return ENABLED, None
    if line.startswith(DISABLED + ":"):
        return DISABLED, line[len(DISABLED) + 1:].strip() or None
    return None, None


class Export:
    """What reached the client of the files an adapter declared (`Adapter.export_paths`), given to a mutation
    adapter's `collect`. `sent`: the patterns went to a server that takes them; `root`: the local directory with the
    exported files at their paths under repo/, None when none came; `marker`: the server's export.json, None when the
    archive did not have it (the export was cut). Nothing is whole without the marker."""

    def __init__(self, sent=False, root=None, marker=None):
        self.sent = sent
        self.root = root
        self.marker = marker

    def own(self, path):
        """Whether repo/`path` is the adapter's: one of its declared patterns matches it. The same root also holds the
        project's files a profile declares (`files`), which the adapter never reads."""
        from ..files import matches
        declared = (self.marker or {}).get("declared")
        if not isinstance(declared, list):
            return True  # a marker that names no patterns: nothing to tell them apart by (restrict() always names them)
        return any(matches(p, "repo/" + path) for p in declared if isinstance(p, str))

    def listed(self, directory, pattern):
        """The adapter's own exported files below repo/`directory` whose names match `pattern` (Path.rglob), as Paths
        under the export's root (its local copy of repo/), sorted; [] without the marker."""
        if not self.sent or self.marker is None or self.root is None:
            return []
        root = Path(self.root)
        base = root / directory if directory else root
        if not base.is_dir():
            return []
        return [p for p in sorted(base.rglob(pattern)) if p.is_file() and self.own(p.relative_to(root).as_posix())]

    def _paths(self, key):
        entries = (self.marker or {}).get(key) or []
        return {e["path"] if isinstance(e, dict) else e for e in entries}

    def file(self, path):
        """The local copy of repo/`path` when it arrived whole; None when it was not exported, skipped, or changed
        while the server read it."""
        if not self.sent or self.marker is None or self.root is None or not self.own(path):
            return None
        if "repo/" + path in self._paths("changed") | self._paths("skipped"):
            return None
        local = Path(self.root) / path
        return local if local.is_file() else None

    def not_whole(self):
        """The paths (`repo/...`, `results/...`) the marker names as skipped or changed while read."""
        return self._paths("skipped") | self._paths("changed")

    def result_changed(self, path):
        """Whether results/`path` changed while the server read it (known only with the marker)."""
        return "results/" + path in self._paths("changed")

    def incomplete_reason(self):
        """One line on why the declared files did not all arrive whole, or None."""
        if not self.sent:
            return "the server does not take declared exports"
        if self.marker is None:
            return "the export was cut (no export.json)"
        if self.marker.get("failed"):
            return "the export failed: %s" % self.marker["failed"]
        if self.marker.get("limit_hit"):
            return "the export reached its %s limit" % self.marker["limit_hit"]
        skipped = self.marker.get("skipped_total") or len(self.marker.get("skipped") or [])
        if skipped:
            return "%d declared file(s) skipped" % skipped
        changed = [p for p in self._paths("changed") if p.startswith("repo/")]
        if changed:
            return "%d declared file(s) changed while they were read" % len(changed)
        return None


def changed_inputs(export, report_dir, names):
    """Of the files `names` (relative to `report_dir`, `../progon/...` for the runner's), those the server read while
    they changed: data read from them is not known to be whole. Each is named relative to the results directory."""
    if export is None:
        return []
    found = []
    for name in names:
        relative = posixpath.normpath("%s/%s" % (Path(report_dir).name, name))
        if export.result_changed(relative):
            found.append(relative)
    return found


class TestContext:
    """What the runner script provides to an adapter's test fragment.

    All paths are container paths. The fragment runs in `workdir` (inside `repo_dir`, the snapshot), must write
    the native exit code of the test command to `exit_file`, and writes its
    reports under `report_dir`. `state_dir` holds the adapter's state files
    from the last run, when there are any, and the tool updates them there; it
    is None when this run keeps no state (see `Adapter.state_files`).
    """

    def __init__(self, workdir, report_dir, exit_file, scratch_dir, results_dir, cpu, *, repo_dir, state_dir=None):
        self.workdir = workdir
        self.repo_dir = repo_dir
        self.report_dir = report_dir
        self.exit_file = exit_file
        self.scratch_dir = scratch_dir
        self.results_dir = results_dir
        self.cpu = cpu
        self.state_dir = state_dir


class Adapter:
    name = None
    kind = "test"  # or "mutation"
    # The file under the report directory that receives the test command's console output, if the
    # adapter keeps one: its last line is the test stage's activity (e.g. a build before tests run).
    console_file = None
    baseline_diagnostic_log = None  # the optional diagnostic's log, relative to its report directory
    # The stage runs the go command (module downloads): with netrc = true the runner also sets GONOSUMDB.
    go_modules = False

    def fence_wrapper(self, profile):
        """Whether the run's tool is launched by a project wrapper under the end-of-run fence (needs the broker)."""
        return False

    def finalize_fragment(self, profile):
        """Shell lines of the `finalize` stage, run after the test stage; empty when the adapter has none."""
        return []

    def baseline_diagnostic_fragment(self, profile, selection, ctx):
        """Shell lines after the test stage has recorded its exit, and after the comparison if requested.

        Only a confirmed tool baseline failure may invoke `progon_baseline_diagnostic LOG STATUS CMD...`.
        The runner bounds this command by the remaining run time and watches its log. Default: no diagnostic.
        """
        return []

    def validate_options(self, options, fail):
        """Check `[kind.X.options]`; call fail(key, message) on an error. Returns the normalized options."""
        if options:
            fail(sorted(options)[0], "unknown option")
        return {}

    def validate_selection(self, selection, fail):
        """Check `[kind.X.selection]`. Returns the normalized selection."""
        if selection:
            fail(sorted(selection)[0], "unknown key")
        return {}

    def parse_narrowing(self, args, profile):
        """Turn the caller's narrowing arguments into a selection; raise UsageError if not allowed."""
        if args:
            raise UsageError("adapter %s takes no narrowing arguments" % self.name)
        return {}

    def describe_selection(self, selection):
        return ""

    # Prefixes of log lines that say nothing of a failure (a runtime's own notes): left out of a failed stage's tail in
    # the summary, kept in the log.
    tail_noise = ()

    def quiet_phase(self, activity, current=None):
        """A phase in which the tool works and logs nothing, e.g. `Stryker.NET's per-test coverage capture of 4736
        tests`, or None: from the run's activity line (`<stage>: <the last line of its log>`, None when there is none)
        and `current`, the phase this returned for the read before (a line the tool writes inside the phase, such as a
        warning, keeps it; the line of its end, or a later stage, ends it). While a run is in one, `progon status` and
        the heartbeat name it where they would say `no progress`, a `stall_timeout_seconds` does not stop it, and a run
        its timeout stops in it says so in its summary (asked again with the runner's last activity line)."""
        return None

    def early_oom_phase(self, phase, activity, quiet):
        """The name of a recognized mutation startup phase before measuring mutants, else None."""
        return None

    def environment(self, profile, ctx):
        """Extra environment for every runner stage."""
        return {}

    def ipv6_options(self, profile, ctx):
        """{variable: words} appended to the variable (after the profile's own value) for every stage when the grant
        network has IPv6 egress (the server sets PROGON_NETWORK_IPV6=1, protocol §3): for tools that otherwise prefer
        IPv4 over the network's ULA source address."""
        return {}

    def preparation(self, profile, ctx):
        """Shell commands the adapter needs before the profile's own preparation."""
        return []

    def state_files(self, profile):
        """The entries that carry the tool's incremental state from one run to the next.

        Each is a plain file name, or a plain directory name ending in `/` for
        a tool that keeps a tree (`mutants.out/`). progon keeps them per
        (project, kind) and puts the last ones into `ctx.state_dir` before the
        test stage (a directory as `ctx.state_dir/<name>`, without the `/`);
        the fragment points the tool at them there, and the tool reads and
        rewrites them. An entry the tool does not write is simply not kept.
        Default: no state.
        """
        return []

    def prune_state(self, name, path):
        """Drop from the kept state entry `name`, restored at `path` in the snapshot, every result other than Killed
        and Timeout, so the tool tests those mutants again; returns how many were dropped. The file is the run's own
        copy. Default: nothing to drop."""
        return 0

    def resume_files(self, profile):
        """Native state entries that the adapter can safely recover from an interrupted run."""
        return []

    resume_across_parts = False

    def filter_resume(self, name, path, mutants):
        """Restrict the exported copy of a resume entry to the measured mutants supplied by the core."""
        return STATE_FAILED

    def export_paths(self, profile, selection, ctx):
        """Patterns of files under the run's repo/ the server adds to the results archive (`repo/...`, `*`, `?`, `**`;
        server/docs/protocol.md, "Declared exports"): what the tool writes on the way outside the report directory.
        Asked when the run is prepared (`ctx`: the test stage's TestContext); sent only to a server that takes them.
        Default: none."""
        return []

    def drop_unmeasured_state(self, name, path, mutants):
        """Before the state entry `name` (the local copy at `path`) is kept: drop from it every mutant this run did not
        measure (`mutants`: the run's normalized mutants; a Pending one, of any reason, is tested again by the next
        run). STATE_OK when the entry may be kept, STATE_FAILED when it must not be (the core keeps it out, as for an
        exception). Default, for an adapter that cannot drop anything: STATE_OK when no mutant is Pending, else
        STATE_FAILED, so an unmeasured result is never kept as measured; an adapter with state overrides it."""
        return STATE_FAILED if any(m.get("status") == "Pending" for m in mutants) else STATE_OK

    def memory_advice(self, options, report_dir=None):
        """One line of advice printed with the runner memory line when processes were killed for memory, or None.
        Decided at finalization: `options` are the profile's options, `report_dir` the results of the stage that saw
        the kills, or None when a baseline run's kills cannot be attributed or the stage has no results."""
        return None

    def snapshot_extras(self, profile, selection, src):
        """Files the adapter adds to the run's tooling directory (`/work/repo/.progon-run/<name>`): {name: bytes}.

        `src` is the local snapshot directory, already complete. It may note in `selection` what the test fragment needs
        (the selection is kept in the plan). Raise UsageError when a file cannot be made.
        """
        return {}

    def test_fragment(self, profile, selection, ctx):
        """POSIX shell that runs the selected tests."""
        raise NotImplementedError

    def stop_fragment(self, profile, selection, ctx):
        """Shell lines that put into `ctx.report_dir` what the test fragment would have copied there at its end (the
        project's reports the profile names), run when a stop (`docker stop`: a cancel, the run's timeout, a broker
        refusal that fails the run) ends the test stage: the fragment is gone, its shell functions and variables with
        it, so the lines are self-contained. They run in the workdir with a bound of their own (script.STOP_COLLECT_
        SECONDS) and must take nothing a run that has not begun its tests could leave there (reports of the snapshot).
        Empty when the fragment copies nothing: what the tool writes into `ctx.report_dir` itself stays as it is."""
        return []

    def tool_version(self, report_dir):
        """The version of the tool the run used, as the runner recorded it under `report_dir` (the local copy of the
        fragment's report_dir), or None when it is not known; the core puts it in `meta.tool` and the summary. Default:
        not known."""
        return None

    def progress_awk(self):
        """An awk program reading the test command's stdout, or None.

        It must copy every input line to stdout unchanged and keep the
        progress files up to date (see docs/adapters.md, "Live progress").
        """
        return None

    def collect(self, report_dir, options, selection, export=None):
        """Parse the exported reports in `report_dir` (the local copy of the fragment's report_dir).

        `options` and `selection` are the validated values from the plan; `export` (mutation adapters only) is the
        Export of the declared files. Only reads files: nothing runs after the runner died.
        Returns (tests, stages, mutation): CTRF test records, extra stage
        records, and a mutation result (model.new_mutation: completeness, source, M, R, pendingReason,
        bound_kernel_oom, unbound_signal; docs/adapters.md, "Partial results") or None. A mutation
        result may carry "notes": lines the summary prints under the mutation
        line, e.g. why the tool measured no mutant.
        """
        raise NotImplementedError


def quote(argv):
    return " ".join(shlex.quote(str(a)) for a in argv)


def split_flag(token):
    """`-run=X` → ("-run", "X"); `-run` → ("-run", None)."""
    if token.startswith("-") and "=" in token:
        name, value = token.split("=", 1)
        return name, value
    return token, None


def check_allowed(flag, allow, adapter):
    if flag not in allow:
        raise UsageError("%s: narrowing argument %s is not allowed by the profile (allowed: %s)"
                         % (adapter, flag, ", ".join(allow) or "none"))
