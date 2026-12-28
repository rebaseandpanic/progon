# progon: the runbook for a new user's agent

You are an agent in a project whose tests should run through progon. A person
gave you this file and the addresses of their test VMs. Follow the steps in
order; each step ends with a check. Afterwards every test run of the project is
one command, and nothing heavy runs on this machine.

What the person gives you:

| Item | Example | Where it goes |
|---|---|---|
| the VMs, as SSH destinations (an IPv6 address bare) | `tester@vm1.example.com`, `tester@2001:db8::10` | `vm.hosts` |
| the progon-server root on them (the same path on every VM) | `/srv/progon` | `vm.root` |
| optional: a script that sets up the SSH session (agent socket) | `~/.config/progon/ssh-env.sh` | `vm.env_script` |

No VM has progon-server yet: its operator installs it first
([`server/docs/install.md`](../../server/docs/install.md) in the progon repository).
Everything below assumes it answers on every VM.

With a session script, load it into your shell before the manual `ssh` and `scp`
commands below (`. ~/.config/progon/ssh-env.sh`); progon itself sources it once
per command and uses that environment for all its SSH and scp calls.

## 1. Install the client

Needed on this machine: Python 3.11 or newer as `python3`, `git`, `ssh`, `scp`.
progon itself has no dependencies: it is the PyPI package `progon`, and the same
client as one file, `progon.pyz`, which every VM serves at `<root>/dist/progon.pyz`.

progon calls ssh with `BatchMode=yes`: key authentication only, and each VM's host
key already known. Check each VM once; `accept-new` records a host key seen for the
first time (trust on first use: compare it with the operator's fingerprint when you
have one):

```sh
ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new tester@vm1.example.com true
```

Install the package with uv or pipx, whichever this machine has:

```sh
uv tool install progon      # or: pipx install progon
```

A run then names a newer client the VMs serve in one line,
`progon <new> is available: uv tool upgrade progon`, and goes on; `progon update`
runs that command. A VM that no longer speaks this client's protocol stops the run
(exit 64) with the same command.

Without uv and pipx, or when PyPI cannot be reached, take the pyz from any VM
instead (scp needs brackets around an IPv6 address: `'tester@[2001:db8::10]:/srv/...'`):

```sh
mkdir -p ~/.local/bin
scp 'tester@vm1.example.com:/srv/progon/dist/progon.pyz' ~/.local/bin/progon
chmod 755 ~/.local/bin/progon
```

`~/.local/bin` must be on `PATH`. Keep the file, and the directory that holds it
(the real file's directory when `progon` on `PATH` is a symlink), writable: a run
replaces the file by itself when the VMs serve a newer client
(`progon updated <old> -> <new>`). Updates of either kind: [configuration.md](configuration.md#updating-progon).

## 2. Write the config

`$XDG_CONFIG_HOME/progon/config.toml` when `XDG_CONFIG_HOME` is set, else
`~/.config/progon/config.toml` (one root for all VMs; SSH destinations, an IPv6
address bare):

```toml
[vm]
hosts = ["tester@vm1.example.com", "tester@2001:db8::10"]
root = "/srv/progon"
# env_script = "~/.config/progon/ssh-env.sh"   # optional: sourced once per command; its environment goes to every ssh/scp
```

Only one config file is read: `$PROGON_CONFIG` when set, else
`./.progon/config.local.toml` when it exists in the current directory, else the
user file above. A container whose home directory does not survive a rebuild can
keep the file as `.progon/config.local.toml` in the workspace, out of git. Every
key and the environment variables that override them: `progon help configuration`
([configuration.md](configuration.md)).
Whose grant a run is — the owner, and how agents sharing a config get their own: [configuration.md](configuration.md#the-run-owner).

## 3. Check the client and the VMs

```sh
progon version
```

prints `progon <version>+<commit> built <date> (protocol 1, <how it is installed>)`:
`package <dir>, uv tool` (or `pipx`), `pyz <path>`, or from a checkout
`checkout <path>`. Then ask each VM's server directly (the same call progon makes):

```sh
ssh -o BatchMode=yes tester@vm1.example.com python3 /srv/progon/bin/progon-server.pyz hello --protocol 1
```

Expected: one JSON line with `"ok": true`, `"protocol": 1`, `server_version` and a
non-null `client_version`, the client that VM serves (`null` means its
`dist/progon.pyz` is missing or unreadable: tell the operator). A failure here is
SSH access or the root path: fix the config before going on.
`"error": {"code": "client_outdated", ...}` means the client and the server speak
different protocols; when this client is the older one: `progon update` (a pyz is
replaced from the VMs, a package is upgraded by its tool).
`hello` does not read the server's `server.toml`: a VM whose configuration is
broken still answers it, and fails the first run instead (the operator checks it
with `status`, install.md §5).

## 4. Write the project's profile

From the repository root, follow `progon help setup`: it says what goes into
`.progon/`, gives a template per stack and the keys for fixtures, containers and
private packages. Pick the stack from the repository: `go.mod` → `go`, `*.sln` or
`*.csproj` → `dotnet`, `pyproject.toml` / `requirements.txt` / `test_*.py` → `python`,
`package.json` with vitest or jest → `js`, `settings.gradle(.kts)` / `build.gradle(.kts)` or `pom.xml` → `jvm`. Use an image of the version the project
builds with; a runner image that no registry has is built from the project's own Dockerfile (`image_build`:
`progon help setup`, and "Building the runner image" in `progon help profiles`). Start with one kind, `unit`.

```sh
progon check <project> unit
```

validates the profile's kind, the narrowing arguments and mutation targets
without touching a VM; an error names the file and the key (exit 64). The
snapshot and the netrc file are checked when a run starts. The full key
reference is `progon help profiles`.

## 5. The first run

```sh
progon <project> unit
```

It prints progress lines (`run <id>: on vm1, grant ...`, `stage: test`, ...), then a
summary of about ten lines when green. The exit code is the verdict:

| Exit | Meaning | Next |
|---|---|---|
| 0 | green | done |
| 1 | tests failed, none ran, tests incomplete, no mutant measured, mutants incomplete (`NOT GREEN (incomplete mutants)`: a mutant not measured, or kills no evidence binds to a mutant), or a baseline not confirmed; or `NOT GREEN (nothing to mutate)`: a diff mutation run had nothing to mutate and no run was made | `progon show <run> --failed` (assertion, stack, last output per test); for incomplete mutants the summary's `mutation: measured N of M` line says what is missing, and a `cause of death` line, when the tool or runner is known to have ended early, why, `progon show <run> --survived` lists the survivors measured; for nothing to mutate there is no run: `--full` mutates everything |
| 2 | infrastructure or cancelled: `infrastructure failure: stage=<stage> reason=<...>` (or `cancelled: ...`), with `log=<path>` when the stage has a log | `progon show <run> --infra`; table below |
| 3 | timeout | raise `timeout_seconds` in the profile, or narrow the run |
| 64 | usage or configuration: no run started (a run whose local checks passed may have asked the VMs `hello`; an installed package a VM refuses stops here with its upgrade command), or a run's verdict `CONFIGURATION ERROR` (stage `config`: a VM refuses this client's protocol, no `ssh`) | the message names the key or the command |

| Stage | Usual cause |
|---|---|
| `server` | a reply that is not the protocol's, or no reply |
| `config` (exit 64) | `client_outdated` (protocols differ): the line says what to update; `vm.env_script` is missing or fails; no `ssh`/`scp` on PATH; `run.netrc_file` unreadable |
| `quota` | no VM answered (`no_server_reachable`: SSH access, `vm.root`, `vm.env_script`, step 3), or no VM has room: lower `cpu`, `memory_mib` or `disk_gib`, or wait with `--quota-wait S` (the message says when waiting cannot help) |
| `image` | the image does not exist or the VM cannot pull it: fix `image`; with `image_build`, the project image's build: `progon show <run> --build-log`, and "Building the runner image" in `progon help profiles` |
| `preparation`, `fixture` | a `prepare` command or a fixture failed: its log lines are in the summary |
| `release` | the grant was not released (the reason names it, its VM and when it expires): the next `progon` command here (a run, `status`, `list`, `wait`) releases it; if the VM stays silent, the operator can (`release --grant ID --force --reason TEXT`) |

A summary line `vm2 skipped: unreachable since ...` means that VM did not answer
an earlier call: progon skips it for up to 15 minutes and probes it again by itself
([configuration.md, "Unreachable VMs"](configuration.md#unreachable-vms)). If it
stays, check that host in `vm.hosts` and the network to it.

Fix the profile until the run is green or fails only on real tests, then commit
`.progon/<project>.toml`.

Long runs: `progon <project> <kind> --background` returns a run id at once;
`progon status <run>` prints its state, what it tests (`source:`) and its live progress, `progon wait <run>` the
summary.
Use `--group` to start several independent runs together and return one summary.

```sh
progon --group --part api unit --part app integration
```

Use the [group options](profiles.md#running-several-profiles-or-kinds-together) for
per-part filters, quota waits and background groups. Use `wait` for already started runs.

```sh
progon <project> unit --background          # started <run1> in the background
progon <project> integration --background   # started <run2> in the background
progon wait <run1> <run2>                   # every run named, in one command
progon wait <group>                         # every part of a split run
progon wait --all                           # every run of this machine still going
```

Do not write your own polling loop (`pgrep`, `sleep` cycles): a `pgrep -f` loop
can match itself and never end. An agent whose shell wakes it when a background
command exits (Claude Code) runs that one wait as its background command:

```sh
# background command: wakes the agent when every run named has ended
progon wait <run1> <run2>
```
Each command's arguments: `progon <command> --help` or `progon help <command>`.
Output contract and every `show` view: [`client/README.md`](../README.md#output-contract)
in the progon repository (it is not a `progon help` topic).

## 6. Tell the project's other agents

Paste this into the project's `AGENTS.md` (or `CLAUDE.md`), with the project's own
names, and add its kinds to the project's testing section:

````markdown
## Tests: on the test VMs, through progon

Tests run on the test VMs through progon, never on this machine. Builds and lint run here.

- Run: `progon <project> <kind> [tests]`; kinds are in `.progon/<project>.toml`. Narrow to what you changed.
- Long runs: `--background`, then `progon status <run>` / `progon wait <run>`. Do not poll logs.
- Several runs: `progon --group --part <project> <kind> ... --part <project> <kind> ...`.
  For already started runs, `progon wait <run> <run>...` or `progon wait --all`.
- Exit 0 green, 1 failed (`progon show <run> --failed`), 2 infrastructure (`progon show <run> --infra`).
- `NOT GREEN (nothing to mutate)` has a run id when it is a `--group` part. See `progon show <part-run-id>`.
- Tests may start containers (Testcontainers, compose) in kinds with `broker = true`.
- Mutation: `progon <project> mutation` mutates the diff to the main branch; `--full` everything, targets exactly
  the targets; `NOT GREEN (nothing to mutate)` means the diff holds no code the tool mutates.
- Mutation and other long kinds: the exact command is in this file's testing section.
- Is the pool busy, and what failed on it lately: `progon stats` (`--since 30d`, `--full`, `--json`).
- Who holds the pool and who waits for quota right now: `progon top --json` (client/README.md, "progon top").
- Not installed, no profile or outdated: `progon help start`, `progon help setup`, `progon update`.
````

## Reference

`progon help` lists the topics: `start` (this runbook), `setup` (profiles per
stack), `profiles` (every key), `configuration` (config file, environment, state on
this machine), `adapters` (a new stack). In the repository:
[`client/docs/model.md`](model.md) (the result model),
[`client/README.md`](../README.md) (output contract, exit codes).
