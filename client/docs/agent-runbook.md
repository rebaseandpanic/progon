# progon: the runbook for a new user's agent

You are an agent in a project whose tests should run through progon. A person
gave you this file and the addresses of their test VMs. Follow the steps in
order; each ends with a check. Afterwards every test run of the project is one
command, and nothing heavy runs on this machine.

What the person gives you:

| Item | Example | Where it goes |
|---|---|---|
| the VMs, as ssh destinations | `tester@vm1.example.com`, `tester@2001:db8::10` | `vm.hosts` |
| the progon-server root on them (the same path on every VM) | `/srv/progon` | `vm.root` |
| optional: a script that sets up the ssh session (agent socket) | `~/.config/progon/ssh-env.sh` | `vm.env_script` |

No VM has progon-server yet: its operator installs it first (`server/docs/install.md`
in the progon repository). Everything below assumes it answers on every VM.

## 1. Install the client

Needed on this machine: Python 3.11 or newer as `python3`, `git`, `ssh`, `scp`.
No packages. progon is one file, `progon.pyz`, which every VM serves at
`<root>/dist/progon.pyz`.

progon calls ssh with `BatchMode=yes`: key authentication only, and each VM's host
key already known. Check each VM once; `accept-new` records a host key seen for the
first time (trust on first use: compare it with the operator's fingerprint when you
have one):

```sh
ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new tester@vm1.example.com true
```

Install from any VM (scp needs brackets around an IPv6 address: `'tester@[2001:db8::10]:/srv/...'`):

```sh
mkdir -p ~/.local/bin
scp 'tester@vm1.example.com:/srv/progon/dist/progon.pyz' ~/.local/bin/progon
chmod 755 ~/.local/bin/progon
```

`~/.local/bin` must be on `PATH`. Keep the file writable: a run replaces it by itself
when the VMs serve a newer client (`progon updated <old> -> <new>`).

## 2. Write the config

`~/.config/progon/config.toml` (one root for all VMs; ssh destinations as ssh takes
them, an IPv6 address bare):

```toml
[vm]
hosts = ["tester@vm1.example.com", "tester@2001:db8::10"]
root = "/srv/progon"
# env_script = "~/.config/progon/ssh-env.sh"   # optional: sourced by sh before every ssh/scp
```

A container whose home directory does not survive a rebuild can keep the same file
as `.progon/config.local.toml` in the workspace, out of git. Every key, the
environment variables that override them and the file search order:
`progon help configuration`.

## 3. Check the client and the VMs

```sh
progon version
```

prints `progon <version> built <date> (protocol 1, pyz <path>)`. Then ask each VM's server
directly (the same call progon makes):

```sh
ssh -o BatchMode=yes tester@vm1.example.com python3 /srv/progon/bin/progon-server.pyz hello --protocol 1
```

Expected: one JSON line with `"ok": true`, `"protocol": 1`, `server_version` and the
`client_version` that VM serves. A failure here is ssh access or the root path: fix
the config before going on. `"error": {"code": "client_outdated", ...}` means this
client is older than the server: `progon update`.

## 4. Write the project's profile

From the repository root, follow `progon help setup`: it says what goes into
`.progon/`, gives a template per stack and the keys for fixtures, containers and
private packages. Pick the stack from the repository: `go.mod` → `go`, `*.sln` or
`*.csproj` → `dotnet`, `pyproject.toml` / `requirements.txt` / `test_*.py` → `python`,
`package.json` with vitest or jest → `js`. Use an image of the version the project
builds with. Start with one kind, `unit`.

```sh
progon check <project> unit
```

validates the profile without touching a VM; an error names the file and the key
(exit 64). The full key reference is `progon help profiles`.

## 5. The first run

```sh
progon <project> unit
```

It prints progress lines (`run <id>: on vm1, grant ...`, `stage: test`, ...), then a
summary of about ten lines when green. The exit code is the verdict:

| Exit | Meaning | Next |
|---|---|---|
| 0 | green | done |
| 1 | tests failed, or none ran | `progon show <run> --failed` (assertion, stack, last output per test) |
| 2 | infrastructure: `infrastructure failure: stage=<stage> reason=<...> log=<path>` | `progon show <run> --infra`; table below |
| 3 | timeout | raise `timeout_seconds` in the profile, or narrow the run |
| 64 | usage or configuration, before any VM contact | the message names the key |

| Stage | Usual cause |
|---|---|
| `server` | ssh to the VMs failed, or the reply is not progon-server's: step 3 |
| `quota` | no VM has room: lower `cpu`, `memory_mib` or `disk_gib`, or wait with `--quota-wait S` (the message says when waiting cannot help) |
| `image` | the image does not exist or the VM cannot pull it: fix `image` |
| `preparation`, `fixture` | a `prepare` command or a fixture failed: its log lines are in the summary |

A summary line `vm2 skipped: unreachable since ...` means that VM did not answer
an earlier call: progon skips it for up to 15 minutes and probes it again by itself
(`configuration.md`, "Unreachable VMs"). If it stays, check that host in `vm.hosts`
and the network to it.

A failure is the project's (a failing test, a wrong command in the profile) far more
often than progon's. Fix the profile until the run is green or fails only on real
tests, then commit `.progon/<project>.toml`.

Long runs: `progon <project> <kind> --background` returns a run id at once;
`progon status <run>` prints one line, `progon wait <run>` the summary. Output
contract and every `show` view: progon's `README.md`.

## 6. Tell the project's other agents

Paste this into the project's `AGENTS.md` (or `CLAUDE.md`), with the project's own
names, and add its kinds to the project's testing section:

````markdown
## Tests: on the test VMs, through progon

Tests run on the test VMs through progon, never on this machine, unit tests included.
Builds, lint and static checks run here.

- Run: `progon <project> <kind> [tests]` from the repository root; the kinds are in
  `.progon/<project>.toml`. Narrow to what you changed: a package, a filter or test ids.
- Long runs: add `--background`, then `progon status <run>` (one line) and
  `progon wait <run>`. Do not poll logs.
- Exit codes: 0 green, 1 tests failed (`progon show <run> --failed`), 2 infrastructure
  (`progon show <run> --infra`), 3 timeout, 64 usage. `progon list` shows recent runs.
- Long-running kinds (mutation, e2e): take the exact command from the testing section
  of this file.
- progon missing or not configured: follow progon's `docs/agent-runbook.md`
  (`progon help start` once installed). Outdated client: `progon update`.
- No `.progon/<project>.toml` for a project: `progon help setup`.
````

## Reference

`progon help` lists the topics: `setup` (profiles per stack), `profiles` (every key),
`configuration` (config file, environment, state on this machine), `adapters` (a new
stack). In the repository: `docs/model.md` (the result model), `README.md` (output
contract, exit codes).
