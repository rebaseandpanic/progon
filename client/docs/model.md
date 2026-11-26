# The normalized result model

Every run produces `report.json` in its run directory. Adapters fill it; the
core summarizes and shows it. Schema identifier: `progon/1`.

```json
{
  "schema": "progon/1",
  "meta": {"run_id": "...", "project": "...", "kind": "...", "adapter": "go", "selection": "-run TestX ./...",
           "vm": "vm1", "grant_id": "...", "cleanup": "released", "seconds": 84,
           "snapshot": {"repositories": [{"path": "...", "dest": ".", "head": "<sha>", "dirty": false, "files": 120}],
                        "files": 120, "bytes": 51234},
           "state": {"restored": ["gomutants-cache.json"], "saved": ["gomutants-cache.json"]},
           "broker": {"refused": 2, "by": [["docker_api_error", 409, 1], ["broker_error", 503, 1]], "benign": [],
                      "last": "2026-11-15T16:11:25.999355+00:00", "dropped": false,
                      "containers": [{"name": "pg", "image": "postgres:17", "state": "exited", "exit_code": 137,
                                      "oom_killed": true, "removed": true}],
                      "containers_dropped": false}},
  "stages": [{"name": "fixture", "status": "ok"}, {"name": "test", "status": "fail", "reason": "...", "log": "...",
              "tail": ["...", "..."], "timeout": true}],
  "results": {"tests": [ ... ]},
  "mutation": {"mutants": [ ... ]},
  "baseline": {"holds": true, "line": "...", "fail_to_pass": ["suite test"], "without": {"passed": 1, "failed": 1}}
}
```

`meta.state` is present for adapters with incremental state (see `profiles.md`):
the files given to this run from an earlier one, and the files kept from it.

`meta.broker` is a digest of the grant diagnostics progon reads with the
server's `diagnostics` before it releases the grant (kept as
`server/diagnostics.json` in the run directory): the Docker requests of the runner
that the broker refused, by error code and HTTP status, whether older events
were dropped, and the last recorded state of each container of the grant (name,
image, Docker state, exit code, OOM kill, whether it was removed): live while the
container exists, else as progon-server recorded it when it last reconciled the
grant, when the broker removed the container or when the release did. A container
created and removed between two of those (e.g. `docker run --rm`) is not listed.
Refusals that are routine are counted apart in `benign`: a request whose client
went away (`client_disconnected`) and the Docker CLI's `ping` it closed itself.
The summary names only the others; `last` is the time of the latest of them.
When that read is missing (it failed, or the run was stopped before it), the
digest is the one of the last read during the run (see below), with `"live": true`. It is absent when
neither exists (for example, no grant was made).

While a run is going, progon reads the same diagnostics at most every 30 seconds and
keeps the digest in the run's live state, under `broker`.

## Tests

Test records follow [CTRF](https://ctrf.io) test objects:

| Field | Meaning |
|---|---|
| `name` | test name as the tool reports it, e.g. `TestSearch/empty_query` |
| `status` | `passed`, `failed`, `skipped`, `pending` or `other` (CTRF statuses); `other` means incomplete |
| `duration` | milliseconds |
| `suite` | list of suite names, outermost first (Go: `[package]`) |
| `message` | assertion lines, compiler errors, or the panic line; for a skipped test, the tool's skip reason (Go and pytest keep its `file:line:`), absent when the report records none (Jest, a bare JUnit `<skipped/>`) |
| `trace` | for a panic or timeout: the panic header and only the test's own goroutines or threads |
| `filePath`, `line` | first assertion location, or the first stack frame inside the snapshot |
| `rawStatus` | the tool's status, or `timeout`, `build-failed`, `package-failed`, `incomplete`, or `initial-run` (failed in a mutation tool's initial test run) |
| `extra.output` | the last 50 output lines, without a goroutine dump |
| `extra.parent`, `extra.hasChildren`, `extra.descendantFailed` | the subtest tree |

**Counting.** A test with subtests is a container: only its leaves count. It
counts by itself only when it failed while none of its subtests failed (a
failure reported by the parent is never lost). So a parent whose subtests were
all skipped counts as nothing, and its subtests count as skipped.

Synthetic records, one per suite, carry failures that belong to no test: `(build)`
(the compiler output) and `(package)` (for example `TestMain` exiting non-zero).

## Mutants

Mutant records follow the Stryker mutation-testing-elements report schema:
`id`, `mutatorName`, `replacement`, `location.start.line` (and `column`),
`status` (`Killed`, `Survived`, `NoCoverage`, `CompileError`, `RuntimeError`,
`Timeout`, `Ignored`, `Pending`), `statusReason`, plus `file` (the path the
schema keeps as a key of `files`).

Score: detected / (detected + undetected), where detected = Killed + Timeout and
undetected = Survived + NoCoverage, as the schema defines it.

## Stages

`name` is one of `config`, `profile`, `snapshot`, `server`, `quota`, `image`,
`fixture`, `preparation`, `test`, `baseline`, `collection`. A failed stage has a
one-line `reason` and, where one exists, the `log` path and its `tail` (the last
50 non-empty lines). `timeout: true` marks a whole-run timeout. A timeout or a
cancelled run names the stage that was running, how long the run had gone, and
the stage's last activity line (see below); a cancelled one has `cancelled: true`,
which makes the verdict `CANCELLED` (exit 2), and says when the tests had already
completed. The summary shows the last five lines of the tail, lines that report
an error first, colour codes removed.

While a stage runs, the runner keeps one line on what it is doing in
`/work/results/progon/activity.txt`: the last line of the stage log while a
preparation or fixture step runs, and for a fixture's readiness wait
`fixture <name>: waiting for ready, <elapsed>/<limit> s, last: <last line of the
readiness command>`. Live progress and `progon status` show it.

## Verdict

In this order: a failed stage → 2 (3 if it is a timeout); a test with
`rawStatus` `timeout` → 3; a counted failure → 1; no passed test in a test run → 1;
incomplete tests → 1; a mutation run without a measured mutant (Killed, Survived or
Timeout) → 1; a baseline that does not hold → 1; otherwise 0. Survivors alone never fail a run.
