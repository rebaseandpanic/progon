# Verifying progon on the VMs

Unit tests cover parsing and orchestration logic with real tool output. A
change to the runner script, the progon-server protocol client or an adapter's commands is
verified with a real run of a sample project. The acceptance set ([e2e/README.md](../../e2e/README.md),
`e2e/run.sh`) runs most of the samples below, with the latest tool versions, and compares them with their
expectations in one command; the steps here are for what it does not cover.

1. Configure progon (see [configuration.md](configuration.md)).
2. From `client/`, put a sample under git in a scratch directory:

   ```sh
   mkdir -p /tmp/progon-verify && cp -a tests/samples/go-edge /tmp/progon-verify/edge
   git -C /tmp/progon-verify/edge init -q && git -C /tmp/progon-verify/edge add -A
   git -C /tmp/progon-verify/edge -c user.name=verify -c user.email=verify@example.com commit -qm sample
   ```

3. Write the profile `/tmp/progon-verify/edge.toml` (`root` is relative to the profile's directory):

   ```toml
   schema = 1
   root = "edge"
   [defaults]
   adapter = "go"
   image = "golang:1.26"
   test_timeout_seconds = 20
   [kind.unit.options]
   parallel = 2
   [kind.unit.selection]
   default = ["./..."]
   ```

4. Still from `client/`: `PROGON_PROFILE_PATH=/tmp/progon-verify bin/progon check edge unit`, then
   `PROGON_PROFILE_PATH=/tmp/progon-verify bin/progon edge unit`.

The other samples work the same way: copy, commit, a profile named after the
sample with the settings of its row below. With `go-pg`, the kind is `integ` of
[example-go.toml](../examples/profiles/example-go.toml), with these changes:
`prepare = ["go mod tidy", "docker exec -i \"$PROGON_FIXTURE_PG\" psql -U postgres -v ON_ERROR_STOP=1 < migrations/001_items.sql"]`,
`[kind.integ.selection] default = ["./store/..."]` and `[kind.integ.options] mod_download = false`
next to `parallel = 1`.

Expected outcomes of the samples. The counts are what earlier runs of these
samples with the pinned tool versions reported; a different tool version or
added source changes them.

| Sample | Settings and arguments | Expected |
|---|---|---|
| `go-basic` | `./...` | 3 passed, 2 failed (`TestAddFail`, `TestSub/bad`), 1 skipped; live progress for about 60 s |
| `go-edge` | the profile above | 6 passed, 5 failed, 4 skipped; `TestHang/inner` timed out (exit 3); `show <run> --skipped` gives each skip with its `file:line:` reason, `db_test.go:18` and `:22` for the helper skips |
| `go-pg` | the `integ` kind above | 2 passed |
| `go-pg`, broker | the same fixture, `broker_cpu = 1`, `broker_memory_mib = 1024`, `prepare` with `docker build`, `docker run --rm` of the built image and `docker compose up`/`down` of a one-service file | every step passes through the broker; after the run no container, network, volume or image of the grant is left (`docker ps -a`/`network ls`/`volume ls`/`image ls --filter label=progon.grant`), nor `runs/<grant>`, `proxies/<grant>` or a `broker-serve` process under the root. An image the release could not remove is recorded as `image_remove_failed` in the grant's diagnostics and fails this check |
| `python-basic`, broker | `broker = true`, `broker_refusal = "fail"`; a test that runs `docker run --rm --network host alpine:3.20 true` and then sleeps 600 s; the same with `broker_refusal = "report"` and `--timeout 120`; then `"fail"` with a test that only runs `docker run --rm <image the grant has not used>` and `docker network inspect <missing>` | `fail`: infrastructure failure, exit 2, `stage=test reason=broker refused unsafe_network 403: ...`, the stop at the next diagnostics read after the refusal (they follow a `wait` and a `live` read, at most every `max(progress_interval_seconds, 30)` s; a refusal the runner outlives fails the run at the final read), grant released (`show --infra`: cleanup released); `report`: the run goes on, `broker refused N request(s) so far` grows, TIMEOUT, exit 3; routine: green, `show --infra` lists `not_found 404 ×2` as routine |
| `python-basic` | `unittest-files` over `pkg/`, `test_timeout_seconds = 15` (needs `timeout` in the image); `mode = "pytest"` over `pt/`, with `network = "grant"` and `prepare = ["python3 -m pip install --user pytest"]` | 2 passed, 5 failed (import error, assertion, error, subtest, timeout), 3 skipped; pytest 2 passed, 1 failed, 1 skipped |
| `dotnet-basic` | `'Category!=Hang'`; `'Category=Hang'` with `test_timeout_seconds = 30` (a bare expression; `--filter` goes after `--`: `-- --filter 'Category=Hang'`) | 2 passed, 3 failed, 1 skipped; the hang kind: `HangsForever` timeout, exit 3 |
| `dotnet-mtp` (xUnit v3 on MTP via `global.json`) | image `mcr.microsoft.com/dotnet/sdk:10.0`, `project = "Sample.Mtp.Tests/Sample.Mtp.Tests.csproj"`, `args = ["--filter-not-trait", "Category=Hang"]`; then without `args`: `-- --filter-class Sample.Mtp.Tests.GreeterTests`, `-- --filter-method Sample.Mtp.Tests.CalculatorTests.AddFails`, `-- --filter-class Nope.Missing`, `'FullyQualifiedName~A'`; `args = ["--filter-trait", "Category=Hang"]` with `test_timeout_seconds = 30` | 3 passed, 3 failed (with `file:line`), 1 skipped (`not today`); class: 1 passed; method: 1 failed; no match: NOT GREEN (no test executed), exit 1; the VSTest expression: usage error, exit 64, no VM; hang: `HangsForever` timeout, exit 3 |
| `dotnet-frameworks` (VSTest, no `global.json`) | image `mcr.microsoft.com/dotnet/sdk:10.0`, `network = "grant"`, `nuget_cache = true`; one kind per project: `project = "NUnitSample.Tests/NUnitSample.Tests.csproj"`, `MsTestSample.Tests/…`, `XunitV3Sample.Tests/…`, `ExpectoSample.Tests/ExpectoSample.Tests.fsproj`, `ReqnrollSample.Tests/…` | NUnit, MSTest, xUnit v3: 3 passed, 3 failed, 1 skipped (`not today`); Expecto: the same in suites `calculator`, `calculator.divide`, `greeter`; Reqnroll: 2 passed, 3 failed (one a missing step definition), 1 skipped |
| `dotnet-mtp-frameworks` (MTP `global.json`) | as above, `project = "TUnitSample.Tests/TUnitSample.Tests.csproj"`; then `-- --treenode-filter '/*/*/GreeterTests/*'`, `'/*/*/CalculatorTests/AddFails'`, `'/*/*/*/*[Category=Slow]'`, `'/*/*/Nope/*'`, `'FullyQualifiedName~X'`; `project = "NUnitMtpSample.Tests/NUnitMtpSample.Tests.csproj"` | TUnit: 4 passed, 3 failed, 1 skipped (`not today`); class: 1 passed; test: 1 failed; property: 1 passed; no match: NOT GREEN (no test executed); the VSTest expression: usage error, no VM; NUnit: 3 passed, 3 failed, 1 skipped |
| `dotnet-mtp-sdk9` (no `global.json`) | image `mcr.microsoft.com/dotnet/sdk:9.0`, `project = "TUnitSample.Tests/TUnitSample.Tests.csproj"` and `MsTestRunnerSample.Tests/…`; TUnit with `-- --treenode-filter '/*/*/GreeterTests/*'`, MSTest with `'FullyQualifiedName~GreeterTests'` and with `args = ["--no-such-option"]`; TUnit on `sdk:10.0` | `mtp-bridge`: TUnit 4 passed, 3 failed, 1 skipped, MSTest 3 passed, 3 failed, 1 skipped; narrowed: 1 passed each; the unknown option: the run fails naming it; on SDK 10: the run fails asking for the MTP `global.json` |
| `js-vitest`, `js-jest` | `install = "npm install --no-audit --no-fund"`; `js-jest` also `runner = "jest"` (the default runner is Vitest) | Vitest: 2 passed, 2 failed, 1 skipped; Jest: 1 passed, 2 failed (one a broken file), 1 skipped |
| `rust-workspace`, `rust-broken` (adapter `rust`) | image `rust:latest` built with `rustup default stable` (Rust 1.100.1), `network = "grant"`, `--keep`; the whole workspace, `shared_name`, `is_short` (a doctest's name only), `-E 'test(ignored_with_reason)'`, `-p words@0.1.0`, `-- --run-ignored only`, `no_such_test`, `-E 'bad('`, `args = ["--lib"]` with `nextest_args = ["--retries", "2"]`; a `.cargo/config.toml` with `term.quiet = true`; a per-test `junit.flaky-fail-status = "success"` override; the workspace in `nested/` by `--manifest-path`; `install = ""` on an image without nextest; a package with a binary only; `args = ["--cargo-profile", "ci"]`; `args = ["--workspace", "--exclude", "words"]` with `-E 'package(calc) | package(words)'`; `--partition count:1/2` and `count:2/2`; a `.config/nextest.toml` that does not parse, and one with `profile = 1`; `runner = "cargo-test"`: the whole workspace (also on `rust:1.80`, cargo's older `deps/` layout, and there with `--target-dir target`, paths cargo prints relative), `no_such_test`, `--cargo-profile ci`; `rust-broken` (two packages that do not compile) with both runners; captured without progon: nextest's line for a test killed by `SIGABRT`, a quiet cargo's doctests | the report directories of `tests/fixtures/rust/`; nextest: 8 passed, 18 failed, 2 skipped: `flaky` passed on its retry, `always_fails` failed after 2 attempts, `strict_flaky` failed (flaky-result) after 2, `times_out` stopped, the library's and the binary's `tests::shared_name` and calc's and words' `api::works` four tests, each at its own place; cargo test: 8 / 18 / 2; a doctest's name: GREEN with that doctest alone; no match: NOT GREEN (no test executed); a bad filterset and no nextest: a failed `nextest` stage; the override: a failed collection (the summary's 17 failing against the report's 16); the binary-only package: GREEN, no doctests; `rust-broken`: one `(build)` per package from cargo's JSON (E0308, E0425) |
| `junit-maven`, `junit-gradle`, `junit-phpunit`, `junit-nextest`, `junit-ctest`, `junit-node` | adapter `shell`, selection `run.sh`, `network = "grant"` (the scripts download their tools), `--keep`; images `maven:3.9-eclipse-temurin-21`, `gradle:8.14-jdk21` (3072 MiB each), `php:8.3-cli`, `rust:1.85` (3072 MiB), `python:3.12.16-bookworm`, `node:22`; `junit` = `target/surefire-reports/*.xml`, `build/test-results/test/*.xml`, `reports/junit.xml`, `target/nextest/ci/junit.xml`, `reports/junit.xml`, `reports/junit.xml`; Maven also `narrow.sh` | the raw reports and consoles of `tests/fixtures/junit/` (copied from `results/shell/junit/` and `out/` of the kept run); the outcomes each test is written for: pass, assertion failure, error, skip `not today`, a test that fails only on its first attempt (passes on the retry with Surefire and nextest), a nested class or suite, a parameterized test |
| `go-mutation` | `gomutants`; `--full`; `--since HEAD~1` after committing a change; on a branch with a change and no arguments; on `main` with a clean tree; `--full --baseline` twice | `--full`: survivors on the `Clamp`/`Sign` boundaries; `--since` and no arguments: only the changed functions (no arguments: since the fork point of `main`, said before the run); clean tree: `NOT GREEN (nothing to mutate)`, exit 1, no run; the second `--full --baseline`: `Cache: N mutant outcomes reused` in the stream and the dropped survivors tested again |
| `go-mutation` with a second package added | `--split 2`, with and without `--since HEAD~1` | the group's mutation line equals that of the same run without `--split` |
| `go-mutation` with a second package `shape` (`Area`, 16 mutants) | targets `calc/calc.go:14-23` (`Sign`); `calc/calc.go:14-23 ./shape`, also with `--split 2`; the same with `--since HEAD~1` after a change of a line in `Sign`, `Abs` and `Area`; `check calc/calc.go:0-2 calc/calc_test.go:1-1 ./calc:1-2` (no VM) | the 19 mutants of lines 16-22, as in a run of `./calc`; with `./shape` 35; with `--since` only the changed lines of `Sign` and `Area`, not `Abs`; each part's note names its lines and the group's mutation line equals the unsplit one; check: exit 64 naming the three targets |
| `go-mutation` with a second package added | `check ./nope calc/missing.go` (no VM); `--split auto` twice, the first with an empty `PROGON_HOME` | exit 64 naming both targets; first run 2 parts, "no earlier finished run"; the second's choice and estimate follow from the first run's time and `timeout_seconds` (a short run: "one run, estimated ...") |
| `js-stryker` | `stryker-js`, `install = "npm install --no-audit --no-fund"`; `--full`; `--full --baseline` twice | survivors on the boundaries of `clamp` and `sign`; the second `--full --baseline`: `... kept result(s) other than Killed and Timeout dropped, they are tested again` before the run, and the Killed results reused |
| `dotnet-mutation` | `stryker-net`, `workdir = "Calc.Tests"`, a pinned tool install, `--full`; then `--full --baseline` twice | 4 survivors (`Numbers.cs` lines 7, 11, 20, 24); the second `--full --baseline`: the Killed mutants `Result based on previous run`, the survivors tested again |
| `dotnet-mutation-mtp` (tests in TUnit) | `stryker-net`, `workdir = "Calc.Tests"`, `install = "dotnet new tool-manifest --force && dotnet tool install dotnet-stryker --version 5.1.0"`, `args = ["--test-runner", "mtp"]` | the same 4 survivors as `dotnet-mutation` |
| `dotnet-mutation` | the same, targets `Calc/Numbers.cs:18-29`; then `Calc/Numbers.cs{18..29}` | lines: `{255..442}`, 2 survivors (lines 20, 24); characters: no mutant measured, the note says `{a..b}` counts characters |
| `python-mutation` | `mutmut` with `pytest` installed, `--full` | every mutant with its file line, whatever its status: killed ones, the timeouts of `countdown` (line 36), the untested nested function of `scale` (line 28), the methods `Meter.__init__` (line 19) and `Meter.over` (line 22), the second of two equal blocks of `cap_twice` (line 45), `twice` after its `@overload` declarations (line 62); no note of mutants without a line |
| `python-mutation` | the same; `--since HEAD~1` after a commit that changes a line of `sign`; then after a commit that only adds a test | only `x_sign` mutants, with survivors on its zero branch; the test-only change: NOT GREEN (no mutant measured), the note says no mutant matches the changed functions |
| `python-cosmic-ray` | `cosmic-ray` with `install` of `cosmic-ray==8.9.0 pytest==8.3.4`, `network = "grant"`, `--full --baseline` | survivors on the lines of `clamp`, `sign`, `over` and the `countdown` loop condition, one Timeout on `n -= 1`, live `done/total, survived`; a second run: `48 killed result(s) reused`; after adding a test: `kept state not reused ... tests/test_core.py`; a failing test: FAILED `[initial-run]`, mutation not run |
| `python-cosmic-ray` | `--since HEAD~1` after a commit that changes line 14 (`return 0`); `--split 2` with a second module added | `--since`: only the mutants of line 14, the note counts those left out; split: one part per module, the group's mutation line equals the unsplit one |
| `robot-basic` | `robot` with `prepare` installing `robotframework==7.5.1` (and once 6.1.1), `default = ["tests"]`, `-- --exclude hang`; `-- --include hang` with `test_timeout_seconds = 20`; `-- --test Nope` | 2 passed, 4 failed (with `file:line` and the failed keywords), 1 skipped, per-test live progress; hang: `Hangs Forever` timeout, exit 3; no match: NOT GREEN (no test executed) |
