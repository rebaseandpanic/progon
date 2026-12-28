<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo/progon-logo-dark.svg">
    <img alt="progon" src="assets/logo/progon-logo-light.svg" width="440">
  </picture>
</p>

# progon

[![PyPI](https://img.shields.io/pypi/v/progon)](https://pypi.org/project/progon/)
[![Python](https://img.shields.io/pypi/pyversions/progon)](https://pypi.org/project/progon/)
[![Client release](https://img.shields.io/github/v/release/rebaseandpanic/progon?filter=client-v*&label=client)](https://github.com/rebaseandpanic/progon/releases/latest)
[![Server release](https://img.shields.io/github/v/release/rebaseandpanic/progon?filter=server-v*&label=server)](RELEASING.md#release-artifacts)
[![CI](https://github.com/rebaseandpanic/progon/actions/workflows/ci.yml/badge.svg)](https://github.com/rebaseandpanic/progon/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/github/license/rebaseandpanic/progon)](LICENSE)

progon runs a project's tests (unit, integration or mutation, in any language)
on shared test VMs with **one command**, and the agent gets back **only what it
needs**: the verdict and counters, and the failed tests with their location and
cause. No logs to read, no context wasted. Common test frameworks and mutation
tools have dedicated adapters ([supported today](#supported-today-and-planned));
anything else runs through the shell adapter, which reads the exit code, TAP or
JUnit XML.

## Quick start

Give your agent [client/docs/agent-runbook.md](client/docs/agent-runbook.md)
(`progon help start`) and the addresses of your test VMs. It installs the
client, writes the project's profile and makes the first run.

The client alone: `uv tool install progon` or `pipx install progon` (PyPI), or
`progon.pyz` from the [latest release](https://github.com/rebaseandpanic/progon/releases/latest).

- No VMs yet: install progon-server on one, [server/docs/install.md](server/docs/install.md).
- Describe a project by hand: [client/docs/project-setup.md](client/docs/project-setup.md)
  (`progon help setup`).

## Why

progon is built for one scenario: AI agents that run tests themselves while
they develop, including mutation tests on the diff, instead of pushing and
waiting for a CI pipeline on a runner.

Doing that without progon hurts in three ways:

- **The development machine.** Test suites, databases in containers and
  mutation runs need a lot of CPU, memory and disk. Several agents testing at
  once on a laptop or a dev host slow it down or take it down.
- **The agent's context.** An agent that runs tests itself reads the whole
  output: build logs, stack traces, thousands of passing tests. That burns
  tokens and pushes the actual work out of its context.
- **Mutation runs are a black box.** A mutation tool often prints nothing
  useful until it finishes, so the agent cannot tell how many mutants are done
  and how many are left, and either waits blindly or polls logs.

progon's answer:

1. Set up one or more test VMs and install progon-server on them.
2. Each project's agent writes a declarative profile, `.progon/<project>.toml`,
   once.
3. From then on a test run is one command. progon picks a VM, sends the
   source, runs the tests in a container, collects the results and cleans up.
   The agent gets a short summary instead of the logs; details come only on
   request, and live progress (including done/total and time left for mutation
   runs) is one more command.

The context stays small, the development machine stays free, and the tests run
where there is room for them.

## What the agent gets

- **One command runs the tests.** VM choice, source upload, the run, result
  collection and cleanup happen inside; the agent does none of it by hand.
- **Only what it needs comes back.** The verdict, the counters and one line per
  failed test with its location and cause. Details only on request.
- **The context stays clean.** No build logs, no thousands of passing tests, no
  log polling: progress is one more command with a one-line answer.

## How it works

Terms used below: a **kind** is one named way to run a project's tests in its
profile (`unit`, `integ`, `mutation`, ...); **narrowing** is the optional
selection after the kind (packages, filters, test ids, files); a **grant** is a
VM's reservation of CPU, memory and disk for one run; the **broker** is a
per-grant Docker API proxy through which a run starts its own containers.

- **Quotas.** Every run holds a grant for the CPU, memory and disk it asked
  for; a VM admits a run only when it has room, so many agents can test at once
  without overloading a VM. A run that does not fit goes to another VM or, with
  `--quota-wait`, waits for room.
- **Any number of VMs, no centre.** VMs never talk to each other. The client
  asks every VM in its `vm.hosts` for free room at once and takes the one with
  the most; adding capacity is one more VM in that list.
- **No daemon.** progon-server is a command called over ssh; a grant whose
  client died ends once its lease has passed, at the next `acquire`, `gc` or call
  for that grant on that VM, and its containers, networks, volumes and workdir are removed.
  Sooner, as a rule: a grant whose release got no answer, or whose client died after
  acquiring it, is a release debt on that machine, which the next progon command
  there releases ([configuration](client/docs/configuration.md#where-state-is-kept));
  the VM's operator releases any grant by its id ([server/README.md](server/README.md)).
- **Disk.** The server keeps a reserve free, counts the disk budgets of live
  grants and refuses image preparation below a floor; before it refuses, it
  evicts the project images and their inputs no live grant uses, least
  recently used first.
- **Project images.** A kind may name a Dockerfile in `.progon/images/<name>/`
  instead of a registry image: whichever VM the run gets builds it there under
  its key (the folders' content and the bases' digests), as the run's first
  stage, and again only for a new key or when that VM has no usable cache of
  the key, its image with the record of it; later runs on that VM, of any project and any root on its Docker
  daemon, use it or wait for the build under way.
- **Sources through the VM's store.** Where a VM's operator enables the source
  store, the client sends a manifest of the snapshot (each file's sha256) and
  then only the contents the store lacks; the VM builds the run's tree from the
  store. Without it, with `PROGON_NO_SOURCE_STORE=1` or after any failure of that
  way that the archive survives, the whole archive goes up as before, on the
  same grant ([configuration](client/docs/configuration.md#the-source-store)).
- **Locally** progon only reads git, hashes the snapshot (and packs it when the
  archive goes up), talks ssh and parses the downloaded reports. Its run cache cleans itself: raw results go after 2
  days, a run after 14, the 5 newest of each project and kind stay; `progon clean` does it now
  ([configuration](client/docs/configuration.md#run-cache)).

## Usage

```
progon <project> <kind> [narrowing...]    # e.g. progon api unit ./internal/search/
progon --group --part api unit --part app integration
progon status <run>    progon wait <run> <run>...    progon show <run> --failed
```

A real run of this repository's own tests:

```
$ progon client unit tests.test_summary
run client-unit-20261212-135352-e2bc: client unit tests.test_summary
run client-unit-20261212-135352-e2bc: on vm3, grant cac237074dd24bbe9c82f3b9f01a9770
progon client unit: GREEN (tests.test_summary, vm3, 20s)
source: 0a2776560bb4 + uncommitted changes
image: python:3.12.16-bookworm sha256:d1f53c761efb
  tests.test_summary: 95 passed, 0 failed
total: 95 passed, 0 failed in 1 suite(s)
```

A failed test adds one line, `FAIL <suite> <test> at <file>:<line>: <first assertion line>`
(`at <file>:<line>` only when the report has a place; the failed subtests of one test
share one line), and
`progon show <run> --failed` prints its details. The exit code is the verdict:
0 green, 1 failed, 2 infrastructure or cancelled, 3 timeout, 64 usage.

## Features

- One command per run; narrowing in the stack's own terms (packages, filters, test ids, files)
- A short summary, exit code = verdict; a run that executed no test is never green
- Details only on request: `progon show <run> --failed | --skipped | --infra`, any view as `--json`
- One-line live status, with done/total and time left for mutation runs
- Mutation on the diff by default (to the main branch, or `--since REF`; `--full` for everything), split across
  VMs (`--split N|auto`) with one combined score
- A mutation run that dies (timeout, cancel, a killed runner) keeps what its tool measured: `measured N of M`, the
  data's completeness and the cause of death, never green while data is missing; a mutant whose tests are proven to have died of a signal
  is not counted as killed, and kills no evidence binds to a mutant are flagged
- Accepted survivors: `progon accept <run> <handle>... --reason "..."` records a survivor no test can or should
  kill in `.progon/accepted/<project>.json`, reviewed in git; `progon show <run> --survived` of a finished run lists
  each survivor to review with that handle and hides the accepted ones, until a later run kills or times one out;
  `progon show <run> --accepted` gives each entry's state, reason and the command that drops it; the summary of a
  finished run whose mutants were measured by name ends with the counters of survivors to review, accepted and
  ambiguous, never changing the verdict
- The project's own files (`files = ["artifacts/test-results/*.log"]`) come with the results, also from a stopped
  run, read on the VM without following links and within limits
- `--baseline-without fix.patch`: proves the new tests fail without the fix
- Profile and targets checked before any VM is used (`progon check`)
- What the pool did: `progon stats` asks every VM at once and prints at most 6 lines (runs, waits, verdict shares,
  yours); `--full` and `--json` add the aggregates by project, repository, kind and base and a line per grant
- The pool now: `progon top` shows each VM's host load, the runs holding it and the runs waiting for quota (a
  waiting run announces itself), the CPU·h and quota wait of the last 8 days and the top projects; coloured,
  `--plain`, `--json` and `--watch [N]`
- The project's own runner image: `image_build = "<name>"` builds `.progon/images/<name>/Dockerfile` on the VM the
  run gets (BuildKit syntax, multi-stage, folders built on each other as `progon.local/<name>`), checked by
  `progon check` before any VM; a line per folder in the summary (`built`, `present`, `waited`) and
  `progon show <run> --build-log`
- Fixtures (databases, queues, stubs) and `docker` / `docker compose` / `docker build` inside the run through a per-grant Docker broker
- Hardened run container: no capabilities, no network unless asked, the runner's uid
- The client from PyPI (`uv tool install progon`) or as one file from the VMs; it keeps up with the VMs: a pyz updates itself, a package names its upgrade command

Every key and option: [client/docs/profiles.md](client/docs/profiles.md).

## Supported today and planned

✅ works today · 🗓 planned. "diff" means mutating only changed lines (the default run, or `--since`),
"incremental" means a `--full --baseline` run reuses the Killed and Timeout results of earlier full runs.

| Stack | Tests | Mutation |
|---|---|---|
| Go | ✅ [`go test -json`](https://pkg.go.dev/cmd/go#hdr-Test_packages) | ✅ [gomutants](https://github.com/gomutants/gomutants) (diff, incremental) |
| .NET | ✅ [`dotnet test`](https://learn.microsoft.com/en-us/dotnet/core/tools/dotnet-test) on [VSTest](https://github.com/microsoft/vstest) or [Microsoft.Testing.Platform](https://github.com/microsoft/testfx) (also MTP applications on the .NET 8/9 SDK): [xUnit](https://github.com/xunit/xunit) v2/v3, [NUnit](https://github.com/nunit/nunit), [MSTest](https://github.com/microsoft/testfx), [TUnit](https://github.com/thomhurst/TUnit) (tree-node filter), [Expecto](https://github.com/haf/expecto), [Reqnroll](https://github.com/reqnroll/Reqnroll) | ✅ [Stryker.NET](https://github.com/stryker-mutator/stryker-net) (diff, incremental) on VSTest or its MTP runner (`--test-runner mtp`, e.g. TUnit; chosen by progon for xUnit v3) |
| JS/TS | ✅ [Vitest](https://github.com/vitest-dev/vitest), [Jest](https://github.com/jestjs/jest), [Node test runner](https://nodejs.org/api/test.html), [Playwright Test](https://github.com/microsoft/playwright) · 🗓 [Mocha](https://github.com/mochajs/mocha), [Deno](https://github.com/denoland/deno), [Bun](https://github.com/oven-sh/bun) | ✅ [StrykerJS](https://github.com/stryker-mutator/stryker-js) (diff, incremental) |
| Python | ✅ [unittest](https://docs.python.org/3/library/unittest.html), [pytest](https://github.com/pytest-dev/pytest), [Robot Framework](https://github.com/robotframework/robotframework) | ✅ [mutmut](https://github.com/boxed/mutmut) (diff by changed functions), [Cosmic Ray](https://github.com/sixty-north/cosmic-ray) (diff, incremental) |
| Anything else | ✅ shell adapter: exit code, [TAP](https://testanything.org/) or JUnit XML (the reports of Gradle, Maven Surefire, cargo-nextest, PHPUnit, CTest and the Node test runner are read with their retries, todo and disabled tests) | — |
| JVM (Java, Kotlin, Groovy) | ✅ [Gradle](https://github.com/gradle/gradle), [Maven Surefire and Failsafe](https://github.com/apache/maven-surefire) ([JUnit](https://github.com/junit-team/junit-framework) 5/6, [Kotest](https://github.com/kotest/kotest), [Spock](https://github.com/spockframework/spock) 2) | 🗓 [PIT](https://github.com/hcoles/pitest) |
| Rust | ✅ [cargo-nextest](https://github.com/nextest-rs/nextest) (with `cargo test --doc` for doctests), [`cargo test`](https://doc.rust-lang.org/cargo/commands/cargo-test.html) | 🗓 [cargo-mutants](https://github.com/sourcefrog/cargo-mutants) (diff) |
| PHP | ✅ [PHPUnit](https://github.com/sebastianbergmann/phpunit), [Pest](https://github.com/pestphp/pest) | 🗓 [Infection](https://github.com/infection/infection) (diff) |
| Ruby | 🗓 [RSpec](https://github.com/rspec/rspec), [Minitest](https://github.com/minitest/minitest) | |
| Scala | 🗓 [sbt](https://github.com/sbt/sbt), [Mill](https://github.com/com-lihaoyi/mill) | 🗓 [Stryker4s](https://github.com/stryker-mutator/stryker4s) |
| Dart / Flutter | 🗓 [`dart test`](https://github.com/dart-lang/test), [`flutter test`](https://docs.flutter.dev/testing/overview) | |
| C / C++ | 🗓 [CTest](https://cmake.org/cmake/help/latest/manual/ctest.1.html), [GoogleTest](https://github.com/google/googletest), [Catch2](https://github.com/catchorg/Catch2) | |
| Elixir / Erlang | 🗓 [ExUnit](https://hexdocs.pm/ex_unit/ExUnit.html), [Common Test](https://www.erlang.org/doc/apps/common_test/) | |
| Swift | 🗓 [`swift test`](https://github.com/swiftlang/swift-package-manager) | |

Runner images, for every stack: ✅ an image of a registry (`image`, with `image_setup` commands on top) · ✅ the
project's own Dockerfile, built on the VM (`image_build`: BuildKit syntax, multi-stage, chains of folders,
linux/amd64).

Also planned: disk autonomy on the VMs (eviction of the other unused runner images, as project images are evicted
today; free-space thresholds, disk state in `status`), a pool list served by the VMs so a client needs one address.

## progon, CI and local runs

| | CI pipeline | Tests on the dev machine | progon |
|---|---|---|---|
| Feedback | push, then wait for a runner | immediate | immediate, one command |
| Load on the dev machine | none | all of it | none |
| What the agent reads | job logs | the whole tool output | a short summary; details on request |
| Mutation on the diff | rarely set up | possible, heavy | the default; `--split` across VMs |
| Progress of a long run | job log | tool output, often none for mutation | one line: done/total, time left |
| Many agents at once | runner queue | they slow each other down | quotas on shared VMs |
| Cleanup | runner | by hand | the grant cleans up after itself |

## Requirements

- **Client:** Python 3.11+, `git`, `ssh` and `scp` with key-based access to the VMs.
- **VM:** Linux on amd64, rootful Docker at `/var/run/docker.sock` (Engine 26.0+ for binds below `/work/repo` or `/work/results` through the broker) with the
  compose plugin, Python 3.11+, an ssh user with Docker access (no root needed
  for progon itself). BuildKit runs additionally need subordinate ids and unprivileged user namespaces; project
  images (`image_build`) need the same and Docker's containerd image store.
  Details: [server/docs/install.md](server/docs/install.md).

## Limitations

- Only `linux/amd64` images and builds.
- Rootless Docker on the VM is not supported.
- progon shares VMs between trusted agents: ssh access to the server user is
  the trust boundary, and Docker access is root on the host. It is not a
  sandbox for untrusted code.
- There is no server-side queue: waiting for room is the client polling, up to
  `--quota-wait`.
- A project image is built again when its key changes, and under the same key when the VM no longer has it: its image
  or record is gone (evicted when a filesystem lacked room, removed from the daemon, or its build never completed).
  There is no forced rebuild, no build argument or target from the profile (the last stage, every `ARG` at its
  default), and no layer cache between two keys, so a new key is a cold build on each VM. Key images are shared by
  every project on a Docker daemon: hidden from other runs by name and id, but not secret from them
  ([SECURITY.md](SECURITY.md)).
- Which process the kernel killed for memory is not known to progon: such a kill is reported with the runner's
  memory, and the Killed and Timeout results it may have affected are flagged, not changed.

## Documentation

| Document | For | What |
|---|---|---|
| [README.md](README.md) | everyone | this page: what progon is, how it works, features, requirements, limitations |
| [client/README.md](client/README.md) | users, tools | the `progon` CLI, output contract, `show` views, exit codes |
| [server/README.md](server/README.md) | operators, contributors | progon-server commands, state, draining a VM, the end-of-run fence |
| [client/docs/agent-runbook.md](client/docs/agent-runbook.md) | a user's agent | from nothing to a first run (`progon help start`) |
| [client/docs/project-setup.md](client/docs/project-setup.md) | a project's agent | writing `.progon/<project>.toml` (`progon help setup`) |
| [client/docs/profiles.md](client/docs/profiles.md) | everyone | full profile reference |
| [client/docs/configuration.md](client/docs/configuration.md) | users | client config: VMs, owner, environment variables, updates |
| [client/docs/model.md](client/docs/model.md) | tools | verdicts and the normalized `report.json` |
| [client/docs/adapters.md](client/docs/adapters.md) | contributors | adding a test stack or mutation tool |
| [client/docs/verification.md](client/docs/verification.md) | contributors | checking a change on real VMs |
| [e2e/README.md](e2e/README.md) | contributors, maintainers | the acceptance set: a real project per adapter, run on the VMs with `e2e/run.sh` |
| [server/docs/install.md](server/docs/install.md) | operators | installing progon-server on a VM |
| [server/docs/protocol.md](server/docs/protocol.md) | contributors | protocol 1 between client and server |
| [AGENTS.md](AGENTS.md) | contributors | layout, rules, build and tests of this repository |
| [CONTRIBUTING.md](CONTRIBUTING.md) | contributors | running the tests without VMs, checks, bug reports, pull requests |
| [SECURITY.md](SECURITY.md) | everyone | trust model, what a run is hardened against, reporting a vulnerability |
| [CHANGELOG.md](CHANGELOG.md) | everyone | releases of the client and the server |
| [RELEASING.md](RELEASING.md) | maintainers | versions, tags, how a release is made, release files |

## License

MIT, see [LICENSE](LICENSE).
