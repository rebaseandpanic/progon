# Writing an adapter

The core of progon is project-agnostic and stack-agnostic. Everything that
knows a test tool lives in one adapter module under `progon/adapters/`,
registered in `progon/adapters/__init__.py`. A new stack or mutation tool is a
new adapter and needs no change to the core, the profile loader or progon-server.

## Where an adapter sits

```
profile + narrowing ─▶ adapter.validate_* / parse_narrowing ─▶ selection (JSON, stored in plan.json)
finished snapshot ───▶ adapter.snapshot_extras ─▶ files in /work/repo/.progon-run/
                       adapter.environment / preparation / test_fragment / finalize_fragment ─▶ runner script (POSIX sh)
runner stdout ───────▶ adapter.progress_awk (in the runner) ─▶ progon/counts.tsv, failures.tsv, mutants.tsv, survivors.tsv
exported reports ────▶ adapter.collect (locally) ─▶ normalized tests and mutants (model.md)
```

The core owns everything else: snapshot, the progon-server protocol, fixtures, stages,
live polling, the summary, `progon show`, exit codes. The result model is
[model.md](model.md).

## The contract (`progon/adapters/base.py`)

| Method | Runs | Returns |
|---|---|---|
| `validate_options(options, fail)` | at profile load | normalized `[kind.X.options]`; call `fail(key, message)` on an error |
| `validate_selection(selection, fail)` | at profile load | normalized `[kind.X.selection]` |
| `fence_wrapper(profile)` | at profile load; optional | whether a project wrapper launches the tool under the end-of-run fence (the profile then needs `broker = true`); default `False` |
| `parse_narrowing(args, profile)` | at the command line | the selection of this run; raise `UsageError` for arguments the profile does not allow; the arguments it takes go as they are to the file `$PROGON_NARROWING` of every stage (the core writes it, `profiles.md`) |
| `describe_selection(selection)` | for output | a short text |
| `snapshot_extras(profile, selection, src)` | after the snapshot is complete, before the script; optional | `{name: bytes}` added to `/work/repo/.progon-run/`; may note in `selection` what the fragment needs; raise `UsageError` when a file cannot be made |
| `environment(profile, ctx)` | script generation | extra environment for every stage |
| `ipv6_options(profile, ctx)` | script generation; optional | `{variable: words}` appended (after a space, to the profile's own value) to each variable for every stage when the grant network has IPv6 (again after a value from `$PROGON_ENV`, not twice) egress (the server sets `PROGON_NETWORK_IPV6=1`, server protocol §3), for a tool that otherwise connects over IPv4 first; default none |
| `preparation(profile, ctx)` | script generation | shell commands before the profile's own `prepare` |
| `state_files(profile)` | run preparation, script generation | the entries that hold the tool's incremental state between `--full --baseline` runs: plain file names, or plain directory names ending in `/` (`mutants.out/`); `[]` (default) for none |
| `prune_state(name, path)` | run preparation, on the run's copy of a restored entry | drop every kept result other than Killed and Timeout, so those mutants are tested again; returns how many were dropped (`mutation.prune_json`, `prune_mte_report` for a mutation-testing-elements file); default 0 |
| `test_fragment(profile, selection, ctx)` | script generation | shell that runs the tests in `ctx.workdir`, writes reports to `ctx.report_dir` and the native exit code to `ctx.exit_file` |
| `finalize_fragment(profile)` | script generation; optional | shell lines of a `finalize` stage after the test stage (the fenced wrapper's checks, `base.FENCE_FINALIZE`); default none |
| `stop_fragment(profile, selection, ctx)` | script generation; optional | self-contained shell lines that put into `ctx.report_dir` what `test_fragment` copies there at its end (reports the build writes elsewhere), run in the workdir when a stop (`docker stop`: cancel, timeout, a failing broker refusal) ends the test stage, bounded by `script.STOP_COLLECT_SECONDS`; they take nothing before the fragment has cleared the snapshot's reports; default none (what the tool writes into `ctx.report_dir` itself stays as it is) |
| `baseline_diagnostic_fragment(profile, selection, ctx)` | script generation; optional | runs after the stage that wrote the tool's exit. On a confirmed tool baseline failure it can call `progon_baseline_diagnostic LOG STATUS CMD...` to start a separate stage with live log activity and a budget within the run's deadline. The diagnostic reports its outcome to `STATUS`. The main diagnostic can retain the original failed verdict if interrupted by a deadline or stall. Default none. |
| `progress_awk()` | script generation | an awk program for live progress, or `None` |
| `progress_input()` | script generation, optional | `(filename, source)` for a Node script that frames console lines and emits flush ticks before the awk filter |
| `collect(report_dir, options, selection, export=None)` | after the run, locally; only reads files | `(tests, stages, mutation)`; `export` (mutation adapters only): the `base.Export` of the declared files |
| `export_paths(profile, selection, ctx)` | run preparation; optional | patterns of files under the run's `repo/` for the results archive (below, "Partial results"); default none |
| `drop_unmeasured_state(name, path, mutants)` | before a state entry is kept, on its local copy | drop every mutant this run did not measure; `base.STATE_OK`, or `base.STATE_FAILED` when the entry must not be kept (an exception counts as failed); default `STATE_OK` without a `Pending` mutant, else `STATE_FAILED` (an adapter with state that can drop overrides it) |
| `resume_files(profile)` | prepare and generate the runner | tool-native checkpoints exportable after an interruption. Uses the same entry format as `state_files`. Defaults to no resume support. |
| `filter_resume(name, path, mutants)` | after the stopped runner exports its state | keep only the supplied measured outcomes in the copied checkpoint. Return `base.STATE_OK` if the entry can be reused. |
| `resume_across_parts` | split planning and checkpoint restore | Defaults to `False`. Enable only when the adapter implements a checkpoint combiner that safely narrows outcomes to each new part. |
| `combine_resume(directories, target, selection, max_bytes)` | restore from a different partition of the same selection | Read tool-native entries from the supplied checkpoint directories. Write matching outcomes into `target` within `max_bytes`, then return the entry names (or `[]`). Keep only compatible measured outcomes in the new part's scope. |
| `tool_version(report_dir)` | after the run, locally; optional | the version of the tool the run used, as the runner recorded it under the local copy of `ctx.report_dir` (`mutation.recorded_version` reads a short printable first line), for `meta.tool` and the summary's `tool:` line; default `None` |
| `quiet_phase(activity, current)` | live reads, the summary | a phase the tool works in and logs nothing, named from the run's activity line (`<stage>: <its log's last line>`) and `current`, what it returned for the read before (a line the tool writes inside the phase keeps it, its end ends it); asked again at a timeout's stop with the runner's last activity line, the one the reason names; e.g. `Stryker.NET's per-test coverage capture of 4736 tests`; it takes the place of `no progress for Nm` in `progon status` and the heartbeat, `stall_timeout_seconds` does not stop a run in it, and a run its timeout stops in it says `stopped during <it>; give the run a larger --timeout or narrow it`; default None |
| `early_oom_phase(phase, activity, quiet)` | live mutation reads | a recognized phase before mutant measurement where a new cgroup OOM kill should stop the runner. Return its name from the runner's phase line or the tool's activity or quiet phase. Default None keeps the run going. |
| `tail_noise` (attribute) | the summary | prefixes of log lines left out of a failed stage's tail in the summary (the log keeps them), e.g. a runtime's note of its options; default none |
| `memory_advice(options, report_dir=None)` | the run's end, for the summary when processes were killed for memory; `options` are the profile's options of the run, `report_dir` the test stage's results (what the runner recorded there, after the preparation), `None` without them | one line of advice, or `None` (default) |
| `check_targets(selection, profile, files, hidden)` | mutation adapters, at the command line and in `progon check` | `(selection, notes)`; raise `UsageError` for a target that matches nothing in the snapshot |
| `check_mode(selection, profile)` | mutation adapters, every run, right after the mode is known and before targets are checked and any diff is computed | raise `UsageError` for what the profile's options would change of the run's mode (`selection["mode"]`: `"diff"`, `"targets"` or `"full"`); default nothing |
| `apply_since(selection, since, profile)` | mutation adapters, `--since` | the selection aimed at the change |
| `split_units(selection, profile, explicit, since, files)` | mutation adapters, `--split` and the estimate | `[(target, weight)]` to divide, `None` for a weight that cannot be counted (it counts as 1, and the run is kept out of the estimate's history); a `(target, weight, {item: weight})` says what the weight covers, and a run weighs each item its targets cover once (mutmut: the functions a pattern takes); a fourth element `False`, `(target, weight, {item: weight}, False)`, says the weight is no measure of the work (mutmut: a pattern of some of a function's mutant numbers) and keeps the run out of the estimate's history; raise `UsageError` when the units are not known without the tool |
| `explicit_basis` (attribute) | mutation adapters, the estimate | the basis of the weights `split_units` gives named targets (`estimate.basis_of`); only runs of the same basis are compared; default `explicit` (1 per target; Cosmic Ray, whose named paths weigh their modules' lines), mutmut `function-lines`, gomutants `package-lines`, Stryker.NET and StrykerJS `file-lines` |
| `work_basis(selection, profile, explicit, since, files)` | mutation adapters, the estimate | selects the history basis for a run or its parts; override when the basis depends on the selection or the snapshot's configuration |
| `enumerate_units(selection, profile, files)` | mutation adapters, `--split` without targets and without `--since` | the default units, or `UsageError` (the default) |
| `shared_target(target)` | mutation adapters, `--split` | whether a target belongs to every part (an exclusion) |
| `part_selection(selection, targets)` | mutation adapters, `--split` | the selection of one part |

For file coverage with ranges, a coverage entry can hold inclusive line intervals instead of a whole-file
line count. The estimate counts their union within each run or part.

Class attributes: `name`, `kind` (`"test"` or `"mutation"`), `console_file` (below)
and `go_modules` (the test stage runs the go command: with `netrc = true` the runner
also sets `GONOSUMDB`).

Rules:
- The fragment is POSIX sh: no bash arrays, `[[`, `pipefail` or GNU-only flags.
  Quote with `quote()` from `base.py`. Write the test command's exit code to
  `ctx.exit_file` from inside a `{ ...; }` group, because a pipeline's status is
  the status of its last command.
- Reports go under `ctx.report_dir` (`/work/results/<adapter name>`); the core
  exports them and gives the same directory to `collect`.
- The fragment runs in a subshell the runner waits for, so a stop (SIGTERM, SIGINT)
  ends it at once: what it hands on is files (`ctx.exit_file`, reports), never shell
  variables, and its `exit` ends only the subshell.
- `collect` reads only files. It never contacts a VM and never runs the tool.
- Incremental state: when `state_files` names files and the run reuses state (a
  `--full --baseline` run: `selection["baseline"]`, decided by the command line),
  `ctx.state_dir` (`/work/results/progon/state`)
  is set and holds the files as the last such run left them, after `prune_state`; on the first run and with
  `--fresh` it is empty, and the tool writes the state for the next run there. The
  fragment points the tool at them there and the tool rewrites them. A directory entry
  `name/` is `ctx.state_dir/name`, kept and restored as a whole tree. In every other run
  `ctx.state_dir` is None: the fragment then runs the tool without incremental state. The core only copies these files
  (`progon/state.py`); see ["Incremental state"](profiles.md#incremental-state).
- Counts are never taken from console totals. A run that executed nothing is not green;
  the core enforces this from the records `collect` returns.

## Live progress

`progress_awk()` returns a program that the runner runs as a filter between the
test command and its stream log, as `awk -v P=<dir> -v SUFFIX=<suffix> -f prog`
(with `-W interactive` under mawk, which otherwise buffers its input). It must:
- copy every input line to stdout unchanged and call `fflush()` per line.

The JavaScript adapter also supplies `progress_input()`. The runner pipes the tool's console through this script
before the awk filter. It prefixes each console line with `L` and sends a separate `T` line on every clock tick
between console lines. With `FRAMED=1`, awk removes the prefix from console lines and publishes pending progress on
ticks without copying them to the console. Without Node the runner supplies raw input and flushes on test outcomes
and EOF. The clock runs with its own empty `NODE_OPTIONS`, while the test runner keeps the project's options.

A test adapter's filter also:
- rewrites `P "/counts" SUFFIX ".tsv"`: one line per suite,
  `suite<TAB>passed<TAB>failed<TAB>skipped<TAB>finished`, where finished is `1`, `0`
  or `-` when the tool does not report it;
- publishes `suite<TAB>test` rows to `P "/failures" SUFFIX ".tsv"`. The JavaScript adapter replaces the complete
  list during its next progress update. Other test adapters normally append a row after each failure.
- optionally rewrites `P "/total" SUFFIX ".tsv"`: one line, the number of tests the tool
  said it will run (it may grow, a tool that announces each binary's count); `progon
  status` and the live lines then show `tests: <done>/<total> done`.

A mutation adapter's filter writes instead:
- `P "/mutants.tsv"`, rewritten: `done<TAB>total<TAB>survived`, where `done` is an
  integer and `total` or `survived` is empty when unknown; replaced whole (written to
  `mutants.tsv.tmp`, read back, then moved in), never truncated in place, so a write that
  fails on a full disk keeps the counter written before. The filter sits in the tool's
  output pipe, and mawk stops on a write to a file that fails, which would take the tool's
  pipe with it: the filters write their files through `system()`, the shell's errors dropped;
- optionally `P "/survivors.tsv"`: `file<TAB>line<TAB>mutator<TAB>replacement` per survivor as
  soon as it is known (empty fields when unknown), appended; after an append that failed (it may
  stop half-way) the file is rewritten from the rows written whole before, then the new row, by a
  copy moved in, so a row written half-way never joins the next one; a reader takes only the lines
  that end. A copy that failed is removed (on a full disk it holds blocks). A row is kept short
  (gomutants cuts a change to at most 1000 bytes, at an ASCII character, so never inside one): the shell gets it as one word, and mawk's
  `sprintf` stops the filter past 8 KiB, so a row is built by concatenation, not formatted. The file
  is what `progon show <run> --survived` reads while the run goes on;
- optionally `P "/activity-end" SUFFIX ".txt"`: a terminal tool message to show as the stage's activity even if
  diagnostics follow it in the console. Write it through the shell to a temporary file and move it into place.
  `SUFFIX` is empty for the test stage and `-baseline` for the baseline stage.

An adapter without a filter (`progress_awk()` returns `None`) may write the same
files from its fragment; the shell adapter does.

The core polls these small files and prints aggregate lines; adapters never
print progress themselves. `console_file` names the file under the report
directory that the fragment writes the tool's console to; while the test stage
runs, the terminal message file takes precedence when present. Otherwise the console's last line is the activity
in heartbeat lines and `progon status` (the build inside `dotnet test`, a mutation tool's initial run). A tool that
writes progress only to a log file can run a monitor loop in its fragment instead (see `stryker_net.py`).

These files are also the run's progress: the core counts the time since any of them last changed (with the size of
the console file, which grows while a line that never ends changes no activity line), shows it once it reaches 5
minutes and stops the run at `stall_timeout_seconds`. An adapter gives the signal by writing them as its tool goes:
an adapter whose tool says nothing for long stretches has nothing to add for it.

## The shared JUnit layer (`progon/adapters/junit.py`)

A tool that writes JUnit XML (Gradle, Maven Surefire, cargo-nextest, PHPUnit, CTest, the
Node test runner, pytest, Vitest) needs no parser of its own. The layer reads the
common dialects into the normalized model; the adapter keeps what is the tool's: the
command, its narrowing (passed to the tool as the caller gave it; the layer reads what
the tool wrote for that run), where the files land and which hooks apply.

**Collecting the files.** `clear_fragment(globs)` is the runner line that removes
matching files left in the snapshot before the tool runs; `copy_fragment(globs)` copies
every matching regular file the tool wrote into the report directory as
`junit/<n>.xml`, with `junit.tsv` mapping n to its path, and lists a matching file it
could not copy in `junit-failed.txt`; `parse_copied(report_dir, **options)` reads them
back as `(tests, paths)` and raises ValueError (a collection failure) for a file that
could not be copied or a row that names no copied file. Globs are relative to the working
directory, without spaces, quotes or `..`. The shell adapter's option `junit` is these
three calls. A build with modules at any depth (POSIX sh has no `**`) uses `find_clear_fragment(find_args)` and
`find_copy_fragment(find_args)` instead: the files `find . -type f <find_args>` lists (the jvm adapter's: every
`TEST-*.xml` wherever the build wrote it, kept by `keep`, a shell condition on `$j`: the jvm adapter's holds a
`<testsuite`, and is newer than a mark made before the build, was not there before it, or changed since (its
`cksum`); a file it cannot read is listed in `junit-failed.txt`); a
`find` that fails (a directory it cannot read) is listed in `junit-failed.txt` too, so the collection fails rather than
miss reports. `parse_copied(report_dir, kwargs_for=..., by_file=...)`
takes options per file from the path it came from (a hook that depends on the file's module) and can return the tests
per file.

**Reading.** `parse_file(path, suite_from, location_from, locate, default_suite)` for one
file, `parse_files(paths, ...)` and `parse_dir(directory, pattern, ...)` for the files of
one run:

| What the file says | Record |
|---|---|
| `<testsuites>`/`<testsuite>` nesting | the suite is the innermost `<testsuite>`; `suite_from="classname"` takes the case's `classname` instead (JVM classes, pytest modules), `suite_from="file"` the case's `file` attribute, from the repository root (the Node test runner); a case outside any suite belongs to `default_suite` (the file's stem) |
| `<failure>`, `<error>` | failed; `rawStatus` the element's name |
| `<skipped>`, or `status="disabled"`/`notrun`/`skipped`/`ignored` (CTest writes a disabled test with the status only) | skipped, with the reason when the file has one |
| `<skipped type="todo">` (Node) | passed, `rawStatus` `todo`, also when the case holds a failure: the runner does not count it |
| `<flakyFailure>`/`<flakyError>` in a passed case, `<rerunFailure>`/`<rerunError>` in a failed one (Surefire, nextest) | `extra.attempts`; a passed case with earlier failed attempts also `extra.flaky` and `rawStatus` `flaky`; a failed case with `<flakyFailure>` (nextest's `flaky-result = "fail"`: it passed a retry) `extra.attempts` and `extra.flaky`, its place and trace from its first failed try when its `<failure>` has none |
| a `<failure>` with no message or body (nextest's `<failure type="test timeout"/>`) | the message is its `type` |
| `time` | milliseconds, also a locale-formatted `0,25` or `1,234.5` |

`message` is the failure's `message` attribute, unless it is missing or only a header
(Rust's `thread '...' panicked at ...`): then it is the first paragraph of the body,
without the line naming the test (PHPUnit writes `Class::method` first) and the panic
header. Every `<testcase>` is a result of its own; cases are never merged, also not two
of one name in one or several files. A flaky test is seen only through the
`flakyFailure`/`rerunFailure` elements inside its case. So the reruns Surefire writes as
separate cases with `@Nested` classes (the first run of a class in the nested class's
file, each rerun as a case of its own in the class's file) count as separate results: a
test that failed and then passed on the rerun is a failure. That red is false, but safe:
merging by name could let a pass hide an independent failure of the same name.

**Location.** For a failed case `locate(Failure)` is asked first and overrides the
case's own `file`/`line` (for PHPUnit the line of the test method); it gets `name`,
`classname`, `file`, the failure `text` and the test's `output` (system-out and
system-err). Then the case's attributes; `location_from(text)`, the older hook, is asked
only for a case without a line. Paths under `/work/repo/`
become snapshot paths. Two hooks come with the layer: `locate_path_line`, the first
`file.ext:LINE` of the failure inside the snapshot (a PHPUnit assertion line, a Rust
panic, a Node stack), else of the output (CTest); `java_frame(roots, base)`, the frame of
the test's own class, the exact (nested) class first (`at pkg.Class.method(File.java:N)`,
also with Gradle's `app//` loader prefix), as `<root>/<package path>/File.java` under the
first of `roots` where `base` (the local source tree) holds that file, else the package
path alone; the method may hold spaces (Spock names a feature method by its sentence). The jvm adapter resolves the
package path itself, to the file in the module that wrote the report (two modules may hold one class name; the root
project counts as a module), never to another module's file.

What the JUnit file does not say stays unknown: nextest leaves `#[ignore]` tests out of
the file by default (with `report-skipped = "ignored"` it writes them, without their `#[ignore = "..."]` reason, and
also those a narrowing leaves out; the Rust adapter takes them from `cargo nextest list` instead), Gradle and PHPUnit write a bare `<skipped/>` without the reason (the PHP adapter reads it from PHPUnit's
event log; PHPUnit's
TeamCity stream has it), CTest's message is the verdict word (`Failed`, `Timeout`) with
the test's output in `extra.output`.

**Live progress.** JUnit files are written at the end, so per-test progress comes from
the console. `progress_program(rules, default_suite)` builds the awk filter of "Live
progress" from `ProgressRule(pattern, kind, head, tail, separator)`s, first matching
rule wins: `pattern` is a POSIX ERE that selects a line; `kind` is `pass`, `fail` or
`skip`, or `suite-start`/`suite-end` for a tool that announces suites (a stack: tests
belong to the innermost; a closed suite is finished; a rule's `suffix` is added to the suite's name), `skip-planned`
for a test the tool will skip and not announce (skipped, and one more of the total), `total` for a line that says how
many tests will run (its number is added to `total.tsv`), `attempt` for a failed try the
tool may retry and `settle` for the line after which no try follows; the name is the line
without the ERE `head` at its start and `tail` at its end; with `separator`, the text
before its first occurrence is the suite. A test is counted once by suite and name, by the
first line that matches, so a recap of failures at the end is not counted again. A failed
try (`attempt`) is pending: a later `pass` of the same test clears it, and what is still
pending at a `settle` line or at the end of the stream counts as a failure (nextest's `TRY
1 FAIL` and `TRY 2 PASS`, then `Summary`). A tool that prints no line telling a final
outcome from an attempt and no line after its last try gets no per-test rules: its live progress
stays per script or per suite. For example, cargo-nextest's
`PASS [   0.003s] (1/5) sample tests::adds` with a rule that removes everything up to
the `(n/m) ` counter and `separator = " "`, PHPUnit's `--teamcity` messages with
`suite-start`/`suite-end` rules on `testSuiteStarted`/`testSuiteFinished` and
`testFinished` as `pass` (a test already counted by its `testFailed` or `testIgnored` is
not counted again), Gradle's `testLogging` lines `CalcTest > adds() PASSED` with
`separator = " > "`. `tests/test_junit.py` runs such rules over real consoles.

## Worked example: the Go adapter (`progon/adapters/go.py`)

**Options and selection.** `validate_options` accepts `parallel`, `flags`,
`mod_download`, `goflags` and `wrapper` (a command the `go test` line is passed
to), and refuses flags progon sets itself (`-json`, `-timeout`, `-p`).
`validate_selection` takes `default` packages and the `allow` list of narrowing
flags. `parse_narrowing` turns `-run TestSearch ./internal/search/` into
`{"flags": ["-run", "TestSearch"], "packages": ["./internal/search/"]}`.

**Environment and preparation.** `GOCACHE`, `GOPATH` and `GOMODCACHE` point
under `/work/.progon/go`; `GOTOOLCHAIN=local` keeps the image's Go.
`preparation` adds `go mod download` when there is a `go.mod` and no `vendor/`,
unless `mod_download = false`.

**The test fragment**, here with `parallel = 1` and `test_timeout_seconds = 600` (the listing template shortened):

```sh
mkdir -p "/work/results/go"
progon_fullpath=; progon_go_minor=$(go env GOVERSION 2>/dev/null | sed -n 's/^go1\.\([0-9][0-9]*\).*/\1/p')
if [ -n "$progon_go_minor" ] && [ "$progon_go_minor" -ge 21 ]; then progon_fullpath=-fullpath; fi
{ go test -json $progon_fullpath -timeout 600s -p 1 -run TestSearch ./internal/search/ 2>"/work/results/go/stderr.txt"; printf '%s\n' "$?" > "/work/results/progon/test-exit"; } | progon_progress > "/work/results/go/test.jsonl"
pwd > "/work/results/go/workdir.txt"
progon_packages=$(sed -n 's/.*"Package":"\([^"]*\)".*/\1/p' "/work/results/go/test.jsonl" | sort -u)
if [ -n "$progon_packages" ]; then go list -e -deps -test -f '{{.ImportPath}}\t{{.Dir}}\t...' $progon_packages > "/work/results/go/packages.tsv" 2>/dev/null || :; fi
```

`-timeout` is always set from `test_timeout_seconds`, so a hanging test costs
one test binary's timeout, not the whole run; `-p` only when `parallel` is set.
`-fullpath` (Go 1.21 and later) prints an assertion at its file's whole path, also when the file is in another
package than the test (a helper without `t.Helper`); it is passed when the image's `go` (`go env GOVERSION`) is 1.21
or later. A `wrapper` runs only `go test`, once, as before: everything else the fragment runs is the runner's own
(a wrapper that brings up services or migrates does so once). So the places' metadata does not go through it:
`pwd` records the directory the runner started go test in, and `go list` lists, from there, the packages go test
reported (by their import paths, which do not depend on the directory a wrapper changes to) and every package their
tests depend on, with the flags that change which packages and files there are (`-tags`, `-mod`, `-modfile`,
`-overlay`, and `-race`, `-asan`, `-msan` with the value they end with), each with its directory, its Go files and its module. Limits: a wrapper that runs another `go` than the
image's gets `-fullpath` by the image's version; a wrapper that changes the environment the packages load in
(`GOFLAGS`, another module) leaves the listing without the packages it cannot load, whose places stay as printed.

**Progress.** `go_progress.awk` reads test2json events: a terminal event of a
test updates its package's counts, a failure is appended to `failures.tsv`, a
terminal event without a test marks the package finished. It applies the same
counting rule as the model: a test with subtests counts only if it failed on
its own.

**Collection.** `parse_events` builds one CTRF record per test, with:
- the assertion lines (`file.go:N: message`, as go test printed them) as `message`; the place, `filePath`/`line`,
  is the first error's. Go 1.27 marks an error's lines (`OutputType` `error`, and `error-continue` for the fragments
  of a line longer than test2json's buffer, which take the type of the line they continue), so a `t.Log` before a
  `t.Fatal` is not the failure and comes after it in the message, and a test that only logged before a panic takes
  the panic's line first and its frame's place. An older go test does not mark them: the first line is taken, and
  a panic's frame in the snapshot goes before it (a `t.Log` before a `t.Fatal` is then the place: the text does not
  tell them apart). A place is never another file than the one meant; where the data does not tell it, the path
  stays as go test printed it. It is a path from the repository root (`place_from_root`): an absolute path inside
  the snapshot (which may hold spaces) made relative; a `-trimpath` path, an import path or a module's
  `path@version` (vendored too: the package's own directory), put in the directory the listing gives it (not when
  the listing gives its import path two directories: then not by its module either); a file's
  name alone (an older go test) put in its test's package directory only when that package has a file of that name
  and no other listed directory has one, inside the snapshot or not; a compiler error's path, relative to where go
  test ran, taken to the file of the package whose build failed (`FailedBuild`) when that is the file it names,
  else, without a wrapper (which may change the directory), joined to the runner's directory, else left as the
  compiler printed it; a panic's place is its first frame inside the snapshot, for a `(package)` record (a panic in
  `init` or `TestMain`) too;
- for a panic or a `-timeout`, `trace` reduced to the panic header and the test's own
  goroutines (`own_goroutines`), and `rawStatus` `timeout` for the hung test;
- `(build)` records with compiler output for packages that failed to build, and
  `(package)` records for packages that failed without a failing test (`TestMain`);
- `extra.hasChildren` / `extra.descendantFailed` for the subtest tree.

**Tests.** `tests/test_go_adapter.py` parses the unmodified `go test -json`
stream of `tests/samples/go-edge`; the expected outcomes follow from what each
sample package is written to do. `tests/test_go_progress_awk.py` runs the real
awk filter through the generated shell function.

## The Python adapter: unittest's outcomes and a failure's message (`progon/adapters/python.py`)

unittest runs under progon's runner (`python_unittest_runner.py`, written next to the results): the same run and
output as `python -m unittest` or `python FILE` (a file runs by its absolute path, as Python runs a script), with a
result that also writes to `unittest-facts.jsonl` a record per process (`start`), per outcome of each test and of each
subtest that does not pass, and per run's end (`done`, with how many outcomes it wrote and how many tests it ran).
The runner calls no code of the tests that unittest would not call: a test's id is made from its class and method
name as `TestCase.id()` makes it (a class's own `id()` or `__str__` is never called), a subtest's description is the
one unittest asked for, a fixture's is unittest's own (`setUpClass (pkg.mod.Class)`), an error's text is the one
unittest formatted for its report, its frames and its type are read from attributes. A subtest is only unittest's
own subtest object, its test the one `addSubTest` names. Whatever the runner cannot have so stops the records of
that run, which then has no end record; so does a record that cannot be written. A test of a file's own runner (a
result class of its own) writes none.

Each block of the stream (a file in files mode, the run in discover mode) takes the records of the next process of
its file, in the order they started. It has its tests from them only when every run of that process wrote every
outcome and unittest's `Ran N` lines in the block are those runs, in order: then each test is named by its id
whatever the text shows, its full id (`extra.key`; a subtest's test's) is what a baseline matches, its short name is
shown, a failure's message is its exception's lines in unittest's text (from its last frame on, so a message holding
another traceback stays below it) and its place the deepest frame inside the snapshot. Any other block is read from
the text; there a record of the block's own process gives a failure's message and place only, by the test's id,
never who a result is. A test the text names only by where its line stands (a docstring line, a line after a header,
a result after output, a name that is no unittest header) is marked `extra.unsure`, and a baseline with such a test on
either side cannot tell (see [model.md](model.md)).
When a named text result carries a subtest suffix, its baseline key is the parent test ID even if the line is unindented.
In discovery mode, tests in function-local classes use the same suite from
their normalized ID in both recorded and text-only results.
The text collector uses the module before the class for both
`test_a (pkg.mod.C.test_a)` and the older `test_a (pkg.mod.C)` form.
If the class has no module in the description, it uses the discover block's label.
Legacy headers do not mark where the module ends and a nested class begins.
For `test_a (pkg.mod.Outer.Inner)` the text fallback takes the final segment
as the class and uses `pkg.mod.Outer` as the suite. The reported name is
`pkg.mod.Outer.Inner` and the baseline key is `pkg.mod.Outer.Inner.test_a`.

When a named test is open and has not printed a subtest result, ordinary
ellipsis output such as `Connecting ... done` keeps it open, even after
output like `worker (ready)`. A qualified unittest header followed by
` ... ` can open the next test. While a test is open, a standalone header
needs a following docstring line with that separator to replace it. A bare
result still belongs to the open test. After subtest results the previous test
may already be finished, so the text fallback also permits custom test
descriptions. An unqualified standalone line cannot supply the identity of
an outcome or timeout by itself. A matching failure heading or a standard doctest docstring
can identify a new test even when the previous result is missing. Without
such evidence, an unqualified custom description can be indistinguishable
from output of the earlier test. A unittest loader error can identify
itself by its matching loader target and dotted import name, even before
its failure details arrive. While a modern test header is open, a
legacy-shaped description needs a matching class or a failure heading to
displace it. The timeout omits `lastActiveTest` if the active description
cannot be normalized.
Older unittest versions can leave a subtest's parent header on the same line
as the next test. In an interrupted text report or in live progress, a
qualified inline header with its own separator identifies the next test.
An earlier unittest summary in the same process does not end parsing of
an interrupted later run.
A joined standalone header still needs a corroborating docstring.
If the stream ends without an exit marker or corroboration, the collector
reports an incomplete test without attributing it to either joined header.
While a test is open, `Connecting ... ok` could be output or an appended
result. The same applies when it follows the opening separator on the
test's own line. A later bare result takes precedence. The next qualified test, an inline
join that ends the previous opening, or a `Ran N` count with a missing result can supply enough context to use a
single candidate outcome for the open test. That outcome has unsure
identity. A timeout without that context leaves the result unknown.
A subtest outcome or a named failure heading with a subtest suffix rules
out using an ambiguous result line as the parent's outcome.
If the run count instead fits an unfinished custom test followed by
distinct custom results, those results keep their own descriptions with
unsure identity. The first result is still reported missing.
Class and module fixture outcomes are reported separately from the tests
counted by unittest's `Ran N` summary.
Test output can itself contain a unittest summary. When the final count
accounts for all results through that summary, it takes precedence over
an earlier count that would report missing results.
In older unittest output, a failure heading for a subtest can explain a
following test's header on the same line. The following test keeps its own
result while the run count still accounts for the missing result line.
A timeout, a failed exit, or a missing exit marker can cut off the failure
headings before the interrupted run prints its own count. A following
docstring can support the second description with unsure identity. A bare
result alone leaves both descriptions uncertain.
An indented subtest repeats the open parent's description with a message or
parameters. This also applies to tests in function-local classes. A
qualified next header ends any pending subtest description. Ellipsis
output between subtests leaves later matching subtests attached to that
parent.
A bare result can finish an open test only if it starts at the left margin,
and its identity after output remains unsure.

For a skipped test read from the text, the message retains unittest's
display of the reason, with just its enclosing quotes removed.

The text is read back (`_traceback`): from the left, a section is a
traceback header (or none, for an exception CPython prints without frames), its frames (the indented lines after
it), its exception line and that exception's message. A chain line between empty lines (`raise ... from`, an
exception raised while handling another) starts the next section; the last section read is the failure: its
exception line is the first line of `message`, everything below it stays in the message (a diff, an embedded
traceback, captured output), and the place is its deepest frame in the repository. Once a message holds a
traceback header (a `traceback.format_exc()` in it) or the output `-b` captured (`Stdout:`, `Stderr:` after an
empty line), the rest is that message, whatever chains it holds. The text cannot tell one case apart: a message
that holds a whole chain without a header before it (a chain line between empty lines in the message's own text)
is read as unittest's chain, and its last exception is taken for the failure, with its frames; and a cause whose
own message holds a traceback stops the reading there: the cause is taken for the failure, and the failure's own
exception line stays in the message, not lost. An exception printed without frames (also an exception group, whose
lines have a `| ` margin) is its section's exception line. A file that fails
before its tests is read from its first traceback header or frame line (the file may print before it); without one
(unittest refusing its arguments), the output's last line, which says why, comes first.

## Mutation adapters

Derive from `MutationAdapter` (`progon/adapters/mutation.py`): it provides the
`workers`, `worker_memory_mib`, `install`, `args`, `since_paths`, `since` and `baseline` options (see
[Mutation adapters](profiles.md#mutation-adapters)) and target narrowing.
`collect` returns `(tests, [], {"tool": name, "mutants": [...]})`, where
`tests` are the tests that failed in the tool's own initial (unmutated) test run,
built with `initial_failure` (rawStatus `initial-run`) from the tool's console or
log; that makes the run a test failure (exit 1) rather than an infrastructure
failure, also when the tool went on mutating (Stryker.NET does when fewer than half
of the tests fail). The mutation part is `None` when the tool wrote no report. A
tool that writes a mutation-testing-elements report is read with `parse_mte`, which gives `(mutants, unreadable,
nameless)`: a record whose fields are not of the schema's types (`mutation.record_problem`) is counted in
`unreadable`; when its id can be read its mutant is `Pending`, `result lost` (`Ignored` when its status reads so: out
of the plan, as the tool left it), else it is not listed and counted in `nameless` too, which the adapter reports as
`unlisted` (a mutant of the plan), unless its status reads `Ignored` (out of the plan: only `unreadable`); its
neighbours are read as before. Such a record measured nothing, whatever its status: `mte_mutants(..., broken=[])`
lists its mutants apart, so that a result of another source (StrykerJS's events) is never disputed by it. A document with no `files` object, or a file
entry that is no object or whose `mutants` is no list, is a `ValueError`. `gomutants.py` and
`stryker_js.py` are the shortest examples.

On interruption, StrykerJS's event recorder can contain measured results missing from its native
incremental report. The events can establish the outcomes in the interrupted run's report. An exact
retry reuses only matching verified results present in the native report and measures event-only
outcomes again.

Run the tool with `tool_pipeline(argv, ctx, stream, phase="main", filters=())`: it writes `$?` into
`ctx.exit_file` as before, its output (stderr too) through `filters` and
`progon_progress` into `stream` (a filter must pass each line on as it reads it: `tr` block-buffers what it writes
to a pipe and holds a slow tool's lines for hours; mutmut's carriage returns go through `mutmut_newlines.py`), and starts it through the runner's `progon_tool`, which appends the raw
status of that process (the one progon starts: a wrapper, the `dotnet` muxer) to `<ctx.exit_file>.status`,
one line per run, tab-separated: `phase exit <code> <epoch>`, `phase signal <N> <epoch>`, or
`phase unknown - <epoch>` when it cannot be read: without `/proc` the tool runs as a plain child and the exit
file holds its exit code as before; when the status of a process started through the holder could not be read
afterwards (its zombie gone, e.g. the runner being stopped), the exit file holds 125. Only the
process's wait status makes a `signal` line: an `exit 137` is `exit 137`, never signal 9. A tool run in
several steps names each (`cosmic_ray.py`: `progon_tool "<status>" baseline ...` and `... main ...`, before
their dumps); nothing else writes the file. The start is bounded (about 30 s): the tool's process waits at a gate
before it execs the tool, and ends by itself once the holder that started it is gone. A start that does not come
through (the pid not handed over, the holder lost) ends the holder, waits until that process is gone, so nothing of
it holds the tool's pipeline, and runs the tool as a plain child instead, `unknown`, with its exit code in the exit
file.

If a mutation console file cannot be opened or written, the runner records one
warning for that stream in `runner.log` and drains the remaining output so the
tool can finish and write its results.

### The place of a mutant (`progon/adapters/place.py`)

The hook `fingerprint(mutation, snapshot)` of `MutationAdapter` gives the mutants of the mutation part `collect`
returned their `fingerprint` ([model](model.md#mutants)). The run calls it right after `collect`, while the snapshot is
still there: `snapshot` is a `place.Snapshot` of the run's `src/` and working directory. What the hook needs of the
tool's report, `collect` leaves in a mutant's temporary `_place` (the hook does not read the report again); the run
removes every `_place` after the hook, whatever happened, so it never reaches `report.json`. The default hook does
nothing: an adapter without one works as before, and none of its survivors can be accepted. A hook that raises
leaves no mutant a fingerprint and a line in the mutation part's `notes`; the run's verdict is the same.

An adapter that reads a mutation-testing-elements report through `mutation.mte_mutants` gets each mutant's
`_place` from it (`mutation.mte_place`: the location's `start` and `end` as `[line, column]`, the tool's `source` of
the lines between them, and the replacement, `""` for `null`) and can take `mutation.mte_fingerprint` as its hook: a
span of the mutant's `file` with the area of the whole file. A mutant without an `end`, without the file's `source`
in the report or without a replacement gets no fingerprint. A tool's columns count what the tool counts:
`mte_mutants(..., columns=)` takes `mutation.UTF8` (gomutants: bytes) or `mutation.UTF16` (StrykerJS: JavaScript's
string units) and turns them into characters of the tool's own line, the end exclusive; a column inside a character
gives no fingerprint. An end at column 1 of the empty line after the file's last line end is the end of the file.

A mutation adapter builds its part of a mutant's fingerprint with `place.fingerprint(snapshot, file, change,
replacement, mutator, scope=None, python=False)`, from the run's snapshot: `place.Snapshot(root,
workdir)` is `src/` of the run and the run's working directory in it, and `file` the mutant's `file`. A file is read
without following a link: a link, a file below a linked directory, a missing file or one that is not UTF-8 gives no
fingerprint. `change` is a `place.Span((line, column), (line, column))` (1-based, the end exclusive, as
mutation-testing-elements' `location`) or a `place.Hunk([original line, ...])` (the lines a diff changes).
An adapter whose tool carries the file's text checks it against the snapshot's itself, as a whole and once per
file: `mutation.mte_fingerprint` gives no mutant of a file a fingerprint when the report's `source` of it is not the
snapshot's text to the character (an indentation, an edit outside the mutated lines, a line end).

The result is `{format, scope, mutator, area, position, fragment, gaps, replacement, tree}`, or `None`:

| Key | What it is |
|---|---|
| `format` | `place.FORMAT`, the form of this part; a fingerprint of another form never matches |
| `scope`, `mutator` | as the adapter gives them (`scope` is `null` when the tool knows none) |
| `area` | the binding area: `kind` (`function` or `file`), `digest` (`sha256:` of its exact text) and, for a Python function, `path` |
| `position` | `line`, from the area's first line (0 for that line); `start` and `end`, the columns of the span, or `whole_lines: true` for a hunk |
| `fragment` | the exact original text: from the span's start to its end, an end inside a line included; a hunk's lines from the first changed to the last, whole |
| `gaps` | a hunk's unchanged lines between its changed ones, as offsets from its first line; `[]` for a span |
| `replacement` | the exact replacement; `""` is a known deletion |
| `tree` | the file's path in the snapshot (working directory and `file`) |

A fragment or replacement longer than `place.TEXT_LIMIT` characters, or one starting with `sha256:`, is kept as its
`sha256:` digest, never cut. There is no fingerprint when the replacement is not known (`None`), when the change does
not lie in the file (a span past its line or the file's end, a hunk line past the end), or when there is no area.

The binding area is decided by `place` only. With `python=True` (mutmut, Cosmic Ray) it is the function the change
lies in: a `def` or `async def` that is not inside any function (it may be in a class or a compound statement), from
the `@` of its first decorator to its last line, by `ast` of the snapshot's text; a nested `def` or `lambda` belongs
to the function around it. A change outside every function (the module, a class body outside a method) or across a
function's first or last line has the area `file`. A file `ast` cannot read has no area, and neither has a function
when another function of the same file has the same text and the same path (two classes of one name with the same
method, a `def` defined again). Every other adapter has the area `file`, the whole file. Any edit inside the area
changes its digest, and so the fingerprint; an edit above a function that only moves it does not.

The path of a Python function is the compound statements around it, innermost first, up to the module: each
`{kind, header, branch}`, where `kind` is `class`, `if`, `while`, `for`, `async for`, `with`, `async with`, `try`,
`try*` or `match`; `header` the source text of its header (a class: its name, type parameters, bases and keywords; `if` and `while`:
the condition; `for`: target and iterable; `with`: each item's expression and target; `try`: each handler's type and
name; `match`: the subject, then the pattern and the guard (`""` without one) of the case the function lies in); and
`branch` is `body`, `orelse`, `finalbody`, `handler N` or `case N`. A function moved
whole into another branch, block or class keeps its text but changes its path.

### Partial results

A run can die among its mutants. What the tool wrote on the way is all there is: `collect` only reads files, nothing
runs after the runner died. The tool writes its results on the way (its own format) where the adapter turned that on,
and only where the tool's version and the project's settings allow it: the fragment decides before it starts the tool
and writes the decision to `<report_dir>/progon-channel.txt` (`base.CHANNEL_FILE`), one line, `enabled` or
`disabled: <reason>`; read back with `base.channel_decision(report_dir)`. A configuration the adapter does not know runs
the tool as before, without the channel, and `collect` says in one line that no partial result per mutant is
available. A project's own reporters and the ordinary run never break.

What the tool writes outside the report directory, under `repo/`, the adapter declares with `export_paths`: the
server adds those files to the results archive (`server/docs/protocol.md`, "Declared exports"). `collect` gets them as
an `Export`: `export.file("<path under repo/>")` is the local copy of a file that arrived whole, `None` for one that
was not exported, was skipped, or changed while the server read it, or is not the adapter's (the same directory holds
the files a profile declares with `files`, which no pattern of the adapter's matches); `export.listed(directory, "*.meta")`
lists the adapter's own files below a directory, never `export.root` itself; `export.result_changed(path)` says the same of a
file of `results/`; `export.incomplete_reason()` is the line for an export that did not arrive whole (a server that
does not take declared exports, a cut export, a limit reached, skipped or changed files).

`collect` returns `model.new_mutation(...)`: `completeness`, `source`, `plan_size` (M), `reused` (R), each mutant's
`pendingReason`, `bound_kernel_oom`, `unbound_signal`, `unreadable` and `incomplete_reason` (`model.md`, "Partial
results"). A `partial` for a cause none of the fields shows (a `Pending` mutant, `unlisted`, `unreadable`, a
`plan_size` the mutants do not add up to) carries `incomplete_reason`: the core reads a `partial` without one as
those fields' (a runner OOM-killed while the tool lived, profiles.md "Mutation: a process killed for memory").
Every adapter handles each class of input:

| Input | `collect` returns |
|---|---|
| the tool's final report, every mutant with a result | `complete` |
| the tool's final report with `Pending` mutants | `partial` |
| results per mutant written on the way | `partial`, with M from the tool's plan |
| the plan was not written | `plan_size: null`; `counter` (progon's count of done mutants) or `none` |
| a source that cannot be read, without identities | no mutant records, `none`, with the reason |
| an attempt was made, its result is lost | the mutant `Pending`, `result lost` |
| no attempt was made (in a run stopped at its timeout, a tool that does not say when an attempt starts leaves its attempts under way at the stop not told apart: its `incomplete_reason` says so) | the mutant `Pending`, `not reached` |
| nothing | `none` |

A mutant whose identity is not known is never made up: it counts in `unlisted`. A record cut in the middle (a line of
an event, an incomplete JSON) is not read; an unreadable record of a known mutant makes it `Pending`, `result lost`,
and counts in `unreadable`. Of several records of one mutant, the result is the last attempt with a reliable result;
two reliable records of the same attempt that disagree make it `result lost`. The final report goes before the
results on the way, and those go before the counter. A tool that does not write a result before its next attempts
(a cache written in batches, a channel that may lose events, a writer that queues its writes) may lose the last
results with no trace: each such loss is the adapter's documented limit (`profiles.md`), and a mutant of the plan
without its result is `result lost`, never a result inferred.

A mutant becomes `Pending` with `memory` or `signal` only on evidence bound to its own attempt: its tests died for
memory, or of a signal the tool did not send for its own timeout. Without such evidence its result stays as the tool
gave it. `bound_kernel_oom` is how many attempts have bound evidence of a kernel OOM kill: one such evidence explains
exactly one kill by the kernel; evidence that a managed heap ran out does not count and explains no kernel kill;
retries of one attempt count once. The core compares it with the kernel's OOM kills the runner journaled during the
mutations (`unbound_oom`). `unbound_signal` is true when a signal kill was seen that no attempt is bound to; the summary
then says that Killed and Timeout results may be affected by signal kills.

For a diff run (a run without targets, `--since` and `--full`, or `--since REF`), `apply_since` receives
`{"ref", "base", "changes", "deletions", "implicit"}`
(`deletions`: per file, the new-side lines after which lines were only removed,
0 before the first line): either turn `changes` (line ranges) into the tool's own targets, or set
`selection["since"] = {"ref", "base", "needs_patch": True, ...}`. With
`needs_patch`, or with a line selection (`selection["lines"]`), the runner
script gets the stage `since` before the fixtures and `since-repo` after
`preparation`: the snapshot at `/work/repo` becomes a git repository whose tag
`progon-since-base` (`since.BASE_TAG`) is the base of the change, and the
fragment runs in `ctx.workdir` inside it. A change with nothing the tool mutates raises
`errors.NothingToMutate` (the verdict `NOT GREEN (nothing to mutate)`, exit 1, before any VM), not `UsageError`.

For `--split`, `split_units` returns the targets the caller named (without those
`shared_target` marks, such as `!` exclusions, which `part_selection` adds to every
part), also with `--since`. Without named targets the base refuses a diff run (the
default without targets, and `--since`), and otherwise (`--full`) calls `enumerate_units`;
the shipped adapters override it and divide the changed units of a diff run (see
`gomutants.py`, `stryker_js.py`), and an adapter that cannot list them without the tool keeps refusing. Override `enumerate_units` when the tool's
default units can be listed from the snapshot's files (`files` maps snapshot paths
to local paths; see `gomutants.py`), and `split_units` when `--since` selects units
(see `stryker_js.py`). Never guess what the tool would select: refuse instead.

## Checklist for a new adapter

1. A sample project under `tests/samples/<name>` that produces every outcome
   the adapter maps (pass, fail, skip, crash or timeout, build failure).
2. Run it through progon on the VMs with `--keep`, and copy the real reports and
   stream into `tests/fixtures/<name>`.
3. Tests for `collect`, the narrowing and the awk filter against those fixtures.
4. A section in [profiles.md](profiles.md) with the options, selection and
   narrowing, and its terse form in [project-setup.md](project-setup.md).
5. Its project in the acceptance set ([e2e/README.md](../../e2e/README.md)): a profile `e2e/.progon/<name>.toml`
   that uses the tool's latest version and prints it, and `e2e/expect/<name>.toml` with the outcomes its tests are
   designed to give, written before the first run, and each of its rows in `e2e/matrix.toml`. `e2e/run.sh` refuses
   to run while an adapter has no project, or the matrix and the expectations disagree.
