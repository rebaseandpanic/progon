<p align="center">
  <img alt="progon" src="https://raw.githubusercontent.com/rebaseandpanic/progon/main/assets/logo/progon-logo-light.png" width="440">
</p>

# progon client

progon runs a project's tests on shared test VMs with one command and returns
low-noise, structured results, so that an AI agent (or a person) spends its
context on failures, not on raw logs.

```
progon <project> <kind> [options] [narrowing...]   # e.g. progon api integ -run TestSearch ./internal/search/
progon --group --part api unit --part app integration   # independent runs, one group id
progon <project> <kind> --background               # return at once with a run id
progon <project> <kind> --baseline-without fix.patch  # also run the selection with the patch reverted
progon <project> mutation                          # a mutation kind: the diff to the main branch
progon <project> mutation --since v1.2.0            # the diff since another base
progon <project> mutation --full [--baseline]       # everything; --baseline reuses earlier Killed/Timeout results
progon <project> mutation --split 4 <targets...>    # the targets in 4 runs, each its own request, as one group
progon <project> mutation --split auto              # the diff, in as many runs as the time limit needs
progon show <run> [<test> | --failed | --infra | --skipped [<suite>] | --survived [<file>] [--new | --all] |
                   --accepted [<file>] [--all] | --timeouts [<file>] | --errors [<file>] | --build-log] [--json]
                   [-- <value>]   # --build-log is text only, not with --json
progon show <group> [--failed | --survived [<file>] [--new | --all] | --accepted [<file>] [--all] |
                     --timeouts [<file>] | --errors [<file>] | --infra | --build-log] [--json] [-- <value>]   # a value that starts with -
progon status <run|group>     progon wait <run|group>... | --all     progon cancel <run|group>
progon accept <run|group> <handle>... --reason TEXT  # accept survivors no test can or should kill
progon accept <run|group> --drop <handle|entry id>... # drop those decisions
progon list [--limit N]                            # newest first: id, kind, verdict or recorded state, seconds, VM
progon clean [--dry-run] [--days N]                # remove old runs from this machine's run cache now
progon stats [--full] [--json] [--since P]         # what the pool of VMs did in a window (default 7d)
progon top [--plain] [--json] [--watch [N]]        # the pool now: load, who holds it, who waits, the week
progon check <project> <kind> [narrowing...]       # validate the profile, no VM contact
progon update                                      # a pyz: the VMs' copy; a package: its tool's upgrade
progon version
progon help [start | setup | profiles | configuration | adapters]  # this documentation, also from the pyz
progon <command> --help | -h, progon help <command>               # one command's arguments
```

For a finished run without a cached report, `progon list` shows the recorded state and exit code.
A damaged report also shows an `unreadable report` marker. Runs retired during cache inspection are skipped.
Readable reports with no recorded elapsed time show `?s`.

It talks to progon-server on the VMs over SSH (protocol 1): progon snapshots
the git working trees when the run starts, after its local checks and the client's update check, before it asks for
a grant (an edit made while the run waits for a grant is not in it; the summary's `source:` line names the commit
tested), generates the runner script, acquires a grant on the VM
with the most room, for a kind with `image_build` builds its image there from `.progon/images/<name>/` (or takes
the one the VM has), uploads the sources (to a VM whose source store is enabled, a manifest and then only the
contents its store lacks: one call when it holds all but the runner script and names `source_publish`, else two;
otherwise, and after any failure of that way, the archive with `upload`; the run's `state.json` records the way as `upload`), starts the runner, follows live
progress, downloads the results, parses the reports into one normalized model,
and always releases the grant. The core is project-agnostic: a project describes itself in a
declarative profile, and each test stack or mutation tool is an adapter:

| Kind | Adapters |
|---|---|
| tests | `go` (go test -json), `dotnet` (TRX; VSTest or Microsoft.Testing.Platform), `python` (unittest, pytest), `robot` (Robot Framework output.xml), `js` (vitest, jest), `php` (PHPUnit, Pest) |
| mutation | `gomutants`, `stryker-js`, `stryker-net`, `mutmut`, `cosmic-ray` (mutation-testing-elements model) |

## Install

An agent setting progon up for a project follows [docs/agent-runbook.md](docs/agent-runbook.md) (`progon help
start`): install, VM config, checks, the first profile and run, and a snippet for the
project's `AGENTS.md`.

Requirements: Python 3.11 or newer, `git`, `ssh` and `scp` on the machine that
starts runs. No third-party packages.

progon is the PyPI package `progon`:

```sh
uv tool install progon      # or: pipx install progon
progon version
```

The same client is one file, `progon.pyz`, which every VM serves at
`<vm.root>/dist/progon.pyz` (`vm.root` is the progon-server root, see
[docs/configuration.md](docs/configuration.md)), for a machine without uv and pipx:

```sh
scp 'tester@vm1.example:/srv/progon/dist/progon.pyz' ~/.local/bin/progon
chmod 755 ~/.local/bin/progon
```

`progon update` updates the client the way it is installed: a pyz is replaced by
the VMs' copy (from the first VM that answers), a package is upgraded by the tool
that installed it. A new run checks the VMs first: a pyz updates itself when a VM
serves a newer `progon.pyz` (`progon updated 0.6.8 -> 0.6.9`, then the same command
runs with the new client; with `PROGON_NO_AUTO_UPDATE=1` or a pyz it cannot replace
it prints `progon 0.6.9 is on the VMs (you have 0.6.8): progon update` and goes on);
a package prints `progon 0.6.9 is available: uv tool upgrade progon` and goes on, or
stops (exit 64) with that command when a VM refuses its protocol
([docs/configuration.md](docs/configuration.md#updating-progon), "Updating progon").
A progon still running from the replaced pyz (`progon wait`, a background run) goes on
with the build it started with.
`scripts/build-pyz.sh` builds `dist/progon.pyz` from a checkout (`python3 -m
zipapp`). A checkout also runs as is, through `bin/progon`; `progon update` then
refuses and a checkout is updated with git.

Then configure the VMs ([docs/configuration.md](docs/configuration.md)) and write a profile
([docs/profiles.md](docs/profiles.md), [examples/profiles/](examples/profiles/)). Without a checkout, `progon help
configuration` and `progon help profiles` print the same files.

## Output contract

A run, `status`, `list` and `wait` first settle the grants earlier runs on this machine could not release
(release debts, [docs/configuration.md](docs/configuration.md#where-state-is-kept)): one line on stderr per debt
released (`progon: released grant <id> on <vm>, left by run <run id> (released)`), found ended on the VM, still owed
or left for the next command, nothing when there is none; stdout (a `--json` document too) is the command's own.
A run command also says on stderr, once per command, each agent session variable it left out of the run owner
(`progon: <name> is left out of the run owner: <reason>`, never the value;
[docs/configuration.md](docs/configuration.md#the-run-owner)).

1. **Live progress** while a run executes, after at most one line about a newer
   progon on the VMs (`progon updated <old> -> <new>`, the `progon update` hint, or for a package
   `progon <new> is available: <upgrade command>`): short lines such as
   `stage: test`, `stage fixture: ok in 4 s` (every stage, also one shorter than
   a poll), `tests: 18 done, 0 failed; suites: 1 finished, 2 running`,
   `<suite> finished: 17 passed, 1 failed, 0 skipped` for a suite with failures, and a
   `FAIL <suite> <test>` line on the first poll after a test fails. As soon as the
   grant exists, `run <id>: on <vm>, grant <grant id>`. When nothing
   changes, `running: <stage>, <seconds>s; <what the stage is doing>` appears once
   per interval, e.g. `running: fixture, 85s; fixture pg: waiting for ready,
   65/75 s, last: <last line of the readiness command>` or `running:
   preparation, 38s; preparation: <last line of preparation.log>`.
2. **Summary** on completion: per-suite totals, a warning when tests were
   skipped, one `FAIL` line per failed test with its place, when the report has
   one, and first assertion line (`FAIL <suite> <test> at <file>:<line>: <first
   line>`, without `at <file>:<line>` when no place is known; the failed subtests
   of one test in one line, `FAIL <suite> <test>: N subtests failed, first: ...`),
   mutation score and survivors for mutation runs, the baseline verdict, and for
   an infrastructure failure: its stage, reason and log path, the last five lines
   of that log (equal lines once, with `×N`), the broker's refused requests
   (`broker refused 58 request(s): docker_api_error 409 ×57, broker_error 503 ×1`; the mapped-port relay's
   connections apart: `340 relay connection(s) in 3 relay_busy event(s)`),
   and `where: <vm>, grant <id>`. Under the first line, what was tested: `source: <commit>`, the commit (12 hex
   digits; `no commit` in a repository without one) of the source's repository when the run started, followed by
   ` + uncommitted changes` when the source had changes to paths it includes. An undeclared nested Git checkout
   is outside the snapshot and does not add this mark. Several sources are
   named by their `dest` (a JSON string, in ASCII, when it has a space, a comma, a quote, a backslash or a character
   that is not printable ASCII), each with its own mark, `source: . 0123456789ab + uncommitted changes, lib
   89abcdef0123`; a group's says it once when
   every part names the same commits with the same marks, else `part <N>: source: ...` per part. `show` and
   `status` of a run an earlier client finished add the line from its report. After it, one line per VM that the
   choice skipped because it did not answer before (`vm2 skipped: unreachable since
   10:12, next probe 10:27 UTC`) or that gave no reply to `acquire` (`vm1 did not
   answer acquire; ran on vm2 (the grant it made on vm1 is released)`); see
   [docs/configuration.md](docs/configuration.md#unreachable-vms), "Unreachable VMs". A green run's summary is at most about ten lines.
   A mutation run that ended before its tool (stopped, or its runner died) also has its cause of death in
   `report.json` (`meta.death`: `timeout`, `cancelled`, `stopped by the broker`, `tool killed by signal <N>`,
   `undetermined (exit <code>)`, with what went with it; [docs/model.md](docs/model.md)): the summary prints it, and
   for data that is not complete, `mutation: measured N of M ... data <completeness>` with
   `progon show <run> --survived` in place of the score line. When the kernel killed processes of the
   runner for memory, one line `runner memory: peak X of Y, N process(es) killed for memory` with the
   adapter's advice (a runner that died before its last reading: `last known peak X of Y`, no count;
   none at all: `memory measurement unavailable`, next to the cause of death); `show --infra` always has
   the runner's memory when it was measured. A run that timed out or failed while it was held at its own
   CPU limit, or while its tasks waited for a core below it, has one line: `cpu: the run hit its own CPU
   limit in X% of its CPU periods (throttled; cpu in the profile)`, `cpu: the VM was CPU-saturated: the
   run's tasks waited for a core P% of the time below its own CPU limit, the VM's Q%` or `cpu: the run's
   tasks waited for a core P% of the time below its own CPU limit (the VM's: Q%)`; `show --infra` always
   has the runner's CPU ([docs/model.md](docs/model.md)). A kind with `files` has the line `files: N in
   <dir>: <first files>` (`results/<adapter>/files`, or `files/` of the run directory when the run wrote that
   directory itself; kept by a green run too), and one line each for files that did
   not arrive whole, patterns that matched nothing, or a server that takes no declared exports
   ([docs/profiles.md](docs/profiles.md), "Project files").
   A kind with `image_build` has a line per folder of its image: `image <folder>: built <key12> in <N>s`,
   `present <key12>` (the VM had it) or `waited <key12> <N>s` (another run on the VM built it), with
   `, registry not checked` when the VM could not ask a base's registry; a failed build names the folder, the step
   and at most 20 lines of its output, and a timeout whether the build or the wait for another run's build ran out
   ([docs/profiles.md](docs/profiles.md), "Building the runner image").
3. **Details on request**: `progon show <run> <test>` prints the assertion
   lines, the stack of the test's own goroutine or thread for a panic or a
   timeout, and the last output lines. `--failed` shows every failure that way.
   `--skipped` lists skipped tests by suite, one line each with the first line
   of the skip reason (`no reason recorded` when the tool's report has none);
   beyond 30 tests it prints one line per distinct reason instead,
   `<reason>  ×N (suite n, ...)`, ignoring the `file:line:` that differs per
   caller of a skipping helper. `--skipped <suite>` lists the tests of the
   suites whose name contains `<suite>`; the summary's skip warning names this view.
   `--survived` lists surviving and uncovered mutants grouped by file, each with
   its line, mutator, source line and replacement (for mutmut, under it the lines
   its diff removes and adds when it changes more than that one line; `--json`
   has the whole diff); `--survived <file>` keeps the
   files whose path contains `<file>`; `--survived --new` compares each survivor
   with the previous finished run of the same project and kind (matched by file,
   mutator, replacement and source text, so moved lines still match) and lists
   the new ones (measured then and not a survivor, or absent from complete data)
   and apart those with nothing to compare (Pending or an error then, absent from
   incomplete data, no earlier run or no mutation result in it, an identity two
   mutants share); a split group compares all its parts with the previous split group of the
   project and kind whose parts have all ended.
   For a finished run or split group (a split part's id gives its group's view of that part),
   `--survived` puts each mutant's handle first (the one
   `progon accept` takes), hides the survivors the registry beside the run's
   profile accepts (for a temporary profile in no git working tree, the registry of the
   repository the run snapshotted, `.progon/accepted/<project>.json`), marks `[ambiguous]` and the history's `[killed <run>]`,
   `[timeout <run>]`, `[history unverifiable]`, and ends with the counters
   `survived N: to review K · accepted A · ambiguous U[ · no coverage C]`
   (` · nothing to review` when K, U and C are 0), the stale entries when there
   are any, `A accepted — reasons: progon show <run> --accepted` and the command
   to accept one; `--all` lists the accepted ones too, each with its state. A run
   without a context, a registry that cannot be used or a profile that is gone
   (not a temporary one: its registry is the repository's) hides nothing and says why, with the path, before the counters. While the
   run or a part of the group is running, `lost` or `unknown`, the view is as
   before, unfiltered, and ends with one line saying accepted survivors are
   hidden once it is finished (in JSON, `warnings`).
   `--accepted [<file>]` of a finished run or group prints the registry's path
   and each entry the run decides on (`matched`, `ambiguous`, `stale`; `--all`
   adds those `not in run`), with its id, reason and the command that drops it;
   it is refused while the run or a part is not finished. `--all` goes only
   with `--survived` (not with `--new`) and `--accepted`, and `--accepted` with
   no other view: anything else is a usage error (exit 64).
   When the mutation data is not complete, `--survived`, `--timeouts` and `--errors`
   say `data incomplete: <completeness> (<why>)` first, and an empty list is never
   "no survivors"; with `--json` each gives `{completeness, incomplete_reason, done,
   plan_size, mutants}` (a group's also `group_id` and `parts`; `--new` also
   `compared_with`, `known`, `nothing_to_compare`; a run still going, `partial` with
   `running` and `as_of`), not a bare list. A group's summary names each part's cause
   of death and memory line, part by part; `show <group> --infra --json` gives
   `{group_id, parts}` with each part's `infra`.
   `--timeouts [<file>]` lists the mutants that timed out, like survivors; the
   summary warns when they are more than a fifth of the measured mutants, since
   the score counts them as detected.
   `--errors [<file>]` lists the mutants the tool could not measure (RuntimeError,
   CompileError) with the error text the tool reported for each (`statusReason` of
   its report, e.g. the Vitest error behind a Stryker "worker restarted"), and those
   `Pending` because their tests died for memory or of a signal, with that reason;
   `--json` gives the complete records.
   `--infra` prints where the run ran and its cleanup state, each failed stage
   with the last 50 lines of its log, a mutation run's cause of death, then, in this
   order, data that is not complete, a declared export that did not arrive whole (and,
   as a note, its patterns that matched nothing), a server that does not take declared
   exports, and records the adapter could not read; then the broker's refused requests and the last
   recorded state of the grant's containers; a group's, part by part. `--json` gives any view as JSON.
   `--build-log` (text only) prints the build log of each folder of a kind with `image_build`, as the run kept it
   in `image/<folder>.log`, or why there is none: nothing built (the VM had the image, or another run built it),
   a build that had not started its steps, a log that did not arrive, or `(not on disk)` for a previously saved log
   the run directory no longer holds; a group's, part by part.
   `progon show <run>` of a finished run or of a part ends, after the summary, with the way its sources reached
   the VM, as its `state.json` recorded it: `upload: source store, <N> files, <k> sent (<size>)` (the files of the
   manifest, and the contents the operation that published the tree received, by its publishing `source-ask` and its
   `source-put` together, uncompressed; not what a failed attempt before it sent), `upload: archive (<reason>[ <code>])`
   (`no_feature`, `client_off`, the server's reason such as `miss`, or `fallback` with the error code of the way
   that failed) or `upload: unknown`; `--json` of that form adds the same record as the top-level key `upload`, and
   `report.json` stays as it is. A run recorded by an earlier client has no such line; no other form of `show`,
   `status` or `wait` and no summary has it.

**While a run is going** (for an agent that started it with `--background` and
went on with its work): `progon status <run>` prints `run <id>: running[ on <vm>, grant <id>]`, the summary's
`source:` line (none when the run's plan cannot be read or does not record its sources), and one line, e.g.
`as of 13:24:54 UTC: stage test; tests: 120 done, 2 failed, 5 skipped` or
`...: stage fixture; fixture pg: waiting for ready, 25/60 s, last: ...` or
`...; mutants: 6746/12240, 680 survived, ~2m left`, with `; broker refused N
request(s) so far: ...` once the broker has refused a request. During the image stage of a kind with `image_build`
it says `building image <folder> (step <i>/<n>, <elapsed>)`, `waiting for image <folder>: built by another run on
this VM (<elapsed>)`, `freeing disk for image <folder> (<elapsed>)` or `image <folder>: present`. Results that find the client's disk full wait on the VM, and the line says `...; waiting for room on the client's disk (<free> free on <run directory>; they need more than <size>), fetched again as it grows, until HH:MM UTC; progon cancel <run> gives them up` ([docs/configuration.md](docs/configuration.md), free space). A run that has made no progress for 5 minutes or
more (nothing it writes live changed: stage, phase, activity line or the size of its log, counters) says so after
its stage, `...: stage test; no progress for 49m; test: Running clean tests`, as do its heartbeat lines
(`running: test, 14404s, no progress for 49m; ...`) and a `TIMEOUT` reason; `stall_timeout_seconds` in the profile
usually stops such a run as a `TIMEOUT` ([docs/profiles.md](docs/profiles.md)). A stalled legacy gomutants baseline
diagnostic keeps the confirmed `FAILED` verdict. In a phase its adapter knows the tool logs
nothing in (Stryker.NET's per-test coverage capture, gomutants' coverage run, baseline test run and per-test coverage map), the phase is said instead (`in Stryker.NET's per-test coverage
capture of 4736 tests for 49m, which logs no progress`), the stall timeout does not stop the run, and a run its
timeout stops there says `stopped during <the phase>; give the run a larger --timeout or narrow it`. `progon show <run> --infra --json` of a
run still going has the seconds as `live.idle_seconds`. The estimate is the average
rate since the counter first moved; tools test mutants at an uneven pace, and
there is no counter (and no estimate) during a tool's initial test run. `progon show <run> --failed` lists the
tests failed so far, and `progon show <run> --survived` the mutants known to have
survived so far (gomutants reports them as it goes; StrykerJS, Stryker.NET and
mutmut only at the end). A finished mutation run's summary ends with the counters of
accepting (`survived N: to review K · accepted A · ambiguous U`), stale entries
when there are any, and the two hints to see the reasons and to accept a
survivor, unless its mutations never ran (only the stale entries then) or its
data names no mutant (data `counter` or `none`: one line says so instead); `summary.txt` and `notify_command` have them as at the end, `show`,
`wait` and `status` count them again from the registry as it is now; the
verdict never depends on it ([docs/model.md](docs/model.md), "Accepting
survivors"). `progon wait <run>` blocks until the summary;
`progon wait <id> <id>...` or `progon wait --all` prints each summary as its run
ends and exits with the worst code: several background runs are waited for with
this one command, never with a polling loop of the agent's own.
If a background run or split part never starts, an explicit wait ends with
infrastructure exit 2. `wait --all` skips already abandoned launches.
`progon status <run> --json` is the run's state with its `owner`, the grant owner it was prepared with (kept after
the cleanup of a green run; `null` for a run an earlier client prepared); `progon status <group> --json` has it in
each part's row. The text of `status`, `show` (also `--json`) and `list` do not show it.

**Targets are checked before the run.** A mutation target that matches nothing in the snapshot
(a wrong path, a file outside `workdir`, a file the profile's `exclude` keeps out, a pattern that
only matches files the tool does not mutate, a mutmut name of a module that does not exist) fails at
once, with the files that look like what was meant, in `progon <project> <kind>` and in
`progon check`, which contacts no VM. Paths are read in both forms, `src/Auth/X.cs` and `Auth/X.cs`
(relative to the repository or to `workdir`); a `.go` file stands for its package. A diff run (the
default without targets, or `--since`) with no changed source file stops at once with `NOT GREEN
(nothing to mutate)` and the hint `--full`, exit 1, before any VM. When a run measures no mutant anyway, the summary
says why (0 mutants generated, or how many were not covered, ignored, did not compile). Before
a run starts, progon compares its estimate (the same speed as `--split auto`) with
`timeout_seconds`; a run that will not fit and has two units or more is split as with `--split auto`, said in one
line (`split into N parts: the estimate exceeds the timeout (...)`); in the foreground, Ctrl-C or SIGTERM, from
before its first part starts, cancels every part as it cancels one run (a part not started yet ends cancelled
without starting); `--no-split` keeps it one run, with a warning instead.

**Split mutation runs.** `progon <project> <kind> --split N [targets...]` divides
the mutation targets into N parts and starts one background run per part, each
its own grant, under one group id (the parts are `<group>-p1` ...).
Without `--background` it then waits like `progon wait <group>`. `progon status`,
`wait`, `show --survived | --failed | --infra | --json` and `cancel` take the group id (and `last`, when the
last run is one of its parts) and combine the parts: one summary with a line per part (the image and the tool
version once when every part has the same, else per part; each part's declared files), the mutants of all parts in
one score (the group's data is incomplete when a part's is: N and M are sums over
the parts that know them, unknown when a part has only a counter), one exit code (the worst part: infrastructure, then timeout, then not
green). A part that fails is named with its part number and stage, and the group
is not green. `progon check <project> <kind> --split N` shows the parts without
contacting a VM. `--split auto` uses comparable timing history, including usable progress from interrupted
runs, and aims each part at 60% of the time available for mutations. Most selections use at most four parts.
StrykerJS can divide a file by recorded mutant locations and account for setup time from an earlier budget
refusal. Without a usable estimate, auto chooses at most two parts. A short run stays one plain run.
Splitting only pays when the quota grants the N requests at the
same time; when it does not, one run with more workers (`--cpu`,
`--memory-mib`) is better. Which targets can be split is in
[docs/profiles.md](docs/profiles.md#splitting-a-mutation-run) ("Splitting a mutation run").

**Independent runs.** `progon --group --part api unit --part app integration` accepts a profile, kind, run options
and narrowing in each part. Each part uses an ordinary grant and waits for quota independently. One summary lists
the profile, kind, id, verdict, counters and first failure of each part. The worst part sets the command's exit code.
Use the group id for `status`, `wait`, `show --failed` or `cancel`, and a part's run id for individual details.
See [group options](docs/profiles.md#running-several-profiles-or-kinds-together).

**Accepted survivors.** `progon accept <run|group> <handle>... --reason TEXT` accepts survivors of a
finished run or split group (every split part is `finished` and resolves handles in its group) into the registry beside
the run's profile, `accepted/<project>.json` (a temporary profile in no git working tree: the registry of the
repository the run snapshotted, `.progon/accepted/<project>.json`, its `.progon/` made when missing), written only inside the git repository of the working directory under
the lock of its directory. It prints the registry's absolute path and the reminder to commit it. Every argument is
checked first: any refused one refuses the command, the registry is left as it was, and each is named with its code
([docs/model.md](docs/model.md), "Accepting survivors"). `--drop <handle|entry id>...` drops entries the same
way: all or none, under the same lock, each entry named once. Handles and the rule for a reason:
[docs/project-setup.md](docs/project-setup.md#accepting-survivors).

For `--group`, mutation views and acceptance use the part run id and that part's registry.

Raw reports and logs stay in the run directory (`~/.cache/progon/runs/<run>`)
when a run is not green or `--keep` is given, until the run cache removes them (after 2 days by default:
[docs/configuration.md](docs/configuration.md#run-cache)); they are never printed by default.
`show` marks a log or an attachment the run directory no longer holds with `(not on disk)`.

**Run cache.** progon removes old runs itself: the raw results of a run that ended more than 2 days ago
(`run.keep_results_days`), the whole run or group that ended more than 14 days ago (`run.keep_days`), never one
still going nor the 5 newest of each project and kind. A run makes that pass before it starts, at most once an
hour and within about 10 s, and says on stderr what it removed (`progon: run cache: removed 3 runs and the raw
results of 56 runs: 5.6 GiB (...)`). `progon clean` makes it at once and prints one line (`removed ...`,
`would remove ...` with `--dry-run`, or `nothing to remove: ...`); `--days N` keeps runs N days this time. A run
whose disk has less free than it needs once its snapshot is made (estimated: the larger of the snapshot's archive
and twice the results the last finished run of its project and kind recorded, or 256 MiB, for each part of a split, and 64 MiB) is refused, after a
pass, with exit 2 (stage `snapshot`); a disk that fills later is one line naming where and what is free.
[docs/configuration.md](docs/configuration.md#run-cache) ("Run cache").

### progon top

`progon top` asks every configured VM for `status` at once and, from the VMs whose `status` answered, their week
(`stats --week`, again only every 5 minutes per VM and on a new UTC day of the client); it changes nothing on a VM,
never reads or writes the VMs' backoff memory and needs no run owner. One screen: a header with the client's time
(`15.12 · 12:07 UTC`); LOAD (host), a line per VM: a 20-character CPU bar, CPU (`load1 / cores`, above 100 with
`OVERLOAD`), `<load> of <cores>`, memory `<total − available> of <total> GB`, disk use as `df` counts it (rounded
up; `!` when the root's admission room for disk is 0 or less), RUNS (its live grants, overdue ones included),
`drained` and, while the root's last refusal for disk is younger than a day by the VM's clock, `disk refused <age>
ago: <code> on <filesystem>` in red; RUNNING NOW, a line per VM, owner, project, kind and repository (`<kind> ×N` for several grants): FOR
(`prep <time>`, the time since start, `done`, `overdue`; a folded line `2–22 m, 1 done, 2 prep, 1 overdue`), the
CPU and memory asked for (`?` for an out-of-range folded total, with unknown CPU sorted last), REPO (the repository's
last part) and WHOSE (the agent of the owner: an agent CLI's session
as its first 8 characters and `(<label>)`, a `run.owner_env` value whole); WAITING FOR QUOTA, one line per wait for
quota a client announced, however many VMs hold it, hidden once the pair has a grant; WEEK, a line per UTC day of
the last 8: a bar of the CPU·h asked for against the capacity, the CPU·h and the p95 of the quota wait, its header
saying `(N of M VMs, oldest data <age> old; <vm> <why>, ...)` when not every VM is counted or the data are 5 minutes
old or more. An out-of-range daily CPU·h total is shown as `?`, with its quota wait still shown and the `~` marker
kept on partial days with a wait measurement. The pooled capacity is checked after adding signed VM contributions.
An out-of-range capacity leaves the bars blank. TOP 7 DAYS,
the five projects with the most CPU·h, ties by name. The pool ranks projects before rounding, using exact
CPU-seconds from servers that provide them and reported CPU·h from older servers. A project whose pool total
exceeds the finite range is omitted and the ranking is marked incomplete. Colours: green below 70 %,
yellow below 90 %, else red; `!`, `OVERLOAD` and
`overdue` red; a run longer than an hour yellow. Every mark is also in the text: `~` an incomplete day or window, `?`
an unknown day, `unknown` a block no VM gave, `incomplete: <vm>, ...` the VMs a block may lack. A VM without an
answer is `<vm> no answer: <reason>` or `<vm> error: <code>`; an older server `<vm> server too old for top (needs
<features>)` with its RUNS; a part of an answer that cannot be read `bad reply`.

The WAITING block uses each VM's `waiting_incomplete` signal. The VM retains the signal for 300 seconds when it
can record a refused announcement. If both writes fail, only the announcing call's reply carries that refusal.

WEEK data refresh per VM when they are at least 5 minutes old at the start of a cycle or the client's UTC date
changes. Age is measured from each VM's reply arriving to the frame being built. Frames use only the current UTC day.

Modes: on a terminal colour (off with a non-empty `NO_COLOR`) and the screen cleared before each frame; `--plain`,
or stdout not a terminal, no escape sequence at all, frames of `--watch` one after another with an empty line
between them; `--json` one JSON object per frame and line. `--watch [N]` starts a cycle every N seconds (default 10,
at least 5) from the start of the last, the next one at once when a poll took longer, until Ctrl-C (exit 0); a cycle
no VM answered is a whole frame and the command goes on.

The `--json` document (format 1; within the format fields are only added): `format`, `at` (the client's moment,
UTC), `root` (`vm.root`), and
- `vms[]` in config order: `vm`; `sources.status` and `sources.week`, each `{state, reason, at}` with `state` one of
  `ok`, `not_asked`, `no_answer`, `too_old`, `bad_reply`, `error` (`reason`: the cause in one line, the missing
  feature, the server's error code or what could not be read; `at`: the VM's moment of the answer); `parts`
  `{load, grants, waiting, week}`, each `{state, reason}`, judged apart from the success of `status`;
  `active_grants` (from an older server too); `load` (`load1`, `cores`, `cpu` the fraction load1/cores,
  `memory_total_mib`, `memory_available_mib`, `disk_total_mib`, `disk_free_mib`, `disk_available_mib`,
  `disk_room_mib`, `disk_short`, `drained`); `waiting_incomplete`; `week_age_seconds`; `week_coverage` (`days`
  `{date: reasons}` of the incomplete days, `top` the reasons of the TOP window); `disk_refusal` (null, or the
  root's last refusal for disk from `status`, protocol §3: `code`, `at`, `fs`, `available_mib`, `required_mib`,
  `alert`, and `age_seconds` by the VM's clock, null without it; null from a server that does not give it);
- `grants[]`, one per grant, not folded: `vm`, `owner`, `whose` (`base`, `pairs` `[[label, value]]`, `agent`,
  `text`), `grant_id`, `project`, `repository`, `kind`, `state` (`prep`, `running`, `done`, `overdue`), `overdue`
  (null, `activation` or `lease`), `timeout_warning`, `cpu`, `memory_mib`, `created_at`, `started_at`, `seconds`
  (since acquisition for `prep`, else since start, by the VM's clock; null when overdue);
- `waiting` `{items, incomplete}`: `items[]` one per owner and request key hash, `owner`, `whose`, `project`,
  `kind`, `request_key_hash`, `cpu`, `memory_mib`, `disk_mib`, `waited_seconds` (the longest of the VMs), `vms`;
  `incomplete` the VMs the block may lack;
- `week` `{days, capacity_cpu, vms, of}`: `days[]` the 8 dates, each `date`, `cpu_hours`, `incomplete`, `wait`
  (the merged distribution, as in `stats`), `p95`; `cpu_hours` and `capacity_cpu` are null when their totals are
  out of range. Wait counts beyond the decimal integer conversion limit are null, and `p95` still uses the exact
  counts; `vms[]` `{vm, at, age_seconds}` the VMs counted; `of` the VMs configured;
- `top` `{projects, incomplete, vms}`: `projects[]` at most 5 `{project, cpu_hours}`; `vms[]` each counted VM's
  own window `{vm, since, until, projects}` and its part of the projects shown.

Unknown is null, a measured zero 0, an empty list `[]`, an unknown list null: `grants`, `waiting.items`, `week` and
`top` are null when no VM gave them. A one-shot `--json` run no VM answered prints the `vms` with their errors and
null for `grants`, `waiting`, `week` and `top`. Exit codes: 0 when any VM's `status` answered, 2 when none did (in
text one line on stderr with each VM's reason and nothing on stdout; with `--json` the document alone, each VM's
reason in its `vms[].sources`, and nothing on stderr), 64 for a wrong argument, before any VM.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | green: tests ran and none failed |
| 1 | tests failed, no test was executed, no mutant was measured, mutants of the plan were left unmeasured (`NOT GREEN (incomplete mutants)`), tests were left incomplete, a baseline was not confirmed, or a diff mutation run had nothing to mutate (a `--group` part still has a report and run id) |
| 2 | infrastructure failed: server, quota, image, fixture, preparation, baseline revert, collection, a release of the grant that did not finish (stage `release`, the run directory is kept), a broker refusal with `broker_refusal = "fail"` (reason `broker refused <code> <status>: <message>`, and `(<details>)` when the server keeps the refusal's details, e.g. the used, requested and limit CPU and memory of `budget_exceeded`), a runner that did not finish its script (killed in a stage or between two), any container of the request (runner, fixture, one the tests started) that was OOM-killed (not the runner of a mutation run whose tool outlived the kill with complete results: `docs/model.md`, "Stages"), a run with the broker that would be green but whose diagnostics could not be read after the release, a mutation tool a signal ended (whatever its report holds and whatever test failed), or whose exit is unknown, or that exited non-zero with mutants it never ran, and no failed test to say why (a failed initial test run of a tool that exited by itself is exit 1); or the run was cancelled (verdict `CANCELLED`); or an unexpected error in progon itself (`progon: internal error: <type>: <message>`, the traceback with `PROGON_TRACEBACK=1`) |
| 3 | timeout: the whole run, or a test binary hit the per-test timeout |
| 64 | usage or configuration error, found before a grant is requested (`progon check` contacts no VM; a run whose local checks passed may first ask the VMs for a newer client, and an installed package a VM refuses stops here, [docs/configuration.md](docs/configuration.md#updating-progon)); also a run's verdict `CONFIGURATION ERROR`: stage `config` (`client_outdated` from a VM, no `ssh` on PATH, the netrc file gone) |

A failed stage prints `infrastructure failure: stage=<stage> reason=<one line> log=<path>` (`timeout:` or
`cancelled:` instead of `infrastructure failure:` for those verdicts, `configuration error:` for stage `config`;
`log=` only when the stage has a log).
Stage `server` is a failure to talk to progon-server at all (a reply that is not the protocol's); the env
script, a missing `ssh` and `client_outdated` are stage `config`, exit 64, with what to fix; `quota` is the request
on the VMs (no VM with room or none reachable, a refused acquire, upload or
start). For both the log is `server/calls.log` in the run directory: one line
per server call with its exit class and error code, and the VMs' capacity when
none had room.
`progon status`, `progon list` and `progon cancel` name the VM and grant of a
run once it has one. `cancel` signals a run's supervisor only when its process is
proven to be the one the run recorded (its start, from /proc or `ps`); a run an
older progon started, or a process this system cannot identify, gets no signal:
`cancel` exits 2 with the pid to stop by hand, `status` says `unknown` (a part of a
split run too) and `wait` (of the run, its group, or `--all`) exits 2 with that line,
never a verdict. A cancelled run's summary names the stage it stopped in,
its last activity and the stage's last log lines, like any other failure.
Broker refusals show while the run is going: progon reads the grant's
diagnostics during the run (at most once per 30 seconds or per
progress interval, whichever is longer) and prints `broker refused 2 request(s) so far: docker_api_error 409 ×2;
last at 16:11:25 UTC` when the count grows; `progon status` carries the same
part. Routine refusals (the Docker CLI's ping, a client that went away, and the
`not_found` the Docker CLI meets before it pulls an image or creates a network)
are left out, as in the summary. With `broker_refusal = "fail"` in the profile, the first
such refusal stops the run at once (as a cancel does, the grant is released) and
fails it as an infrastructure failure, exit 2, instead of letting code that retries
it run on until the timeout.

## Documentation

- [docs/agent-runbook.md](docs/agent-runbook.md) — install, configure, first profile and run, for a new user's agent
- [docs/project-setup.md](docs/project-setup.md) — what goes into a project's `.progon/`, templates per stack
- [docs/configuration.md](docs/configuration.md) — VM settings, environment, where state is kept
- [docs/profiles.md](docs/profiles.md) — the profile reference
- [docs/model.md](docs/model.md) — the normalized result model
- [docs/adapters.md](docs/adapters.md) — writing a stack or mutation adapter, with the Go adapter as the worked example
- [docs/verification.md](docs/verification.md) — verifying progon itself on the VMs
