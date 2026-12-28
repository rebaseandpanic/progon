"""`progon help [topic]`: the user documentation, from a checkout or from the pyz.

docs/ in the checkout is the only copy: scripts/build-pyz.sh puts the topic files
into the pyz as `progon/docs/`, and a checkout reads them from `docs/` next to the
package directory.
"""

from importlib import resources
from pathlib import Path

from .config import KEEP_DAYS, KEEP_RESULTS_DAYS
from .errors import UsageError
from .retention import KEEP_NEWEST

# topic: (file under docs/, one line)
TOPICS = {
    "start": ("agent-runbook.md", "install the client, configure the VMs, first profile and run; a snippet for AGENTS.md"),
    "setup": ("project-setup.md", "set up a project: what goes into .progon/, templates per stack, what progon does"),
    "profiles": ("profiles.md", "write a project profile (<project>.toml): minimal Go, .NET, Python, JS examples, then the reference"),
    "configuration": ("configuration.md", "VM settings, config file, environment, where state is kept"),
    "adapters": ("adapters.md", "writing a stack or mutation-tool adapter"),
}

FILES = tuple(name for name, _ in TOPICS.values())

# command: its help, for `progon <command> --help` (or -h) and `progon help <command>`; the first line is its synopsis.
# `<run>` is a run id, a unique prefix of one, or `last`; `<group>` the id of a split run. An id never starts with "-".
COMMAND_HELP = {
    "--group": r"""progon --group [--background] [--quota-wait S] --part PROJECT KIND [options] [narrowing...] --part ...

Run the named parts independently on the VM pool and print one summary. Each part is one run and takes the
usual run options and narrowing. `--part` starts a new part even after a part's `--`. Pass `\--part` as one
quoted argument to send a literal `--part` to a test tool after `--`.
  --background   return the group id for progon status, wait, show or cancel
  --quota-wait S wait per part. A part's own override wins, then its profile, then 900 seconds
Give --background before the first part. Splitting is disabled within each explicit part.
A part that fails leaves the others running. The worst verdict decides the group's exit code.
Use a part's run id for its full report or mutation results.""",
    "show": """\
progon show <run> [<test> | --failed | --infra | --skipped [<suite>] | --survived [<file>] [--new | --all] |
                   --accepted [<file>] [--all] | --timeouts [<file>] | --errors [<file>] | --build-log] [--json]
                   [-- <value>]
progon show <group> [--failed | --survived [<file>] [--new | --all] | --accepted [<file>] [--all] | --timeouts [<file>] |
                     --errors [<file>] | --infra | --build-log] [--json] [-- <value>]

Details of a run or of a group (--group or --split); without a view, its summary.
  <test>                 every test whose name contains it: status, assertion, stack, last output
  --failed               the failed tests and stages (while running: the failures so far)
  --infra                where it ran, cleanup, each failed stage with the end of its log, broker refusals
  --skipped [<suite>]    the skipped tests with their reasons
  --survived [<file>]    the surviving mutants (while running: those known so far); --new: not in the previous run.
                         A finished run or group: each with its handle for `progon accept`, accepted ones hidden
                         (--all: listed with their state), then the counters and how to accept one; until every part
                         is finished, nothing is hidden and one line says so. --new: the classes of every survivor,
                         then the accepted ones left out, a kill or timeout since marked in any class
  --accepted [<file>]    a finished run's registry entries: matched, ambiguous, stale (--all: also those not in
                         the run), each with its id, reason and the command that drops it; no other view with it
  --timeouts [<file>]    the mutants that timed out
  --errors [<file>]      the mutants the tool could not measure, with its error text
  --build-log            a kind with image_build: each image folder's build log as the run kept it, or why there is
                         none (nothing built: the key; no step begun; the log did not arrive: the code and its tail);
                         a group's per part; text only, not with --json
  --json                 the view (or the whole report) as JSON
A group's other views take a part's run id, as do the mutation views for --group. A test name or a filter that starts with "-" goes after `--`, where
nothing is read as a view: progon show <run> --skipped -- --slow, progon show <run> -- --failed""",
    "status": """\
progon status <run|group> [--json]

One look at a run or a group, without waiting: its state, the VM and grant, and the live progress line (stage,
tests or mutants done, failures so far); the summary once it has ended. To block until the end: progon wait.""",
    "wait": """\
progon wait <run|group>... | --all

Block until every run and group named has ended; print each summary as it ends, then exit with the worst exit
code (2 for a run whose supervisor progon cannot follow).
  <run|group>...   one or more run ids (or prefixes, or `last`) and group ids, in one command
  --all            every run and group of this machine still going

Several runs at once: start each with --background, then wait for all of them with ONE command:
  progon <project> <kind> --background        # prints `started <run> in the background`; repeat per run
  progon wait <run1> <run2> <run3>            # or a group id (--split), or --all
Do not write a polling loop (`pgrep`, `sleep` cycles): `progon wait` already waits, and a `pgrep -f` loop can
match itself and never end. An agent whose shell wakes it when a background command exits (Claude Code) runs
that one `progon wait <run1> <run2> ...` as its background command. Progress meanwhile: progon status <run>.""",
    "cancel": """\
progon cancel <run|group>

Stop a run, or every part of a group: progon stops the runner and releases the grant; the summary (progon wait)
names the stage it was in. A run whose supervisor progon cannot identify is not signalled: the line names the
pid to stop by hand (exit 2).""",
    "accept": """\
progon accept <run|group> <handle>... --reason TEXT
progon accept <run|group> --drop <handle|entry id>...

Accept surviving mutants of a finished mutation run that no test can or should kill: each is written to the
registry beside the run's profile (`accepted/<project>.json`). Commit the registry with the change.
  <run|group>      a finished run, a split run's group, or a part of one (its handles are the group's)
                   for --group, use the part run id and its own handles and registry
  <handle>...      mutants of the run (`progon help setup`, "Accepting survivors"); each must be a Survived mutant
                   with a full fingerprint that no other mutant of the run shares
  --reason TEXT    why the mutant is equivalent or not worth a test, for whoever reads the registry
  --drop <handle|entry id>...  drop those decisions: a handle names its mutant's entry, an entry id (r...) the
                   entry itself, the `id` in the registry; each entry once
Nothing is written when any argument is refused; each refused one is named with its code.""",
    "list": """\
progon list [--limit N]

The runs and groups of this machine, newest first (default 10): id, kind, verdict or state, seconds, VM.""",
    "clean": """\
progon clean [--dry-run] [--days N]

Remove old runs from this machine's run cache (<home>/runs, <home>/groups), as a run does by itself at most once an
hour: a run or group that ended more than keep_days ago (default %(days)d), but the %(newest)d newest of each project
and kind; the raw results (results/, server/, run.json, a src/ left behind) of one that ended more than keep_results_days ago (default
%(results)d). A run still going, or a group with a part still going, is never removed. One line: what was removed
and the space it took.
  --dry-run   only say what would be removed
  --days N    keep runs N days this time (1 or more; the %(newest)d newest of each project and kind stay), raw
              results at most N
The defaults are run.keep_days and run.keep_results_days: progon help configuration.""" % {
        "days": KEEP_DAYS, "results": KEEP_RESULTS_DAYS, "newest": KEEP_NEWEST},
    "stats": """\
progon stats [--full] [--json] [--since P]

What the pool of VMs did in a window: every VM asked at once, each within 15 s.
  --since P   the window's start: <N>h, <N>d or <N>w ago (N from 1), or YYYY-MM-DD (that day's start in UTC);
              default 7d
  (none)      at most 6 lines: runs and each VM's share, waits, verdict shares, yours (your base: run.owner or
              PROGON_OWNER, else user@host; your top projects and repositories) and the marks of VMs that gave
              no answer or a partial one
  --full      every VM's answer, capacity and peaks, the aggregates by project, repository, kind and base, a line
              per grant with its project and repository (the origin of a run's first source, without credentials)
  --json      the same as one JSON object (format 1); wins over --full
Exit codes: 0 with at least one VM's answer, 2 with none (the marks on stderr; --json still prints its object),
64 usage.""",
    "top": """\
progon top [--plain] [--json] [--watch [N]]

The pool now, for a person at a terminal: each VM's host load (CPU, memory, disk, runs), the runs holding it, the
runs waiting for quota, the CPU·h and quota wait of the last 8 UTC days, and the top projects of the last 7 days.
Every VM is asked at once; top changes nothing on them.
  (none)      one screen, coloured on a terminal (NO_COLOR turns the colour off)
  --plain     no colour and no escape sequence at all (also when stdout is not a terminal)
  --json      one JSON object (format 1) per screen: client/README.md "progon top"
  --watch [N] a new screen every N seconds (default 10, at least 5) until Ctrl-C; the week is asked again every
              5 minutes and on a new UTC day
Exit codes: 0 with at least one VM's answer, 2 with none (the reasons on stderr; with --json they are in its object
and stderr stays empty; --watch goes on), 64 usage.""",
    "check": """\
progon check <project> <kind> [options] [narrowing...]

Validate the profile's kind, the run options, the narrowing arguments and the mutation targets, without
contacting a VM (exit 0 valid, 64 with the file and key that are wrong). The options are those of a run:
progon --help. Arguments after `--` go to the test tool, --help among them.""",
    "update": """\
progon update

Update this client the way it is installed: a progon.pyz is replaced by the copy the VMs serve; an installed
package is upgraded by the tool that installed it (uv, pipx). From a checkout it names the git command instead.""",
    "version": """\
progon version

The client's version and build, its protocol, and how it is installed (pyz, package, checkout).""",
}

COMMANDS = """\
  progon <project> <kind> [options] [narrowing...]   run a kind of tests on the VMs (progon --help: options)
  progon --group --part PROJECT KIND ...            run several profiles and kinds with one group id
  progon check <project> <kind> [narrowing...]       validate the profile, no VM contact
  progon show <run> [<test> | --failed | --infra | --skipped | --survived [--all] | --accepted [--all]] [--json]
                                                     details of a run; --accepted: its accepted survivors' reasons
  progon status <run>    progon wait <run>... | --all    progon cancel <run>    progon list
  progon clean [--dry-run] [--days N]                remove old runs from this machine's run cache
  progon stats [--full] [--json] [--since P]         what the pool of VMs did in a window (default 7d)
  progon top [--plain] [--json] [--watch [N]]        the pool now: load, who holds it, who waits, the week
  progon update          progon version
  progon <command> --help, progon help <command>     one command's arguments (e.g. progon help wait)"""


def overview():
    width = max(len(topic) for topic in TOPICS)
    lines = ["Commands:", COMMANDS, "", "Topics (progon help <topic>):"]
    lines += ["  %-*s  %s" % (width, topic, line) for topic, (_, line) in TOPICS.items()]
    return "\n".join(lines)


def doc_file(name):
    """The documentation file `name`: shipped inside the package (pyz), else docs/ beside the package (checkout)."""
    package = resources.files("progon")
    shipped = package.joinpath("docs", name)
    if shipped.is_file():
        return shipped
    if isinstance(package, Path):
        return package.parent / "docs" / name
    return shipped


def topic_text(topic):
    if topic in COMMAND_HELP:
        return COMMAND_HELP[topic]
    if topic not in TOPICS:
        raise UsageError("unknown help topic %r; topics: %s; commands: %s"
                         % (topic, ", ".join(TOPICS), ", ".join(COMMAND_HELP)))
    return doc_file(TOPICS[topic][0]).read_text(encoding="utf-8")


def text(args):
    if not args or args == ["--help"] or args == ["-h"]:
        return overview()
    if len(args) > 1:
        raise UsageError("help takes at most one topic")
    return topic_text(args[0]).rstrip("\n")
