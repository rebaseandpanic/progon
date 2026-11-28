# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The client and the server are versioned separately; each has its own section and its own tags (`client-vX.Y.Z`, `server-vX.Y.Z`). How versions are chosen and releases are made: [RELEASING.md](RELEASING.md).

The id at the end of an entry, such as `(progon-24)`, is the task in [Skein](https://skein.net) ([GitHub](https://github.com/tryskein/skein)), the open-source task tracker for agents and people that progon is developed with.

## Client

### 0.6.26 - 2026-11-28

- Fixed: a runner that did not finish its script (killed in a stage it had begun, or between two stages, so without the end mark in `progon/phase.txt`) is an infrastructure failure (exit 2) naming the stage and the container exit, instead of a verdict from partial output (a shell run was green). (progon-25)
- Fixed: an OOM-killed container of the request (the runner, a fixture, one the tests started), also one only a read during the run saw, and a mutation run whose tool exited non-zero with mutants it never ran (mutmut killed mid-queue), are infrastructure failures (exit 2) with the cause, and keep their raw results, instead of green with mutants "not measured"; a failed initial test run stays a test failure (exit 1). A run with the broker whose diagnostics could not be read after the release is not green either. The server's `oom_killed_total` counts also containers whose records were dropped; from a server without it, dropped records only add a summary warning. (progon-32)
- Fixed: without `run.owner`/`PROGON_OWNER` and with no user name known (a container uid without a passwd entry), a run is refused with `cannot determine the run owner: set PROGON_OWNER or run.owner` (exit 64) instead of a traceback; other commands no longer need the owner. Without `HOME` either, a command that needs the default paths stops with `cannot determine the home directory ...` (exit 64). (progon-36)
- Fixed: an unexpected error in progon is one line and exit 2 (exit 1 is only a negative verdict of the run); `PROGON_TRACEBACK=1` prints the traceback. `progon list --limit` takes only a positive integer and `--cpu` only a finite number of at least 0.001 (exit 64 otherwise). (progon-36)
- Fixed: a run that would upload the configured `run.netrc_file` with the sources is refused with a configuration error (exit 64): as a snapshot file under any name (a hard link included), a kept state file, a changed file of `--since` or its base version in the patch (file names reach git as literal paths, never as pathspec patterns), the `--baseline-without` patch, or in the history of `git_history = true`. (progon-37)

### 0.6.25 - 2026-11-28

- The client is published on PyPI: `uv tool install progon` or `pipx install progon`. A package installation does not update itself from the VMs; upgrade it with the same tool (`uv tool upgrade progon`). (progon-42)

### 0.6.24 - 2026-11-28

Initial public release. Tag `client-v0.6.24`; speaks protocol 1.

- `progon <project> <kind>` runs a project's tests on shared test VMs from a declarative profile (`.progon/<project>.toml`) and prints a short summary; the exit code is the verdict. (progon-22)
- Adapters for Go, .NET, Python and JS/TS tests, a shell adapter (exit code, TAP or JUnit XML), and mutation through gomutants, Stryker.NET, StrykerJS and mutmut, with `--since` and `--split`. (progon-22)
- Live status, details on request (`progon show`), `progon check` before any VM is used, and self-update from the VMs. (progon-22)

## Server

### 0.5.7 - 2026-11-28

- Security: a bind below the workdir is sent to the daemon as a subpath of a hidden bind-type volume of `repo/` or `results/`, which the daemon resolves inside that directory at every start; with the broker the run container now has `repo/` and `results/` as mount points of their own, so the run cannot replace them (`rename(2)` and `link(2)` between them fail with EXDEV: `ln` fails, `mv` copies), the broker refuses such binds without them (`binds_unavailable`), and an `upload` is refused once the run container exists, even after an interrupted start, instead of replacing the mounted sources; an upload is unpacked under `state/uploads/<gid>/`, never inside the workdir a run container mounts. A run could replace a directory with a symlink after `docker create` and have the next start mount a host path, up to `/`. The image's files are not copied into a bound directory (`NoCopy`). A bind below `repo/` or `results/` needs Docker Engine 26.0 or newer; an older daemon refuses it with `docker_engine_too_old`. (progon-24)
- Fixed: a container's `--cap-drop` is applied: it gets the base set (`CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID`, `SETUID`) minus what it drops (`--cap-drop ALL`: none), plus `SYS_PTRACE`, and for a root container `SYS_CHROOT`, when asked. `HostConfig.CapAdd` holds only what was asked for: the base set is what remains of Docker's default set after the broker's `CapDrop`. A `--cap-drop` naming no Linux capability is refused (`unsafe_hostconfig`). dockerd must hold all of Docker's default capabilities (a rootful dockerd does unless its service limits them). (progon-39)
- Added: `diagnostics` answers `oom_killed_total`, the number of the grant's containers that were OOM-killed (each once, never going down when old container records are dropped or a container is removed), and `last_oom_container`, the name of the last one (protocol 1, additive). While the broker runs it counts them from the daemon's `oom` events, from the daemon's clock at its start and once more up to the release, so a container removed by the daemon itself (`docker run --rm`) is counted too. (progon-32)

### 0.5.6 - 2026-11-28

Initial public release. Tag `server-v0.5.6`; protocol 1.

- A one-shot command over SSH: grants with CPU, memory and disk quotas, admission, uploads, runs in a hardened container, results and cleanup. (progon-22)
- A per-grant Docker broker for fixtures, `docker compose` and builds inside a run, image preparation with a disk floor, and draining a VM for maintenance. (progon-22)
- `scripts/install.sh` installs it with the client it serves. (progon-22)
