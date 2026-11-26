# progon

progon runs a project's tests on shared test VMs with one command and returns a
short, structured result: the verdict and counters, and the failed tests with
their location and cause. It is built for AI agents that run tests while they
develop: one call is one run (VM choice, quota, source transfer, result
collection and cleanup happen inside), live status is one command, and details
come only on request. Nothing heavy runs on the development machine.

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
