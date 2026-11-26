# progon

progon runs a project's tests on shared test VMs with one command and returns a
short, structured result: the verdict and counters, and the failed tests with
their location and cause.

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
   The agent gets a short summary instead of the logs, and live progress
   (including done/total for mutation runs) is one more command.

The context stays small, the development machine stays free, and the tests run
where there is room for them.

progon-server gives out **quotas** on the test VMs: every run holds a grant
for the CPU, memory and disk it asked for, and a VM admits a run only when it
has room. Many agents can test at the same time without fighting over a VM or
overloading it; a run that does not fit goes to another VM or, with `--quota-wait`, waits for room.

## Usage

```
progon <project> <kind> [narrowing...]    # e.g. progon api unit ./internal/search/
progon status <run>    progon wait <run>    progon show <run> --failed
```

A project describes itself in a declarative profile (`.progon/<project>.toml`);
each test stack (Go, .NET, Python, JavaScript) and mutation tool (gomutants,
Stryker.NET, StrykerJS, mutmut) is an adapter. Python 3.11+, standard library
only, on both sides.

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
