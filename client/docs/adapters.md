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
| `parse_narrowing(args, profile)` | at the command line | the selection of this run; raise `UsageError` for arguments the profile does not allow |
| `describe_selection(selection)` | for output | a short text |
| `snapshot_extras(profile, selection, src)` | after the snapshot is complete, before the script; optional | `{name: bytes}` added to `/work/repo/.progon-run/`; may note in `selection` what the fragment needs; raise `UsageError` when a file cannot be made |
| `environment(profile, ctx)` | script generation | extra environment for every stage |
| `preparation(profile, ctx)` | script generation | shell commands before the profile's own `prepare` |
| `state_files(profile)` | run preparation, script generation | plain names of the files that hold the tool's incremental state between runs; `[]` (default) for none |
| `test_fragment(profile, selection, ctx)` | script generation | shell that runs the tests in `ctx.workdir`, writes reports to `ctx.report_dir` and the native exit code to `ctx.exit_file` |
| `finalize_fragment(profile)` | script generation; optional | shell lines of a `finalize` stage after the test stage (the fenced wrapper's checks, `base.FENCE_FINALIZE`); default none |
| `progress_awk()` | script generation | an awk program for live progress, or `None` |
| `collect(report_dir, options, selection)` | after the run, locally | `(tests, stages, mutation)` |
| `check_targets(selection, profile, files, hidden)` | mutation adapters, at the command line and in `progon check` | `(selection, notes)`; raise `UsageError` for a target that matches nothing in the snapshot |
| `apply_since(selection, since, profile)` | mutation adapters, `--since` | the selection aimed at the change |
| `split_units(selection, profile, explicit, since, files)` | mutation adapters, `--split` | `[(target, weight)]` to divide; raise `UsageError` when the units are not known without the tool |
| `enumerate_units(selection, profile, files)` | mutation adapters, `--split` without targets and without `--since` | the default units, or `UsageError` (the default) |
| `shared_target(target)` | mutation adapters, `--split` | whether a target belongs to every part (an exclusion) |
| `part_selection(selection, targets)` | mutation adapters, `--split` | the selection of one part |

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
- Incremental state: when `state_files` names files and the profile keeps state
  (`incremental` is not `false`), `ctx.state_dir` (`/work/results/progon/state`)
  is set and holds the files as the last run left them; on the first run and with
  `--fresh` it is empty, and the tool writes the state for the next run there. The
  fragment points the tool at them there and the tool rewrites them. `ctx.state_dir`
  is None only without state files or with `incremental = false`: the fragment then
  runs the tool without incremental state. The core only copies these files
  (`progon/state.py`); see ["Incremental state"](profiles.md#incremental-state).
- Counts are never taken from console totals. A run that executed nothing is not green;
  the core enforces this from the records `collect` returns.

## Live progress

`progress_awk()` returns a program that the runner runs as a filter between the
test command and its stream log, as `awk -v P=<dir> -v SUFFIX=<suffix> -f prog`
(with `-W interactive` under mawk, which otherwise buffers its input). It must:
- copy every input line to stdout unchanged and call `fflush()` per line.

A test adapter's filter also:
- rewrites `P "/counts" SUFFIX ".tsv"`: one line per suite,
  `suite<TAB>passed<TAB>failed<TAB>skipped<TAB>finished`, where finished is `1`, `0`
  or `-` when the tool does not report it;
- appends `suite<TAB>test` to `P "/failures" SUFFIX ".tsv"` at once when a test fails
  (`close()` the file after each write).

A mutation adapter's filter writes instead:
- `P "/mutants.tsv"`, rewritten: `done<TAB>total<TAB>survived`, where `done` is an
  integer and `total` or `survived` is empty when unknown;
- optionally `P "/survivors.tsv"`, appended: `file<TAB>line<TAB>mutator<TAB>replacement`
  per survivor as soon as it is known (empty fields when unknown), which
  `progon show <run> --survived` reads while the run goes on.

An adapter without a filter (`progress_awk()` returns `None`) may write the same
files from its fragment; the shell adapter does.

The core polls these small files and prints aggregate lines; adapters never
print progress themselves. `console_file` names the file under the report
directory that the fragment writes the tool's console to; while the test stage
runs, its last line is the stage's activity in heartbeat lines and `progon status`
(the build inside `dotnet test`, a mutation tool's initial run). A tool that writes progress only to a log file can
run a monitor loop in its fragment instead (see `stryker_net.py`).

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

**The test fragment**, here with `parallel = 1` and `test_timeout_seconds = 600`:

```sh
mkdir -p "/work/results/go"
{ go test -json -timeout 600s -p 1 -run TestSearch ./internal/search/ 2>"/work/results/go/stderr.txt"; printf '%s\n' "$?" > "/work/results/progon/test-exit"; } | progon_progress > "/work/results/go/test.jsonl"
```

`-timeout` is always set from `test_timeout_seconds`, so a hanging test costs
one test binary's timeout, not the whole run; `-p` only when `parallel` is set.

**Progress.** `go_progress.awk` reads test2json events: a terminal event of a
test updates its package's counts, a failure is appended to `failures.tsv`, a
terminal event without a test marks the package finished. It applies the same
counting rule as the model: a test with subtests counts only if it failed on
its own.

**Collection.** `parse_events` builds one CTRF record per test, with:
- the assertion lines (`file.go:N: message`) as `message`, the first as `filePath`/`line`;
- for a panic or a `-timeout`, `trace` reduced to the panic header and the test's own
  goroutines (`own_goroutines`), and `rawStatus` `timeout` for the hung test;
- `(build)` records with compiler output for packages that failed to build, and
  `(package)` records for packages that failed without a failing test (`TestMain`);
- `extra.hasChildren` / `extra.descendantFailed` for the subtest tree.

**Tests.** `tests/test_go_adapter.py` parses the unmodified `go test -json`
stream of `tests/samples/go-edge`; the expected outcomes follow from what each
sample package is written to do. `tests/test_go_progress_awk.py` runs the real
awk filter through the generated shell function.

## Mutation adapters

Derive from `MutationAdapter` (`progon/adapters/mutation.py`): it provides the
`workers`, `worker_memory_mib`, `install`, `args` and `since_paths` options (see
[Mutation adapters](profiles.md#mutation-adapters)) and target narrowing.
`collect` returns `(tests, [], {"tool": name, "mutants": [...]})`, where
`tests` are the tests that failed in the tool's own initial (unmutated) test run,
built with `initial_failure` (rawStatus `initial-run`) from the tool's console or
log; that makes the run a test failure (exit 1) rather than an infrastructure
failure, also when the tool went on mutating (Stryker.NET does when fewer than half
of the tests fail). The mutation part is `None` when the tool wrote no report. A
tool that writes a mutation-testing-elements report is read with `parse_mte`;
`gomutants.py` and `stryker_js.py` are the shortest examples.

For `--since`, `apply_since` receives `{"ref", "base", "changes"}`: either turn
`changes` (line ranges) into the tool's own targets, or set
`selection["since"] = {"ref", "base", "needs_patch": True, ...}`. With
`needs_patch`, or with a line selection (`selection["lines"]`), the runner
script gets the stage `since` before the fixtures and `since-repo` after
`preparation`: the snapshot at `/work/repo` becomes a git repository whose tag
`progon-since-base` (`since.BASE_TAG`) is the base of the change, and the
fragment runs in `ctx.workdir` inside it.

For `--split`, `split_units` returns the targets the caller named (without those
`shared_target` marks, such as `!` exclusions, which `part_selection` adds to every
part), also with `--since`. Without named targets it refuses `--since`, and
otherwise calls `enumerate_units`. Override `enumerate_units` when the tool's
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
