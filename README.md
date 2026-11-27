# progon

progon runs a project's tests (unit, integration or mutation, in any language)
on shared test VMs with one command and returns a short, structured result: the
verdict and counters, and the failed tests with their location and cause. Go,
.NET, Python, JS/TS and their mutation tools have dedicated adapters; anything
else runs through the shell adapter, which reads the exit code, TAP or JUnit XML.

## Why

progon is built for one scenario: AI agents that run tests themselves while
they develop, including mutation tests on the diff (gomutants, StrykerJS,
Stryker.NET), instead of pushing and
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
   The agent gets a short summary instead of the logs; details (a failed
   test's output, the full log) come only on request, and live progress
   (including done/total and time left for mutation runs, once the tool's
   initial test run is over) is one more command. Locally progon only reads
   git, packs the snapshot, talks ssh and parses the downloaded reports.

The context stays small, the development machine stays free, and the tests run
where there is room for them.

progon-server gives out **quotas** on the test VMs: every run holds a grant
for the CPU, memory and disk it asked for, and a VM admits a run only when it
has room. Many agents can test at the same time without fighting over a VM or
overloading it; a run that does not fit goes to another VM or, with
`--quota-wait` (or `quota_wait_seconds` in the profile), waits for room.
The server also watches the VM's disk: it keeps a reserve free, counts the
disk budgets of live grants and refuses image preparation below a floor.

## Usage

```
progon <project> <kind> [narrowing...]    # e.g. progon api unit ./internal/search/
progon status <run>    progon wait <run>    progon show <run> --failed
```

A project describes itself in a declarative profile (`.progon/<project>.toml`);
each test stack (Go, .NET, Python, JS/TS with Vitest or Jest, shell scripts)
and mutation tool (gomutants, Stryker.NET, StrykerJS, mutmut) is an adapter.
Python 3.11+, standard library only, on both sides.

A real run of this repository's own tests:

```
$ progon client unit tests.test_summary
run client-unit-20261126-211906-689a: client unit tests.test_summary
run client-unit-20261126-211906-689a: on vm2, grant 60c929563207485ca00ee70d3aae9b42
progon client unit: GREEN (tests.test_summary, vm2, 7s)
  tests.test_summary: 40 passed, 0 failed
total: 40 passed, 0 failed in 1 suite(s)
```

A failed test adds one line, `FAIL <suite> <test>: <first assertion line>`, and
`progon show <run> --failed` prints its details. The exit code is the verdict:
0 green, 1 failed, 2 infrastructure or cancelled, 3 timeout, 64 usage.

## Features

- **Running**
  - One command per run: `progon <project> <kind> [narrowing...]`
  - Narrowing per stack: Go packages and `-run`, .NET filters, Python test ids, JS files, shell scripts
  - `--background`, then `progon status`, `progon wait <run>... | --all`, `progon cancel`
  - `--cpu`, `--memory-mib`, `--timeout`, `--test-timeout` per run, within the profile's `[limits]`
  - `--baseline-without fix.patch`: the same tests with the patch reverted, to prove they fail without it
  - `notify_command` runs when a background run ends
  - `progon list`: recent runs with kind, verdict, seconds and VM
- **Results and output**
  - A green summary is a few lines; one `FAIL` line per failed test with its first assertion
  - A run that executed no test, or measured no mutant, is never green
  - `progon show <run> <test> | --failed | --skipped | --infra`, any view as `--json`
  - Panics and timeouts show only the test's own goroutine or thread
  - Normalized `report.json` (`progon/1`): CTRF-style tests, mutation-testing-elements mutants
  - Raw reports and logs are kept locally for non-green runs or with `--keep`, never printed
- **Live progress**
  - Stage changes, failures as they happen, a heartbeat with what the current stage is doing
  - `progon status <run>`: one line with stage, counters and, for mutation, done/total and time left
  - Fixture readiness and image preparation show their last log line while they wait
  - Docker broker refusals are reported during the run, not only at the end
- **Mutation testing**
  - Adapters: gomutants, StrykerJS, Stryker.NET, mutmut
  - `--since REF`: only lines changed since the merge-base, working tree included (not mutmut)
  - Line-range targets `file:first-last` (gomutants, StrykerJS, Stryker.NET)
  - `--split N|auto`: parallel parts on separate grants, one group id, one combined score
  - Targets are checked against the snapshot before any VM is contacted
  - Incremental state kept between runs (gomutants, StrykerJS); `--fresh` ignores it
  - `progon show --survived [<file>] [--new]`, `--timeouts`, `--errors`
  - Survivors never fail a run; there is no score threshold
- **Stacks and adapters**
  - Tests: Go (`go test -json`), .NET (TRX; VSTest or Microsoft.Testing.Platform), Python (unittest, pytest), JS/TS (Vitest, Jest), shell scripts (exit code, TAP or JUnit)
  - One module per stack or tool; the core and the server know no stack
- **Profiles**
  - One declarative TOML file per project: `.progon/<project>.toml`, one table per test kind
  - Validated before any VM contact; `progon check` runs the validation alone
  - Several git sources per snapshot, with excludes and a size cap
  - `prepare` commands, `image_setup` to extend the runner image, `env`, `workdir`
  - `skipped = "fail"` and `ignore_tests` keep a skipping or placeholder layer from looking green
  - Private dependencies through a netrc kept outside the repository (`netrc = true`)
- **VM pool, quotas and disk**
  - Every run holds a grant for CPU, memory and disk; a VM admits it only when it has room
  - The client asks all VMs at once and takes the one with the most room
  - `--quota-wait` waits for room; a request no VM can ever fit stops waiting at once
  - The server keeps a disk reserve free, counts the unused disk budgets of live grants, and refuses image preparation below a floor
  - Unreachable VMs are backed off and probed again; a silent `acquire` moves to the next VM
  - Operators drain a VM for maintenance; runs move to the others
- **Isolation and security**
  - Run container: all capabilities dropped, `no-new-privileges`, PID and memory limits, the runner's uid
  - No network by default; outbound network only for kinds that ask for it
  - Uploads are extracted safely: no absolute paths, no `..`, no links out, size bounded by the grant
  - Grant tokens are stored only as hashes; the netrc secret is mounted read-only and never logged
- **Docker broker and fixtures**
  - Fixtures (databases, queues, stubs) with readiness checks and init commands
  - `docker`, `docker compose`, `docker build` inside the run through a per-grant broker
  - Allow-listed Docker API, resource caps across the grant, other grants' objects hidden
  - Port relay and host-gateway for Testcontainers-style addresses
  - Internal networks without egress, for stubbing external APIs under their real names
  - Optional rootless BuildKit per grant: OCI export, provenance and SBOM attestations, `--load`
- **Images**
  - The VM pulls the runner image when absent; a cached image is used at once
  - One image preparation per VM at a time, crash-safe job records
  - Pull and build errors are classified, with credentials removed from the message
- **Cleanup**
  - Release removes the grant's containers, networks, volumes, images and workdir
  - A grant whose client died ends at its lease; expired grants are cleaned on the next `acquire`
  - No daemon and no cron job on the VM
- **Client self-update**
  - One file, `progon.pyz`, served by every VM
  - A new run updates an older client from the VMs first; `progon update` does it on demand
  - `PROGON_NO_AUTO_UPDATE=1` turns it off

## progon, CI and local runs

| | CI pipeline | Tests on the dev machine | progon |
|---|---|---|---|
| Feedback | push, then wait for a runner | immediate | immediate, one command |
| Load on the dev machine | none | all of it | none |
| What the agent reads | job logs | the whole tool output | a short summary; details on request |
| Mutation on the diff | rarely set up | possible, heavy | `--since`, `--split` across VMs |
| Progress of a long run | job log | tool output, often none for mutation | one line: done/total, time left |
| Many agents at once | runner queue | they slow each other down | quotas on shared VMs |
| Cleanup | runner | by hand | the grant cleans up after itself |

## Requirements

- **Client:** Python 3.11+, `git`, `ssh` and `scp` with key-based access to the VMs.
- **VM:** Linux on amd64, rootful Docker at `/var/run/docker.sock` with the
  compose plugin, Python 3.11+, an ssh user with Docker access (no root needed
  for progon itself). BuildKit runs additionally need subordinate ids and unprivileged user namespaces.
  Details: [server/docs/install.md](server/docs/install.md).

## Limitations

- Only `linux/amd64` images and builds.
- Rootless Docker on the VM is not supported.
- progon shares VMs between trusted agents: ssh access to the server user is
  the trust boundary, and Docker access is root on the host. It is not a
  sandbox for untrusted code.
- There is no server-side queue: waiting for room is the client polling, up to
  `--quota-wait`.
- mutmut has no `--since` and no incremental state.

## Layout

| Path | What |
|---|---|
| `client/` | the `progon` CLI: profiles, adapters, progress, summaries ([client/README.md](client/README.md)) |
| `server/` | progon-server, the VM side: grants, admission, Docker broker, image preparation, cleanup ([server/README.md](server/README.md)) |
| `server/docs/protocol.md` | protocol 1 between them, over SSH |

## Getting started

- Set up the client and a first run: [client/docs/agent-runbook.md](client/docs/agent-runbook.md)
  (`progon help start`).
- Describe a project: [client/docs/project-setup.md](client/docs/project-setup.md)
  (`progon help setup`), full reference in [client/docs/profiles.md](client/docs/profiles.md).
- Install progon-server on a VM: [server/docs/install.md](server/docs/install.md).
- Contributing: [AGENTS.md](AGENTS.md).

## License

MIT, see [LICENSE](LICENSE).
