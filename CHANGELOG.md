# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). The client and the
server are versioned separately; each has its own section and its own tags
(`client-vX.Y.Z`, `server-vX.Y.Z`). How versions are chosen and releases are
made: [RELEASING.md](RELEASING.md).

## Client

### 0.6.25 - 2026-11-28

- The client is published on PyPI: `uv tool install progon` or
  `pipx install progon`. A package installation does not update itself from
  the VMs; upgrade it with the same tool (`uv tool upgrade progon`).

### 0.6.24 - 2026-11-28

Initial public release. Tag `client-v0.6.24`; speaks protocol 1.

- `progon <project> <kind>` runs a project's tests on shared test VMs from a
  declarative profile (`.progon/<project>.toml`) and prints a short summary;
  the exit code is the verdict.
- Adapters for Go, .NET, Python and JS/TS tests, a shell adapter (exit code,
  TAP or JUnit XML), and mutation through gomutants, Stryker.NET, StrykerJS
  and mutmut, with `--since` and `--split`.
- Live status, details on request (`progon show`), `progon check` before any
  VM is used, and self-update from the VMs.

## Server

### 0.5.6 - 2026-11-28

Initial public release. Tag `server-v0.5.6`; protocol 1.

- A one-shot command over SSH: grants with CPU, memory and disk quotas,
  admission, uploads, runs in a hardened container, results and cleanup.
- A per-grant Docker broker for fixtures, `docker compose` and builds inside a
  run, image preparation with a disk floor, and draining a VM for maintenance.
- `scripts/install.sh` installs it with the client it serves.
