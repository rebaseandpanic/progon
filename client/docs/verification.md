# Verifying progon on the VMs

Unit tests cover parsing and orchestration logic with real tool output. A
change to the runner script, the progon-server protocol client or an adapter's commands is
verified with a real run of a sample project.

1. Configure progon (see `configuration.md`).
2. Put a sample under git in a scratch directory, e.g.
   `cp -a tests/samples/go-edge /tmp/edge && git -C /tmp/edge init -q && git -C /tmp/edge add -A && git -C /tmp/edge commit -qm sample`.
3. Write a profile `edge.toml` next to it with `root` pointing at the sample, and run
   `bin/progon --help`, then `PROGON_PROFILE_PATH=<dir> bin/progon edge unit`.

Expected outcomes of the samples:

| Sample | Kind of run | Expected |
|---|---|---|
| `go-basic` | `./...` | 3 passed, 2 failed (`TestAddFail`, `TestSub/bad`), 1 skipped; live progress for about 60 s |
| `go-edge` | `./...`, `test_timeout_seconds = 20`, `parallel = 2` | 6 passed, 5 failed, 4 skipped; `TestHang/inner` timed out (exit 3); `show <run> --skipped` gives each skip with its `file:line:` reason, `db_test.go:18` and `:22` for the helper skips |
| `go-pg` | a Postgres fixture as in `examples/profiles/example-go.toml` (`pg_trgm`), `prepare = ["go mod tidy", <apply migrations/001_items.sql>]`, `mod_download = false` | 2 passed |
| `go-pg`, broker | the same fixture, `broker_cpu = 1`, `broker_memory_mib = 1024`, `prepare` with `docker build`, `docker run --rm` of the built image and `docker compose up`/`down` of a one-service file | every step passes through the broker; after the run no container, network, volume or image of the grant is left (`docker ps -a`/`network ls`/`volume ls`/`image ls --filter label=progon.grant`), nor `runs/<grant>`, `proxies/<grant>` or a `broker-serve` process under the root |
| `python-basic`, broker | `broker = true`, `broker_refusal = "fail"`; a test that runs `docker run --rm --network host alpine:3.20 true` and then sleeps 600 s; the same with `broker_refusal = "report"` and `--timeout 120`; then `"fail"` with a test that only runs `docker run --rm <image the grant has not used>` and `docker network inspect <missing>` | `fail`: infrastructure failure, exit 2, `stage=test reason=broker refused unsafe_network 403: ...`, the stop within one diagnostics interval (30 s) of the refusal, grant released (`show --infra`: cleanup released); `report`: the run goes on, `broker refused N request(s) so far` grows, TIMEOUT, exit 3; routine: green, `show --infra` lists `not_found 404 ×2` as routine |
| `python-basic` | `unittest-files` over `pkg/`, `test_timeout_seconds = 15`; `pytest` over `pt/` | 2 passed, 5 failed (import error, assertion, error, subtest, timeout), 3 skipped; pytest 2 passed, 1 failed, 1 skipped |
| `dotnet-basic` | `--filter Category!=Hang`; `--filter Category=Hang` with `test_timeout_seconds = 30` | 2 passed, 3 failed, 1 skipped; the hang kind: `HangsForever` timeout, exit 3 |
| `dotnet-mtp` (xUnit v3 on MTP via `global.json`) | image `mcr.microsoft.com/dotnet/sdk:10.0`, `project = "Sample.Mtp.Tests/Sample.Mtp.Tests.csproj"`, `args = ["--filter-not-trait", "Category=Hang"]`; then without `args`: `-- --filter-class Sample.Mtp.Tests.GreeterTests`, `-- --filter-method Sample.Mtp.Tests.CalculatorTests.AddFails`, `-- --filter-class Nope.Missing`, `'FullyQualifiedName~A'`; `args = ["--filter-trait", "Category=Hang"]` with `test_timeout_seconds = 30` | 3 passed, 3 failed (with `file:line`), 1 skipped (`not today`); class: 1 passed; method: 1 failed; no match: NOT GREEN (no test executed), exit 1; the VSTest expression: usage error, exit 64, no VM; hang: `HangsForever` timeout, exit 3 |
| `js-vitest`, `js-jest` | `install = "npm install --no-audit --no-fund"` | 2 passed, 2 failed, 1 skipped; jest: 1 passed, 2 failed (one a broken file), 1 skipped |
| `go-mutation` | `gomutants`; `--since HEAD~1` after committing a change | survivors on the `Clamp`/`Sign` boundaries; with `--since` only the changed function; a second run without changes: `Cache: 33 mutant outcomes reused` in the stream |
| `go-mutation` with a second package added | `--split 2`, with and without `--since HEAD~1` | the group's mutation line equals that of the same run without `--split` |
| `go-mutation` with a second package `shape` (`Area`, 16 mutants) | targets `calc/calc.go:14-23` (`Sign`); `calc/calc.go:14-23 ./shape`, also with `--split 2`; the same with `--since HEAD~1` after a change of a line in `Sign`, `Abs` and `Area`; `check calc/calc.go:0-2 calc/calc_test.go:1-1 ./calc:1-2` (no VM) | the 19 mutants of lines 16-22, as in a run of `./calc`; with `./shape` 35; with `--since` only the changed lines of `Sign` and `Area`, not `Abs`; each part's note names its lines and the group's mutation line equals the unsplit one; check: exit 64 naming the three targets |
| `go-mutation` with a second package added | `check ./nope calc/missing.go` (no VM); `--split auto` twice | exit 64 naming both targets; first run 2 parts "no earlier finished run", the second "one run, estimated 1m" |
| `js-stryker` | `stryker-js`, `install = "npm install --no-audit --no-fund"` | survivors on the boundaries of `clamp` and `sign`; a second run without changes: `23 of 23 mutant result(s) are reused` |
| `dotnet-mutation` | `stryker-net`, `workdir = "Calc.Tests"`, a pinned tool install | 4 survivors (`Numbers.cs` lines 7, 11, 20, 24) |
| `dotnet-mutation` | the same, targets `Calc/Numbers.cs:18-29`; then `Calc/Numbers.cs{18..29}` | lines: `{255..442}`, 2 survivors (lines 20, 24); characters: no mutant measured, the note says `{a..b}` counts characters |
| `python-mutation` | `mutmut` with `pytest` installed | survivors with file lines, including the `Meter.over` method |
