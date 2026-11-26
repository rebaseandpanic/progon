# Configuration

progon has no built-in knowledge of a site. The VMs, the progon-server root
on them and the request owner come from a config file or from the environment.
Environment variables win over the file.

Config file, the first that applies:

1. `$PROGON_CONFIG`;
2. `./.progon/config.local.toml`, relative to the current directory, when it exists:
   the workspace copy next to the profiles, which survives a rebuild of a container
   whose home directory is lost. It holds site data (VM addresses, owner), so keep it
   out of git: add `.progon/config.local.toml` to the workspace's `.gitignore`;
3. `$XDG_CONFIG_HOME/progon/config.toml`, else `~/.config/progon/config.toml`.

Only one file is read. Its keys and the precedence rules are the same whichever
file it is: an environment variable always wins over the file. Relative paths in
the file (`home`, `profile_path`, `env_script`) resolve against the current
directory. A background run keeps using the file its command found.

```toml
[vm]
hosts = ["tester@vm1.example", "tester@[2001:db8::10]"]   # vm1, vm2 in progon's output; `progon update` tries them in order
root = "/srv/progon"                            # the progon-server root on every VM
env_script = "~/.config/progon/ssh-env.sh"                # optional: sourced by sh before ssh/scp

[run]
owner = "my-agent-id"                     # grant owner shown by progon-server
home = "~/.cache/progon"                  # runs, kept tool state
profile_path = ["~/work/profiles"]        # where <project>.toml is searched
notify_command = ["notify-send", "progon"] # optional: run when a background run finishes
netrc_file = "~/.config/progon/netrc"     # optional: credentials sent to kinds with netrc = true
```

| Key | Environment | Default |
|---|---|---|
| `vm.hosts` | `PROGON_VM_HOSTS` (comma-separated) | none: required for runs |
| `vm.root` | `PROGON_VM_ROOT` | none: required for runs (an absolute path) |
| `vm.env_script` | `PROGON_ENV_SCRIPT` | none |
| `run.owner` | `PROGON_OWNER` | `<user>@<hostname>` |
| `run.home` | `PROGON_HOME` | `$XDG_CACHE_HOME/progon` or `~/.cache/progon`: runs, kept tool state, unreachable VMs |
| `run.profile_path` | `PROGON_PROFILE_PATH` (`:`-separated) | empty; `./.progon/` is always searched last |
| `run.notify_command` | — | none |
| `run.netrc_file` | `PROGON_NETRC_FILE` | none: a kind with `netrc = true` is refused without it |

`vm.root` is the directory that holds `bin/progon-server.pyz` and
`dist/progon.pyz` on each VM. Every server call is
`ssh -o BatchMode=yes <host> python3 <vm.root>/bin/progon-server.pyz <command> --protocol 1 ...`.

A run asks `status` on every host at once and calls `acquire` on the VM with
the most room first (memory, then CPU), moving on to the next on
`insufficient_capacity`; the request key is the run id, so a repeated
`acquire` on the same VM gets the same grant. With a quota wait
(`quota_wait_seconds`, `--quota-wait`) it asks again every 10 seconds until a
VM grants or the wait ends; the progress line says what each VM lacks. The wait
ends at once when every VM that refused for capacity can never grant the budget:
progon-server's refusal kind `exceeds_static_cap` (above the VM's capacity, its
total minus reserves) or `measurement_boundary` (equal to it), which `status`
already shows; the quota stage then says that waiting cannot help. A VM its
operator drained for maintenance (progon-server `drain`, shown by `status` as
`draining`, or an `acquire` refused with `draining`) has no room until it is
undrained: the run takes another VM, and the quota wait keeps waiting while every
VM is drained or full. The progress line, `server/calls.log` and the quota stage
of a refused run name it as `vm1: draining (<reason>)`. A VM that does not answer
is skipped for a while (see "Unreachable VMs" below), and the wait does not end as
"waiting cannot help" while any VM was skipped or did not answer `status`: it may
have the capacity the others lack. Then
`image` (unless `prepare_image = false`), `upload`, `secret` (with `netrc = true`), `start`, a loop of short `wait` and
`live` calls, `results`, `diagnostics`, and `release`, which runs whatever
happened before it. A release the server refuses for now (exit 10, e.g. an image
preparation of the grant not finished) is asked again every 10 seconds with the
run's own credential for up to 5 minutes; only a release that still fails then
makes the run an infrastructure failure. progon itself stops the runner at `timeout_seconds` and on
`progon cancel`; the server's lease ends a grant whose progon was killed.

`netrc_file` is a netrc (at most 64 KiB) with the credentials the tests need for downloads: private Go
modules, a private pip index or npm registry. It is site data like the VM addresses, so it belongs here and
never in a profile. progon sends it only to runs whose kind has `netrc = true` (see "Credentials for
downloads" in `profiles.md`), with progon-server's `secret` call before the runner starts; it is never logged
or copied into the run directory. A relative path resolves against the current directory when the config is
loaded.

The env script is for SSH agent sockets and similar session settings. It is
sourced with its output discarded; progon never prints the environment.

`notify_command` runs after a `--background` run ends, with `PROGON_RUN_ID`,
`PROGON_EXIT` and `PROGON_SUMMARY` (path of the summary file) in its environment.
For a split run (`--split N`) it runs once, when
every part has ended, with the group id in `PROGON_RUN_ID`, the group's exit code
and its combined summary.

## Unreachable VMs

progon remembers a VM that does not answer, so that later runs do not pay its
timeouts again (10 s to connect, 60 s for `status` or `hello`). The record is per
host, in `<home>/hosts/<hash>.json` (`run.home`), replaced atomically under the
host's `<hash>.lock`, so progon processes running at once share it safely.

- Only a failure of the network counts: ssh exit 255 whose message is a
  connection failure (timed out, refused, reset or closed, no route, network
  unreachable), or `hello` or `status` without a reply within its limit. An
  authentication or host-key failure, an incompatible server
  (`client_outdated`), a drained VM or any error the server reports is never
  counted: it is reported as before, and ssh keeps `BatchMode=yes` and its host
  key checks.
- After a failure the host is backed off: 1 minute, doubling with each failure
  in a row up to 15 minutes, each delay with ±20% jitter (never above 15
  minutes). Calls that were already under way when the first of them failed count
  as one failure.
- A backed-off host is not asked `status` (when a run chooses its VM) or `hello`
  (auto-update). Once its delay has passed, it is probed with a 20 s limit, in
  parallel with the others; the choice does not wait for that probe when a VM that
  answered as usual grants the run. When every host is backed off, all of them are
  probed with that limit instead of the run failing at once.
- Any answer of the VM to `hello`, `status` or `acquire`, also a refusal, clears
  its record.

The summary (after its first line) and `server/calls.log` name a skipped VM:
`vm2 skipped: unreachable since 10:12, next probe 10:27 UTC`; the quota stage of a
refused run has `vm2: unreachable, skipped until 10:27 UTC`. The records hold no
secret; the hosts come from `vm.hosts` or `PROGON_VM_HOSTS` as before.

**An `acquire` without a reply.** It is asked once more on the same VM (the
request key, the run id, is idempotent per VM: the VM's progon-server keys it by
owner and request key, so the same key on another VM is a separate request). When
that gets no reply either, the run moves on to the next VM with room. The silent
VM may have made a grant all the same: no reply proves nothing, ssh's exit 255
included. Once the run has its grant elsewhere, progon repeats the acquire on the
silent VM in the background with the same request key; a grant it returns (the
replay of the lost one, or a new one) is released. A VM that still does not answer
keeps that grant, if there is one, until its activation deadline, when the VM's gc
expires it: by default 15 minutes after the acquire (progon-server
`activation_seconds`). The summary says it in one line, e.g.
`vm1 did not answer acquire; ran on vm2 (the grant it made on vm1 is released)` or
`vm1 did not answer acquire; ran on vm2 (vm1 still did not answer; a possible grant
there expires by 10:40 UTC)`; the time assumes the default activation of 15 minutes.
The end of the run waits at most 30 s for that reclaim, and says `a possible grant
on vm1 is released or expires by 10:40 UTC` when it has not finished. When no
other VM grants the run, it fails with the acquire's error as before, and the
summary names the possible grant and when it expires.

## Updating progon

`progon update` replaces the running `progon.pyz` by `<vm.root>/dist/progon.pyz` of the first VM in
`vm.hosts` whose copy runs: downloaded next to it, checked with `version`, renamed over it, its mode kept.

A command that starts a new run (`progon <project> <kind>`, also with `--split` or `--background`) first asks
every VM `hello` at once, which names the version of the client it serves (also when it refuses the
protocol with `client_outdated`). When a VM serves a newer one (versions compared as numbers `X.Y.Z`, the
`+<commit>` ignored), progon replaces itself the same way from a VM serving the newest, checks that the
download reports exactly that version, prints `progon updated 0.6.8 -> 0.6.9` and executes the new client
with the same arguments, before it reads the profile or starts anything. The new client does not update
again (`PROGON_AUTO_UPDATED` marks the re-execution and is not passed on). Instead of updating it prints one
line and the run goes on with the current client:

- `PROGON_NO_AUTO_UPDATE=1`: `progon 0.6.9 is on the VMs (you have 0.6.8): progon update`;
- the pyz's directory is not writable, or no download ran and reported the version: the same line with
  `; auto-update: <dir> is not writable` or `; auto-update failed: <why per VM>`.

Nothing is asked or printed from a checkout (`bin/progon`: update it with git), when no VM answers or names
a version, or when the client is as new as the VMs' or newer. `progon check`, `status`, `wait`, `show`,
`list` and `cancel` never update: they work on the run directories that exist.

## Where state is kept

- `<home>/hosts/` — the record of each VM that did not answer (see "Unreachable VMs").
- `<home>/state/<project>/<kind>/` — the incremental state of mutation tools,
  kept between runs (see "Incremental state" in `profiles.md`).
- `<home>/runs/<run-id>/` — one directory per run, see `progon/store.py`.
  A green run keeps only `plan.json`, `state.json` (with its `state.lock`),
  `report.json` and `summary.txt`; other runs, or runs with `--keep`, also keep
  `results/` (raw reports and logs, `runner.log`) and `server/` (`calls.log`: one line per
  server call, never the grant token; `live-errors.txt`; `diagnostics.json`).
- `<home>/groups/<group-id>/group.json` — a split run (`--split N`): its parts,
  which are runs named `<group-id>-p<n>`.
