# Installing progon-server on a VM

For the agent (or person) who sets up a test VM. The result: a root on the VM with
the server and the client pyz, which progon clients reach over ssh. Contract of
every command: `docs/protocol.md`.

progon-server is no daemon: every call is a one-shot `ssh <host> python3
<root>/bin/progon-server.pyz <command> --protocol 1`, run as the ssh user. Cleanup of
old grants runs inside `acquire`, so there is no cron job and no service unit. A run
with `broker = true` starts a per-grant broker process, which ends with the grant.

## 1. Host requirements

| What | Why | Check (as the server's ssh user) |
|---|---|---|
| Linux on amd64 | images are pulled as `linux/amd64`; the host is read through `/proc` | `uname -sm` → `Linux x86_64` |
| Python 3.11+ as `python3` on the non-interactive ssh `PATH` | the server and the client are zipapps (`tomllib`) | `python3 -c 'import sys; print(sys.version_info >= (3, 11))'` → `True` |
| Docker Engine, rootful, at `/var/run/docker.sock` | the server runs the `docker` CLI; the broker connects to `/var/run/docker.sock` directly. Rootless Docker (its socket elsewhere) is not supported | `docker info --format '{{.SecurityOptions}}'` answers without sudo and shows no `name=rootless`; `test -S /var/run/docker.sock && echo ok` |
| an ssh user with access to that socket (the `docker` group) | every command runs as that user; the run containers run as its uid | `id`; `docker ps -q` without sudo |
| the Docker CLI on `PATH` and the compose plugin | the broker copies both into each run that has `broker = true` (`broker_unavailable` otherwise) | `docker compose version`; the plugin must be a file in one of `~/.docker/cli-plugins`, `/usr/local/lib/docker/cli-plugins`, `/usr/local/libexec/docker/cli-plugins`, `/usr/lib/docker/cli-plugins`, `/usr/libexec/docker/cli-plugins` |
| for `buildkit` runs only: the buildx plugin, in the same directories | copied into runs with `buildkit = true` | `docker buildx version` |
| for `buildkit` runs only: a non-root ssh user with at least 65536 subordinate uids and gids | the BuildKit daemon maps its build users to the runner's own ranges (`buildkit_unavailable`, reason `runner_is_root` / `no_subordinate_ids`, otherwise) | `grep "^$(id -un):" /etc/subuid /etc/subgid` → one line per file, third field ≥ 65536 (a line may also name the uid instead of the login) |
| for `buildkit` runs only: unprivileged user namespaces | rootless BuildKit; nothing on the host is changed for it | `cat /proc/sys/user/max_user_namespaces` → greater than 0 |
| cgroup v2 (recommended) | admission measures the containers of a starting grant through their cgroup; without it a starting grant counts with its whole budget | `docker info --format '{{.CgroupVersion}}'` → `2` |
| outbound access to the image registries the projects use | the server pulls images with the host's registry credentials (`docker login` as the ssh user) | `docker pull --platform linux/amd64 <an image the projects use>` |

Disk: workdirs live under the root, images in Docker's data root. Admission
measures the filesystem of the root only. progon sets no minimum; a request must be
below the static capacity (total minus `reserve`) of some VM, and the client's
default request is 2 CPUs, 2048 MiB of memory and 4 GiB of disk.

Access to the Docker socket is root on the host: give ssh access to that user only
to people and agents you trust with the VM. ssh access is the whole trust boundary,
operator commands (`drain`, `gc`) included (`docs/protocol.md` §3).

## 2. Prepare the host (as an administrator)

```sh
sudo useradd --create-home --shell /bin/sh tester            # or use an existing user
sudo usermod -aG docker tester
sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 tester   # only for buildkit, if absent
sudo install -d -o tester -g tester -m 755 /srv/progon           # the root, empty, owned by the user
```

Add the public keys of the clients (and of your own machine, for the install) to
`~tester/.ssh/authorized_keys`. Clients connect with `BatchMode=yes`: keys only.

The root (here `/srv/progon`) must not exist, or be empty, or already be a
progon-server root: `install.sh` refuses any other directory. Every VM a client uses
has its root at the same path (`vm.root` is one value).

## 3. `server.toml`

One per VM, kept out of git (it is site data). Every key without a default is
required: a missing or invalid key makes every command except `hello` fail with
`config_invalid`, naming the key.

```toml
# uid and gid of the run container. Must be the ssh user's (`id -u`, `id -g` on the VM):
# install.sh refuses another value unless PROGON_INSTALL_OTHER_RUNNER=1.
runner_uid = 1000
runner_gid = 1000

# Image of the helper that gives a run's leftover directories back to the server user
# before a workdir is removed. Needs python3. Pulled (linux/amd64) when absent. Pin a tag.
reclaim_image = "python:3.12-slim"

# Cap of results/runner.log (the run container's log) in bytes; at least 4096.
logs_max_bytes = 8388608

# Seconds a grant may wait between acquire and start; every upload or image call
# before start renews it. Default 900.
activation_seconds = 900

# Seconds past a run's own timeout_seconds after which the server stops and releases
# a grant whose client is gone. Default 600.
lease_grace_seconds = 600

# Days the files of finished grants are kept (diagnostics). Default 7.
retention_days = 7

# Optional: the rootless BuildKit image for runs with `buildkit = true`. Without it
# such a run is refused with buildkit_unavailable. Pulled when absent. Pin a tag.
# buildkit_image = "moby/buildkit:v0.35.1-rootless"

# What admission keeps free for the host itself: room = measured free - reserve.
[reserve]
cpu = 2            # CPUs (a number)
memory_mib = 4096  # MiB of memory
disk_mib = 5120    # MiB on the filesystem of the root
```

## 4. Build and install

On your machine, in a checkout of the progon repository, with Python 3.11+, ssh and
scp, and ssh access to the VM as the server user:

```sh
client/scripts/build-pyz.sh     # client/dist/progon.pyz, prints its version
server/scripts/build-pyz.sh     # server/dist/progon-server.pyz
server/scripts/install.sh tester@vm1.example.com /srv/progon vm1.server.toml
```

`install.sh HOST ROOT SERVER_TOML [CLIENT_PYZ]`: `HOST` as ssh takes it (an IPv6
address bare, `tester@2001:db8::10`); `ROOT` absolute; `CLIENT_PYZ` defaults to
`client/dist/progon.pyz` of the same checkout. It checks that `SERVER_TOML` is TOML and that its
`runner_uid`/`runner_gid` are the ssh user's on the VM, creates `ROOT/bin` and
`ROOT/dist`, copies `bin/progon-server.pyz`, `dist/progon.pyz` and `server.toml` (mode
600) under temporary names and renames each into place, then runs `hello` and
`status` on the VM.

## 5. Verify

The end of `install.sh` prints two JSON lines:

- `hello`: `"ok": true`, `"protocol": 1`, `server_version` (`<version>+<commit>`) and
  `client_version`, the client pyz now served from `ROOT/dist/progon.pyz`;
- `status`: `"ok": true`, `capacity` (static capacity: total minus `reserve`), `room`
  (free now), `active_grants`, `draining: null`. A `config_invalid` error names the
  key to fix.

`status` reads `/proc` and the root's filesystem; on an empty root it does not call
Docker. Docker access, the image pull and the run container are proven by the first
real run: from a client configured for this VM (`client/docs/agent-runbook.md`),
run any project's kind, or progon's own `progon client unit` from the root of its
checkout. Again later, from your machine:

```sh
ssh -o BatchMode=yes tester@vm1.example.com python3 /srv/progon/bin/progon-server.pyz status --protocol 1 --owner check
```

## 6. A second VM

Repeat 1–5 on it, with its own `server.toml` (its ssh user's uid and gid; `reserve`
for its size) and the same root path. Then add it to `vm.hosts` of every client: a
run asks every VM and takes the one with the most room.

## 7. Upgrade

Build both pyz again and run `install.sh` with the same arguments on every VM. A
command that runs during the install sees either the old or the new file. To upgrade
with no run in flight, drain the VM first and undrain it afterwards (`README.md`,
"Maintenance: drain a VM"); clients take the other VM meanwhile. Clients update
themselves: a new run first asks every VM's `hello` and replaces an older client with
`ROOT/dist/progon.pyz`.

A server of another protocol answers clients with `client_outdated`, which names
`progon update`.
