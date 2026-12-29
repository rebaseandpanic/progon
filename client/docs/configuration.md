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

Only one file is read; files are never merged. Its keys and the precedence rules
are the same whichever file it is: an environment variable always wins over the
file. A background run keeps using the file its command found.

A relative path in `PROGON_CONFIG`, `home`, `profile_path`, `env_script` and
`netrc_file` (from the file or from its environment variable, after `~` is
expanded) is made absolute against the current directory once, when the config
is loaded. A background run, like every part of a split run, works from its run
directory and gets those absolute paths, so it reads the same files.

```toml
[vm]
hosts = ["tester@vm1.example", "tester@2001:db8::10"]   # vm1, vm2 in progon's output; `progon update` tries them in order
root = "/srv/progon"                            # the progon-server root on every VM
env_script = "~/.config/progon/ssh-env.sh"      # optional: sourced once per command, for ssh/scp

[run]
owner = "my-agent-id"                     # base of the grant owner shown by progon-server
owner_env = ["MY_AGENT_SESSION"]          # optional: more session identity variables (see "The run owner")
home = "~/.cache/progon"                  # runs, kept tool state
profile_path = ["~/work/profiles"]        # where <project>.toml is searched
notify_command = ["notify-send", "progon"] # optional: run when a background run finishes
netrc_file = "~/.config/progon/netrc"     # optional: credentials sent to kinds with netrc = true
keep_days = 14                            # optional: how long a run stays in the run cache
keep_results_days = 2                     # optional raw retention, including image archives and build logs (see "Run cache")
```

`vm.hosts` are SSH destinations as ssh takes them: an IPv6 address bare, without
brackets (progon adds the brackets scp needs).

| Key | Environment | Default |
|---|---|---|
| `vm.hosts` | `PROGON_VM_HOSTS` (comma-separated) | none: required for runs |
| `vm.root` | `PROGON_VM_ROOT` | none: required for runs (an absolute path) |
| `vm.env_script` | `PROGON_ENV_SCRIPT` | none |
| `run.owner` | `PROGON_OWNER` (the owner as it is, see ["The run owner"](#the-run-owner)) | `<user>@<hostname>`; with no user name known (a uid without a passwd entry and no `USER`/`LOGNAME`) a run is refused: `cannot determine the run owner: set PROGON_OWNER or run.owner` (exit 64) |
| `run.owner_env` | — | empty: only the recognised agent CLIs give the session identity |
| `run.home` | `PROGON_HOME` | `$XDG_CACHE_HOME/progon` or `~/.cache/progon`: runs, kept tool state, unreachable VMs |
| `run.profile_path` | `PROGON_PROFILE_PATH` (`:`-separated) | empty; `./.progon/` is always searched last |
| `run.notify_command` | — | none |
| `run.netrc_file` | `PROGON_NETRC_FILE` | none: a kind with `netrc = true` is refused without it |
| `run.keep_days` | `PROGON_KEEP_DAYS` | 14: a run or group is removed from the run cache once it ended more than this many days ago ([Run cache](#run-cache)) |
| `run.keep_results_days` | `PROGON_KEEP_RESULTS_DAYS` | 2: the raw results of a run are removed once it ended more than this many days ago ([Run cache](#run-cache)) |

`vm.root` is the directory that holds `bin/progon-server.pyz` and
`dist/progon.pyz` on each VM. Every server call is
`ssh -o BatchMode=yes <host> python3 <vm.root>/bin/progon-server.pyz <command> --protocol 1 ...`.

Without `HOME` and with a uid that has no passwd entry (a bare container), the home
directory is unknown: unless `PROGON_CONFIG` and `PROGON_HOME` (or `XDG_CONFIG_HOME`
and `XDG_CACHE_HOME`) name the paths, every command that reads the config stops with
`cannot determine the home directory ...` (exit 64).

## The run owner

The owner is how progon-server tells whose a grant is: its `status` counts a
caller's own grants by it, and it is kept with the grant. It is an attribution
label, not a credential: every action on a grant still needs the grant's token.
A run works its owner out once, when it is prepared; only a command that runs
tests does.

**Sources**, the first that applies:

1. `PROGON_OWNER`, when it is not empty: the owner as it is. No session identity is
   added, and `run.owner` and the identity variables are not looked at.
2. The base followed by the session identity: `<base>/<label>=<value>[,<label>=<value>...]`.
   The base is `run.owner`, else `<user>@<hostname>`.
3. The base alone, when no identity variable is taken. This is the owner earlier
   clients gave for the same config and environment.

Loading the config comes first and does not depend on `PROGON_OWNER`: `run.owner`,
when the file has it, must be a string (an empty one counts as unset), and `run.owner_env` must be a
valid list (below), else the config does not load (exit 64). What a source not
taken escapes is only the usability check below, and the identity values are
read only when the owner is built from a base.

| Source | empty | usable | not usable |
|---|---|---|---|
| `PROGON_OWNER` | as if unset: the next source | the owner as it is; `run.owner` is not used or checked for usability, and no identity value is read | the run is refused (exit 64) |
| `run.owner` (no `PROGON_OWNER`) | the config does not load (exit 64), also when `PROGON_OWNER` is set | the base | the run is refused (exit 64) |
| `<user>@<hostname>` (neither) | no user name: `cannot determine the run owner: set PROGON_OWNER or run.owner` (exit 64) | the base | the run is refused (exit 64) |

**Usable** is the client's rule: 1 to 128 characters (code points),
no control character (C0 or DEL), valid UTF-8 (a value from the environment with
bytes that are not UTF-8 is not), and not starting with `-`. It is stricter than
progon-server, which takes some owners starting with `-` (`-`, `-1`, `-0.5`): the
client refuses them, one simple rule instead of the server's argument parser.
A command that runs tests checks the source it takes, and only that one: a
usable `PROGON_OWNER` runs with a `run.owner` that is not usable. The refusal names
the source (`PROGON_OWNER`, `run.owner in <file>`, `<user>@<hostname>`) and the
rule, never the value, and comes before any VM is asked, the version check of
the auto-update included. Commands that send no
owner (`status`, `list`, `wait`, `show`, `cancel`, `check`, `update`) load such a
config and work as before.

**Session identity.** Every variable set, in this order, gives a `label=value`
pair:

| Agent CLI | Variable | Label | Checked |
|---|---|---|---|
| Claude Code | `CLAUDE_CODE_SESSION_ID` | `claude` | in an interactive session: one value for every command; that two sessions differ is taken from its documentation, not checked; resume not checked |
| Codex CLI | `CODEX_THREAD_ID` | `codex` | in `codex exec`: one value for every command of a session, different in two sessions; interactive mode and resume not checked |
| Grok Build | `GROK_SESSION_ID` | `grok` | in `grok -p`: one value for every command of a session, different in two sessions; interactive mode and resume not checked |
| Kimi Code | `KIMI_CODE_SESSION_ID` | `kimi` | in `kimi -p`: one value for every command of a session, different in two sessions; interactive mode and resume not checked |

then each name in `run.owner_env`, in its order, labelled with its own name.
A name given twice, or the variable of a recognised CLI, counts once, at its first
place. All of them count, not only the first: an agent started from another
agent's shell inherits the parent's variable and adds its own, so two such
children still differ. Per-command variables (`CODEX_TOOL_CALL_ID`) and session
tokens are not identities.

A value is taken only when it is 1 to 64 characters of `[A-Za-z0-9_.:-]`. An
empty variable is ignored; a variable with any other value is left out of the
owner, and the run goes on with the others. The run command says so on stderr,
one line per such variable with its name and the reason, never its value:
`progon: MY_SESSION_ID is left out of the run owner: its value has a character outside [A-Za-z0-9_.:-]`.
That line comes once per command, as soon as the owner is worked out and before any
VM is asked: not again from the parts of a split run, from a background run's own
progon, or from the client an auto-update executes again (below). Commands that
send no owner, a run with a non-empty `PROGON_OWNER`, and a run whose owner is
refused read no identity and print no such line. A value left out does not by
itself stop the command: the command goes on, and a later failure of its own is
a separate one. With `ssh` missing, for example, the run prints the line about
`MY_SESSION_ID` and then stops with `ssh not on PATH; progon needs ssh and scp`
(exit 64).

The identity variables are read from the environment of the progon process (the
agent's shell), not from the environment `vm.env_script` makes for `ssh`: a
variable set only in that script gives no identity.

When `<base>/<pairs>` is longer than 128 characters, the pairs give way to a
fingerprint: `<base>/id-<32 hex>`, the first 32 hex digits (lower case) of the
SHA-256 of the UTF-8 of the whole `<base>/<pairs>`; a base too long for that is
cut at its end so that the owner is 128 characters. Two different sets of pairs,
or two different bases, give different owners (in the fingerprint form, unless
the 128-bit fingerprints collide). The owner is the string: two sources that give
the same string, for example `run.owner = "team/codex=x"` and the base `team`
with `CODEX_THREAD_ID=x`, are the same owner.

**The owner's base** is the owner without its session identity: `PROGON_OWNER` as it
is, else `run.owner`, else `<user>@<hostname>` (an empty `run.owner` counts as unset).
It is "you" of `progon stats`: the grants of every session of the base are yours. A run
prepared by this client keeps it in its `run.json`, and after the summary sends it to the
grant's VM with the run's verdict, counters and the seconds it waited for quota, when the
VM takes it (`report`, server/docs/protocol.md §3). Sending it never changes the output,
the exit code or the moment of the summary, holds the process at most 10 s after the
summary (the call gets at most 9.5 s from its last line, the rest is left for the process to end), and a failure is written only to the run's `server/calls.log`.

**`run.owner_env`** lists more variables with a session id: an agent CLI progon
does not recognise, or a site's own session id. It is a list of environment
variable names (`[A-Za-z_][A-Za-z0-9_]*`), possibly empty, and no name may be a
label of the table above (`claude`, `codex`, `grok`, `kimi`; compared exactly) or
start with `PROGON_` (progon's own variables; `progon_x` is a name like any other);
anything else is a configuration error naming the file and `run.owner_env`, from
every command that loads the config. The values go wherever the owner goes
(below): **never name a variable that holds a credential**; progon does not judge
names by their meaning. An earlier client refuses a config with `run.owner_env`
as an unknown key in every command that loads the config, its auto-update
included (`help` and `version` load none): update the client before adding the
key, and remove the key before going back to an earlier client.

An agent progon does not recognise gets an owner of its own from `PROGON_OWNER`
set in the environment of its session, or from a variable of its own named in
`run.owner_env`.

**Telling who holds a grant.** The owner is what names the holder of a grant on
a VM, next to the repository the run's sources come from, which the grant names
on its own (server/docs/protocol.md §3 `acquire`): both are in the grant's record
under the server's root, which the VM's operator reads for a live grant, and in
the run history, from which `progon stats --full` prints a line per ended grant
with its owner and repository. `status` on the VM names the owner, project,
repository, kind of run and requested resources of every live grant of its root
(`grants`, from a server that names `pool_status` in `features`), to anyone who
can run it there, for as long as the grant lives.
The default base `<user>@<hostname>` names the machine only where the host name
means something: inside a container it is often a generated id that maps to no
one. To name the agent and the machine, give them to the owner:

- the machine, or the team, as the base: `run.owner = "build-host-3"`, written
  into each machine's config;
- the agent as a pair: the launcher that starts agents exports a variable with
  the agent's name in each agent's environment, and `run.owner_env` names it.

```toml
[run]
owner = "build-host-3"
owner_env = ["AGENT_NAME", "MACHINE_NAME"]
```

With `AGENT_NAME=reviewer-2` and `MACHINE_NAME=rack-a` the owner is
`build-host-3/AGENT_NAME=reviewer-2,MACHINE_NAME=rack-a` (a recognised agent
CLI's pair comes first). Each value must be 1 to 64 characters of
`[A-Za-z0-9_.:-]`, and the whole owner should stay within 128 characters: past
that the pairs become a fingerprint (`<base>/id-<32 hex>`) that names no agent.
The names in `owner_env` are labels anyone who sees the owner reads, and their
values go wherever the owner goes (below): a name and a machine, never a
credential.

**Where the owner goes.** In the readable form the owner carries the identity
values; in the fingerprint form only the base and the fingerprint. They are
session ids, not credentials:

| Place | For how long |
|---|---|
| every VM of `vm.hosts` asked `status --owner` while a run chooses its VM (not one skipped for backoff) | the call |
| the answer of `status` on the VM, to anyone who can run it there (`grants`, a server that names `pool_status`) | while the grant lives: until its release, or its expiry once a gc pass has ended it |
| the answer of `status` on the VM, to anyone who can run it there (`waiting`: a wait announcement, from a client that announces its wait for quota to a server that names `wait_announce`) | until the announcement expires (at most 300 s after its last write) or is withdrawn: by the client at the end of its wait, or by the `acquire` that returns its grant |
| the announcement file `state/waits/<sha256>.json` on the VM | until it is withdrawn, or past its expiry until the next gc pass that succeeds (longer on an idle root: a pass runs on an `acquire`, on a `status` that finds a grant past its deadline or the root at its limit of 1024 announcement files, or by hand); that pass also lifts the limit, which refuses new announcements while it holds |
| the local ssh command line and the one-shot command on the VM (`/proc` on the VM); the Engine API request on the Docker socket that creates the run's container; the arguments of the Docker CLI process that creates the grant's network and the BuildKit container and volume, and that filters images in the cleanup (`/proc` on the VM) | the call |
| the grant record on the VM | until the release or the expiry and the server's `retention_days` after it, then until gc removes it; gc keeps the record while the Docker inventory and the cleanup of the grant's objects have not succeeded (`cleanup_pending`, objects left) |
| the image preparation job record on the VM | until the preparation's upkeep removes it, after the grant record is gone |
| the `.owner` marker of the grant's workdir | until the grant is cleaned up; the run's code sees it too when the server and the runner have the same UID |
| the Docker label `progon.owner` | on containers, networks and volumes, until the grant is cleaned up; on an image, as long as the image lives: the cleanup removes the grant's tags and its untagged images without force, so an image another tag or digest holds, or one whose removal the daemon refuses, keeps the label after the cleanup; with the broker enabled the run's code sees the label in the broker's answers on its grant's objects that carry their labels (list, inspect, the answer that creates a volume) and in the Docker events on those objects |
| the local `run.json` | until the cleanup of a green run without `--keep` removes it (the run directory with its summary stays); after a failure or with `--keep`, until the run cache's retention removes the run's raw results (`run.keep_results_days`, ["Run cache"](#run-cache)) |
| the local debt record | until the grant is released, or the VM confirms it is already released, expired or unknown; it may outlive the grant's expiry until the VM confirms its end |
| the local state of the run (`state.json`, shown by `progon status --json`) | until the run cache's retention removes the run directory (`run.keep_days`); the run directory is made with mode `0700` and `state.json` is written through a private temporary file, so whoever can enter the run directory reads it (its owner and root) |

The identity values reach neither the run container's environment nor the
diagnostics.

**Where to see a run's owner.** `progon status <run> --json` (a part's id too)
has `owner`, the owner the run was prepared with, also after the cleanup of a
green run and for a part cancelled before it reached a VM; it is `null` for a run
an earlier client prepared. `progon status <group> --json` (and `last` when it
names the group) has it in each part's row. The text of `progon status`, `show`
and `show --json`, and `list` do not show it.

`PROGON_TRACEBACK=1` is for reporting a bug in progon: an unexpected error, which
progon otherwise prints as one line `progon: internal error: <type>: <message>` with
exit 2, is preceded by its full Python traceback on stderr.

## How a run takes a VM

A run asks `status` on every host at once. A VM whose `status` shows it cannot
fit the budget now, or that its operator drained for maintenance
(progon-server `drain`, shown as `draining`), is not asked to `acquire`; the
others are asked in order of room (memory, then CPU), moving on to the next on
`insufficient_capacity` or `draining`. The request key is the run id: a repeated
`acquire` with the same request on the same VM gets the same live grant with a
fresh token (the earlier token stops working), a changed request is refused with
`idempotency_conflict`, and a grant that has already ended is not given again.

With a quota wait (`quota_wait_seconds`, `--quota-wait`; 0 for a single run
unless set, 900 s per part of `--split` or `--group`) progon asks again every 10 seconds until a VM
grants or the wait ends; the progress line says what each VM lacks and names a VM whose acquire did not answer by
its label and configured host. It waits
while some VM refused for capacity or is drained, or did not answer because of
the network: a connection reset or refused, timed out, a host that is down (as
sshd's `MaxStartups` resets connections when many start at once). Such a VM is
asked again in the next round, or probed once its backoff (above) ends; an
acquire it did not answer is asked again on it with the same request key in
every round, whatever room or drain its status shows (a grant that acquire
made takes that room, and the key gives it back before the VM looks at either).
Only when the wait ends is the run refused, `no_server_reachable` ("no VM
answered within the quota wait"), also when it was the acquire the network cut
off to the end; no round and no acquire begins after the wait's end (a call
already going finishes, a status's limit is what is left of the wait). Without
a quota wait it is refused at once, as before. A failure that is not of the
network (authentication, a host key, a reply progon cannot read) ends the wait
at once when it is all there is; when another VM keeps the wait going, that VM
is not asked again. The wait ends at once, with "waiting cannot
help", when at least one VM refused for capacity, every VM that did can never
grant the budget (progon-server's refusal kind `exceeds_static_cap`, above the
VM's capacity, its total minus reserves, or `measurement_boundary`, equal to it),
no VM is drained, and every VM answered `status` and `acquire` (a skipped or
silent VM may have the capacity the others lack). A drained VM keeps the wait
going like a busy one. The progress line, `server/calls.log` and the quota stage
of a refused run name it as `vm1: draining (<reason>)`.

While it waits, progon announces the wait, so `status` on a VM shows who waits
for what (`waiting`, progon-server protocol §3): from the second round on, the
same `status` of each round carries the run's owner, project, kind, the hash
of its request key, its budget, the whole seconds it has waited since the
search began and the announcement's TTL (enough for the longest round and the
next `status`, at most 300 s). It goes only to a VM whose last `status` in
this search named `wait_announce`; a VM that did not answer, failed or no
longer names it gets none until it does again. A VM that refuses the
announcement (`invalid_arguments`) is asked the same `status` without it at
once in that round, unless the wait has ended, and is not announced to again;
only that second call counts for the VM's choice and its backoff, and only it
is in the run's call log. When the wait ends (a grant, its end, a refusal, an
interrupt) progon withdraws the announcement in parallel from the VMs that
took it and still name `wait_announce`, each call bounded by 10 s and kept out
of the backoff memory and the run's call log; the run does not wait for it,
and its summary waits at most 10 s more, which the run's duration does not
count. An announcement not withdrawn (a VM that did not answer, a client that
died) expires by its TTL. None of it changes the VM chosen, the seconds
waited, the outcome, the summary (the call log it quotes included), the
duration or the exit code. A client before this version announces nothing.

Then `image` (unless `prepare_image = false`), `upload`, `secret` (with
`netrc = true`), `start`, a loop of short `wait` and `live` calls, `results`,
`diagnostics`, and `release`, which runs whatever happened before it.

Timing:

- progon stops the runner `timeout_seconds` after it started, and on
  `progon cancel`; the quota wait, the image, the upload and the results come on
  top of it.
- Each server call has its own local limit (for example 120 s for `acquire`,
  1800 s for `image`, 600 s for `release`), which only ends a hung connection.
- A `release` without a reply is tried once more. One the server refuses for now
  (exit 10, e.g. an image preparation of the grant not finished) is asked again
  every 10 seconds with the run's own credential while 5 minutes have not passed
  since the first attempt; any other refusal, or one still there then, makes the
  run an infrastructure failure (stage `release`).
- A grant whose progon was killed is expired by the VM's gc at its lease, the
  next time a command there runs gc.

`netrc_file` is a netrc (at most 64 KiB) with the credentials the tests need for
downloads: private Go modules, a private pip index or npm registry. It is site data
like the VM addresses, so it belongs here and never in a profile, nor anywhere
inside a source tree of the profile: a run that would upload the file with the
sources (the snapshot under any name, a hard link included; `--since`; the
`--baseline-without` patch; the history of `git_history = true`) is refused with a
configuration error (exit 64), and `progon check` refuses a snapshot that would take it. progon sends it only to runs whose kind has
`netrc = true` (see ["Credentials for downloads"](profiles.md#credentials-for-downloads)),
with progon-server's `secret` call before the runner starts; that content is never
logged or copied into the run directory.

The env script is for SSH agent sockets and similar session settings. It is
sourced by sh with its output discarded, once per progon command; the resulting
environment is used for every ssh and scp call of that command. progon never
prints the environment.

`notify_command` runs after a background run ends, with `PROGON_RUN_ID`,
`PROGON_EXIT` and `PROGON_SUMMARY` (path of the summary file) in its environment.
For a group (`--group` or `--split N|auto`) it runs once, when every part has ended, with
the group id in `PROGON_RUN_ID`, the group's exit code and its combined summary;
the parts always run in the background, so this holds also when the command waits
in the foreground. The last finisher allows an unstarted part's launch grace period
to expire before treating it as abandoned. If the disk is full while saving the
group summary or claiming the notification, the finisher retries once.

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
  (auto-update). The run's skip diagnostic shows its VM label and configured host. Once its delay has passed, it is
  probed with a 20 s limit, in
  parallel with the others. A VM with measured room can grant the run while a probe
  is pending. A candidate that needs estimated disk room waits for the probes
  so a VM with enough measured room can go first. In later quota rounds the remaining
  wait limits each probe. A timeout at that shortened limit leaves the host's backoff unchanged.
  If the deadline prevents asking a provisional candidate for a
  grant, the refusal includes its estimated shortage. When every host is backed off, all of them are
  probed with that limit instead of the run failing at once.
- Any answer of the VM to `hello`, `status` or `acquire`, also a refusal, clears
  its record when the host's local lock is free. If another process holds that
  lock, the call returns its result that time and later calls can update the record.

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
expires it (progon-server `activation_seconds`, counted from when the VM made the
grant). The summary says it in one line, e.g.
`vm1 did not answer acquire; ran on vm2 (the grant it made on vm1 is released)` or
`vm1 did not answer acquire; ran on vm2 (vm1 still did not answer; a possible grant
there expires by 10:40 UTC)`; that time is an estimate: when the first acquire was
sent plus the default activation of 15 minutes. The end of the run waits at most
30 s per silent VM for that reclaim, and says `a possible grant on vm1 is released
or expires by 10:40 UTC` when it has not finished; a reclaim still under way keeps
the progon process alive until it ends, so a release it began is not cut off. When
no other VM grants the run, it fails with the acquire's error as before, and the
summary names the possible grant and when it expires.

## Updating progon

How progon updates depends on how it runs; `progon version` names it:
`(protocol 1, pyz <file>)`, `(protocol 1, package <dir>, uv tool)` (the tool that
installed it: `uv tool`, `pipx`, `pip` or `uv`), `(protocol 1, checkout <work tree>)`,
or `(protocol 1, sources <dir>)` for a copy of the sources outside git.

`progon update`:

- a pyz: replaced by `<vm.root>/dist/progon.pyz` of the first VM in `vm.hosts`
  whose copy runs: downloaded next to it, checked with `version`, renamed over it,
  its mode kept. The directory of the pyz (of the real file, when `progon` is a
  symlink) must be writable. A progon already running from the pyz (`progon wait`,
  a background run) goes on with the build it started with: a pyz reads its archive
  once, at its start, and runs from that copy; a background run gets the copy of the
  command that started it;
- a package: progon never replaces its files; it runs the upgrade of the tool that
  installed it (`uv tool upgrade progon`, `pipx upgrade progon`,
  `<python> -m pip install --upgrade progon`, with `--user` for a package in the user site,
  `uv pip install --python <python> --upgrade progon`) and prints one line with the command and
  `progon <old> -> <new>`, or `progon <version> is already the newest release <command> finds`. A failed upgrade is
  exit 2 with the last line of its output; a tool progon has no command for is
  refused (exit 64) with its name;
- a checkout is refused (exit 64): update it with `git -C <work tree> pull`;
  a copy of the sources is refused with how to install progon.

A command that starts a new run (`progon <project> <kind>`, also with `--split` or
`--background`) asks every VM `hello` at once once its arguments, profile, targets
and configuration are checked (a run they refuse contacts no VM), and before it
prepares the snapshot. `hello` names the version of the client the VM serves, also
when it refuses this client's protocol with `client_outdated`. A newer one (versions
compared as numbers `X.Y.Z`, the `+<commit>` ignored):

- a pyz replaces itself the same way from a VM serving the newest, checks that the
  download reports exactly that version, prints `progon updated 0.6.8 -> 0.6.9` and
  executes the new client with the same arguments. The new client does not update
  again (`PROGON_AUTO_UPDATED` marks the re-execution and is not passed on), and it
  does not repeat a line about an identity variable left out of the owner: the
  names the first client said come in `PROGON_OWNER_WARNED` (names only, never
  values; not passed on to a background run or the notify command). Instead
  of updating it prints one line and the run goes on with the current client:
  - `PROGON_NO_AUTO_UPDATE=1`: `progon 0.6.9 is on the VMs (you have 0.6.8): progon update`;
  - the pyz's directory is not writable, or no download ran and reported the version:
    the same line with `; auto-update: <dir> is not writable` or
    `; auto-update failed: <why per VM>`;
- a package prints `progon 0.6.9 is available: uv tool upgrade progon` (its tool's
  command) and the run goes on; when a VM refuses its protocol (`client_outdated`),
  the run stops before anything starts, exit 64, whatever version the VM names:
  `configuration error: stage=config reason=vm1 refuses progon 0.6.8 (protocol 1; it speaks
  protocol 2, serves progon 0.7.0); upgrade: uv tool upgrade progon` (`, serves ...` only when
  the VM names its client), or, for a VM whose protocol is older than the client's,
  `vm1 speaks protocol 0, older than progon 0.6.8 (protocol 1): that VM needs a newer progon-server`.
  A refusal that only a run meets (a VM `hello` did not ask) ends it as a configuration
  error too (exit 64, stage `config`), with the same line (a pyz: `update with: progon update`;
  a checkout: its git command).

`hello` is still asked with `PROGON_NO_AUTO_UPDATE=1`. Nothing is asked or printed
from a checkout or a copy of the sources, when no VM answers or names a version, or
when the client is as new as the VMs' or newer. `progon check` (it reads only the
profile and the local sources), `status`, `wait`, `show`, `list` and `cancel` never
update.

## The source store

A VM whose operator enables the source store (server/docs/install.md) names it in its
answer to `acquire`. A run there sends its sources in at most two calls instead of the
whole archive: `source-ask` with a manifest of the snapshot (each file's path, type, size,
owner execute bit and sha256), then `source-put` with only the contents the store
does not hold; the VM builds the run's tree from the store, the same tree `upload`
would make. A VM that also names `source_publish` takes `source-ask --publish` with
the runner script after the manifest (it names the run, so no store holds it yet):
when its store holds every other content, that one call builds and publishes the
tree and no `source-put` follows. The manifest is made from the finished snapshot
before the first call, and only for the store's way; the archive is packed only when
it goes up with `upload`, so a run the store serves never packs it. After a manifest
was made, the archive is checked against it as it is packed: a snapshot that changed
since (a file changed, added or removed under the run's `src/`) fails the run's
snapshot stage instead of sending other sources than the run's.

`PROGON_NO_SOURCE_STORE=1` (only the value `1`) sends the archive with `upload`, as
to a VM without the store; nothing else changes, and the VM still fills its store
from that archive.

The archive goes up with `upload` on the same grant, and the run goes on as it would
have, when the store's way fails in a way `upload` survives: no answer or one the
client cannot read, the store refused or unusable, a content still missing after one
more `source-ask` and `source-put`, or too little time left before the grant's
activation deadline for the next call
and the start of `upload` (the client counts that deadline from the sending of its
calls, not from their answers). When a `source-put` or publishing `source-ask` has no usable
reply, the client checks the same manifest with a plain `source-ask` and uses the tree
if it is already published. If the check itself has no usable reply, the client repeats
it once within the same time limits. What
`upload` would not survive either (the grant expired, released or started, the
snapshot refused or over the grant's disk budget, an outdated client, an interrupt)
ends the run as `upload` would. The calls of the store's way take at most 780 s from
the sending of the first (on a monotonic clock, whatever the wall clock does): a call
begins only while the time since then and its own
timeout (`source-ask` 60 s, `source-put` and a publishing `source-ask` 300 s) stay
within it.

The run's `state.json` records the way as `upload`: `{"via": "source_store",
"manifest_files", "sent_files", "sent_bytes"}` (the snapshot's files, and the
contents the operation that published the tree received, by its publishing
`source-ask` and its `source-put` together, and their uncompressed bytes; an offered
content the store held already, and what a failed attempt before it sent, are not
counted), or `{"via": "archive", "reason"}` with
`reason` `no_feature`, `client_off`, the VM's own (`miss`, `manifest`, `ledger`,
`line`, `promised`) or `fallback` with its `code` (the failure: an error code of the
VM, `ssh_failed`, `call_timeout`, `bad_reply`, `client_changed`, `client_io`,
`activation_deadline`). When a `source-put` or a publishing `source-ask` and its check
got no answer and `upload` then failed, the VM's diagnostics of the grant names how
its tree was published,
`{"via": "source_store"}` or `"archive"`, else `{"via": "unknown"}`. `progon show <run>`
(a part's id too) ends with it as one line, `upload: ...`, and its `--json` has it as
the key `upload`; `progon status <run> --json` leaves it out.

## Where state is kept

- `<home>/hosts/` — the record of each VM that did not answer (see "Unreachable VMs").
- `<home>/grants/` — release debts: `<grant_id>.json` (mode 0600, the grant's id, token, VM and expiry
  estimate) and its `<grant_id>.lock`, written right after a grant is acquired and held by the run while the
  grant is its own; removed when its release succeeds. A grant whose release failed (the VM did not answer) or
  whose client died keeps its debt: the next `progon <project> <kind>`, `status`, `list` or `wait` on this
  machine sends the grant's release with its token (a release finishes a cleanup the VM left pending too) and
  drops the debt when the VM answers, released or no longer there; one stderr line per debt says what it did. A
  debt whose VM does not answer is kept, whatever the time, until it does. A sweep starts no release past about
  a minute (none with less than 15 s left, none longer than what is left); what is left waits for the next command,
  the debts tried longest ago first (the minute counts from the sweep's start: reading `vm.env_script` comes
  before it). A cancel stops it, the release on its way too, and a run cancelled during its sweep asks for no grant.
  A client that dies between the acquire's answer and the first write of the debt leaves none: that grant expires
  at its activation deadline on the VM.
- `<home>/state/<project>/<kind>/` — the incremental state of mutation tools,
  kept between `--full --baseline` runs (see ["Incremental state"](profiles.md#incremental-state));
  a part of a split run keeps its own under `parts/<key>/`, keyed by its selection.
- `<home>/runs/<run-id>/` — one directory per run, see `progon/store.py`.
  A green run keeps only `plan.json`, `state.json` (with its `state.lock`),
  `report.json` and `summary.txt`, plus `progress.log` for a background run or a
  group part, and for a kind with `image_build` `images/` (the archived folders) and `image/<folder>.log`
  (each folder's build log) until raw cleanup; other runs, or runs with `--keep`, also keep
  `results/` (raw reports and logs, `runner.log`) and `server/` (`calls.log`: one line per
  server call, never the grant token; `live-errors.txt`; `diagnostics.json`) until the
  run cache removes them (`run.keep_results_days`, see [Run cache](#run-cache)).
- `<home>/groups/<group-id>/` — `group.json` with its parts, which are runs named `<group-id>-p<n>`.
  A split stores shared image archives here in `images/`; an independent part holds its own archives in
  its run directory. With `notify_command`, a group also stores the combined `summary.txt` and `notified` marker.
- `<home>/clean.stamp`, `<home>/clean.lock` — when the run cache's last automatic pass went through
  everything, and the lock that keeps two passes apart ("Run cache").
- `<home>/evidence/<project>/<kind>.json` — what the history marks of accepted mutants read of the runs
  and groups the run cache removed ("Run cache").
- `<home>/trash/` — a run or group the run cache removes is moved here whole first, then deleted, so a command
  reading the cache never sees one half gone; what a cleanup cut off leaves here the next one deletes.

## Run cache

`<home>/runs/` and `<home>/groups/` are shared by every progon of the user on the machine (several agents
in one container, for example), and progon removes what is old there itself, in two tiers:

- the raw results of a run — `results/`, `server/`, `run.json`, a `src/` a run left behind, `images/` and
  the build logs in `image/` — once it ended more than `run.keep_results_days` ago (default 2). For a
  group, this tier removes its parts' raw files and any shared `images/` directory after the group ends.
  What stays is what `progon show`, `show --new`,
  `accept` and the time estimate read: `plan.json`, `state.json`, `report.json`, `summary.txt`,
  `progress.log`, `snapshot-files.json`; the project's files the profile names (`results/<adapter>/files`)
  stay too, including files copied before an interrupted collection could finish its report. `show` marks
  a removed log or attachment with `(not on disk)`, including build logs shown by `show --build-log`;
- the whole directory of a run, or of a group with all its parts, once it ended more than
  `run.keep_days` ago (default 14). The 5 newest ended runs or groups of each project and kind stay whatever
  their age. A group of independent parts is kept if it is among the five newest for any part's project and kind.
  Parts with nothing to mutate do not count toward those five.
  The cache keeps the previous comparable split group for
  `show --new` and the most recent split group for the next
  split run even if they fall outside those five. Older groups kept for comparison retain their summaries and metadata.
  Their raw results, project files and image directories go when the groups would otherwise expire. The cache also
  keeps up to five comparable timings per project, kind and weight basis in `estimates.json` for `--split auto`
  after their run directories go. Split planning ignores an invalid timing archive and uses any comparable samples
  still in the cache. Cleanup rebuilds the archive from the samples it retires.
  If the archive cannot be read or written because of an I/O error, a run with a sample stays, except for its raw
  results, so the next pass can retry.

A group and its parts are one: it ended when its last part did. An interrupted group retirement resumes from the
trash, and its remaining parts do not count as standalone runs. Before a run or group is removed whole,
what the history marks of accepted mutants (`killed <run>`, `history unverifiable`: [model.md](model.md)) read of
it is kept in `<home>/evidence/<project>/<kind>.json`, so a mark stays when its run goes; one whose evidence
cannot be kept (that file cannot be read: it is never written over) stays too, but for its raw results. That file keeps
only the latest run of each fingerprint and file it saw, so it does not grow with runs that measure the same again. Nothing is removed while it may still be
going: a run whose supervisor is alive, or whose pid runs a process progon cannot tell apart from it, and a
group with such a part. A run directory still being made counts from its own last change.

**When.** `progon <project> <kind>` makes a pass before it prepares the run, at most once an hour
(`<home>/clean.stamp`); a pass another progon is making is not waited for (`<home>/clean.lock`). A pass
spends at most about 10 s across inventory and deletion. It reclaims independently expired raw results before
trying standalone retirements. Among those, it tries runs that still hold raw results first. If their timing or
evidence cannot be kept and time remains, it reclaims their raw results before trying the next retirement.
When old groups are due, it processes standalone retirements before reading the reports that determine which
groups to keep for comparison.
An interrupted deletion resumes on the next pass,
and only a complete pass advances the hourly timestamp. When it removed something it says
so on stderr: `progon: run cache: removed 3 runs, 1 group and the raw results of 56 runs: 5.6 GiB
(keep_days, keep_results_days: progon help configuration)`, with `; 2 could not be removed` when a run or
group it is due to remove stays (its permissions, for example: the next pass tries again); a pass that fails
(`<home>` cannot be written, for example) is one line `progon: run cache: the cleanup failed: <reason>` and the
run goes on.
`status`, `wait`, `show`, `list` and `cancel` never remove anything.

**`progon clean [--dry-run] [--days N]`** makes the pass at once, with no time limit, waiting for one
another progon is making. `--dry-run` counts without creating cache files and checks whether the evidence
and timing archive destinations can be written. Free space and other conditions at write time can still
change the result. `--days N` keeps runs `N` days this time (`1` or more: a run
still being prepared is never removed) and their raw results at most `N`; the 5 newest of each project and kind
stay. One line: `removed <what>: <size>`,
`would remove <what>: <size>`, or `nothing to remove: runs stay 14 days, their raw results 2, and the 5
newest of each project and kind stay`.

**Free space.** Before a grant is requested, progon checks the free space of the filesystem `<home>/runs` is on,
where the snapshot, both archives (the upload and the results) and the results are. A single run is checked once
its snapshot is made (sources, history bundle, kept state, runner script), before its plan is written; a group
once, after every part's snapshot is made, before the group is written and any part starts. The snapshot is already
on the disk; from then on the run needs, estimated, the larger of the archive its snapshot is sent in (about the
snapshot's size measured on disk; a group's parts together) and twice its results (their archive, then unpacked;
a group's parts each), and 64 MiB to spare. For each part the results estimate uses its own project and kind.
The results are what the last finished run of the same project and kind
recorded (`results_disk_bytes` in its `state.json`, written only when its results arrived whole); 256 MiB when there
is no such run or it recorded none. With less, progon makes a pass at once (whatever the hour, within about 30 s,
the wait for another pass included; what is left goes in the next pass), then checks again; still too little ends
the command with exit 2 and removes the snapshot (for a group, all its parts and the group are removed):
`infrastructure failure: stage=snapshot reason=estimated: only 263 MiB free on the disk of <home>/runs; the run
needs 264 MiB: the larger of 10 MiB for the archive of its snapshot and 200 MiB for its results twice (archive and
unpacked; 100 MiB, as the last run of demo unit recorded (<run>)), and 64 MiB to spare; largest in the cache: <run>
(1.2 GiB), <group> (800 MiB), <run> (300 MiB); free space, or remove older runs with progon clean --days N (keeps
runs younger than N days, not their raw results)`. `progon clean --days N` removes the runs that ended more than N
days ago; the raw results of younger ones still go after `run.keep_results_days`.

The estimate can fall short. A disk that fills later neither ends the run on the VM nor loses what it measured:

- While the run goes on, the client's own records of it (its progress lines, the live state `progon status` shows,
  its live errors) are dropped while the disk is full; the run goes on, and the report has the warning `the
  client's disk was full during the run: N of its progress lines and live records were not written (the run went
  on)`.
- Results whose archive or unpacking finds the disk full stay on the VM: the client keeps the grant, looks at the
  free space every 30 s and fetches them again once it has grown by a MiB and at least every 5 minutes.
  The last retry reserves up to 2 minutes to transfer the results, or half of the time remaining at the first
  disk failure if the lease is shorter. A fetch after a wait stops at a cancel or the lease's end (the run's
  `timeout_seconds` and the VM's lease grace from its start, less a minute). If the retry fails for another
  reason, its stage gives the terminal cause and the report warns about the earlier wait.
  Meanwhile the
  progress and `progon status` say `waiting for room on the client's disk (<free> free on <run directory>; they need
  more than <size>), fetched again as it grows, until HH:MM UTC; progon cancel <run> gives them up`; on a disk
  that has no room even for a new live state, the line is written over the old one in place (without its previews of
  failures and survivors when it would not fit otherwise). Collected after the
  wait, the run ends as its tests say, with the warning `the client's disk was full when the results came: they
  stayed on the VM and were collected after <time>`.
- Results still without room at the lease's end or a cancel fail the run's `collection` stage with `results: no
  space left on the disk of <run directory> (<free> free): free space, or remove older runs with progon clean
  --days N (...)`, or are a warning beside a timeout, a cancel or an earlier failure that ended the run.

A full disk anywhere else in the run is `during the run: ...` or `while finishing the run: ...` of the same form,
and one met by a command outside a run is `progon: no space left on the disk of <path> ...` on stderr with exit 2.
A path longer than 100 characters is shown by its end.

After releasing the grant and assembling the report, progon removes its local
source snapshot. It retries local writes of the report, summary and finished state for up to a
minute if the disk is full. A cancel during this retry leaves the completed
result intact and lets the retry finish. If the writes still fail, the supervisor exits 2 with the disk diagnosis on stderr
when it is writable. The run stays unfinished and any collected raw results stay in its run directory.
