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
  `retention` (the run cache: what of old runs is removed, `progon clean`, the free-space check),
  `targets`, `estimate`, `group` (independent and split runs), `state`, `registry` (accepted
  mutants), `acceptance` (a mutant's identity and the predicates of accepting one),
  `policy`, `reach`, `files` (the project's files a profile names, placed from the declared exports),
  `diagnostics`, `errors`, `help`, `images` (the folders of `.progon/images/`: selection, `tree`, archive, the chain),
  `dockerfile` (the client's copy of the server's Dockerfile parser, held to it by one corpus in both `tests/fixtures/dockerfile/`), `stats` (`progon stats`: the poll of the VMs,
  the pool, its output), `top` (the model of `progon top`: the poll of the pool, the sources and parts of each VM,
  the summary, the `--json` document), `topview` (the text of `progon top` from that model, coloured or plain),
  `install` (how progon runs: pyz, package,
  checkout, and how each updates), `pyzimage` (a pyz runs from the image of its
  archive read at its start, so replacing the file cannot break it; standard
  library only, executed before the package exists; `client/scripts/pyz-main.py`
  is the pyz's `__main__.py` that installs it).
- `client/progon/adapters/` — one module per test stack or mutation tool,
  registered in `client/progon/adapters/__init__.py`, with its `*.awk` progress
  scripts. The core never parses a tool's report. `place.py` is the adapters'
  library of a mutant's place in the snapshot (fragment, binding area, the path
  around a Python function); the core never reads a project's sources itself.
- `client/docs/` — user documentation; `progon help` and the pyz read it from
  here, so it stays next to the package. `client/scripts/build-pyz.sh` copies
  the help topics into the pyz as `progon/docs/`: never commit `client/progon/docs/`.
- `client/tests/` — stdlib `unittest`; `fixtures/` holds real tool output,
  `samples/` the small projects that produced it.
- `client/examples/profiles/` — generic example profiles.
- `server/progon_server/` — the one-shot server CLI; `broker/` is the per-grant
  Docker API proxy.
- `server/scripts/` — `build-pyz.sh`, `install.sh` and `rollout.sh` (installing a VM and updating a pool:
  `server/docs/install.md`).
- `server/tests/` — stdlib `unittest`; Docker, the broker, image preparation and
  host sampling are replaced by doubles (`tests/support.py`, `tests/broker_fakes.py`).
- `.progon/client.toml`, `.progon/server.toml` — the profiles that run this
  repository's own tests through progon.
- `assets/logo/` — the logo: SVG masters (`progon-mark.svg`, `progon-mark-small.svg`
  for 64 px and below, `progon-logo-light.svg` and `progon-logo-dark.svg` with the
  wordmark, its letters outlined from Cinzel, SIL Open Font License 1.1), the PNG
  sizes, `favicon.ico` and `social-preview.png` (1280×640, the repository's
  social preview). Files carry no metadata.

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
- Documentation changes with the code, in the same commit. A change to the
  architecture, a command, a profile key, the output, the protocol, an adapter
  or installation updates every document it makes wrong:

  | Document | What it covers |
  |---|---|
  | `README.md` | what progon is, how it works, features, the "Supported today and planned" table, requirements, limitations, the list of documents |
  | `client/README.md`, `server/README.md` | each half: CLI and output contract; server commands and state |
  | `client/docs/agent-runbook.md` | a user's agent from nothing to a first run (`progon help start`) |
  | `client/docs/project-setup.md` | writing `.progon/<project>.toml` (`progon help setup`) |
  | `client/docs/profiles.md` | full profile reference |
  | `client/docs/configuration.md` | client config: VMs, owner, environment variables, updates |
  | `client/docs/model.md` | verdicts and the normalized `report.json` |
  | `client/docs/adapters.md` | the adapter contract |
  | `client/docs/verification.md` | checking a change on real VMs |
  | `e2e/README.md` | the acceptance set: its projects, expectations and `e2e/run.sh` |
  | `server/docs/install.md` | installing progon-server on a VM |
  | `server/docs/protocol.md` | protocol 1 between client and server |
  | `AGENTS.md` | this file: layout, rules, build, tests |
  | `CONTRIBUTING.md` | running the tests without VMs, checks, bug reports, pull requests |
  | `SECURITY.md` | trust model, run hardening, reporting a vulnerability |
  | `CHANGELOG.md` | releases of the client and the server |
  | `RELEASING.md` | versions, tags, how a release is made, release files |

  A new or removed document is added to or removed from this table and from
  the "Documentation" table in `README.md`.
- `CHANGELOG.md`: one line per entry, no hard wraps (the release notes are taken from it as is), and every
  entry ends with the id of its task in parentheses, e.g. `(progon-24)`.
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
| e2e | enabled | the acceptance set: a real project per adapter and mutation tool, the latest tool versions, run through progon on the VMs and compared with expectations; run by hand: before a client release over the pool, before a server release once over the pool on the staging root of every VM, its table showing each VM ran image build and mutation rows and naming the VM of the source store rows, with `--each-vm` only for a change that depends on the machine: image builder, runner rights and uid, networking, disk accounting (`RELEASING.md` step 2), and when an adapter, the runner script or the protocol client changes; not per commit (`e2e/README.md`) | `PROGON_SOURCE_ROOT=<root with the source store> e2e/run.sh` (the source store rows run on that root, refused without it; `PROGON_VM_ROOT=<root>` for another root; `--each-vm` for each VM alone; `--also-root <root2> 'image-build-roots roots'` for one image key asked from two roots of one VM; `--top-root <staging root> 'shell exit'` for a run waiting on a root the mode holds in drain, seen by `progon top`) | `e2e/run.sh <name>...` | `e2e/` |
| smoke (image contract) | not provided | no image is shipped | — | — | — |
| mutation | enabled for the client and the server | mutmut 3.8.1, once at the end of a body of work | `progon client mutation "progon.<module>.x_<function>*"`, `progon server mutation "progon_server.<module>.x_<function>*"` | — | `.progon/client.toml`, `.progon/server.toml` (`kind.mutation`), `client/setup.cfg`, `server/setup.cfg` |
| checks that read code | not provided | — | — | — | — |
| artifact contract | not provided | the build scripts run the built pyz (`progon version`) | — | — | — |

From a checkout without an installed client, `client/bin/progon` takes the
place of `progon`.

For changes to independent groups, run `e2e/run.sh --group` to check three profiles in one command.

### Specifics

- A client test that needs a missing tool (`sh`, `awk`, `git`) is skipped with
  the reason.
- Server unit tests need no Docker: `server/tests/support.py` injects an
  in-memory Docker and doubles of the broker and image preparation.
- mutmut itself has no diff mode; progon's `--since` selects the changed functions by name (function
  granularity, `client/docs/profiles.md`). These profiles select changes under `client/progon/` and
  `server/progon_server/` respectively. "no mutants found" does not prove a test is sensitive.

## Commits

One logical change per commit, with a subject that says what changed.
