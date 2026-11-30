"""The adapter contract.

An adapter knows one stack or one mutation tool. The core gives it the
resolved profile and the caller's narrowing arguments; the adapter returns
POSIX shell for the runner, an optional awk progress filter, and a parser that
turns the exported reports into the normalized model (progon.model).

The core never looks inside a stack's reports, and an adapter never talks to
a VM. See docs/adapters.md.
"""

import shlex
from importlib import resources

from ..errors import UsageError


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
    # The stage runs the go command (module downloads): with netrc = true the runner also sets GONOSUMDB.
    go_modules = False

    def fence_wrapper(self, profile):
        """Whether the run's tool is launched by a project wrapper under the end-of-run fence (needs the broker)."""
        return False

    def finalize_fragment(self, profile):
        """Shell lines of the `finalize` stage, run after the test stage; empty when the adapter has none."""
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

    def environment(self, profile, ctx):
        """Extra environment for every runner stage."""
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

    def progress_awk(self):
        """An awk program reading the test command's stdout, or None.

        It must copy every input line to stdout unchanged and keep the
        progress files up to date (see docs/adapters.md, "Live progress").
        """
        return None

    def collect(self, report_dir, options, selection):
        """Parse the exported reports in `report_dir` (the local copy of the fragment's report_dir).

        `options` and `selection` are the validated values from the plan.
        Returns (tests, stages, mutation): CTRF test records, extra stage
        records, and a mutation result {"mutants": [...]} or None. A mutation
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
