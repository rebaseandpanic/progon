# progon

progon runs a project's tests on shared test VMs with one command and prints
low-noise, structured results. This repository holds both halves:

- `client/` — the `progon` CLI: profiles, adapters, snapshot, live progress,
  summaries. The only client of the server.
- `server/` — progon-server, the VM side: grants, admission, runs, the per-grant
  Docker broker, image preparation, cleanup.

They speak protocol 1 over SSH; the contract is `server/docs/protocol.md`, and
code cites its sections as `protocol §N`. Client and server are versioned
separately and released with tags `client-vX.Y.Z` and `server-vX.Y.Z`.

## Layout

- `client/bin/progon` — launcher from a checkout; adds `client/` to `sys.path` and
  calls `progon.cli.main`.
- `client/progon/` — the stack-agnostic core: `cli`, `config`, `profile`
  (TOML profiles), `snapshot` (git trees → `src/`), `archive`, `script` (the
  generated runner script), `server` (protocol client: transport, VM choice,
  grant calls), `orchestrate` (the run flow), `live`, `model` (normalized
  results), `summary`, `store` (run directories), `baseline`, `since`,
  `targets`, `estimate`, `group` (split runs), `state`, `policy`, `reach`,
  `diagnostics`, `errors`, `help`.
- `client/progon/adapters/` — one module per test stack or mutation tool,
  registered in `client/progon/adapters/__init__.py`, with its `*.awk` progress
  scripts. The core never parses a tool's report.
- `client/docs/` — user documentation; `progon help` and the pyz read it from
  here, so it stays next to the package. `client/scripts/build-pyz.sh` copies
  the help topics into the pyz as `progon/docs/`: never commit `client/progon/docs/`.
- `client/tests/` — stdlib `unittest`; `fixtures/` holds real tool output,
  `samples/` the small projects that produced it.
- `client/examples/profiles/` — generic example profiles.
- `server/progon_server/` — the one-shot server CLI; `broker/` is the per-grant
  Docker API proxy.
- `server/scripts/` — `build-pyz.sh` and `install.sh` (installing a VM:
  `server/docs/install.md`).
- `server/tests/` — stdlib `unittest`; Docker, the broker, image preparation and
  host sampling are replaced by doubles (`tests/support.py`, `tests/broker_fakes.py`).
- `.progon/client.toml`, `.progon/server.toml` — the profiles that run this
  repository's own tests through progon.

## Rules

- Python 3.11+, standard library only, in both halves. No third-party packages;
  the only build is the optional zipapp. Files next to the code are read as
  package resources (`importlib.resources`), never through `__file__`, so they
  load from the pyz.
- Nothing about a site is built in: VM addresses, SSH user, server root and
  owner come from configuration or the environment, never from defaults in the
  source.
- Generated runner scripts and the shell scripts in `scripts/` are POSIX sh with
  `set -u`: no bash, zsh or GNU-only features.
- A new test stack or mutation tool is a new adapter (`client/docs/adapters.md`);
  it must not require changes to the core or the server.
- A change to the protocol changes `server/docs/protocol.md` in the same commit,
  on both sides.
- `client/docs/project-setup.md` (`progon help setup`) is the guide a project's
  agent follows to set up `.progon/`: every user-visible feature, key or command
  lands there in the same change, in its terse form; the full reference stays in
  `client/docs/profiles.md`.
- `client/docs/agent-runbook.md` (`progon help start`) takes a new user's agent
  from nothing to a first run; it links to the references and never copies them.
- Everything in the repository is in English.

## Build and static checks

```sh
python3 -m compileall -q client server
client/scripts/build-pyz.sh     # client/dist/progon.pyz, then prints `progon version`
server/scripts/build-pyz.sh     # server/dist/progon-server.pyz
```

Both builds take only tracked files from a git checkout and are marked `-dirty`
only by changes under their own directory.

## Testing

Tests run through progon itself, on VMs with progon-server installed. progon
must be configured first (`vm.hosts` and `vm.root`, `client/docs/configuration.md`);
the run container is `python:3.12.16-bookworm`. Run from the repository root,
where `.progon/` is found:

### Kinds

| Kind | Status | What it is here | Command | Narrow run | Where |
|---|---|---|---|---|---|
| unit (client) | enabled | stdlib unittest over the core and the adapters, with real tool output as fixtures | `progon client unit` | `progon client unit tests.test_go_adapter` (modules, classes or test ids) | `client/tests/` |
| unit (server) | enabled | stdlib unittest of `progon_server` through its command line, with Docker, broker and preparation replaced by doubles | `progon server unit` | `progon server unit tests.test_runs` | `server/tests/` |
| integration | not provided | — | — | — | — |
| e2e | not provided | a real run on a VM is a manual verification (`client/docs/verification.md`, `server/docs/install.md` §5) | — | — | — |
| smoke (image contract) | not provided | no image is shipped | — | — | — |
| mutation | enabled for the client | mutmut 3.8.1, once at the end of a body of work | `progon client mutation "progon.<module>.<function>*"` | — | `.progon/client.toml` (`kind.mutation`), `client/setup.cfg` |
| checks that read code | not provided | — | — | — | — |
| artifact contract | not provided | the build scripts run the built pyz (`progon version`) | — | — | — |

From a checkout without an installed client, `client/bin/progon` takes the
place of `progon`.

### Specifics

- A client test that needs a missing tool (`sh`, `awk`, `git`) is skipped with
  the reason.
- Server unit tests need no Docker: `server/tests/support.py` injects an
  in-memory Docker and doubles of the broker and image preparation.
- mutmut has no diff mode: target mutants by name pattern; "no mutants found"
  does not prove a test is sensitive.

## Commits

One logical change per commit, with a subject that says what changed.
