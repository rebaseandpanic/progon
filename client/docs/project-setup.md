# Setting up a project for progon

A project is ready for progon when its repository has `.progon/<project>.toml`.
Without it `progon <project> <kind>` answers `profile <project>.toml not found`: create it as
below, commit it, and from then on every agent runs the project's tests with one
command.

progon not installed or not configured yet: [agent-runbook.md](agent-runbook.md) first (`progon help start`).

## What goes into `.progon/`

| File | Committed | What it is |
|---|---|---|
| `<project>.toml` | yes | the profile: image, stack adapter, one table per test kind |
| more `*.toml` | yes | other projects of the same repository (one profile per project) |
| `config.local.toml` | **no** (add to `.gitignore`) | optional site config (VM hosts, root) |

`<project>` is the name you type: `progon api unit` reads `.progon/api.toml`. It cannot be the name of a progon
command (`show`, `status`, `wait`, `cancel`, `list`, `check`, `update`, `version`, `help`).
Run progon from the repository root. progon reads one config file, not a merge: `$PROGON_CONFIG`, else
`./.progon/config.local.toml` when it exists, else `$XDG_CONFIG_HOME/progon/config.toml`
(`~/.config/progon/config.toml`); see [configuration.md](configuration.md).

The grant owner is `run.owner` (else `<user>@<hostname>`) plus the session id of a recognised agent CLI, so
agents sharing one config get owners of their own when their accepted session ids differ (with none accepted
the owner is the base); a non-empty `PROGON_OWNER` replaces it whole. `[run] owner_env = ["NAME", ...]`
adds more session id variables (names only, never a credential, none starting with `PROGON_`; update the client
before adding it):
[configuration.md](configuration.md#the-run-owner). Each identity variable with a non-empty value the owner
rejects is one warning line on stderr per run command (its name and reason, never the value); an empty one
is skipped silently. A run's owner is `owner` in `progon status <run> --json` (in each part's row of a group's).
To show on the VMs which agent and machine hold a grant, put the machine into `run.owner` and a variable with the
agent's name into `owner_env` ([configuration.md](configuration.md#the-run-owner), "Telling who holds a grant");
the grant names the run's repository by itself (the `origin` URL without credentials, else the directory name).

## Steps

1. Pick the stack template below, save it as `.progon/<project>.toml`.
2. Name the kinds you need: `unit` (no external services), `integ` (with fixtures:
   databases, queues), `mutation` (a mutation tool). A kind is a table
   `[kind.<name>]`; it inherits `[defaults]`.
3. `progon check <project> <kind>` — validates the profile (that kind, its options, narrowing and mutation
   targets) without touching the VMs; the snapshot and what depends on it are checked when the run starts.
4. `progon <project> <kind>` — the first real run; fix what it reports.
5. Commit `.progon/<project>.toml`, and put the commands into the testing section of
   the project's `AGENTS.md`: command `progon <project> <kind>`, narrow run
   `progon <project> <kind> <test or filter>`. The project's agents need the rules for
   running tests once: the snippet in `progon help start`, step 6.

Run independent profiles or kinds with one result using
`progon --group --part api unit --part app integration`. Put the filters and run options after
their own `--part`. Use `--quota-wait S` before the first part to set the wait for all parts.
See [profiles.md](profiles.md#running-several-profiles-or-kinds-together).

## Templates

`root = ".."` makes the repository the snapshot (tracked and untracked, not
ignored files; `.git`, `.netrc` and submodule contents are not taken, symlinks are taken as links when they point inside the tree, refused (exit 64) otherwise: see "`[[source]]`" in
`progon help profiles`). The VM pulls a registry image when it does not have it yet, and an image given by a tag (`rust:latest`) is checked with its registry at most every `image_check_seconds` of the VM's `server.toml` (server/docs/install.md) and pulled again when the registry has a newer one; one pinned by digest (`name@sha256:...`) never;
the run starts from the image the VM answered, named in the summary's `image:` line (when the
registry cannot be asked, the image the VM has, and the line says `registry not checked`)
(`prepare_image = false` only for an image put on the VMs by hand that is in no registry);
`network = "grant"` is needed for anything that downloads packages.

A bare `sha256:<64 hex>` image ID only works on a VM that already has the image.
Use `name:tag` or `name@sha256:<manifest digest>` for a pullable runner image.
For a service image without a registry, include an OCI image tar in the snapshot, set
`broker = true`, and load it with `prepare = ["docker load -i test-image.tar"]` from the runner.
Give the service `broker_cpu` and `broker_memory_mib` and start it in a later `prepare` command
or from the tests. Fixtures start before `prepare`.

A runner image no registry has: `image_build = "<name>"` in place of `image` builds the folder
`.progon/images/<name>/` (a Dockerfile, its last stage, linux/amd64) on the VM before the run
(`image_build_timeout_seconds`, the whole stage with sending and waiting, 60..86400, default 5400). A kind's own `image` or `image_build` replaces the other
from `[defaults]`; both in one table, or `image_setup` / `prepare_image = false` with `image_build`, are refused.
The image needs `sh` and the runner's utilities (`mkdir`, `date`, `cut`, `mv`, `rm`, `cat`, `tail`, `wc`, `sleep`,
`kill`; `git` for `--since`, `git` or `patch` for a baseline; a lack fails the start, `image_tools_missing`, with
the names; no `sh` at all is the server's `image_unusable`) in PATH, tools in system paths readable by any uid
(with `broker = true` the broker's tools stay first in PATH, before a PATH from `env` or `$PROGON_ENV`),
nothing under `/work`, `ARG` defaults, pinned downloads, no secrets in the folder; `USER`, `WORKDIR`, `ENTRYPOINT`,
`CMD`, `HEALTHCHECK` do not apply (entrypoint setup goes to `prepare`). The folder sits beside the profile, in the git
tree, and sends what a snapshot would take (no symlinks, devices, setuid/setgid files; at most 128 MiB compressed,
512 MiB, 10000 entries, counting each content tree once); it is never part of the sources' snapshot. Another folder is named as
`progon.local/<name>` (a literal, no tag; no cycle; at most 8 deep). The client skips unreachable stages' folders
when the reachable bases' ONBUILD triggers are known. `Dockerfile.dockerignore` takes precedence over
`.dockerignore`. The build is stage `image` of the run
on its VM, before the sources (`progon status`: `building image <folder> (step i/n, …)`); its logs land in
`image/<folder>.log` of the run directory, printed by `progon show <run> --build-log` (`show <group>
--build-log`: per part; text only, `--json` is refused). The raw retention period applies to these logs and to the
image folder archives. The summary has a line per folder (`image <folder>: built
<key> in <N>s`, `present <key>`, `waited <key> <N>s`), and for a failed build the folder, the step and its last
lines (a timeout says whether the build or the wait for another run's build ran out; Ctrl-C or `progon cancel`
cancels the stage, keeps its logs, releases; 50 s without an answer of the VM gives the stage up); a log that did not arrive whole is said in the summary (`the full build log did not arrive (K of N bytes
kept)`) and listed in `meta.image_build.log_incomplete`. In `report.json`, `meta.image_build` records the build outcome
when the VM provides one. A failed entry in `stages` has `cause: "image_session_lost"` if the session window
expires, or `cause: "image_context_recovery_timeout"` if the client cannot recover after a lost folder upload reply
([report fields](model.md#stages)). The tests' `timeout_seconds` is not shortened by the image build.
`progon check <project> <kind>` checks all of it
before any VM (`image_build_invalid`, the rule, the place, a hint). Such a kind runs only on a VM that can build
project images: none ready is `image_builder_unavailable` with each VM's reason (an older progon-server, a builder
not set up, a passing reason). A stage that fails for its VM's builder or disk (`image_builder_unavailable`,
`image_insufficient_disk`, `image_disk_full`) releases the grant and goes to the next VM in the same call. The fallback
skips VMs that already reported a disk shortage and keeps their measurements. A failure of the description is never
tried elsewhere. With no VM left, the failure names each VM with its disk numbers. See "Building the runner image"
in `progon help profiles`.

Go:

```toml
schema = 1
root = ".."
[defaults]
adapter = "go"
image = "golang:1.24"
network = "grant"
[kind.unit]
```

.NET:

```toml
schema = 1
root = ".."
[defaults]
adapter = "dotnet"
image = "mcr.microsoft.com/dotnet/sdk:9.0"
network = "grant"
nuget_cache = true
memory_mib = 4096
[kind.unit.options]
project = "MyApp.sln"
[kind.unit.selection]
filter = "Category!=Integration"
```

.NET on Microsoft.Testing.Platform (a `global.json` with `"test": {"runner": "Microsoft.Testing.Platform"}`,
found from `workdir` up): use an SDK 10 image; progon switches to MTP by itself. MSTest/NUnit keep `filter`
(NUnit needs the package `Microsoft.Testing.Extensions.TrxReport`). xUnit v3 takes no `filter`: put a fixed
filter in `args = ["--filter-not-trait", "Category=Integration"]` and narrow with
`progon api unit -- --filter-class Ns.FooTests` or `-- --filter-method Ns.FooTests.Bar`. TUnit takes no `filter`
either: narrow with `-- --treenode-filter '/*/*/FooTests/*'` (a test: `/*/*/FooTests/Bar`, a property:
`'/*/*/*/*[Category=Fast]'`), one per run; a fixed one goes into `args`. A per-test timeout needs
the package `Microsoft.Testing.Extensions.HangDump`. MTP applications (TUnit, or `TestingPlatformDotnetTestSupport`
set) without that `global.json` need an SDK 8/9 image: progon passes their options after `--` (`runner =
"mtp-bridge"`; also for `MSTest.Sdk` without `UseVSTest`); the SDK 10 refuses MTP 2.x applications without the `global.json`. `options.runner = "vstest" | "mtp" | "mtp-bridge"`
overrides the detection.

.NET builds only what `dotnet test` builds (the test projects and their references). Tests that load another
project of the solution from its `bin/` at test time (a fixture app, a plugin) need it built first:
`prepare = ["dotnet build MyApp.sln -c Release"]` (the same configuration the tests look in); without it they fail
with `DirectoryNotFoundException` for that `bin/` directory.

Python (pytest; for plain unittest use `mode = "unittest-discover"` and drop `prepare`; the live progress also reads
pytest-xdist's output, `args = ["-n", "auto"]` with pytest-xdist installed):

```toml
schema = 1
root = ".."
[defaults]
adapter = "python"
image = "python:3.12-bookworm"
network = "grant"
prepare = ["python3 -m pip install --user -r requirements.txt"]
[kind.unit.options]
mode = "pytest"
```

Robot Framework (`progon <project> acceptance -- --include smoke tests/login.robot`: `--test`, `--suite`,
`--include`, `--exclude` and paths; per-test progress; `test_timeout_seconds` bounds the whole run):

```toml
[kind.acceptance]
adapter = "robot"
image = "python:3.12-bookworm"
network = "grant"
prepare = ["python3 -m pip install --user robotframework==7.5.1"]
[kind.acceptance.selection]
default = ["tests"]
```

Rust (cargo-nextest, and `cargo test --doc` for doctests; `runner = "cargo-test"` for plain `cargo test`; narrowing
`-p words -E 'test(short)' adds`, `-- --run-ignored only`; the whole workspace unless narrowed to packages; cargo
arguments in `args`, nextest's in `nextest_args`):

```toml
[kind.unit]
adapter = "rust"
image = "rust:latest"
image_setup = ["rustup update stable --no-self-update && rustup default stable"]
network = "grant"
```

PHP (PHPUnit; `runner = "pest"` for Pest; narrowing `tests/Unit -- --filter testAdds --group slow`; `composer install`
in preparation; php:latest needs ext-mbstring for PHPUnit):

```toml
schema = 1
root = ".."
[defaults]
adapter = "php"
image = "php:latest"
image_setup = ["apt-get update && apt-get install -y --no-install-recommends unzip git libonig-dev && docker-php-ext-install mbstring"]
network = "grant"
[kind.unit]
# Pest:
# [kind.unit.options]
# runner = "pest"
```

JS/TS (vitest; `runner = "jest"` for jest):

```toml
schema = 1
root = ".."
[defaults]
adapter = "js"
image = "node:22-bookworm"
network = "grant"
[kind.unit.options]
runner = "vitest"
```

The Node test runner (`node --test`), and Playwright Test in the Playwright image of the project's
`@playwright/test` version:

```toml
schema = 1
root = ".."
[defaults]
adapter = "js"
image = "node:latest"
network = "grant"
[kind.unit.options]
runner = "node"
install = ""          # no dependencies; else npm ci (the default)

[kind.e2e]
image = "mcr.microsoft.com/playwright:v1.65.1-noble"   # the version in package.json
memory_mib = 3072
[kind.e2e.options]
runner = "playwright"
```

Narrowing: `progon app unit -- test/calc.test.js --test-name-pattern 'adds'`, `progon app e2e -- tests/app.spec.ts:12
--grep 'title' --project chromium`; the traces and screenshots of failed tests: `progon show <run> --failed`.
JavaScript live progress publishes the first four test outcomes as they arrive, then in batches of up to 32 outcomes
or about one second, and at the end of the stream. An I/O failure is retried on the next update.

JVM (Gradle or Maven, found from the project's files; JUnit 5/6, Kotest, Spock):

```toml
schema = 1
root = ".."
[defaults]
adapter = "jvm"
image = "gradle:jdk21"   # or a maven image; the project's ./gradlew or ./mvnw is used when it has one
network = "grant"
memory_mib = 3072

[kind.unit]

# Maven's integration tests (Failsafe), read with the unit tests' reports
[kind.verify.options]
goals = ["verify"]
```

Narrowing: Gradle `progon app unit -- :core:test --tests 'pkg.CalcTest.adds'`, Maven `progon app unit -- -Dtest='CalcTest#adds' -pl core`
(`progon app verify -- -Dit.test='CalcIT'` for one integration test).

Integration kind with Postgres, added to one of the profiles above (any image works the same way; the fixture
is reachable by its `name` as host name). Kinds do not share `options`: repeat what the stack needs in
`[kind.integ.options]` (`mode = "pytest"`, `runner = "jest"`) or put it in `[defaults.options]`:

```toml
[kind.integ]
env = { DATABASE_URL = "postgres://postgres:test@pg:5432/postgres?sslmode=disable" }
[[kind.integ.fixture]]
name = "pg"
image = "postgres:17-alpine"
pull = true
cpu = 1
memory_mib = 512
env = { POSTGRES_PASSWORD = "test" }
tmpfs = ["/var/lib/postgresql/data"]
ready = ["pg_isready", "-U", "postgres", "-h", "127.0.0.1"]
```

Tests that start containers themselves (Testcontainers, `docker compose`,
`docker build`): add `broker = true` and the room they need,
`broker_cpu = 2`, `broker_memory_mib = 2048`. A container started in `prepare` joins the
request network to be reachable by name: `--network "$PROGON_NETWORK" --network-alias NAME`. A sibling container
that shares files with the runner gets its group with `--group-add "$PROGON_SHARED_GID"` (the only group allowed);
`$PROGON_GRANT_ID` is the request's id (the broker labels the request's containers `progon.grant` itself and refuses
`progon.*` labels; use your own, e.g. `--label test.grant="$PROGON_GRANT_ID"`). A container that runs setuid binaries
(`sudo`) needs `--security-opt no-new-privileges=false` (compose: `security_opt: ["no-new-privileges=false"]`).
`docker buildx build` with BuildKit features (`--output type=oci,dest=...`, `--provenance`, `--attest type=sbom`):
add `buildkit = true` (with `broker = true`; room `buildkit_cpu = 1`, `buildkit_memory_mib = 1024` by default; the VM
needs BuildKit set up, see "BuildKit" in `progon help profiles`). Include trusted CA certificates in the runner
image for registry access. `--load` (and `docker load -i`) puts the image into
the request's Docker as its own, `docker run own:1` then works; `--resource` is refused (RUN steps run within the room
above). A file written to `/work/results` comes back to `<home>/runs/<run>/results/`; a green run keeps it only with
`--keep`.
A stand that depends on the selected tests: `$PROGON_NARROWING` names a file with the run's narrowing arguments as
typed (`progon svc integration ./internal/billing/...` gives one line, `./internal/billing/...`), one per line, empty
without narrowing; e.g. `scope=all; if [ -s "$PROGON_NARROWING" ] && ! grep -qv '^\./internal/billing/'
"$PROGON_NARROWING"; then scope=billing; fi; sh scripts/integration-test.sh up "$scope"` in a prepare script. Not
the adapter's rendering (.NET `--filter X` arrives as typed, the default filter is not there); the file is `progon/narrowing.txt` of the
results, kept with them (`--keep`, a run not green), and a step that prints it logs it, so no secrets as narrowing; an argument with a line break or not valid UTF-8 is refused (exit 64).
Code that retries what the broker refuses (`--network host`, sysctls) would run until the timeout: `broker_refusal = "fail"`
ends the run at the first refusal, exit 2 `reason=broker refused <code> <status>: <message> (<details>)`; for
`budget_exceeded` the details are the used, requested and limit CPU and memory to size `cpu`/`memory_mib` by. A stopped run (this,
`progon cancel`, the timeout) keeps the JUnit reports the tests wrote before the stop; `progon show <run> --failed`
lists the shell script the stop ended as `<script> (stopped)` with the end of its output.
A run that timed out or failed adds `cpu: ...` when it hit its own CPU limit (raise `cpu`) or its tasks waited for a
busy VM; `progon show <run> --infra` always shows the run's CPU throttling and waiting, its own and the VM's.

Private modules or packages (Go `GOPRIVATE`, a private pip index or npm registry): add `netrc = true` to the
kind and point `run.netrc_file` (or `PROGON_NETRC_FILE`) in your progon config at a netrc file on your
machine, outside the repository and never committed (a run that would upload that file with the sources or its history is refused, exit 64); the runner gets it as `$HOME/.netrc`, plus `NETRC`, a git credential helper (`GIT_CONFIG_*`) and, for Go
kinds without `GOPRIVATE`/`GONOSUMDB`, `GONOSUMDB` = the netrc's hosts, so test children that keep the environment
(even with another `HOME`/`GOPATH`) fetch private modules too. Never commit credentials anywhere in the repository.

Stubbing an external API (a bot, a payment provider) so a run cannot reach the real one: `internal_network = true` plus a fixture `network = "both"` (or `"internal"`) with `aliases = ["api.example.com"]`; see "Stubbing an external API" below.

More keys of a kind (`progon help profiles`): values computed in `prepare` reach the tests through `echo "NAME=value" >> "$PROGON_ENV"`, `port_relay = true` (Testcontainers' `<gateway>:<mapped port>` reaches the run's containers; needs `broker = true`; up to 1024 connections at once, more wait up to 30 s, then the broker refusal `relay_busy`), `host_gateway = true` (`NAME:host-gateway` in ExtraHosts), `git_history = true` (the commit history as `/work/repo/.progon-run/history.bundle`, the snapshot has no `.git`), `netrc_env = { NPM_TOKEN = "git.example.com" }` (a password from the netrc
as an environment variable, for an `.npmrc` with `${NPM_TOKEN}`); `image_setup = ["apt-get update && apt-get install -y
qpdf"]` (tools on top of the runner image, built on the VM as root); `skipped = "fail"`
(skipped tests fail the run, `skipped_allow` lists exceptions); `ignore_tests = ["marker*"]` (not counted); `files = ["artifacts/test-results/*.log"]` (files the project writes, globs in the workdir with `*`, `?`, `**`, put into `results/<adapter>/files/` also when the run is stopped and named in the summary); `runner_alias = "itest-runner"` (a DNS name of the runner in the request network for services of a compose stack that call back; put the stack in `$PROGON_NETWORK`);
Go `options.wrapper = ["sh", "scripts/harness.sh"]` (a script that sets up a deployment and runs `"$@"`, the
`go test -json` command, keeping progon's report and narrowing); adapter `shell` for scripts as tests
(`selection.default = ["tests/unit/*.sh"]`, TAP read; `options.junit = ["artifacts/test-results/*.xml"]` counts the
test cases of the JUnit files the scripts write instead, a retried test once with its final outcome, none is not green); stryker-js `options.command` (a project wrapper around Stryker).

Mutation (adapters `gomutants`, `stryker-net`, `stryker-js`, `mutmut`, `cosmic-ray`; gomutants needs a Go 1.26+ image):

```toml
[kind.mutation]
adapter = "gomutants"
image = "golang:1.26"
cpu = 4
memory_mib = 4096
timeout_seconds = 7200
```

A mutation kind takes `[[kind.mutation.fixture]]`, `prepare` and `env` like `integ` (copy them: kinds do not inherit
from each other), so DB-backed tests run under the tool too; with one shared database set `options.workers = 1`
(Go: `GOFLAGS = "-p=1"` too). gomutants runs the tests twice before any mutant (coverage, then its baseline) on the
same fixtures: a test that fails when run again on what its first run left fails the baseline; progon reports it as a
failed initial test run and names the failed tests from gomutants' output (v0.8.0 and later), or runs that go test
again (`results/gomutants/baseline-rerun.log`) for an earlier gomutants. That diagnostic needs `timeout` and `setsid`
in the runner image and uses the time left in the run.
If it runs out of time or stalls, progon keeps `FAILED` and reports incomplete diagnostics. A gomutants `baseline:`
config setting is disabled in progon runs, and its ratchet flags are rejected in `args`. Use `progon accept`
for known survivors. Each `--split` part gets its own fixtures. gomutants, mutmut and Cosmic Ray are
installed at their latest release; `options.version = "3.10.0"` pins one; the summary's `tool:` line names the version
used. gomutants keeps each run's results in a cache progon reads when the run dies. progon reads the cache by its
format, and one of another format is not read, with one line; a `--cache` of your own in `args` runs without it, with
one line. An interrupted baseline leaves outcomes unlisted when the current edit or mutator cannot be established.
A run that measured a mutant quotes
the console's `no space left on device` error line. A StrykerJS run that dies keeps the mutants tested so far when its
config is JSON (or there is none), the command is the default one and @stryker-mutator/core is 10.1.1 (progon reads
its event-recorder's events); otherwise one line says why not. StrykerJS with Vitest: `vitest: { pool:
'forks' }` in the Stryker config runs the tests as Vitest does (its default is `threads`). Stryker.NET runs on VSTest
unless the profile passes `--test-runner mtp` or its `stryker-config.json` sets `"test-runner": "mtp"` (needed for
TUnit, which has no VSTest adapter). A run whose test projects are all on xUnit v3 gets `--test-runner mtp` from progon,
with one summary line (on VSTest no test reaches a mutant: no coverage, every mutant survives); one that mixes xUnit v3
test projects with others is refused: if all run on MTP, set `--test-runner mtp` in `args`; else test them in separate
kinds or profiles (`workdir` the test project; Stryker.NET refuses `--test-project` when the solution is in `workdir`).
A `--test-runner` in `args` or a `test-runner` in the config of the sources keeps its own choice (one a `prepare` step
writes is read only on the VM, after the refusal), and a
dotnet-stryker older than 4.13.0 stops the run naming the version to install. A run where Stryker.NET's coverage
capture failed says so: it tests those mutants against all the tests, and with none killed its survivors may be false. On MTP, after one test times out during per-test coverage capture or starts
a child process that loads the mutated assembly, Stryker.NET marks the later tests Dubious and their mutants end as
Timeout ([stryker-net issue 3871](https://github.com/stryker-mutator/stryker-net/issues/3871)). A Stryker.NET run that dies keeps
the mutants tested so far when the image has `curl`, the tool is dotnet-stryker 4.16.0 or 5.2.0 and the project sets
no reporters of its own (progon reads its HTML report's live events); otherwise one line says why not. A
`report-file-name` in the Stryker.NET config names the JSON report progon reads (the config as the run reads it, after
`prepare`, read as Stryker.NET reads it; a symbolic link or a file outside the project is not read); in a YAML
config progon does not read it ("Stryker.NET, its JSON report" in
`progon help profiles`). A mutant whose test runs the managed heap out (`OutOfMemoryException`) is `Killed`, as Stryker.NET
reports it: under VSTest the run says its Killed results may be that, under MTP nothing shows it ("Stryker.NET, a
managed heap that runs out" in `progon help profiles`).
When a kernel OOM kill during mutation startup stops a run, the infrastructure failure names the phase and the
runner's memory limit. Increase `memory_mib` or narrow the amount of code the tool processes in that phase.
mutmut with `--since` selects the mutants of the changed functions and methods (`options.since_granularity =
"file"`: of the changed files), never lines; give no targets with it. The live counter and estimate of a mutmut run with
name patterns count only the mutants they select (without a `wrapper`; "mutmut, the live counter" in `progon help
profiles`). `--split` weighs each name pattern by the source lines of the functions whose mutants it takes, in the files
mutmut's config in the snapshot has it mutate (`source_paths`, `only_mutate`, `do_not_mutate`). A mutmut run killed for memory (OOM) that ran
with mutmut's default `fork` (the summary's advice says which, as mutmut read its config after `prepare`): set
`process_isolation = "forkserver"` and `forkserver_warmup = "none"` in the project's mutmut config (`[tool.mutmut]`
in `pyproject.toml`); with `forkserver` already, more `memory_mib` or `--split`; and narrow it with `only_mutate` and `pytest_add_cli_args_test_selection`. A mutant killed for
memory shows as `RuntimeError`, counted in `not measured` (`progon show <run> --errors`). Details: "mutmut,
memory" in `progon help profiles`. A mutmut run that dies before `mutmut results` keeps the mutants measured so far
with mutmut 3.8.1, 3.9.0 or 3.10.0 on a server that takes declared exports (progon reads its `.meta`, which the
adapter declares with `export_paths`); another version, or a server without declared exports, keeps the counter only,
with one line
("mutmut, a run that dies before `mutmut results`" in `progon help profiles`). Cosmic Ray reads the project's
`cosmic-ray.toml` (`options.config`; targets are module paths that replace `module-path`), tests one mutant at a
time (divide with `--split`), filters the diff by line with `cr-filter-git` (git in the image) and, in a
`--full --baseline` run, reuses the kept session's Killed results only while no file, file mode, link, setting,
`$PROGON_ENV` value or tool version changed; a run that dies keeps what its session holds (Cosmic Ray 8.9.0 is
followed per test run; another version runs as before):

```toml
[kind.mutation]
adapter = "cosmic-ray"
image = "python:3.12-bookworm"
network = "grant"
[kind.mutation.options]
install = "python3 -m pip install --user cosmic-ray==8.9.0 pytest"
```

## Stubbing an external API

A service of the project calls `https://api.example.com`; the run must not reach the real one. The stub is a
fixture under the real name, and the service runs where there is no route out:

```toml
[kind.integ]
broker = true
internal_network = true                      # $PROGON_NETWORK_INTERNAL: a network with no egress, no external DNS
[[kind.integ.fixture]]
name = "example-stub"
image = "mystub:1"                           # serves TLS for api.example.com; the CA is in YOUR service's image
cpu = 0.5
memory_mib = 128
aliases = ["api.example.com"]
network = "both"                             # "internal": only the internal network, invisible to the runner
```

Start the service in `prepare` on the internal network: `docker run -d --network "$PROGON_NETWORK_INTERNAL" ...`
(or a compose file with `networks: { default: { name: "${PROGON_NETWORK_INTERNAL}", external: true } }`). It resolves
`api.example.com` to the stub and has no other way out. The runner stays on the request network (it needs egress for
downloads) and reaches the stub there under the same alias when the fixture is `"both"`; it does not make the runner
itself egress-free. Check it once: from a container on the internal network, `example.com` must not resolve and a
connect to `1.1.1.1:443` must fail. Real tokens and real endpoints never go into the run.

## Accepting survivors

A survivor no test can or should kill (an equivalent mutant, or one not worth a test) is accepted with its reason
into the registry beside the profile:

```sh
progon accept <run> <handle>... --reason "..."   # a finished run, or a split run's group; writes
                                                 # .progon/accepted/<project>.json beside the run's profile
git add .progon/accepted/                        # commit it with the change it belongs to
```

A run made with a temporary profile outside any git working tree (`--profile /tmp/x.toml`, a copy with other limits)
belongs to the repository it snapshotted: `accept` writes that repository's `.progon/accepted/<project>.json`, and
its entries match the runs of the repository's own profile, either way; the temporary file may be gone by then.
Accepting and dropping entries require the recorded repository to still be the current Git working tree.

`progon show <run> --survived [<file>]` of a finished run lists each survivor to review with its handle first,
hides the accepted ones and ends with the counters and the command to accept one:

```text
calc/core.py: 1 survived
  3f9a1c 12 Boundary: if v > hi: -> ">="
survived 3: to review 1 · accepted 2 · ambiguous 0
2 accepted — reasons: progon show <run> --accepted
to accept a survivor: progon accept <run> <handle>... --reason "..."
```

`--all` lists the accepted ones too, with their state; `[ambiguous]` marks mutants that share one entry's fingerprint
(none can be accepted alone). `progon show <run> --accepted [<file>] [--all]` prints the registry's path and each
entry the run decides on (`matched`, `ambiguous`, `stale`: its file gone from a full run with complete data whose
report, each part's, carries fingerprints; `--all` adds those `not in run`), with its id, reason and the `progon accept <run> --drop <id>` that takes it back. The summary of a finished
run (as it ends, and in `show`, `wait` and `status`, counted again from the registry) ends with the same counters and
hints, listing no survivor; its verdict and score never depend on the registry. Two exceptions: mutations that never
ran (the tool's initial test run failed) give no counters and no hints, and data `counter` or `none` (of the group, or
of the part shown) gives one line, `survived: no data per mutant in this run`, instead. `--survived --new` counts its
classes over every survivor as before, then lists the new ones and those with nothing to compare without the accepted
ones, and a known one only when the history marks it (killed or timed out by a later run, or `history
unverifiable`). A broken earlier run or group is passed over in choosing the one compared with. Until every part of a split run is finished,
nothing is hidden and one line names the part that is not. A run of a client before accepting, a registry that cannot be read and a profile that
is gone (not a temporary one, whose registry is the repository's) hide nothing: a line before the counters says why, with the path.

A handle names one mutant of the run: at least six hex digits of the sha256 of its part number (empty for a run
that is no part of a group), a NUL byte and its id, longer where two mutants of the run or group (`Ignored` ones
included) would share them; a fingerprint another mutant shares, `Ignored` or not, is ambiguous.

- The reason argues for this one mutant: why it is equivalent, or why killing it is not worth a test. A changed key,
  identifier, error code or type, or a string the code branches on, is a gap in the tests, not "just text": write the
  test instead.
- What an entry records is the mutant's place: the text of its function (Python: the `def` not inside another
  function, from its first decorator, with the class and blocks around it; outside a function, and for gomutants,
  StrykerJS and Stryker.NET, the whole file), its position there and its change.
- An accepted survivor comes back to review, marked, when a later run says the decision may not hold. Only this
  machine's local history of runs counts (runs and whole finished groups of the project and kind that finished in a
  second after the entry's date, which has whole seconds):
  - `killed <run>`: that run's tests killed the same mutant, so a test can kill it. Look at what killed it there; it
    is no longer a survivor to accept as it was.
  - `timeout <run>`: that run's tests ran out of time on the same mutant. That is no kill, but the decision is no
    longer as it was taken: look at why it timed out there.
  - Either way, if it still is a survivor to accept, `--drop` the entry and `accept` it again (a new date).
  - `history unverifiable`: a later run has mutants of its file without fingerprints (a tool or an older progon that
    gives none), or its plan, state or report cannot be read, so whether one killed it is not known. Review it once
    more; if the reason still holds, `--drop` the entry and `accept` it again: runs before the new date no longer
    count. When the mark comes from a broken run in the local history, repairing that run or removing its directory
    also takes the mark away; a run the run cache removed keeps its mark (`<home>/evidence/`).
- The command is refused as a whole, nothing written, each refused argument named with its code
  (client/docs/model.md, "Accepting survivors"): an unknown or repeated handle; a mutant that is not `Survived`
  (`NoCoverage` included), has no full fingerprint, or shares it with another mutant of the run; no reason; a run
  that is not finished (a group: every part `finished`, also by a part's id); a run of a client before accepting; a
  profile that is gone or outside the repository of the working directory (another worktree); a registry that
  cannot be read.
- To take a decision back: `progon accept <run> --drop <handle|entry id>...` (a handle of the run names its mutant's
  entry, an entry id, `r` and hex digits, is the `id` of an entry in the registry), refused as a whole like
  `accept`; naming one entry twice (also by its handle and its id) is refused. Accepting again with the same reason
  changes nothing.
- `accept` is a command: a profile `accept.toml` is refused, rename the project.

## What progon does for you

- picks the VM with the most room; waits only when asked (`quota_wait_seconds`, `--quota-wait S`; default 0, the
  parts of `--split` wait 900 s), for capacity and for a VM the network kept from answering (a connection reset or
  refused), which is asked again until the wait ends,
  uploads the working tree, starts fixtures, runs the tests, releases everything (a grant whose release got no
  answer is released by the next progon command on the machine: `progon help configuration`);
- skips a VM that did not answer recently and probes it again later (`vm2 skipped: unreachable ...` in the
  summary); an `acquire` without reply moves on to the next VM, and in a wait is asked again on its VM with the
  same key (whatever room the VM shows: the grant it made is the one it gives back); a grant the silent VM may
  hold is released or expires;
- snapshots the sources when the run starts, before it asks for a grant: an edit made while the run waits is not in
  it; a VM with the source store gets only the files it lacks, and the whole archive when it lacks too much
  (`PROGON_NO_SOURCE_STORE=1` always sends the archive); `progon show <run>` ends with the way, `upload: ...`, and its
  `--json` has the key `upload` (configuration.md, "The source store");
- one short summary: verdict, counters, failed tests with place and cause, and what was tested,
  `source: <commit>[ + uncommitted changes]` (also in `progon show <run>` and `progon status <run>`);
- `progon status <run>` — live progress, with `no progress for Nm` once nothing has changed for 5 minutes (in a
  phase the tool logs nothing in, such as Stryker.NET's per-test coverage capture or gomutants' baseline, that phase
  instead, and no stall; `waiting for room on the client's disk (...)` when the client's own disk is full as the
  results come: they stay on the VM until there is room or the grant's lease ends, `progon cancel <run>` gives them
  up; `progon help configuration`); live progress that lacks something: `results/progon/loop-*.log` of the run
  directory (normally empty) say what failed in the runner's background loops (model.md);
  after release, progon retries final writes on a full disk for up to a minute and keeps collected raw results
  if it still cannot finish the writes;
  `progon wait <run> <run>...` (or `--all`): several background runs in one command, no polling loop;
  `--background`; `progon <command> --help`;
- `stall_timeout_seconds = N` (default 0, off) stops a run with no progress for N s. Set it above the longest
  quiet stretch of a healthy run. The usual verdict is `TIMEOUT`. A stalled legacy gomutants baseline diagnostic
  keeps the confirmed `FAILED` verdict.
- `progon show <run> --failed | --skipped | --timeouts | --errors | --infra | <test>` — details on demand;
- narrowing: `progon api unit ./internal/search/ -run TestFind` (Go), a filter
  (.NET; xUnit v3 on MTP: `-- --filter-class Ns.FooTests`), Python node ids (pytest, `tests/test_a.py::test_x`),
  test names (unittest-discover, `tests.test_a.TestA`) or files (unittest-files), files (JS), Robot
  `-- --test 'Login*' tests/` (after `--`);
- mutation: `progon api mutation` mutates the diff to the main branch (the fork point of `options.since`, else
  `origin/HEAD`, `main`, `master`; working tree included; said before the run); `--since REF` another base;
  targets mutate exactly the targets; `--full` everything. A diff with nothing to mutate is `NOT GREEN (nothing to
  mutate)`, exit 1, no VM; `--full --baseline` (or `options.baseline = true` with `--full`) reuses the tool's
  kept results of earlier full runs: Killed and Timeout for gomutants, StrykerJS and Stryker.NET, Killed for
  Cosmic Ray, whose timeouts are stored as killed and come back as Timeout (its stream says how many); survivors are
  tested again in a baseline. To continue after a timeout or cancel, repeat the same selection on the same source
  with gomutants, StrykerJS or Cosmic Ray. `--fresh` ignores the checkpoint.
  StrykerJS can divide a file by the recorded mutant spans and counts setup once per part. A partial timing
  estimates the share it measured, using more complete history for the rest when available. Budget projections
  are compared by the number of mutants whose tests informed them and scaled to the full historical mutant plan
  when estimating part sizes. If setup leaves
  too little time for a mutant, automatic splitting keeps one run and asks for a longer timeout. If setup
  takes more time than it leaves for mutation tests, automatic splitting uses up to four parts. A supported StrykerJS run whose planned tests
  exceed the time limit stops after its dry run and reports a suggested number of parts, or asks for a longer
  timeout. In `report.json`, `budget_recommended_parts` is the part count or 0 for a longer timeout.
  In the diff a moved file counts only its edited lines; with `--split`
  and no named targets the parts come from the diff, StrykerJS always takes the diff's ranges; Stryker.NET gets the
  changed lines as character spans (within the profile's targets and the config's `mutate`), and a file `prepare`
  rewrites stops such a run; for gomutants and Cosmic Ray what `prepare` rewrites is on both sides of the diff, not
  part of the change; gomutants and Cosmic Ray need git in the image (Stryker.NET only for `--baseline`), and a change that does not revert on the snapshot fails at stage `since`.
  StrykerJS's incremental options are progon's: `--incremental` or `--incrementalFile` in `options.args` or
  `options.command` is refused; for Stryker.NET `--since` and `--with-baseline` there always, `--config-file`/`--test-project` in `options.command` (they belong in `options.args`; `--config-file` there is
  relative to `workdir`), `--mutate` in a diff or target run, a YAML `stryker-config` in any run, and a `command`
  that changes directory (not `dotnet stryker`) while the config in `workdir` competes with another config
  (the one Stryker.NET reads in its directory), or, with none in `workdir`, one anywhere in the snapshot sets `since` or `baseline`,
  unless `options.args` names the one it reads: `["--config-file", "tests/X/stryker-config.json"]`;
  `--split N|auto` (parallel runs as one group; `auto` picks N from the speed of the earlier runs, named targets
  weighed by the source lines they take: a gomutants pattern its packages', a StrykerJS or Stryker.NET glob its
  files', a range or span its lines; a run estimated
  beyond `timeout_seconds` is split so by itself, `--no-split` keeps it whole),
  `progon show <run> --survived`. Targets are checked before any grant: one that matches no file fails at once,
  also in `progon check`; paths work as `src/Auth/X.cs` and as `Auth/X.cs` (relative to `workdir`; Stryker.NET gets them as full
  paths, and a run whose patterns Stryker.NET's mutate filter matches with no file says so); part of a file:
  `X.cs:347-367` names lines (StrykerJS, Stryker.NET and gomutants; for Stryker.NET progon turns it into the span,
  gomutants runs the file's package with `--changed-since` a base that differs on those lines, git needed in the
  image; other targets of that run, e.g. `./other`, select all their lines; `--since` with targets keeps the
  changed ones),
  `X.cs{a..b}` is Stryker.NET's own span in characters, not lines; a run
  estimated beyond `timeout_seconds` is warned about before it starts;
- `--baseline-without fix.patch` — the same tests again with a patch reverted (relative to the snapshot root;
  `git apply -R`, or `patch -R -p1` without git in the image), to show a test was red before a fix; not with
  `--split`; it holds when tests that pass with the patch fail without it (a failed subtest stands for its test),
  never on failures no test of the main run answers for;
- keeps the run cache small by itself: a run's raw results go 2 days after it ended (`run.keep_results_days`), the
  run 14 days after (`run.keep_days`), never one still going nor the 5 newest of a project and kind; `progon clean
  [--dry-run] [--days N]` does it now (`clean` is a command, so a profile cannot be named `clean.toml`); a disk too
  full for the run, estimated once its snapshot is made, refuses it before a grant is requested (`progon help
  configuration`, "Run cache");
- `progon stats [--full] [--json] [--since P]`: what the pool of VMs did in a window (`<N>h`, `<N>d`, `<N>w` or
  `YYYY-MM-DD`, default `7d`). Durations are positive whole numbers, including leading zeroes, and must start
  within the UTC date range. The short output is at most 6 lines with your top projects and repositories. `--full` adds the
  aggregates by project, repository, kind and base and a line per grant (a grant names the `origin` of the
  profile's first source without credentials, or its directory). Counts beyond the decimal integer conversion limit
  appear as `-` in text and `null` in JSON. Capacity and peak values outside the text formatter's numeric range
  also appear as `-` in `--full`, with other measurements still reported. `stats` is a command, so a profile cannot
  be named `stats.toml` (rename it);
- `progon top [--plain] [--json] [--watch [N]]`: the pool now, for a person at a terminal (each VM's load, the runs
  holding it, the runs waiting for quota, the week; a VM's refusal for disk of the last day closes its LOAD line);
  JSON weekly wait counts beyond the decimal integer conversion limit appear as `null`;
  `top` is a command, so a profile cannot be named `top.toml`;
- `progon list`, `progon cancel <run>`, `progon update`, `progon version`; a new run updates a progon.pyz
  older than the VMs' by itself first (`progon updated <old> -> <new>`; off with `PROGON_NO_AUTO_UPDATE=1`,
  which prints the `progon update` hint instead).

This page: `progon help setup`. Install, config and the first run: `progon help start`. Full reference: `progon help profiles` (all keys, adapters, fixtures, mutation),
`progon help adapters`, `progon help configuration`.
