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
| `js-node`, `js-playwright` (runners `node`, `playwright`) | the e2e profiles `e2e/.progon/js-node.toml` and `js-playwright.toml`: Node `unit`, `-- test/strings.test.ts`, `-- --test-name-pattern shout`, `^skipped$`, `^todo`, `nothing-matches`, `withbroken`, `tsx`, `identity` (on every VM alone); Playwright (image of the package's version, 3072 MiB) `e2e`, `-- --grep heading`, `-- tests/app.spec.js:5`, `-- --project chromium`, `-- --grep nothing-matches`, `webdead`, `oldbrowser`; `--keep` | as `e2e/expect/js-node.toml` and `js-playwright.toml` say: Node 8 passed, 10 failed, 2 skipped (two todo tests among the passed, the hooked tests failed at the hook, a describe failed by its `after`, a subtest, a helper's failure, a path with a space); one file or name: 1 passed, 1 failed; only a skip: NOT GREEN; only todo: GREEN; a file that does not load: `(file)` at its line next to the others; tsx: the TypeScript line; identity: 3 passed on each VM whatever its runner uid (`os.userInfo()`, `id -gn`, `/etc/passwd` and `/etc/group` root's). Playwright 11 passed (two flaky, two expected failures), 11 failed (two unexpected passes, two timeouts), 4 skipped over the two projects; the heading: 2 passed; chromium: 6, 5, 2; skips alone: NOT GREEN; a spec that does not load: `(file)`; the web server or the browser that does not start: infrastructure failure; `progon show <run> --failed` names the traces and screenshots, files of the run's results; `tests/fixtures/js/node*`, `playwright*` come from these runs |
| `jvm-gradle`, `jvm-maven` (adapter `jvm`) | the e2e profiles `e2e/.progon/jvm-gradle.toml` and `jvm-maven.toml` (images `gradle:latest`, `maven:latest`, `network = "grant"`, 3072 MiB): Gradle `unit`, `-- :core:test --tests sample.CalcTest.adds`, `-- :twin:test --tests sample.CalcTest.addFails`, `-- :core:test --tests sample.CalcTest.adds :twin:test --tests sample.CalcTest.addFails`, `partial`, `ktbroken -- :kt:test`, `stalefilter`, `strict`, `confbad`; Maven `unit`, `verify`, `verify -- -Dtest=AbsentTest#missing`, `verify -- -Dit.test=CalcIT#integrationFails`, `-- -pl core -Dtest=CalcTest#adds`, `partial`, `groovybroken -- -pl spock`, `flakes`, `crash`, `confbad`; `--keep` | as `e2e/expect/jvm-gradle.toml` and `jvm-maven.toml` say: Gradle 7 passed, 8 failed, 2 skipped (`flaky` a flaky pass); one method of one module: 1 passed, also with two tasks each narrowed to its own method; a method only the other module has, or two tasks narrowed to a method none has: NOT GREEN (no test executed); a task the build runs for a narrowed one that matched nothing: infrastructure failure; two dynamic tests of one display name: two tests; a module that does not compile (Java, Kotlin): its `(build)` failure, the other modules' results; the project's own filter matching nothing: infrastructure failure next to the other results; with the configuration cache and `--warning-mode fail`: the same as `unit`. Maven 9 passed, 7 failed, 2 skipped, `verify` 10 passed, 8 failed, 2 skipped; a module whose Surefire writes no XML: infrastructure failure; the absent unit test: NOT GREEN; the one integration test: 1 failed; Groovy that does not compile: its `(build)`; one flake over `failOnFlakeCount`, a test JVM that exits: infrastructure failure next to the other results; `tests/fixtures/jvm/` comes from these runs |
| `js-vitest`, `js-jest` | `install = "npm install --no-audit --no-fund"`; `js-jest` also `runner = "jest"` (the default runner is Vitest) | Vitest: 2 passed, 2 failed, 1 skipped; Jest: 1 passed, 2 failed (one a broken file), 1 skipped |
| `rust-workspace`, `rust-broken` (adapter `rust`) | image `rust:latest` built with `rustup default stable` (Rust 1.100.1), `network = "grant"`, `--keep`; the whole workspace, `shared_name`, `is_short` (a doctest's name only), `-E 'test(ignored_with_reason)'`, `-p words@0.1.0`, `-- --run-ignored only`, `no_such_test`, `-E 'bad('`, `args = ["--lib"]` with `nextest_args = ["--retries", "2"]`; a `.cargo/config.toml` with `term.quiet = true`; a per-test `junit.flaky-fail-status = "success"` override; the workspace in `nested/` by `--manifest-path`; `install = ""` on an image without nextest; a package with a binary only; `args = ["--cargo-profile", "ci"]`; `args = ["--workspace", "--exclude", "words"]` with `-E 'package(calc) | package(words)'`; `--partition count:1/2` and `count:2/2`; a `.config/nextest.toml` that does not parse, and one with `profile = 1`; `runner = "cargo-test"`: the whole workspace (also on `rust:1.80`, cargo's older `deps/` layout, and there with `--target-dir target`, paths cargo prints relative), `no_such_test`, `--cargo-profile ci`; `rust-broken` (two packages that do not compile) with both runners; captured without progon: nextest's line for a test killed by `SIGABRT`, a quiet cargo's doctests | the report directories of `tests/fixtures/rust/`; nextest: 8 passed, 18 failed, 2 skipped: `flaky` passed on its retry, `always_fails` failed after 2 attempts, `strict_flaky` failed (flaky-result) after 2, `times_out` stopped, the library's and the binary's `tests::shared_name` and calc's and words' `api::works` four tests, each at its own place; cargo test: 8 / 18 / 2; a doctest's name: GREEN with that doctest alone; no match: NOT GREEN (no test executed); a bad filterset and no nextest: a failed `nextest` stage; the override: a failed collection (the summary's 17 failing against the report's 16); the binary-only package: GREEN, no doctests; `rust-broken`: one `(build)` per package from cargo's JSON (E0308, E0425) |
| `php-phpunit`, `php-pest`, `php-broken`, `php-fatal` (adapter `php`) | image `php:latest` with ext-mbstring, `network = "grant"`, `--keep`; PHPUnit: the whole sample, `--fail-on-risky --fail-on-deprecation --fail-on-warning`, `--fail-on-all-issues`, `--configuration strict.xml` (with and without `--do-not-fail-on-risky`), `--filter testDoubles`, `--filter testHalves@five`, `--group slow`, `--exclude-group=slow`, `--testsuite other`, `tests/Other`, `--filter no_such_test`, `--filter testSkipped`, `install = ""`; the sample in `php app/` (`workdir`); its copy with an attribute phpunit.xml does not allow (`--filter 'testAdds$'`, and `--do-not-fail-on-phpunit-warning`); Pest: the whole sample, `--filter doubles`, `--group slow`, `tests/Unit/WordsTest.php`, `--filter no_such_test`; `php-broken`, `php-fatal`; two runs in a row on one VM of a test that leaves a marker in `COMPOSER_HOME` and `COMPOSER_CACHE_DIR` and fails on finding one | the report directories of `tests/fixtures/php/` (44, with a copy of the PHPUnit sample with more tests, `phpunit-mix-*`, and of the Pest sample, `pest-mixed`); the counts of each run are those of `e2e/expect/php-*.toml` (the whole PHPUnit sample 11 passed, 7 failed, 3 skipped, 1 incomplete; Pest's 7 / 6 / 5 / 1), each failure at the line the design names (the trait's assertion, setUp's call, the test's call into src/, src/'s frame after vendor/'s), an issue failing its test only when it is all a failed run has (notice, risky, a direct but not an indirect deprecation, a suppressed one `<source>` counts), class hooks that fail or throw, a stopOnRisky run not green, the XML the preparation makes read; Pest: the helper's line in tests/Pest.php, a PHPUnit class it runs with its reasons; no match: NOT GREEN (no test executed), skipped alone too; the parse error a `(load)` at `tests/BrokenTest.php:14`; the fatal error fails `testDeclaresTheClassTwice` at line 15; the configuration warning a `(phpunit)` failure, none when told not to fail; no `vendor/bin/phpunit`: a failed `php` stage; the marker runs: both green |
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

## Accepting survivors

Accepting survivors ([project-setup.md](project-setup.md), "Accepting survivors"; the model in
[model.md](model.md), "Accepting survivors") is checked on a real file system with a real mutation run. The
examples use this repository's own client mutation kind, whose command is in the `## Testing` section of
[AGENTS.md](../../AGENTS.md); any project with a mutation kind and a profile under git does the same. The registry
is a file of the repository, beside the profile, so each step is checked on the tree: start from a clean checkout
(`git status --short --untracked-files=all` prints nothing), and before each step keep that command's output and a
copy of the registry (or note that there is none); after a step that writes, the only change is the registry's;
after a refusal, the command prints the same and the registry is byte for byte the kept copy (`cmp`), or still
absent.

### The cycle

1. A mutation run with survivors: `progon client mutation "progon.acceptance.x_accepted_lines*"`.
2. `progon show <run> --survived`: each survivor with its handle; the summary ends with the counters (`to review`
   the number of survivors, `accepted 0`) and the two hints.
3. `progon accept <run> <handle> --reason "..."` for one survivor: exit 0, the registry
   `.progon/accepted/<project>.json` holds one entry with that reason, the run, the date and the mutant's
   fingerprint; nothing else in the tree changed.
4. `progon show <run> --survived` again: the accepted survivor is not listed, `accepted 1`, `to review` one less;
   `--all` lists it with its state. `progon show <run>` ends with the same counters; the verdict is the one of
   step 1.
5. `progon show <run> --accepted`: the registry's path and the entry `matched`, with its id, reason and the command
   that drops it.
6. `progon accept <run> --drop <entry id>`: the entry is gone from the registry; `show <run> --survived` lists the
   survivor again, as in step 2.
7. The refusals exit 64, name each refused argument with its code ([model.md](model.md), "Accepting survivors")
   and change nothing (the tree check above, before and after each):
   - the same handle twice in one command (`repeated`);
   - a handle of a mutant that is not `Survived` (`not-survived`): the view of survivors of the finished run lists
     `NoCoverage` mutants with their handles too (a killed one has no handle to name); targets whose run leaves no
     `NoCoverage` mutant need others that do (the counters say `no coverage C`);
   - `--reason ""` (`no-reason`);
   - a run not finished (`not-finished`): start one with `--background`, write down the run id it prints, and accept
     any handle against the new id while `progon status <id>` says it is `starting` or `running`: the one refused
     argument is `run`, before any handle is looked at; an attempt made after the run has finished does not count,
     and is made again with a new run.

### Parallel accepts

Accept N different survivors of one run at the same time, each its own process, against a known base:

1. The reference: from a committed registry (the base; none is a base too), accept the N handles one command after
   another, and keep the entry ids `progon show <run> --accepted --json` lists (`entries`, field `id`). Put the
   registry back to the base (`git checkout -- <registry>`, or remove it when the base is none).
2. The same N accepts at once, each process's id kept and waited for alone, its exit code written down:

   ```sh
   progon accept <run> <h1> --reason "parallel" & p1=$!
   progon accept <run> <h2> --reason "parallel" & p2=$!
   progon accept <run> <h3> --reason "parallel" & p3=$!
   wait $p1; echo "h1 $?"
   wait $p2; echo "h2 $?"
   wait $p3; echo "h3 $?"
   ```

Every code is 0, and the registry is one whole JSON document whose entry ids are the base's and the reference's,
each once, nothing else. Accepting needs no VM and takes a lock of the file system, so this check is repeated on
each platform a client runs on (macOS among them).

### Accepted verdicts of an earlier review

The mechanism holds over time when verdicts made on an earlier run are accepted and later runs hide exactly what
they should. The procedure, with the inputs written down before the runs that count:

1. Inputs, chosen and written down first and not changed afterwards:
   - a snapshot (a commit) with the same product code and the same tests as the runs the verdicts were made on;
   - the explicit targets of both runs below (mutant name patterns, or targets of the tool);
   - one unchanged control: an accepted mutant whose code the current version keeps as it is; expected `Survived`
     and not in the queue;
   - one changed control: an accepted mutant whose place the current version rewrote; expected in the queue.
2. The snapshot's run, with the client under test (not the snapshot's own): `git checkout <snapshot>` in the
   project's checkout, then the mutation run with the targets of step 1; write down its run id. The profile there
   must give the project, kind, `workdir` and sources the current profile gives: a fingerprint holds them, and an
   entry made under others matches nothing later.
3. Match each verdict of the review to a survivor of that run by its function and mutation, and accept the matched
   ones with `progon accept <run> <handle>... --reason "..."`, the verdict's reason as the reason. Write down each
   verdict that matches no survivor, or more than one, with the reason. No accepted survivor fails the check. Write
   down the entry ids of both controls from `progon show <run> --accepted --json` (`entries`: `id`, `file`, `line`,
   `mutator`).
4. Back to the current code with the same registry: copy the registry (`.progon/accepted/<project>.json` beside the
   profile) out of the tree, `git checkout <current>`, and put it back at the same path beside the current profile.
5. A mutation run of the current code with targets that cover every accepted place; write down its run id. `progon
   show <run> --accepted --all` lists both controls' entry ids, so the run reads that registry. Each unchanged
   accepted mutant is measured `Survived` and is not in the queue of `show <run> --survived` (`--all` shows it
   accepted); the changed control is in the queue; no other accepted mutant is in the queue unless its code
   changed, which is written down for each.
6. A diff run of the current code (`--since <base>`), finished, its run id written down: `progon show <run>
   --accepted --all` lists no `stale` entry.

A control that is lost (not measured, or its place gone from the targets) fails the check; the procedure is done
again with controls chosen anew, before new runs. A control is never replaced after a result has been seen.

## Mutation runs that die

The acceptance set kills mutants' test processes and ends runs by `--timeout` (the `*-death` and `stryker-net-oom`
rows); the ways of dying below, the mixed pools of server versions and the state of a run killed for memory are
checked by hand, on a staging root of the VMs (`server/docs/install.md`), once before a release that changes the
runner, the death report or an adapter's partial results. Each check is written down with its run id and what was
observed. A check that cannot be made even by hand is recorded as such, with why.

The five tools run from their death samples, the e2e profiles `e2e/.progon/cosmic-ray-death.toml`,
`gomutants-death.toml`, `mutmut-death.toml`, `stryker-js-death.toml` and `stryker-net-oom.toml`, kind
`mutationslow` (from its first mutants on, every test sleeps into the tool's own timeout, so the run lasts while
the step is made), with the arguments of its row in `e2e/matrix.toml` but without `--timeout`, from the repository
root:

```sh
client/bin/progon mutmut-death mutationslow --full --profile e2e/.progon/mutmut-death.toml --keep
```

The run prints its VM and grant. On that VM, as its SSH user, the run's container and the tool's process are:

```sh
docker ps -q --filter label=progon.grant=<grant> --filter label=progon.role=run          # <container>
docker exec <container> cat /work/results/progon/test-exit.status.pid                     # the process progon started
```

That process is the tool for Cosmic Ray, gomutants and mutmut; for StrykerJS (`npx`) and Stryker.NET (`dotnet`) it is
a launcher, and `<tool pid>` is its child that runs Stryker (`/proc/<pid>/cmdline`). Killing only the launcher leaves
the tool running to its own report: the run is then complete, with the launcher's death as its cause.

Make the step once the tool has measured mutants: for Cosmic Ray, gomutants, StrykerJS and Stryker.NET when the
live line shows them (`done K of M`, K > 0); mutmut writes no live counter before its end, so for it when a key of a
`.meta` under `mutants/` in the container has an exit code (`docker exec <container> grep -l '": [0-9-]' -r
/work/repo/mutants`), about a minute into its test stage. Then `progon show <run> --json` and the summary give what
is checked in every cell: the line `cause of death: ...` (`meta.death.cause`), `mutation: measured N of M ...` with N
and M by the definitions of [model.md](model.md) ("Partial results"), the data's completeness, and the verdict: not
GREEN when the data is partial (a run whose tool lived on to its own report is complete, and may be GREEN with the
cause it saw). The tool's own
files of the same run (cosmic-ray's session, gomutants' cache, mutmut's `.meta`, StrykerJS's events, Stryker.NET's
events) are the reference for N: every mutant they hold measured is measured in the report, with its status.

| Way of dying | Step | Expected cause | Also observed |
|---|---|---|---|
| the tool's process killed by a signal | `docker exec <container> kill -9 <tool pid>` | by the status of the process progon started: `tool killed by signal 9` when that is the tool (Cosmic Ray, gomutants, mutmut); under a launcher, which passes the end on as an exit code (Stryker.NET's `dotnet`), `undetermined (exit 137)`; killing only a launcher (StrykerJS's `npx`) leaves Stryker to its own report: complete data with `tool killed by signal 9` | partial data, nothing of the tool's later mutants (but the launcher case) |
| the tool's process killed for memory, the runner alive | `docker exec <container> sh -c 'echo 1000 > /proc/<tool pid>/oom_score_adj'`, then `docker exec <container> sh -c 'head -c 64G /dev/zero \| tail'` (`tail` holds a line with no end until the cgroup's limit) | as above by the started process's status: `tool killed by signal 9`, under Stryker.NET's launcher `undetermined (exit 137)` | the observation `processes killed for memory`; the memory line `runner memory: peak X of Y, K process(es) killed for memory`; no mutant `Pending`, `memory` without evidence bound to its own attempt, and no cause says memory (no evidence names the kernel's victim) |
| `docker kill` of the container | `docker kill <container>` | `undetermined (exit 137)` | the memory line `runner memory: last known peak X of Y` (no count of kills), or `memory measurement unavailable` |
| OOM of the container (its PID 1) | `docker exec <container> sh -c 'echo 1000 > /proc/1/oom_score_adj'`, then the `head \| tail` above | `undetermined (exit N)` | `processes killed for memory` when the journal saw the kill; a runner that died at once: its last known peak and limit, no count of kills |
| cancel | `progon cancel <run>` | `cancelled` | the stop's observation when the tool had ended first |
| timeout | the acceptance set's `mutationslow ... --timeout` rows | `timeout` | — |
| a stop by the broker | the profile with `broker = true` and `broker_refusal = "fail"`; then one request the broker refuses: `docker exec <container> sh -c 'curl -s --unix-socket "${DOCKER_HOST#unix://}" -H Content-Type:application/json -d "{\"Image\":\"alpine:3.20\",\"HostConfig\":{\"NetworkMode\":\"host\"}}" http://docker/containers/create'` | `stopped by the broker` | `show --infra`: the refusal (`unsafe_network`) |

Two more runs, each with one tool that keeps state (cosmic-ray) and one that does not (mutmut):

- a test process killed for memory and then the tool killed by a signal: raise the `oom_score_adj` of a test
  process of the tool (a child of `<tool pid>`, `ps -o pid,ppid,args` in the container), the `head | tail` step,
  then `kill -9 <tool pid>`: the cause is the signal, `processes killed for memory` an observation;
- a test process killed for memory while the tool goes on and exits 0 (the first step of the item above, without
  the kill): no cause of death; the warning `Killed/Timeout results may be affected by memory kills`; never GREEN:
  `INFRASTRUCTURE FAILURE` (container OOM-killed) when Docker marked the runner container so, which goes first, else
  `NOT GREEN (incomplete mutants)`.

The memory line (SC-003): while the run goes on, read the runner's own numbers, `docker exec <container> cat
/sys/fs/cgroup/memory.peak /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.events` (cgroup v2 with the
container's own cgroup namespace). After a kill for memory with the runner alive, the line's peak, limit and number
of processes killed equal `memory.peak`, `memory.max` and `oom_kill` of `memory.events` read last; after the
container died at once, the line gives the last known peak and the limit and no count.

### Servers of two versions

A client that sends the declared exports only to a server whose grant names them works with an older server, and an
older client with a newer one. Three roots are needed: one with the server of the release before the change (the
old one), one with the new server, and two VMs of those two versions under one root path (`vm.root` is one value).
Check each root with `python3 <root>/bin/progon-server.pyz hello --protocol 1` (`server_version`).

| Check | Run | Expected |
|---|---|---|
| a new client, the old server | the `mutationslow` runs of mutmut and StrykerJS with `--timeout`, `vm.root` the old server's root | no `.progon-export/` under the run's `results/`; StrykerJS: data `counter` (done K of M); mutmut: data `counter` only when its live counter was written, else `none`, its reason saying the server does not take declared exports; the run is otherwise as before |
| the latest released client, the new server | the client of the latest release (`progon version` names it) against the new server's root, any mutation row | an ordinary run; no `.progon-export/` under its `results/` |
| a mixed pool | `vm.hosts` of both VMs, the root they share, the same runs a few times, `--quota-wait` so both VMs take runs | each run as its VM's server decides (the grant's `features`): `.progon-export/` and per-mutant partial data on the new server's VM, the counter on the old one's; the VM is named by the run's first lines |

### State after a run killed for memory (SC-009)

cosmic-ray and Stryker.NET, three `--full --baseline` runs of one project and kind without `--fresh` (the kept
state is per project and kind): the first makes the state, the second has a kill for memory that no evidence binds
to a mutant, the third has none. The unbound kill: the memory step above on a test process of the tool, the tool
going on; or, reproducibly, a process the profile's last `prepare` step leaves behind, which a few seconds into the
test stage raises its own `oom_score_adj` and fills the memory (`(sleep 8; echo 1000 > /proc/self/oom_score_adj; head
-c 64G /dev/zero | tail) > /dev/null 2>&1 &`): the kernel kills it, a process of no mutant. A sample whose own fault
runs a test host out of memory (`stryker-net-oom`) kills for memory in every run and never keeps state.

1. After the first run, note the size and time of the kept files under `<home>/state/<project>/<kind>/`
   (cosmic-ray's session and its files list, Stryker.NET's `stryker-net-baseline.json`).
2. The second run: the warning `Killed/Timeout results may be affected by memory kills`, one line per file `<file>:
   not kept, processes were killed for memory during the mutations without evidence bound to a mutant`, the kept
   files the same as after step 1.
3. The third run starts from the state of the first: the files of step 1 are restored, and what it reuses can only
   come from them (cosmic-ray: `N killed result(s) reused from the kept session`; Stryker.NET: `Result based on
   previous run`). An unbound kill leaves the statuses as the tool gave them, so the second run may have no `Pending`
   mutant; a `Pending` mutant measured again is the check of a kill bound to its attempt (the signal rows above).

## Source store

The source store rows of the acceptance set (`e2e/README.md`, "The source store rows") see the way each run's sources
went up and its verdict; what they cannot see is checked by hand on a staging root whose `server.toml` enables the
store (`server/docs/install.md`), once before a release that changes the client's way of sending the sources, the
store or `upload`. Each check is written down with its run ids and what was observed; one that cannot be made even
by hand is recorded as such, with why.

1. The same tree both ways. A run releases its grant and its `src/` goes with it, so the check uses one snapshot made
   for it and two grants of its own, and compares the two published trees before anything starts:
   - The snapshot: a directory with what the runs put there, `.progon-run/history.bundle` (`git bundle create`), a
     mutation kind's `.progon-run/state/`, `.progon-run/baseline.patch`, the folders of several `[[source]]`, a name
     and a link text that are not UTF-8, links, empty directories and owner execute bits. From a checkout,
     `sources.prepare` (`client/progon/sources.py`) makes its manifest and `archive.pack` its archive.
   - Two grants on the VM's staging root, with `acquire` of progon-server (protocol §3) and two request keys. Grant A
     takes the archive with `upload`. Grant B takes the manifest with `source-ask`, then with `source-put` the
     contents its `need` names (a store warmed by an earlier `upload` of the same tree, so the way is taken).
   - Before any `start`, the two `repo/` trees under the grants' `workdir` are equal by path, type, bytes, owner
     execute bit, link text and empty directories (`find`, `stat`, `cmp`, `readlink`). Then both grants are
     released, and so they are when a step fails on the way.
2. A cold miss. A tree whose missing contents are over `source_fallback_bytes`, run with an image the VM already has
   and no `image_setup` (so nothing but the sources is timed), with `--keep` (a green run's cleanup removes its
   `server/` otherwise): the run's `server/calls.log` has exactly `source-ask` and `upload` between `acquire` and
   `start`, and `progon show <run>` says `upload: archive (miss)`. That log writes each call's line when the call
   ends, to the second: the upload phase runs from the line of the call before the first `source-ask` (or `upload`)
   to the line of the last `upload` or `source-put` before `start` (of the last `source-ask` when a publishing one
   was the only call), give or take 1 s. Write it down three times each with the fill and with the store off. Also
   write down the share of the files the fill left out (the grant's `source_store_skipped` event in `diagnostics`).
   The next run of the same tree on that VM, after a whole fill, is warm (`upload: source store`, no file of the
   project sent). A tree whose own `.progon-run/` contents are over the line goes by the archive again.
3. An older client and the switch. A client without the store, and this client with `PROGON_NO_SOURCE_STORE=1`, on a
   root that enables it: `upload` answers as on a root without the store, the fill takes place, the verdict is the
   same.
4. Failures. A `source-put` whose answer is lost before the tree is published and one lost after (cut the SSH
   connection at each point): the check `source-ask` goes on with the published tree, or the archive goes up.
   Lose the first check's answer after publication too: if the budget and activation deadline allow a second
   check, it finds the published tree and no archive goes up. A store
   that refuses (`source_store_unavailable`), a content removed between the answer and the put (`source_missing`, then
   one more pair) and a short `activation_seconds` (the client goes to `upload` with time left): each run ends with
   the verdict of a run without the store and `progon show <run>` names the way.
5. The VM's disk.
   - An idle VM: `gc` runs there as anywhere else (`server/docs/install.md`).
   - The choice of a VM. Make a VM whose free space is too little for the grant a run asks only because of the
     store's pins of operations whose grants have ended (`status` before shows the room it leaves). The other VMs
     have no room. Then run an ordinary command without `--quota-wait`. Expected: the expired pins are freed, the
     acquire on that VM succeeds, and the run's `state.json` names it. `status` after shows the room the freeing gave.
     Exhaustion: when the space freed is still too little, the run gets the refusal it would get without the store,
     with the same code and numbers.
   - A full filesystem while the tree is written (a small filesystem as `source_store`): the run fails as `upload`
     fails there, with the same stage and code, and no half-built `repo/`.
   - Two versions on one VM. Install the previous server version on another root of the same VM. Read `status` and
     `acquire`'s numbers on the new root, run `gc` of the old version on its root, and read them again: the same
     numbers. Then the same the other way round, the old root's numbers around a `gc` of the new one.
6. Many files. A tree of about 2000 small files (say 8 KiB each, all new, under `source_fallback_bytes` together) on
   a root that keeps thousands of grant records, as a pool's roots do (grants are kept until their retention ends),
   timed as in 2 with the archive (`PROGON_NO_SOURCE_STORE=1`) on the same VM. Expected: the cold run's upload phase,
   `source-ask` (with the runner script) and `source-put` of every other file, is at most a few seconds longer than
   the archive's; the warm run's, the same tree again, is shorter than the archive's (one `source-ask --publish`, no
   archive packed). Write down the three times and the root's number of grant records (`find <root>/state/grants
   -maxdepth 1 -type f -name '*.json' | wc -l`).
