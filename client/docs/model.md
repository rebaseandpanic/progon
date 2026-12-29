# The normalized result model

Every finished run produces `report.json` in its run directory. Adapters fill
it; the core summarizes and shows it. Schema identifier: `progon/1`. A command
refused before a run was prepared (exit 64), or a supervisor killed before it
wrote the file, leaves no report.

A small, complete example (a Go mutation run with a fixture):

```json
{
  "schema": "progon/1",
  "meta": {"run_id": "api-mut-20261115-161000-1a2b", "project": "api", "kind": "mut", "adapter": "gomutants",
           "selection": "./calc", "progon_version": "0.6.24", "targets": ["./calc"],
           "vm": "vm1", "grant_id": "60c929563207485ca00ee70d3aae9b42", "cleanup": "released", "seconds": 84,
           "snapshot": {"repositories": [{"path": "/home/me/api", "dest": ".",
                                          "head": "4f1c2e9a7d3b5c8e1f0a2b4c6d8e9f1a3b5c7d9e", "dirty": false,
                                          "files": 120}], "files": 120, "bytes": 51234},
           "state": {"restored": ["gomutants-cache.json"], "saved": ["gomutants-cache.json"]},
           "broker": {"refused": 1, "by": [["docker_api_error", 409, 1]], "relay": null,
                      "benign": [["not_found", 404, 2]],
                      "last": "2026-11-15T16:11:25+00:00",
                      "first": {"code": "docker_api_error", "http_status": 409, "message": "POST /containers/create: conflict",
                                "details": null, "at": "2026-11-15T16:11:25+00:00"},
                      "latest": [{"code": "docker_api_error", "http_status": 409,
                                  "message": "POST /containers/create: conflict", "details": null,
                                  "at": "2026-11-15T16:11:25+00:00"}],
                      "dropped": false,
                      "containers": [{"name": "pg", "image": "postgres:17", "state": "exited", "exit_code": 137,
                                      "oom_killed": true, "removed": true}],
                      "containers_dropped": false}},
  "stages": [{"name": "fixture", "status": "ok"}, {"name": "test", "status": "ok"}],
  "results": {"tests": []},
  "mutation": {"tool": "gomutants",
               "mutants": [{"id": "calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1", "file": "calc/calc.go",
                            "mutatorName": "CONDITIONALS_BOUNDARY", "status": "Survived",
                            "location": {"start": {"line": 5, "column": 7}}, "replacement": "<="}]},
  "baseline": null
}
```

`meta` always has `run_id`, `project`, `kind`, `adapter`, `selection`,
`snapshot`, `progon_version` and `seconds`. Once a VM was contacted it also has
`vm`, `grant_id` and `cleanup` (the grant's final state, or
`release failed: <code>`). `vm` is the run's label, such as `vm1`. When recorded, `vm_host` is the configured
hostname or IP address without the SSH user. Text output includes it beside the label. Optional: `targets` (mutation targets), `since_files`
(the files a `--since` change touched), `vm_notes` (the summary lines about
skipped or silent VMs), `warnings` (lines the summary prints as `WARNING: ...`, a split's group summary as
`WARNING: part <N>: ...`),
`ignored_tests` (how many tests the profile's test policy ignored), `image_build` (a kind with `image_build`, once
its image stage gave an outcome: `final`, the kind's folder; `state` `succeeded` or `failed`; `seconds`, the whole
stage; `images`, the reported folders of the chain in neighbours-first order, with
`{folder, key, result, seconds, image_id, registry_checked}` and `result` `built`, `present` (the VM had it) or
`waited` (another run on the VM built it). An absent or unrecognized result is null and appears as `unknown`
in the summary. A final-key cache hit can omit ancestors and report only the final folder. A failed stage reports
folders finished before the failure. Older servers can omit those folders and the duration, which appears as an
empty `images` list and null `seconds` in the report;
`error` of a failed stage, else null, `{code, message, folder, step, mode, tail}` with at most 20 lines of at most 200
characters. Registry errors may also include `ref` and `registry_message` from the server. The text view
`progon show <run> --infra` displays that diagnostic. `logs`, `{folder, size, kept, complete}` of each folder's build log read into `image/<folder>.log` of the
run directory (`kept` counts bytes saved locally); `log_incomplete`, the folders whose log could not be retrieved
or saved in full; the summary's `image <folder>: ...`
lines), `image` (the image the run used: `reference`, the
profile's; `id`, the image the server answered, which the run started from (with `image_setup` the image built from the
base); `digest`, the registry digest of that image (with `image_setup`, of the base)
`name@sha256:...`, null for an image without one or from a server before digests; `checked_at`, when the server last
checked the tag with its registry; `refreshed`, that check found a newer image; `check_failed`, why the registry could
not be asked: the run used the image the VM had; the summary's `image:` line says the same; absent for a kind with
`image_build`, whose image is in `image_build`), `tool` (present when the
adapter knows the version of the tool the run used, as the runner recorded it: `{name, version}`, the adapter's name
and the tool's version line, at most 80 printable characters; the summary's `tool:` line), `release_debt` (a release
that failed: `grant_id`, `vm`, `kept` whether a release debt was kept on this machine for the next
progon command, `expires` when the grant ends on the VM, epoch seconds, or null, and `lease_known`: true when that is
the lease the VM said, false when it is an estimate: an activation deadline, or the run's timeout after a start whose
answer was lost, without the VM's lease grace), `state` and
`broker` (below). `mutation` is `null` for a test
run or when the tool wrote no report; `baseline` is `null` without
`--baseline-without`, else `{holds, line, fail_to_pass, without: {passed, failed,
skipped}, tests_without}` (`holds`, `line` and an optional `skip_reason` when the baseline did not run). It holds
when the run is green with the patch, red without it, and `fail_to_pass` (the tests that passed with the patch and
fail without it; a failed subtest stands for its test) is not empty: failures without the patch that no test of the main run answers for are
named in `line`, which says it does not hold. When either run has a test named only by where its line stands
(`extra.unsure`: unittest's text read without the runner's records), the two runs cannot be matched surely:
`undecided` is true, `holds` false, `fail_to_pass` empty, and `line` says `CANNOT TELL` and names those tests.
If the legacy gomutants diagnostic leaves only the shutdown reserve before the comparison starts,
`holds` is false and `skip_reason` is `diagnostic_budget`. The confirmed main failure remains the verdict.
If the comparison starts after that diagnostic and reaches the run deadline, a confirmed main baseline failure
keeps the `FAILED` verdict. The comparison has `holds: false`, `undecided: true`, `timeout: true`, an empty
`fail_to_pass` list, a deadline reason in `line` and the path to its log in `log`.

`meta.state` is present for a `--full --baseline` run of an adapter with incremental state (see
[profiles.md](profiles.md#incremental-state)): the files given to this run from an
earlier one (`restored`), how many kept results other than Killed and Timeout were dropped from them before the run
(`dropped`: the client's count, for gomutants, StrykerJS and Stryker.NET; Cosmic Ray carries only its killed results
over in the runner, timeouts among them, and says how many in its stream), and the files kept from it (`saved`); `refused` lists the entries not kept and why (a state directory that did not arrive whole, a failed collection, a run
in which processes were killed for memory during the mutations without evidence bound to a mutant (`unbound_oom`), or
by a signal no evidence binds to an attempt (`unbound_signal`), or with mutants the report could not identify or
read (`unlisted`, `unreadable`): the next run starts from the state kept before, an entry whose mutants this run did not measure the adapter could not
drop). A `Pending` mutant is never kept as measured: the adapter drops it from each entry before it is kept, and the
next run tests it again.

`meta.resume` is present when an interrupted mutation run or a completed split part saved a checkpoint. Its `key`
contains the source and selection fingerprint and the resolved image ID. `measured`
counts the measured outcomes considered when constructing the checkpoint. `scope` identifies the original
selection when StrykerJS can reuse the checkpoint across a change in partitioning.
`planning` identifies the source files and original selection before partitioning. `group`, `parts`, and
`complete` identify the partition and mark parts that already finished.
`meta.resume_restored` says whether the client gave the runner a checkpoint.

A StrykerJS budget refusal sets the test stage's `cause` to `mutation_budget_exceeded`.
The partial mutation plan includes the estimated wall-clock `seconds_per_mutant_estimate` for the
requested concurrency, `budget_mutants` (the number of mutants whose tests informed the projection),
and `budget_recommended_parts` (the advised number of parts, or 0 when the advice is to raise the timeout).
Older client reports may omit the recommendation. `budget_remaining_seconds` is present when the reporter
recorded it. The planner uses the
difference from the original timeout to estimate setup time for a later run.
StrykerJS runs with the budget reporter record `mutation_setup_seconds` and
`mutation_execution_seconds` in the mutation result when timing was available. Setup ends when StrykerJS
has planned the mutants. Execution lasts from the plan to the mutation report or, for recovered events from an
interrupted run, to the runner's stop timestamp when it observed the tool still running.
`meta.mutation_test_seconds` records the elapsed test stage, when the runner wrote both timestamps.

`meta.broker` is a digest of the grant diagnostics progon reads with the
server's `diagnostics` once it has released the grant, when the release has
recorded the last state of every container it removed (kept as
`server/diagnostics.json` in the run directory, which a green run without
`--keep` removes):

- `refused` and `by` (`[code, http_status, count]`): the Docker requests of the
  runner that the broker refused, by error code and HTTP status; `benign` the same
  for routine refusals, counted apart: a request whose client went away
  (`client_disconnected`), `not_found` (the Docker CLI meets it on the first
  `docker run` of an image the grant has not used, and before it creates a
  network or volume) and the Docker CLI's `ping`. The summary names only the
  others.
- `relay`: `{events, connections}` of the mapped-port relay's refusals (`port_relay`), `null` without one: each
  `relay_busy` event, one of `refused` and `by`, stands for a burst of refused connections; `connections` is their sum
  over the events the server kept (a lower bound when `dropped`). The text lines name them apart from the requests.
- `first`, `latest` (one per row of `by`), `last`: the earliest reported refusal,
  the latest of each code, and the time of the latest, as
  `{code, http_status, message, details, at}`; `null` or empty when none. `details`
  is the refusal's object of names and numbers as the server kept it (e.g. the
  `used_cpu`, `requested_cpu`, `limit_cpu` and the same `_memory_bytes` of
  `budget_exceeded`), `null` when it has none or the server keeps none; kept as it
  came (the text lines show what is not printable in it as spaces).
- `dropped`: older events were dropped.
- `containers`: the last recorded state of each container of the grant (name,
  image, Docker state, exit code, OOM kill, whether it was removed): live while the
  container exists, else as progon-server recorded it when it last reconciled the
  grant, when the broker removed the container or when the release did. A
  container created and removed between two of those (e.g. `docker run --rm`) is
  not listed. `containers_dropped`: the list was cut. `oom_killed_total` and
  `last_oom_container`: how many containers of the grant were OOM-killed over its
  whole life, and the latest one's name; `null` from a server without them.

When the final read is missing (it failed, or the run was stopped before it), the
digest is the one of the last read during the run, with `"live": true`. It is
absent when neither exists (for example, no grant was made).

While a run is going, progon reads the same diagnostics after a `wait` and a
`live` read, at most every `max(progress_interval_seconds, 30)` seconds, and keeps
the digest in the run's live state, under `broker`.

`meta.death`, for a run that ended before its tool: `{cause, observations, tool_exit, tool_status, container_exit,
finished_at}`. `cause` is one of `timeout`, `cancelled`, `stopped by the broker`, `stopped after an OOM kill during
mutation startup`, `runner killed for memory`,
`tool killed for memory`, `tool killed by signal <N>`, `undetermined (exit <code>)`; `observations`, what went with it
(a stop that came after the tool's own end, processes killed for memory without a proven victim). `tool_exit` is the
tool's exit code, `tool_status` the raw status of its process (`exit <code>`, `signal <N>`), `container_exit` the
runner container's exit code, `finished_at` when it ended; each one is `unknown` when the run could not establish it.

A mutation run has `meta.death` when the client stopped it (timeout, cancel, a broker refusal with
`broker_refusal = "fail"`, or an early mutation OOM kill), its runner died during or before the test stage (in a stage it had begun and not ended),
the tool's process died of a signal (the runner then still ends the stage), or the test stage ended with the tool's
exit other than 0 while mutants of the plan were not run (`not reached` or `result lost`, or unlisted): the cause is
then `undetermined (exit <code>)` (a launcher, `npx` or `dotnet`, passes its child's death on as an exit code). A runner that died without a memory
journal at all gets `memory measurement unavailable` next to the cause. The main cause: the client's stop, when the
server confirmed it (its answer says `stopped: true`) and the stop found the tool still running (`progon/stop.txt`, which
the runner's stop writes first: `<epoch>\t<running|exited|unknown>`: `running` when the tool's process, by the pid it
handed over, is alive, `exited` when it has a `main` status line or is a zombie, else `unknown`, which orders
nothing), the tool had ended with 0, or the test stage
had ended (a timeout or cancel after the tests is still `timeout` or `cancelled`). Otherwise, when the tool died first
(a signal, a non-zero exit), the stop found nothing, or its outcome is not known (no answer to `stop`), the cause is the
tool's end, and the stop is an observation. The tool's end is `tool killed by signal <N>` only from its process's wait
status, never from an exit code of 128+N; else `undetermined (exit <code>)`, the tool's exit code, else the
container's. A kernel OOM kill in the runner's own scope (its memory journal counted one, or Docker marked the
runner container OOM-killed) gives the observation `processes killed for
memory`; an OOM kill of another container of the grant (a fixture) stays in the infrastructure diagnostics. The verdict
and exit code come from the stages and results.

`meta.runner_memory`, the runner's memory journal (below, `memory.tsv`) read back: `{state, peak, limit, oom_kills,
oom_kills_test}`. `state` is `final` (the reading after every process of the runner was stopped), `last_known` (the
runner died before that: the last reading it wrote), `unavailable` (the journal was begun, no reading was written) or
`none` (no cgroup v2 memory files: nothing measured). `peak` and `limit` in bytes, `limit` `max` when the container has
none; `oom_kills`, the kernel's OOM kills in the runner's cgroup over its life (from the `final` reading only),
`oom_kills_test` those during the test stage: the growth of `oom_kill` from `phase test begin` to `phase test end`, or
to the last reading when the stage did not end; null when not known.

`meta.runner_cpu`, the runner's CPU journal (below, `cpu.tsv`) read back: `{state, scope, seconds, periods,
throttled, throttled_share, throttled_seconds, pressure, host_pressure}`. `state` is `measured`, `unavailable` (the
journal was begun, but there are not two readings to take a difference of, or it is damaged: no runner's header, more
than 64 KiB) or `none` (no cgroup v2 CPU files: nothing
measured). `scope` is the stage read (`fixture`, `since-repo`, `since`, `preparation`, `test`, `finalize` or `baseline`; a stage of
another name is not read): the one that timed out, else `test`, from `phase <stage> begin` to `phase
<stage> end`, else to the last reading after it; or `runner` (a runner that never began that stage: its first reading
to its last), `seconds` its length. `periods` and
`throttled` are the CPU periods (100 ms) of the span in which the runner had work and in which it was held at its own
CPU limit (`cpu` of the profile), `throttled_share` the second over the first, `throttled_seconds` the time its tasks
were held (summed over the CPUs); null without a CPU limit or without a period. `pressure` and `host_pressure` are the
shares of the span in which a task of the runner, and a task anywhere on the VM, waited for a core (PSI `some`); null
without PSI or for a span under 10 s (the readings carry whole seconds). A share is at most 1.

The summary of a run that timed out or failed (`TIMEOUT`, `FAILED`, `NOT GREEN`, ...) names the CPU in one line,
`cpu: ...`, read over the stage that timed out, else over the tests (a reading of another stage, or of the whole
runner when the journal has no reading of that stage, names nothing):

- `the run hit its own CPU limit in X% of its CPU periods (throttled; cpu in the profile)` when X is more than 25,
  over a span of at least 10 s with at least 100 periods (a few periods held say nothing of the run);
- else, when the run is known not to be at its limit (X at most 25) and P, its own cgroup's pressure, is more than
  25: `the VM was CPU-saturated: the run's tasks waited for a core P% of the time below its own CPU limit, the VM's
  Q%` when Q, the VM's pressure, is more than 25 too, else `the run's tasks waited for a core P% of the time below
  its own CPU limit (the VM's: Q%)` (`unknown` without the VM's PSI): the run's tasks may have shared the cores they
  had among themselves.

The percentages are compared as printed, in whole percent. A run that does not use its whole limit still has some
throttled periods (a single busy thread at `cpu = 1`: about 15%, with almost no time held), which the first threshold
stays above; a run at its limit makes the VM's tasks wait too, so it is named for its limit alone. The VM's pressure
alone is no evidence about the run (the load of other runs, a test waiting for a service), so only `show --infra` has
it. `show --infra` (and `"runner_cpu"` of `show --infra --json`) always has the runner's CPU when there is a journal:
`runner cpu over the tests (S s): throttled in X% of CPU periods (N of M, T s); its tasks waited for a core P% of the
time, the VM's Q%` (`the <stage> stage` for another stage, `the whole runner` when the journal has no reading of the
stage, `unknown` for what was not measured), `runner cpu: not measured (no cgroup v2 CPU files)` or `runner cpu:
measurement unavailable`.

`meta.unbound_oom` (present only when true; `mutation.unbound_oom` of a run with a mutation part) is true when `oom_kills_test` is more
than `bound_kernel_oom` (0 without a mutation part); such a run keeps no state, whatever its results: each attempt the adapter binds to
a kernel OOM kill explains one kill, the cgroup's count says nothing of which process the kernel killed, and kills
before the test stage (the preparation) do not count.

`meta.export`, the files the adapter declared out of `repo/` for the server's archive: `{declared, server_unsupported,
marker}`: the patterns, whether the server does not take them (none were sent), and the server's
`.progon-export/export.json` as read (`server/docs/protocol.md`, "Declared exports"), `null` when the archive did not
have it; with the profile's `files` the marker is restricted to the adapter's own patterns (what they matched,
skipped and changed; a limit reached or a failed export concerns both, and skipped files the marker does not name
count for both).

`meta.files` (present when the kind declares `files`; client/docs/profiles.md, "Project files"): `{declared,
server_unsupported, dir, total, files, unmatched, skipped, incomplete, not_placed}`: the patterns (relative to the workdir),
whether the server does not take declared exports (none were sent), the local directory the files are in
(`results/<adapter>/files`, or `files` of the run directory when the run wrote that directory itself; `null` when no
file came), how many files, the first 1000 as `{path, bytes, snapshot}` (the path in the workdir; `snapshot` true when
the file has the bytes of the snapshot's file at that path; `changed: true` when it changed while the server read
it), the patterns that matched nothing, the files the server skipped as `{path, reason}` (`symlink`, `hard link`,
`netrc`, ...; the ones its marker names; also a place on the way to them the server did not enter, a link
where a directory could be or a directory it could not open, with a final `/`, as its path in the tree when it is the
workdir or above it; a skipped file counts only for the patterns it matches, and a place counts also for a pattern that matches it itself (a link `logs` for `logs` and `logs/*.log`: one skip); a server before export `format` 2 names a directory it could not open without the final `/`, and such an `unreadable` entry counts as that place too), why the files did not all arrive whole (`null` when they did) and why they
were not put in `results/<adapter>/files` (`null` when they were; with `dir` set they are in the other place).

An explicit `--group` part whose mutation selection contains no changed code still has a report and a run id.
Its `meta.nothing_to_mutate` gives the local reason, and the empty results carry an exit 1 verdict. It did not
request a grant.
When a part reports mutation data, the group summary infers why no mutants ran only from complete records.
A finished part with invalid stage, test or mutation details is reported as a collection failure.
In `show <group> --failed --json`, a synthetic collection stage can include a `reason_code`.
`unreadable_report` means a finished part has a missing or unreadable cached report.
`supervisor_not_started` means the part failed to launch, and `supervisor_lost` means it has no result and its
supervisor is no longer present. The stage also carries a human-readable `reason`.
Its siblings' results are still available in the group summary and in filtered group views.
The `--infra` and `--build-log` views also continue with the readable parts
when another part has malformed optional diagnostics. If a readable cached
report omits its own run ID, `--infra` uses the ID from the group.

## Tests

Test records follow [CTRF](https://ctrf.io) test objects. Every record has
`name`, `status`, `duration` and `suite`; the other fields are optional:

| Field | Meaning |
|---|---|
| `name` | test name as the tool reports it, e.g. `TestSearch/empty_query` |
| `status` | `passed`, `failed`, `skipped`, `pending` or `other` (CTRF statuses); `other` means incomplete |
| `duration` | milliseconds |
| `suite` | list of suite names, outermost first (Go: `[package]`) |
| `message` | assertion lines, compiler errors, or the panic line; for a skipped test, the tool's skip reason (Go and pytest keep its `file:line:`), absent when the report records none (Jest, a bare JUnit `<skipped/>`) |
| `trace` | the stack or details the tool reports: for Go a panic or timeout reduced to the panic header and the test's own goroutines; Jest, TRX and JUnit also give it for an ordinary failure |
| `filePath`, `line` | first assertion location, or the first stack frame inside the snapshot, when known; a place inside the snapshot is a path from the repository root (of the source at `dest = "."`) where the adapter can tell its directory; otherwise the path as the tool printed it (a file outside the snapshot, a Go run without its package listing) |
| `rawStatus` | the tool's status, or one progon sets: `timeout`, `build-failed`, `package-failed`, `file-failed`, `crashed`, `incomplete`, `count-mismatch`, `no-tests`, `no-report`, `skipped` (made a failure by `skipped = "fail"`), `initial-run` (failed in a mutation tool's initial test run), `flaky` (passed after a failed attempt), `todo` (a Node todo test, counted as passed), `stopped` (what a stop of the run ended: the shell adapter's script `<script> (stopped)`, a report it cut off while it was written `(report) <path>`) |
| `extra.output` | the last output lines of the test (Go: up to 50, without a goroutine dump) |
| `extra.timeoutScope` | `suite` for one unittest discovery invocation or `file` for one unittest file |
| `extra.lastActiveTest` | the id of the test last seen running when a unittest suite timed out, when available |
| `extra.parent`, `extra.hasChildren`, `extra.descendantFailed` | the subtest tree (Go) |
| `extra.subtestOf` | the test a Python `subTest` belongs to |
| `extra.parentTest`, `extra.parentTestId` | the full name of the outermost test (not a `describe`) a Node subtest (`t.test`) runs under, and that test's id in its file's process: two tests of one name are two tests |
| `extra.unsure` | a unittest test read from the text, named only by where its line stands |
| `extra.attempts`, `extra.flaky` | how many times a retried test ran, and whether it passed after a failed attempt (JUnit `flakyFailure`/`rerunFailure`: Surefire, nextest) |

**Counting.** A test with subtests is a container: only its leaves count. It
counts by itself only when it failed while none of its subtests failed (a
failure reported by the parent is never lost). So a parent whose subtests were
all skipped counts as nothing, and its subtests count as skipped.

**In the summary.** Each counted failed test has a line `FAIL <suite> <name>[ [<rawStatus>]][ at
<filePath>:<line>][: <first message line>]`: the status in brackets only for `timeout`, `build-failed`,
`package-failed`, `file-failed`, `crashed`, `incomplete` and `initial-run`; the place when the record has both
`filePath` and `line`. A first message line that starts with the same place (the same file, by its path, the tool's
short name of it as Go's `x_test.go:12:`, or its absolute path in the snapshot, `/work/repo/<path>`, as a compiler's `file:line:column:`;
and the same line) loses it, its column going to the place; a file of the same name in another directory, or an
absolute path outside the snapshot's root that ends in the same path, is another place, kept in the message; a place alone on that
line gives way to the message's next line. The failed subtests of one test in one suite (`extra.subtestOf`, a Node test by `extra.parentTestId`, a
Go subtest's top-level test; a Node subtest that failed by itself too) share one line at the place of the first one: `FAIL <suite> <test>: N subtests failed,
first: <the first one's line after the suite>`. At most 30 such lines; the rest is `... N more failure(s): progon
show <run> --failed`, N counting tests.

Synthetic records carry failures that belong to no test, named after what
failed, for example Go's `(build)` (the compiler output) and `(package)`
(`TestMain` exiting non-zero), .NET's `(build)` and `(hung test)`, Jest's
`(file)` for a file that did not load, and unittest's `(suite)` for a
discovery invocation that exceeded its timeout.

## Mutants

`mutation` is `{"tool": <name>, "mutants": [...]}`, plus `notes` (lines the
summary prints under the mutation line) when the adapter has any. Mutant records
follow the Stryker mutation-testing-elements report schema: `id`, `mutatorName`,
`status` (`Killed`, `Survived`, `NoCoverage`, `CompileError`, `RuntimeError`,
`Timeout`, `Ignored`, `Pending`), `location.start.line`, plus `file` (the path the
schema keeps as a key of `files`); optional: `location.start.column`,
`replacement`, `statusReason`, `sourceLine`, `fingerprint`, `diff`.

`diff` (mutmut) is the whole change of a `Survived`, `NoCoverage` or `Timeout` mutant as mutmut gives it, a unified
diff from its `--- ` line, taken on the VM while mutmut's `mutants/` still exists (it does not outlive the run):
`replacement` holds only the first line it adds. It is kept whole, whatever its length. The diffs come from the
place helper's `located.json`, written after `mutmut results`, whichever of `results.txt` and mutmut's `.meta` gave
the statuses; a mutant whose lookup failed there takes the diff a take while mutmut ran had of it, in the same file.
When it is missing (the run ended before it: its timeout, a cancel, a death), cut, or changed while it
was read, they come from `located-live.json`, where the helper adds the place, the source line and the diff of every
undetected mutant while mutmut runs (every 60 s) and once more when a stop ends the run (for a mutmut version whose
`.meta` progon reads, without `options.wrapper`, and with a server that takes declared exports, which bring mutmut's
`.meta`; only the `.meta` of the files mutmut mutates, when the runner recorded them; mutmut's own lookup of every
mutant first, then `mutmut show`, 30 s each, for the ones it gave none of): such a mutant has its line,
`sourceLine`, `replacement`, `diff` and fingerprint as in a finished run (a lookup that failed is tried again at the
next take). The file keeps each mutant's exit code too: one whose `.meta` did not reach the client whole (the stop
cut it while mutmut rewrote it, or the export left it out) is still listed with its status from there
(`statusReason` says it was taken while mutmut ran), and the data is `partial`. An undetected mutant measured after
the last of those, or whose lookup failed then (`progon/loop-mutants.log` while running,
`locate-live-errors.txt` at a stop), has no `diff`, and a note of the mutation
part says how many lack one and why. `progon show <run> --survived`
and `--timeouts` print, under a mutant whose one line
(`source -> replacement`) does not say all of the change, the lines the diff removes and adds (each hunk's body by its
header's counts; at most 8, then how many more); in these text views the mutant's line, its replacement and the diff's lines have their control characters and line separators escaped (`\x1b`, `\u2028`), `--json` keeps them as they are and has the whole `diff`.

`fingerprint` is progon's own, added by the adapter from the run's snapshot when the mutant's data allow it: what
the mutant changes and where, `{format, scope, mutator, area, position, fragment, gaps, replacement, tree}`
([adapters](adapters.md#the-place-of-a-mutant-progonadaptersplacepy)). `area` is the binding area: `kind`
(`function`, a Python function, or `file`), `digest` (`sha256:` of the area's text, which the report never holds),
and for a function `path`, the compound statements around it. `fragment` is the exact original text the mutant
changes and `replacement` its exact replacement, each once; a long one is its `sha256:` digest. A known deletion has
`replacement: ""` here while the mutant's own `replacement` stays absent, as before. A mutant without enough data (an
unknown replacement, a fragment not in the snapshot, no area) has no `fingerprint`; neither have the mutants of a
report from an earlier progon, which read as before.

Score, in percent: 100 × detected / (detected + undetected), where
detected = Killed + Timeout and undetected = Survived + NoCoverage, as the schema
defines it; `n/a` when the denominator is 0.

A `Pending` mutant may say why in `pendingReason`: `not reached` (no attempt was made; in a run stopped at its timeout, a tool that does not say when an attempt starts leaves its attempts under way at the stop not told apart, and the run says so), `result lost` (an attempt was
made and its result is not known: an unreadable or contradictory record, a loss in the export or in the tool's
channel), `memory` or `signal` (its tests died for memory, or of a signal the tool did not send for its own timeout,
and the adapter has evidence bound to that attempt).

For gomutants, when fresh checkpoints account for all but some console completions of an identical edit,
the remaining completions are pending with `statusReason` naming their uncheckpointed outcome.

### Partial results

A run that died among its mutants keeps what the tool wrote on the way. The mutation part says how much that is:

| Field | Meaning |
|---|---|
| `completeness` | `complete` (every mutant of the plan has a result other than `Pending`, and no loss is known), `partial` (results per mutant, some `Pending` or lost), `counter` (only "done K of M" is known), `none` (nothing) |
| `source` | where the results came from: `final` (the tool's final report), `incremental` (a report the tool rewrote on the way), `per-mutant` (one record per mutant as it was measured), `counter` (progon's progress count, from `progon/mutants.tsv` or the last saved live read if collection failed and that file is missing or unreadable) |
| `plan_size` | M, the size of the plan: the mutants the tool chose to test in this run (after `--since`, targets and the split's part), without `Ignored`; `null` when the tool had not written its plan. From a final report: its mutants without `Ignored` and those not selected; per mutant: the tool's plan (each adapter, `adapters.md`); from the counter: the total it recorded. Each part of a split has its own |
| `done` | K of a counter (only with `counter`) |
| `reused` | R, the mutants whose result was reused from the incremental state; `null` when unknown or when a refused cache is replaced by the live counter |
| `cache_reuse_error` | when gomutants refuses recovery because the reuse count cannot confirm the candidates: `count_missing` if the tool did not report a count, or `count_mismatch` if it reported a count outside the possible number of reuses (including zero) |
| `unlisted` | mutants of the plan whose identity is not known: each one is not measured |
| `incomplete_reason` | one line on why the data is not complete |
| `ambiguous_console_results` | when gomutants results were recovered from a cache, the number of console completions that could not be attributed to an edit, mutator or resolved group, including zero. A truncated preview or several identical completions may match just one entry carried over from a previous run and still leave its outcome unattributable. When fresh checkpoints account for every completion of an exact edit, unchanged entries can count as reuses if the reported reuse count agrees with the remaining candidates. If a distinct completion of an exact edit with unchanged entries may be missing from the cache, recovery checks the count against the possible number of reuses, retains fresh checkpoints of the same or other edits and leaves ambiguous unchanged results unlisted. |
| `bound_kernel_oom` | how many attempts the adapter's evidence binds to a kernel OOM kill (one kill each; retries of an attempt once; a managed heap running out is not one) |
| `work_comparable` | `false` when the mutmut runner did not confirm the source file set used for the run's estimate weight; the result is excluded from future estimates |
| `unbound_signal` | a signal kill was seen that no attempt is bound to |
| `unreadable` | how many records of the tool could not be read |
| `unbound_oom` | the runner saw a kernel OOM kill during the mutations that no such evidence explains (the core's, from the runner's memory journal) |

A report without `completeness` (from an earlier progon) is `partial` when a mutant is `Pending`, else `complete`; read
back, it gets the field by that rule. Without `plan_size` its records are the plan. `complete` stands only for data
that is: a `Pending` or `unlisted` mutant of the plan, a record that could not be read (`unreadable`), or a known M
the plan's mutants do not add up to, reads `partial`, for the verdict and the summary alike.

The counts (`model.measured_counts`): one result per mutant `id` (of several records, the last one that is not
`Pending`, else the last); N, the measured mutants of the plan (`Killed`, `Survived`, `Timeout`, `NoCoverage`, results
of this run and reused ones alike); errors (`CompileError`, `RuntimeError`); not measured (`Pending`, by reason, and
`unlisted`). When M is known, N + errors + not measured = M. A counter gives only "done K of M": the other numbers
are unknown, never 0.

`progon show --survived | --timeouts | --errors --json` gives `{completeness, incomplete_reason, done, plan_size,
mutants}`: a run without a mutation part is `none`. A split group's completeness is `complete` when every part's is,
the parts' common value when they agree (all `counter`, all `none`), else `partial`; N and the status counts are sums
over the parts that know them, unknown when a part has only a counter; `done` the sum of the counters'; M the sum when
every part knows its M.

For a finished run, or a group whose parts are all `finished`, `--survived --json` lists every survivor and
`NoCoverage` mutant, accepted ones included (a group's each with its `part`), each with `acceptance: {handle, state, entry, mark}`: `state` `review`, `accepted` or `ambiguous` (null for `NoCoverage`),
`entry` the id of the registry entry it matched (null for none), `mark` null or `{status, run}` (`killed` or
`timeout` with the run that measured it, `history unverifiable` with `run` null). The object also has `acceptance:
{survived, review, accepted, ambiguous, no_coverage, stale, registry}`, the counters of the text and the registry's
path (null when the filter is off for a run without a usable context), and `warnings`, the lines that say why
accepted survivors are not hidden; nothing is printed before the JSON. A part's id of such a group gives the part's
object with the group's handles and classes (a twin in another part is `ambiguous`). `--survived --new --json` keeps
`mutants` (the new ones), `known` and `nothing_to_compare` as they were, their classes counted over every survivor
(accepted ones included) against the same earlier run (`previous_run` for a run or a part, the previous group for a
group; a candidate whose plan or `group.json` cannot be read is passed over), and adds `acceptance` to each row and to the object, with `warnings`; its text leaves the accepted ones out
of the lists, not out of the counts, and marks `killed <run>` / `timeout <run>` in any class: a known survivor, not
listed otherwise, is listed under `known with a history mark (N):` when the history marks it, `history unverifiable` included.
When the earlier run's report cannot be read or its mutation records are malformed, `compared_with` still names that
run, `comparison_unavailable` gives the reason, and the current survivors are listed in `nothing_to_compare`.

`progon show <run|group> --accepted [<file>] [--all] --json` of a finished run or split group
gives `{registry, warnings, entries}`: the registry's path (null without a usable run context), the warnings of
`--survived`, and the entries the run decides on in the registry's order, each `{id, state, mark, file, line,
mutator, source, replacement, reason, run, date, drop}`: `state` `matched`, `ambiguous`, `stale` (its file gone
from a full run with complete data whose report, each part's, carries fingerprints, the name not excluded and no
mutant of that file), and with `--all` `not in run` (any other entry no mutant matched); `mark` the history's against it, as in `--survived` (null for none); `drop` the command that takes it
back. `<file>` narrows by the entry's file. Refused (exit 64) while the run, or a part of the group, is not
finished. The other JSON forms of `show` (the report, `<test>`, `--failed`, `--infra`, `--skipped`, `--timeouts`,
`--errors`) and `status --json` stay as they were, a mutant's `fingerprint` passed as the report has it. While the run, or a part of the
group, is running, `lost` or `unknown`, nothing is filtered: the object is as before with only `warnings`, one line
that accepted survivors are hidden once it is finished, naming what is not; the text ends with that line. Whether
every part is finished and the reports counted come from one reading of the parts, each one's state before its report:
a part that finishes meanwhile is still running for that command, and a finished part whose report cannot be read is
named (`part N (<run>) has no readable report`) and filters nothing either.
Cached reports with malformed mutant display text, test details, stage log paths, or summary metadata (such as
image, exported files, runner measurements, or tool information), or JSON nested
beyond the decoder's limit, make only the affected part unreadable. The group's failure details identify that part
with the collection `reason_code` `unreadable_report`, and the other parts' results remain available.

### Run context

A mutation run writes what its mutants are matched in, so that matching uses the run's own context and not the
profile as it is later. `plan.json` of the run has `context`:

| Key | What it is |
|---|---|
| `format` | the form of the context (1) |
| `project`, `kind` | the run's project and kind |
| `profile` | the absolute path of the profile that owns the registry (below) |
| `profile_used` | for a temporary profile, the recorded absolute path of the profile used for the run |
| `workdir` | the kind's working directory, as the profile writes it (`app/` stays `app/`, so an accepted entry keeps matching) |
| `mode` | how the run chose its mutants: `diff`, `full` or `targets` |
| `tool` | the mutation adapter |
| `sources` | the profile's sources: `[{index, dest, repo, exclude}]`, `repo` relative to the profile's directory (never an absolute path or a URL) |
| `group` | the split group's id for a part, else `null` |
| `registry_profile` | the absolute path of the profile whose registry the run's accepting uses, told as the run was prepared: `profile` itself, or for a temporary profile the repository's (below) |

A run made with a profile in no git working tree (a temporary copy with other limits or arguments, maybe removed
since) is read as a run of the profile `.progon/<project>.toml` at the root of the repository it snapshotted (its
source with `dest` `.`), whether that file is there or not: its `profile` is that one and each `repo` is relative to
its directory, so the run's mutants have the fingerprints the same mutants have in a run of the repository's profile,
`accept` writes that repository's registry and `show` and the history of later runs read it so. New plans store
these paths in the format-1 fields so earlier clients retain the same digests when cleaning up runs.
`profile_used` records the temporary profile. Earlier plans with `registry_profile` are rebased using the
recorded paths, even if the temporary profile later became a symlink. A profile in a working tree is read as
it is. If there is no `registry_profile` and the profile's directory is gone, it keeps its own profile because
its directory may have belonged to a workspace with a separate registry.
An older temporary-profile run with multiple sources at the snapshot root cannot determine a registry owner.
Before accepting or dropping an entry for a temporary-profile run, progon checks that the recorded owner is
still at the root of the current Git working tree.

`snapshot-files.json` in the run's directory is the snapshot's content: for each entry (a file or a link), by its path
from the snapshot's root (POSIX, with its source's `dest`), the list of `[index of the source, name inside that
source]` that put it there, in the order of copying; two items or more are a path a later source wrote over. The
source of a file is the one that copied it, never the one with the longest `dest`. A run of another kind, or of an
earlier progon, has neither and reads as before.

## Accepting survivors

`progon accept <run|group> <handle>... --reason TEXT` checks every argument before it writes; when any is refused it
writes nothing, exits 64 and names each refused one on stderr as `  <what>: <code>: <why>`, `<what>` being the
handle, or `run`, `profile`, `registry` or `--reason` for what the whole command lacks:

| Code | What |
|---|---|
| `unknown` | no mutant of the run, or of any part of the group, has this handle |
| `repeated` | the handle is named more than once |
| `not-survived` | the mutant's status is not `Survived` (`NoCoverage` included) |
| `no-fingerprint` | the mutant has no full fingerprint: none from the adapter, no binding area, an unknown replacement, or a run without its context |
| `ambiguous` | another mutant of the run or group has the same full fingerprint |
| `other-reason` | the registry already accepts the mutant with another reason (drop it first) |
| `not-finished` | `run`: the run, or a part of the group, is running, lost or unknown, or finished without a readable report (missing or broken); each such one is named |
| `no-context` | `run`: a run (or part) of a client that recorded no run context, parts with different profiles, or a context whose project is no file name (`/`, `.`, `..`, empty) |
| `no-reason` | `--reason`: missing or blank |
| `no-profile` | `profile`: the run's profile is not there (not for a temporary profile, read as the repository's: "Run context") |
| `outside-repository` | `profile`: the profile is not in the git repository of the working directory; or a run of a temporary profile whose repository is no git working tree now (run the kind again from the repository and accept from that run) |
| `registry-unusable` | `registry`: the registry cannot be read, is no registry, or is of an unknown format |
| `registry-changed` | `registry`: the registry or its directory changed under the write, by something that does not take its lock; run again |

`progon accept <run|group> --drop <handle|entry id>...` is refused the same way, with the same codes: `unknown`
is also an entry id the registry does not hold, or a handle whose mutant no entry accepts; `repeated` is also two
arguments naming one entry (a handle and its entry's id); `ambiguous` a handle whose fingerprint other mutants share
(drop that entry by its id).

The registry is read again under its lock before it is written. What it refuses then, after another command wrote
first, is named the same way and nothing of the command is written: every handle or id whose entry is there with
another reason (`other-reason`) or no longer there (`unknown`), or the registry or profile with its code.

A split part's id resolves handles in its group. An independent part created by `--group` uses its own run id,
handles and registry for mutation views and acceptance. The entry of an accepted mutant goes to `accepted/<project>.json` beside
the run's profile (`client/progon/registry.py`): `{id, digest, fingerprint, readable: {file, line, source,
replacement, mutator}, reason, run, date}`, `run` the run that measured it (a part's for a group), `date` in UTC.
An entry matches by its `digest` alone, so the digest must be the one of its `fingerprint`: `sha256:` and the hex
sha256 of the UTF-8 bytes of the fingerprint's JSON with sorted keys, no spaces (`,` and `:` alone), and characters
outside ASCII written as they are, never as `\u` escapes. A registry with an entry whose digest is not is no
registry of this form (`registry-unusable`), never read for matching and never written over.

An accepted survivor's history is this machine's runs and whole finished groups of the same project and kind that
finished in a second after the entry's `date`: the date has whole seconds, so a run that finished within the second
the entry was accepted in does not count, whichever came first. One that measured the entry's fingerprint `Killed` or
`Timeout` marks it `killed <run>` / `timeout <run>` (the last such one; a group's readable parts count even when
another part's report cannot be read); else one with a mutant of its file whose fingerprint cannot be told marks it
`history unverifiable`: no full fingerprint, a plan that cannot be read (the run then counts when its report's meta
names the project and kind), or a state that cannot be read (missing, not an object, or finished without a finite
time: the run then counts by the mtime of its `state.json`, later than every entry when even that is not there); and
so does one whose report cannot be read (including a legacy report whose mutation completeness cannot be inferred
from its records, or a finished run with no `report.json`), for every entry before it. When a legacy report's mutation
completeness cannot be inferred, readable project and kind metadata still identifies its history without a plan.
A run that ended with a
broken state and wrote no `report.json` measured
nothing and is no evidence. A group whose `group.json` cannot be read is not known to be of the project and is
passed over. A run or group the run cache's cleanup removed still counts: before it removes one whole, it keeps what
this reads of it in `<home>/evidence/<project>/<kind>.json` ([configuration.md](configuration.md#run-cache)); a
file there that cannot be read, or a record in it that is not of its form, marks `history unverifiable` every entry
that no readable run marks killed or timed out.

The summary of a finished mutation run, or of a split group whose parts have all ended, ends with the lines of accepting,
in this order: the warnings about the registry (with its path: it cannot be read, is no registry or of an unknown
format, or the run's profile is gone, unless it was a temporary one read as the repository's: "Run context"; nothing
is hidden then), the counters `survived N: to review K · accepted A ·
ambiguous U[ · no coverage C][ · nothing to review]`, `S stale — progon show <run> --accepted` when S > 0, and the
two hints `A accepted — reasons: progon show <run> --accepted` and `to accept a survivor: progon accept <run>
<handle>... --reason "..."`. It lists no survivor. A run, or the group or part shown, whose mutations never ran
(a test failed in the tool's initial test run and no mutant was measured: the summary's `mutation: not run`) ends with
neither the counters nor the hints: only the registry's warnings and the stale line. One whose data is `counter` or
`none` (the group's, or the part's when a part is shown) ends with `survived: no data per mutant in this run (data
<completeness>): nothing can be told accepted or to review` in place of the counters and hints; any other, a run of
compile errors only among them, ends with the counters (`nothing to review`). `summary.txt` and `notify_command` get these lines as they stood
when the run (or the group's last part) ended; `show`, `wait` and `status` print the summary of the report with the
lines counted again from the registry and the runs' directory as they are now, so an `accept` after the run changes
them. A run of a client that recorded no run context prints its `summary.txt` as it is, with the `source:` line
put under its first line when the file has none and the report records the sources ([client README](../README.md)).
A group with a part `lost`
hides nothing: its summary ends with one line, `accepted survivors are hidden once the run is finished (part N (<run>)
is lost)`. A part `unknown` (progon cannot follow it) gives no summary: `status` and `wait` (which still exits with
its infrastructure failure; a `wait` of several runs too) end with that line, `(part N (<run>) is unknown)`, naming
every part not finished, whatever the others have written, and `show <group>` still refuses a group not ended. The registry never changes the verdict, the score or the exit code.

## Stages

`name` is one of, in the order of a run: `config`, `profile`, `snapshot`,
`server`, `quota`, `image`, then the runner's stages `since` (with `--since` for
a tool that needs a git repository, or a line selection), `fixture`,
`preparation`, `since-repo` (with `since`), `test`, `baseline-diagnostic` (legacy
gomutants after a confirmed baseline failure), `finalize` (a fenced wrapper run),
`baseline` (with `--baseline-without`), `baseline-comparison-diagnostic` (if the
comparison needs the same diagnostic), and after the run
`collection` and `release` (added when the grant could not be released). A
failed stage has a one-line `reason` and, where one exists, the `log` path and
its `tail` (the last 50 non-empty lines). `timeout: true` marks a whole-run
timeout: its reason names `timeout_seconds` and the stage's last activity line
(see below), and the elapsed time is `meta.seconds`, also in the summary's first
line; when the run had made no progress for 5 minutes or more by then, the reason says so (`run exceeded
timeout_seconds=14400; no progress for 49m before it; last activity: ...`); stopped in a phase its adapter knows
the tool logs nothing in (the adapter's `quiet_phase`), the reason names it instead (`run exceeded timeout_seconds=7200;
stopped during Stryker.NET's per-test coverage capture of 4736 tests; give the run a larger --timeout or narrow it;
last activity: ...`), and `stall_timeout_seconds` does not stop a run in it. A run stopped by
`stall_timeout_seconds` has `timeout: true` and `stalled: true`, the verdict `TIMEOUT` (exit 3), and the reason
`stopped: no progress for 30m in stage test (stall_timeout_seconds=1800); last activity: ...`; a mutation run's
`meta.death.cause` follows the stop's and the tool's evidence as for any stop (`timeout` when the stop came first,
undetermined when the tool had not started). A runner that ended on its own just before the stall's stop reached it (no stop trap ran, and its end is one its script makes: a failed stage with the exit 90 the script gives after one, or its end mark with the exit it gives) is judged by what it did, not as a stall; one the stop killed stays a stall, its stalled stage first and a stage the runner failed on its way out after it. The same holds at the run's own `timeout_seconds`, whose stage is the last one the results' journal records (`test` without one) and whose last activity is the results' own, else the last one a live read saw. The stall's stage and last activity are those of the live read that saw it: the stage its journal has open (else its phase line's), the activity as it was. A cancelled run names the stage that was running, how long the run had
gone, and its last activity line, says when the tests had already completed,
and has `cancelled: true`, which makes the verdict `CANCELLED` (exit 2). A stage
the broker's first refusal failed (`broker_refusal = "fail"`) has
`broker_refusal: true`.

A deadline or stall that interrupts the main `baseline-diagnostic` keeps `FAILED` (exit 1) when the collected
reports confirm the original baseline failure and show that the mutation tool exited. The report's warnings name
the stop. A diagnostic that uses up its own remaining-time budget reports incomplete diagnostics with the failed
baseline test. Failures already recorded by the diagnostic remain in the report.

An `image` stage that loses contact with the VM has `cause: "image_session_lost"` when the session window
expires without an answer, including during the first `--begin`. The stage has
`cause: "image_context_recovery_timeout"` when the client cannot recover it after a lost folder upload reply.
Both have a one-line reason and an infrastructure verdict.

A runner that did not finish its script is an infrastructure failure, and its raw
results stay in the run directory, whatever its stages wrote:

- a stage that had begun and had not ended when the runner exited fails with
  `the runner exited during stage <stage> (container exit <N>[, OOM-killed])`;
  stopped by SIGTERM or SIGINT (its stage row `stopped`), with `the runner was
  stopped by a signal during stage <stage> (it exited 143; container exit <N>)`;
- with every stage ended and none failed, the script ends only one way: after the
  test stage and every stage after it (a wrapper's `finalize`, the baseline) it
  writes `done` to `progon/phase.txt` and exits 0 when the tests exited 0, 1 when
  they exited non-zero (an empty exit file too), 90 when there is no exit file
  (`unknown`). A runner without that mark
  (killed between two stages, e.g. after the tests and before a wrapper's
  `finalize`) fails the last stage with `the runner exited after stage <stage>
  ended, before the end of its script (...)`; one with the mark and another
  container exit with `the runner exited after stage <stage> ended without
  finishing (container exit <N>; a runner that finishes exits <M>)`; one that
  never began the test stage with `... after stage <stage>, before the test stage
  began (...)`.

When the live memory journal records a new cgroup OOM kill during recognized mutation startup, the client stops
the runner and reports `INFRASTRUCTURE FAILURE`. The failed stage has `oom_killed: true`, `oom_phase` with the
adapter's phase name, and `oom_limit` with the cgroup limit in bytes or `max`. The reason shows the phase and the
limit. The client allows one activity update before classifying a kill, since the memory journal can report it first.
Memory samples leave the stall timer alone. Startup includes initial tests, coverage and mutant generation when the adapter recognizes the phase. During
measurement, kills still follow the per-mutant rules below. A run without cgroup v2 memory readings still uses
the container exit and the existing deadlines.

An OOM-killed container of the request fails the run (`oom_killed: true` on the
stage): the runner (its `wait` reply), and every container any diagnostics read
listed, during the run or after the release, as OOM-killed: a fixture, one the
tests started, BuildKit; a container a later read no longer lists still counts.
A progon-server that counts them also reports `oom_killed_total`, never lowered
when it drops old container records: above 0, it fails the run with the latest
such container's name (`last_oom_container`) even when no record lists it.
The reason is `container <name> was OOM-killed (exit <N>)` (`run` is the runner;
without `(exit <N>)` when only the count knows the container),
the stage `test` when it began, else the last runner stage that began (the
diagnostics do not say when a container was created). The stage goes before every
other failed stage, which an OOM kill can cause (a tool's exit, a failed
preparation, a timeout), so the verdict is `INFRASTRUCTURE FAILURE`; after a cancel
it goes last and the verdict stays `CANCELLED`. One exception, for a mutation run:
the runner gives the tool's process (and every process it starts) the highest
`oom_score_adj` (1000), so when the run's memory runs out the kernel kills a
process of the tool's (a mutant that grew), not the runner; Docker still marks
the runner container OOM-killed. No stage fails for it when all of these hold:
the runner is the only OOM-killed container of the grant (none other listed;
the server's `oom_killed_total`, read in the last diagnostics, counts none but
the runner; a run with the broker from a server without the count does not
qualify); the runner's memory journal ends with the final reading
(`runner_memory.state` `final`: it reached its end); every kill fell in the test
stage (`oom_kills` equals `oom_kills_test`), which ended, and while the test
stage's tool process ran (between its `tool main begin` and `tool main end`
readings: a kill before it started, of a helper, or after it ended, of
`mutmut results` or the collection, or in the baseline, is no kill of the tool's); the
tool's own process exited (no signal ended it, an exit code of 128 or less); the
results came whole;
and the mutation result is complete but for the mutants `Pending` with
`pendingReason` `signal` or `memory` (no other mutant Pending, none unlisted, no
record unreadable; an adapter's `partial` without `incomplete_reason` is read from
these fields). A mutant whose tests died keeps the tool's result, or stays `Pending`
where the adapter binds the kill to it: not measured, it makes the run
`NOT GREEN (incomplete mutants)`, or `NOT GREEN (no mutant measured)` when no other
mutant was measured, exit 1. A tool that then exits non-zero (StrykerJS's break
threshold) fails no stage for it: only a mutant the tool did not run, or a tool a
signal ended, does.
Without the broker the runner is the only container: a last diagnostics read that
failed does not count against it, only a count read that names another. The kills stay in `runner_memory` and the
summary's memory line with its advice. The adjustment is a preference of the kernel's choice, not a
limit per mutant: the tool's coordinator is among the tool's processes, and when
it is killed the run fails as before. What each tool makes of a killed worker is
in `docs/profiles.md`, "Mutation: a process killed for memory". A container that exited non-zero
without an OOM kill fails nothing: tests may stop their own containers. A run with
the broker that would otherwise be green, whose diagnostics could not be read after
the release (asked twice when the first call gets no reply or a refusal for now),
fails as `collection` (a red run keeps its verdict): `the grant
diagnostics were not read after the release (<code>): an OOM kill of a container of
the request cannot be ruled out`. Dropped container records (`containers_dropped`)
fail nothing: with `oom_killed_total` the count covers them; from an older server
without it, the summary warns `WARNING: older container records were dropped; an
OOM kill among them is not visible: update progon-server` (`meta.warnings`), and
an OOM kill of a container created and removed between two of the server's
records of it (e.g. `docker run --rm`) goes unseen as well.

The summary shows at most five lines of a failed stage's tail, colour codes
removed, a run of equal lines as one `<line>  ×N`: the latest lines that report
an error (at most half of them), filled up with the most recent lines, in their
original order.

While a stage runs, the runner keeps one line on what it is doing in
`/work/results/progon/activity.txt`: the last line of the stage log while a
preparation or fixture step runs, the last line of the tool's console during the
test stage for adapters that keep one (`console_file`), and for a fixture's
readiness wait `fixture <name>: waiting for ready, <elapsed>/<limit> s, last:
<last line of the readiness command>`. Live progress and `progon status` show it.

The runner's background loops write what goes wrong in them to `/work/results/progon/loop-<name>.log`, normally empty:
`activity` (that line), `memory` (the journal below), `mutants` (mutmut's and Stryker.NET's live mutants) and `channel`
(Stryker.NET's live channel). Look there when a run's live progress or its memory journal lacks something. Each file
stops growing at about 64 KiB; none of it changes the verdict.

From its start to its end, the runner keeps a journal of its memory in `/work/results/progon/memory.tsv`, read
from its own cgroup v2 (`memory.peak`, `memory.max`, `memory.events`: the container's, every stage of it). The file
is only appended to, a whole line at a time (the monitor pauses while a stage line is written; a `tool` line is
one append beside it), so its lines are in the order of their readings; tab-separated:

- the first line `cgroup v2`, or `cgroup none` and nothing more when those files cannot be read (cgroup v1, an
  older kernel without `memory.peak`) or the mount is not the runner's own cgroup (`/proc/self/cgroup` other than
  `0::/`: a Docker daemon whose containers share the host's cgroup namespace, where the mount's root is another
  cgroup): no measurement then, and that is not an error;
- `periodic <epoch> <peak> <max> <oom_kill> <oom>` every 2 s while a value changed since the monitor's last line;
- `phase <stage> begin|end <epoch> <peak> <max> <oom_kill> <oom>` when a stage begins and ends (the test stage
  and the baseline end when the tests are done);
- `tool <phase> begin|end <epoch> <peak> <max> <oom_kill> <oom>` when a mutation tool's process of that phase
  (`main`, Cosmic Ray's `baseline`) starts and when it has ended; the baseline's invocation writes its own;
- `final <epoch> <peak> <max> <oom_kill> <oom>`, once, as the runner exits (at the end of the script, when a stage
  fails, when a stop — `docker stop`, a cancel, the timeout — ends it): after its processes were stopped and its
  fixtures removed; nothing follows it.

`peak` and `max` are bytes (`max` is `max` when the container has no limit), `oom_kill` and `oom` the counts of
`memory.events` since the container started. A runner killed at once (by the kernel or `docker kill`) has no
`final`: its last line is the last known reading.

Beside it, the runner keeps a journal of its CPU in `/work/results/progon/cpu.tsv`, with no monitor: a reading at
each line, tab-separated:

- the first line `cgroup v2`, or `cgroup none` and nothing more when the runner is not in a cgroup of its own (as
  for the memory journal) or its `cpu.stat` has no `usage_usec`;
- `phase <stage> begin|end <epoch> <usage_usec> <nr_periods> <nr_throttled> <throttled_usec> <pressure>
  <host_pressure>` at the stage boundaries, as in the memory journal;
- `final ...` with the same fields, once, as the runner exits, after its fixtures were removed.

The counters are those of the cgroup's `cpu.stat` (`nr_periods`, `nr_throttled` and `throttled_usec` only with a CPU
limit), `pressure` the `some` total (µs) of the cgroup's `cpu.pressure` and `host_pressure` the one of
`/proc/pressure/cpu`, which is the VM's (it is not namespaced); `-` for a value that cannot be read. They only grow:
what a span did is the difference of its two readings. The journal is among the project's results, so the run itself
can write it: a line with a value that is not a decimal number within the kernel's 64-bit counters is not read, and a
journal over 64 KiB or without the runner's header leaves the measurement `unavailable`; neither changes anything else
of the run.

## Verdict

In this order, the first that applies:

1. a failed stage, the first one in `stages`: `TIMEOUT` (3) when it is a timeout,
   `CANCELLED` (2) when cancelled, `CONFIGURATION ERROR` (64) for stage `config` or
   `profile` (the caller's setup: a netrc file gone, no `ssh`, a VM that refuses this
   client's protocol), else `INFRASTRUCTURE FAILURE` (2);
2. a test with `rawStatus` `timeout`: `TIMEOUT` (3);
3. a counted failure: `FAILED` (1);
4. a test run (no `mutation`) with zero passed and zero incomplete tests: `NOT GREEN (no test executed)` (1);
5. a mutation run without a measured mutant (Killed, Survived or Timeout):
   `NOT GREEN (no mutant measured)` (1);
6. a mutation run with a mutant of its plan not measured (`Pending`, of any reason, or `unlisted`), or with kills
   during the mutations no evidence binds to a mutant's attempt (`unbound_oom`, `unbound_signal`): `NOT GREEN
   (incomplete mutants)` (1): a partial result never looks complete, and no status is changed for such kills; the
   summary says `WARNING: Killed/Timeout results may be affected by memory kills` (and `... by signal kills`, on
   the same line);
7. incomplete tests (`other`): `NOT GREEN (incomplete tests)` (1);
8. a baseline that does not hold: `BASELINE NOT CONFIRMED` (1); one that cannot tell:
   `BASELINE NOT CONFIRMED (cannot tell)` (1);
9. otherwise `GREEN` (0).

A mutation run whose data is not `complete` shows, instead of the score line, `mutation: measured N of M (reused R):
K killed, S survived, T timeout, C no coverage, errors E, not measured U; data <completeness> (<why>); survivors:
progon show <run> --survived` (`?` for what is not known; a counter: `mutation: done K of M`), and one that ended
before its tool, the line `cause of death: <cause>; <observations>` before it. A run that died with nothing per
mutant gets progon's own count of done mutants (`progon/mutants.tsv`), `completeness: counter`.

A test run whose test command exited non-zero, or left an empty exit file,
without a failing test in its report gets a failed `test` stage, so it is an
infrastructure failure (2).

Survivors alone never fail a run. A mutation run whose test stage finished
without a report and without failures of the initial test run gets a failed
`test` stage, so it is an infrastructure failure (2). So does one whose tool
exited non-zero with mutants it never ran (`Pending`, e.g. mutmut's
`not checked`) and no failed test that explains the stop: `the tool exited <N>
with <M> mutant(s) not run: <its last error line>`, with `stream.log` as the log.
So does one whose tool a signal ended, whatever its report holds: its status
shows the signal, an exit above 128 a wrapper passed on, or, without a status of
the tool's process, the test stage's exit above 128 (`the tool exited <N> ended
by signal <S>`, or `with a signal's code`); `meta.death` records what is known of
the cause, the verdict does not depend on it.
A failed initial test run (the tool stops before any mutant: tests with
`rawStatus` `initial-run`) is a test failure, `FAILED` (1). A mutation run whose
tool exit is unknown (its exit file missing or empty) and that has no failed test
gets a failed `test` stage too: `the tool's exit is unknown (...)`, whatever its
mutants say.
