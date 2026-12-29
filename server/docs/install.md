# Installing progon-server on a VM

For the agent (or person) who sets up a test VM. The result is an installation
directory on the VM, the *root* (for example `/srv/progon`), holding the server and
the client pyz, which progon clients reach over SSH. Contract of every command:
[protocol.md](protocol.md).

progon-server is a one-shot command, not a daemon: every call is `ssh <host> python3
<root>/bin/progon-server.pyz <command> --protocol 1`, run as the SSH user. Expired grants are cleaned up by the gc pass that
`gc` and `drain --status` run and that `acquire` starts in the background (`gc --detached`,
one at a time; `status` starts it too while the image store's snapshot of evictable space is
missing or stale, or when a live grant of the root is past its deadline), and by any credentialed command that finds its grant past a deadline ([protocol.md §3](protocol.md#3-protocol)). A run with
`broker = true` starts a per-grant broker process, which ends with the grant. The installer also enables a systemd user timer
for each root, running `gc --scheduled` every ten minutes even when the VM receives no requests.

## 1. Host requirements

| What | Why | Check (as the server's SSH user) |
|---|---|---|
| Linux on amd64 | images are pulled as `linux/amd64`; the host is read through `/proc` | `uname -sm` → `Linux x86_64` |
| Python 3.11+ as `python3` on the non-interactive SSH `PATH` | the server and the client are zipapps (`tomllib`) | `python3 -c 'import sys; print(sys.version_info >= (3, 11))'` → `True` |
| Docker Engine, rootful, at `/var/run/docker.sock`; 26.0 or newer for the broker's binds below `/work/repo` and `/work/results`; dockerd with all of Docker's default capabilities | the server runs the `docker` CLI, and creates and stops each run container through the Engine API on `/var/run/docker.sock` (at the daemon's own API version, as the CLI negotiates it; its environment, which may hold secrets, is then on no command line; `DOCKER_HOST` and docker contexts do not apply to it, and a socket it cannot reach fails `start` and `stop` with `docker_unavailable`, never falls back to the CLI); the broker connects to `/var/run/docker.sock` directly. Rootless Docker (its socket elsewhere) is not supported. The broker drops capabilities by name, and the daemon refuses to drop one it lacks itself, so a dockerd service limited below Docker's default set (a `CapabilityBoundingSet` in its unit) makes every container create through the broker fail. A bind through the broker of a path below `/work/repo` or `/work/results` (not of the directory itself) is a volume subpath, which needs API v1.45 (Engine 26.0; protocol §6) | `docker version --format '{{.Server.APIVersion}} {{.Server.MinAPIVersion}}'` (checked with Docker 29.9.1, API 1.56, and 29.10.1, API 1.57, both minimum 1.40); for binds below `/work/repo`: `{{.Server.APIVersion}}` → 1.45 or higher; `docker run --rm --cap-drop CHOWN --cap-drop DAC_OVERRIDE --cap-drop FSETID --cap-drop FOWNER --cap-drop MKNOD --cap-drop NET_RAW --cap-drop SETGID --cap-drop SETUID --cap-drop SETFCAP --cap-drop SETPCAP --cap-drop NET_BIND_SERVICE --cap-drop SYS_CHROOT --cap-drop KILL --cap-drop AUDIT_WRITE busybox true` succeeds (any small image; these are Docker's 14 default capabilities, every name the broker may drop); `docker info --format '{{.SecurityOptions}}'` answers without sudo and shows no `name=rootless`; `test -S /var/run/docker.sock && echo ok` |
| the server root on one filesystem (its `state/` and `runs/`) | `upload` unpacks the sources under `state/uploads/` and publishes them into `runs/<grant>/repo/` by a rename (`unsafe_path` otherwise) | `stat -c %d ROOT/state ROOT/runs` prints one number twice |
| an SSH user with access to that socket (the `docker` group) | every command runs as that user; the run containers run as its uid | `id`; `docker ps -q` without sudo |
| the Docker CLI on `PATH` and the compose plugin | the broker copies both into each run that has `broker = true` (`broker_unavailable` otherwise) | `docker compose version`; the plugin must be an executable file in one of `~/.docker/cli-plugins`, `/usr/local/lib/docker/cli-plugins`, `/usr/local/libexec/docker/cli-plugins`, `/usr/lib/docker/cli-plugins`, `/usr/libexec/docker/cli-plugins` |
| for `buildkit` runs only: the buildx plugin, an executable file in the same directories | copied as is into runs with `buildkit = true`; it must also run inside the run image (a static build runs in glibc and musl images), else the image's own `docker buildx` is used | `docker buildx version` on the host; a first `buildkit` run proves it in the image |
| for `buildkit` runs only: a non-root SSH user (uid and gid not 0) with at least 65536 subordinate uids and gids | the BuildKit daemon maps its build users to the runner's own ranges (`buildkit_unavailable`, reason `runner_is_root` / `no_subordinate_ids`, otherwise) | `grep -E "^($(id -un)\|$(id -u)):" /etc/subuid /etc/subgid`: the server uses the first matching line of each file (by login or by uid); its third field must be ≥ 65536 |
| for `buildkit` runs only: unprivileged user namespaces | rootless BuildKit; nothing on the host is changed for it | `cat /proc/sys/user/max_user_namespaces` → greater than 0 (a preliminary check: the daemon proves it at its first start) |
| for `buildkit` runs whose `--load` must keep attestations: the containerd image store | buildx loads an OCI image index with its attestations only into a containerd image store; the classic store keeps the image without them | `docker info --format '{{json .DriverStatus}}'` names `driver-type` `io.containerd.snapshotter.v1` |
| for project images (`image_build` of a profile) | the same as `buildkit` runs: `buildkit_image` in `server.toml` (§3), a non-root runner with 65536 subordinate ids, unprivileged user namespaces; Docker's containerd image store (the classic store exports an image with a rewritten manifest, so a base image pinned to its registry digest cannot be used; `acquire --image-build` refuses such a daemon with `image_store_not_containerd`, and `status` names it for 600 s after an acquire has seen it; once the operator switches the daemon to the containerd store, the VM is `ready` again in `status` within those 600 s and the next `acquire --image-build` asks the daemon anew; a binding conflict of the image store is checked before that record is written: it is refused as `image_store_conflict` and leaves the store's directory unchanged, even when the daemon's store is classic); and the image store (`image_store`, §3), a directory of the server user that no one else may write, the same for every root on the Docker daemon. `progon-server status` answers `image_build.state` `ready`, or `unavailable` / `unknown` with a `reason` and a `hint` naming this table or §3: `buildkit_image_missing`, `runner_is_root`, `no_subordinate_ids`, `image_store_not_containerd`, `image_store_unusable`, `image_store_conflict` are fixed by the operator; `builder_failed` (a builder start failed within the last 600 s: see the grant's events, it clears by itself) and `check_unavailable` (the image store's files or Docker did not answer) pass. The builder image is pulled when absent; nothing is installed on the VM for it | `progon-server status --protocol 1 --owner me` → `"image_build": {"state": "ready", ...}`; `docker info --format '{{json .DriverStatus}}'` names `driver-type` `io.containerd.snapshotter.v1`; for the store: `ls -ld <image_store>` shows the SSH user and no group or other write bit |
| cgroup v2 (recommended) | admission measures the containers of a grant through their cgroup; without it a starting grant counts with its whole budget, a later `running` one with its CPU floor (`cpu_floor`), an `exited` one with no CPU past the startup window | `docker info --format '{{.CgroupVersion}}'` → `2` |
| outbound access to the image registries the projects use | the server pulls images with the host's registry credentials (`docker login` as the SSH user) | `docker pull --platform linux/amd64 <an image the projects use>` |

Disk: workdirs live under the root, images in Docker's data root, project images'
inputs in the image store. Admission and ordinary image preparation are refused only for the
filesystem of the root; one of its own for Docker's images is measured by a preparation too, but
only to give the build cache on it back (below):

- admission (`acquire`): the disk budget must be below the static capacity (total
  minus `reserve.disk_mib`) and fit the room now (which counts what the image store
  could evict on the root's filesystem, what the source store could evict there, and the root's build cache there
  as its entries estimate it, protocol.md §4; a grant that needs the cache is admitted only once it went and the
  free space was measured again); fewer
  than 1000 free inodes, counted with the inodes the source store could evict, also refuse. The client's default request is 2 CPUs, 2048 MiB of memory and 4 GiB of disk.
- ordinary image preparation (a pull of `image` or a build that is not cached, `image_setup`,
  a commit, an image archive a run loads through the broker, before its body is read): the
  root's filesystem must have 5 GiB plus the grant's disk budget free. When it is short,
  the root's build cache (the untagged steps its builds made, protocol.md §2 "Build cache") goes first, then
  the source store's contents no pin holds on the root's filesystem, then
  the image store's data there (protocol.md §4 "Source store room", "Eviction"); still short, `insufficient_disk` (exit 10,
  `details{available_bytes, required_bytes, evictable_bytes}`), noted in `status` as `disk_refusal`. With a separate
  Docker data filesystem, the build cache on it also goes until that filesystem has the same threshold free; that
  filesystem never refuses the step (Docker's own error does when it fills). While a loaded archive
  is spooled the same threshold is watched, with the bytes already spooled counted back; below it the
  root's build cache goes first, and still below the load stops with
  `insufficient_disk` (`details{available_bytes, required_bytes}`). With the default
  budget that is 9 GiB free at the first run of an uncached image.
- build cache with several roots on one Docker daemon: every root runs the same server release and has a usable
  image store, otherwise `builds.lock` cannot protect another root's build from the removal of a step it reuses
  (protocol.md §2 "Build cache"); nor can it once the server process of that build has died.
  `gc` records each root in `roots.json` after validating the shared image store against its Docker daemon. Legacy cleanup
  checks those roots' cache and job records before removing a dangling image based on the grant label.
  In the `gc` report, `build_cache.skipped = builds_running` means a build holds the lock.
  `build_lock_unavailable` means the store or lock could not be verified or opened.

The steps of a project image's stage (`image_build`) measure each filesystem they write,
the image store's and the one Docker keeps its images on, separate or not. That is `DockerRootDir`, or
with the containerd image store and the system's containerd (the packages' default) containerd's root:
`root` of `/etc/containerd/config.toml`, else `/var/lib/containerd`, which a mount of `/var/lib/docker`
alone does not cover (a containerd at another address counts as `DockerRootDir`). If the daemon uses
another image directory, for example because containerd was started with `--config` or `--root`,
set `docker_image_dir` to that absolute directory on every server root that shares the daemon.
Each filesystem must keep
its line free, `reserve.disk_mib` plus the unused reserves and claims of the other live
grants on it (protocol.md §4 "Disk reserves"), evicting there first; else
`image_insufficient_disk`, or `image_disk_full` when a running step falls below it.

Access to the Docker socket is root on the host: give SSH access to that user only
to people and agents you trust with the VM. SSH access is the whole trust boundary,
operator commands (`drain`, `gc`) included ([protocol.md §3](protocol.md#3-protocol)).

## 2. Prepare the host (as an administrator)

```sh
sudo useradd --create-home --shell /bin/sh tester            # or use an existing user
sudo usermod -aG docker tester
sudo install -d -o tester -g "$(id -gn tester)" -m 755 /srv/progon   # the root, empty, owned by the user
sudo loginctl enable-linger tester  # let the user GC timer run after SSH logout
```

For `buildkit` runs only, the user needs its own subordinate id ranges. `useradd`
usually allots them on its own (`SUB_UID_MIN` and the like in `/etc/login.defs`);
check with the command in §1. An existing user without them gets a range that no
other line of `/etc/subuid` and `/etc/subgid` overlaps, chosen by the administrator:

```sh
sudo usermod --add-subuids <first>-<last> --add-subgids <first>-<last> tester   # at least 65536 ids, unused
```

Add the public keys of the clients (and of your own machine, for the install) to
`~tester/.ssh/authorized_keys`. Clients connect with `BatchMode=yes`: keys only.

## 3. `server.toml`

One per VM, kept out of git (it is site data). Save the template below on your
machine as `vm1.server.toml` and put in the uid and gid of the SSH user on the VM
(`ssh tester@vm1.example.com 'id -u; id -g'`).

A missing or unreadable file, invalid TOML, or a missing or invalid key makes every
command except `hello` fail with `config_invalid` (exit 12); `details.path` names the
file, and `details.key` the key when one is at fault. Keys without a default below
are required.

```toml
# uid and gid of the run container (integers >= 0). Must be the SSH user's (`id -u`, `id -g` on
# the VM): install.sh refuses another value unless PROGON_INSTALL_OTHER_RUNNER=1.
runner_uid = 1000
runner_gid = 1000

# Image of the helper that gives a run's leftover directories back to the server user
# before a workdir is removed. Needs python3. Pulled (linux/amd64) when absent. Pin a tag.
reclaim_image = "python:3.12-slim"

# Cap of results/runner.log (the run container's log) in bytes; at least 4096.
logs_max_bytes = 8388608

# Seconds (>= 1) a grant may wait between acquire and start; every upload, secret or
# image call before start, and start itself, renews it. Default 900.
activation_seconds = 900

# Seconds (>= 0) past a run's own timeout_seconds after which the server stops and
# releases a grant whose client is gone (at the next command or gc pass). Default 600.
lease_grace_seconds = 600

# Days (>= 0) a finished grant's record is kept for diagnostics; its workdir is removed
# at release. Default 7.
retention_days = 7

# Seconds (>= 0) between two checks of a floating image tag (rust:latest) with its
# registry: an image older than that is pulled again before a run uses it. A reference
# pinned by digest is never checked. 0: on every run. Default 3600.
image_check_seconds = 3600

# Share (0 to 1) of its granted CPU a running grant keeps in admission's room once its
# first 60 s are over (an exited one keeps none): it counts with max(measured use,
# cpu x cpu_floor), so runs in a quiet phase let in fewer grants; below 1 the cores can
# still be overcommitted by up to cpu x (1 - cpu_floor) per quiet grant once all are
# busy, 1 rules that out but keeps idle cores unused. 0: only measured use counts.
# Default 0.5.
cpu_floor = 0.5

# Whole months (>= 1) the run history (state/history/) keeps a month after its last
# moment: the facts of grants after retention_days removed their records. Default 6.
history_months = 6

# Optional: the rootless BuildKit image for runs with `buildkit = true`. Without it
# such a run is refused with buildkit_unavailable. Pulled when absent. Pin a tag.
# buildkit_image = "moby/buildkit:v0.35.1-rootless"

# Optional: grant networks with IPv6 egress (true/false, default false). The daemon gives
# each a ULA /64 and NAT66 (Docker 27 and later with ip6tables on, its default); runs of
# JVM tools then download over IPv6 (a registry that rate-limits the host's IPv4 address):
# the client's jvm adapter appends -Djava.net.preferIPv6Addresses=true to MAVEN_OPTS
# (Maven) or JAVA_TOOL_OPTIONS of its Gradle command (Gradle) when the run's network has IPv6.
# Only on a host with an IPv6 default route: without one it changes nothing (`status`
# answers network_ipv6: "unavailable"). Check below before you turn it on.
# run_network_ipv6 = true

# Optional: the image store, an absolute path. Project images built from a project's
# Dockerfile belong to the Docker daemon, not to a root: every root of progon-server on
# this daemon shares their records, locks and cached inputs through this directory, so
# give every root on the daemon the same path (the default is the same for roots of one
# user). All those roots run as one user, the directory's owner; others may not write it.
# The server makes it, and every missing directory above it, 0700 whatever its umask; a
# store an earlier server left writable by the group (a host with umask 0002) is refused
# (`image_store_unusable`) until `chmod 700 <image_store>`, once it holds only progon's files.
# One uid per daemon: the disk reserves of every grant of those roots live here too, so
# each root's image steps leave room for the others' grants (protocol §4 "Disk reserves").
# A running build, export or import is measured every 2 s: between two measures it may
# briefly use room below that line before it is stopped and its result removed.
# The first root to use it binds it to the daemon (an anchor.json there and a labelled
# Docker volume `progon-image-store`); another daemon's directory, or a second directory
# for one daemon, makes the VM unable to build project images (`image_store_conflict`).
# Default: $HOME/.local/state/progon-image-store of the server user.
# image_store = "/srv/progon-image-store"

# Seconds (>= 0) the image store keeps a project image folder's content after its last
# use; gc removes it afterwards. Default 604800 (7 days).
context_keep_seconds = 604800

# Override detection if Docker keeps its images in a custom directory.
# docker_image_dir = "/var/lib/containerd"

# Seconds (>= 0) the root keeps an image of its build cache (the untagged steps its broker
# builds and image setups made, which later builds reuse) after its last use; gc removes it
# afterwards, and a preparation short of disk removes the least recently used first.
# Default 604800 (7 days).
build_cache_keep_seconds = 604800

# Periodic GC for managed Docker images. In dry-run mode the scheduled pass reports candidates.
# Defaults are enforce, 7 days, 15360 MiB (clamped to 10% of the image filesystem), and 5 seconds per turn.
# Use image_gc_min_free_mib = 0 for age-only eviction or image_gc_budget_seconds = 0 to disable this collector.
# image_gc_mode = "enforce"
# image_gc_keep_seconds = 604800
# image_gc_min_free_mib = 15360
# image_gc_budget_seconds = 5

# Whether this root keeps the contents of uploaded sources in the source store (true/false,
# default false), so a later upload of the same files sends only what the store lacks.
source_store_enabled = false

# Optional: the source store, an absolute path. Every root of the server user that names
# the same path shares it (the default is the same for roots of one user). The directory
# is made 0700 by the first root that uses it, with its mark `format`; a path that is
# there and is not that (not a directory, another owner, writable by the group or others,
# no mark, another mark) or that is a root, its runs/ or state/grants/, or the image store,
# lies in one of them or holds one is unusable: nothing in it is written or removed.
# Default: $HOME/.local/state/progon-source-store of the server user.
# source_store = "/srv/progon-source-store"

# Bytes (>= 0) of contents the store lacks up to which a client sends them alone; more,
# and it sends the whole archive. Default 33554432 (32 MiB).
source_fallback_bytes = 33554432

# Seconds (>= 0) the source store keeps a content after its last use; gc removes it
# afterwards. Default 86400 (1 day).
source_keep_seconds = 86400

# Bytes (>= 0) gc keeps the source store below, the least recently used unpinned contents
# first; 0: no cap. Default 21474836480 (20 GiB).
# Give source_keep_seconds and source_store_max_bytes the same values on every root that
# names the same source_store: each root's gc applies its own, so the stricter one wins.
source_store_max_bytes = 21474836480

# What admission keeps free for the host itself: room = measured free - reserve (all >= 0).
[reserve]
cpu = 2            # CPUs (a number)
memory_mib = 4096  # MiB of memory
disk_mib = 5120    # MiB on the filesystem of the root
```

Before `run_network_ipv6 = true`, check IPv6 egress from a network of your own (checked
with Docker 29.9.1; remove the network afterwards):

```sh
docker network create --ipv6 v6check
docker run --rm --network v6check <an image with curl> curl -6 -sS -o /dev/null -w '%{http_code}\n' https://repo.maven.apache.org/maven2/
docker network rm v6check
```

`200` means the network gets a ULA subnet and NAT66 egress; then `progon-server status`
answers `"network_ipv6": "on"`. The daemon's `daemon.json` is not changed for it.

Runs with `nuget_cache = true` start with a copy of the shared NuGet cache `ROOT/cache/nuget`
(packages whose `.nupkg` matches its `.nupkg.sha512`). The seeded package directories in the
grant's cache are private (mode 0700). Nothing a run restores goes back into the shared cache:
the run writes those files itself, so a package from it could hand any content to later runs.
The cache is filled by the operator only, as the server's SSH user, by a restore from feeds you
trust, for example `NUGET_PACKAGES=/srv/progon/cache/nuget dotnet restore` in a project whose
packages the runs need, and is used only once it holds the mark `.progon-cache-version` with `1`
(`echo 1 > /srv/progon/cache/nuget/.progon-cache-version`); the server never writes the mark.
Without it the runs restore from their feeds every time.

## 4. Build and install

On your machine, in a git checkout of the progon repository, with Python 3.11+, git,
ssh and scp, and SSH access to the VM as the server user:

```sh
client/scripts/build-pyz.sh     # client/dist/progon.pyz, prints its version
server/scripts/build-pyz.sh     # server/dist/progon-server.pyz
server/scripts/install.sh tester@vm1.example.com /srv/progon vm1.server.toml
```

From the files of a GitHub Release instead of a checkout: download `progon-server.pyz`,
`install.sh`, `rollout.sh` (§7) and `SHA256SUMS.server` of the newest server release (the newest `server-v*`
on the Releases page, `gh release list`), and `progon.pyz` and `SHA256SUMS.client` of the
latest client release (the repository's "Latest"), all into one folder; check them with
`sha256sum -c SHA256SUMS.server` and `sha256sum -c SHA256SUMS.client`, then

```sh
sh ./install.sh tester@vm1.example.com /srv/progon vm1.server.toml ./progon.pyz
```

`install.sh HOST ROOT SERVER_TOML [CLIENT_PYZ [SERVER_PYZ]]`:

- `HOST` is the SSH destination; an IPv6 address bare (`tester@2001:db8::10`), the
  script adds the brackets scp needs;
- `ROOT` is an absolute path of ASCII letters, digits and `._/-` only (one trailing
  `/` is dropped); it must not exist, be empty, or already be a progon-server root
  (it holds `bin/progon-server.pyz`). Every VM a client uses has its root at the same
  path (`vm.root` is one value);
- `CLIENT_PYZ` defaults to `client/dist/progon.pyz` of the same checkout;
- `SERVER_PYZ` defaults to `progon-server.pyz` in the folder of `install.sh` (a
  downloaded release), else `server/dist/progon-server.pyz` of the same checkout.

It checks `SERVER_TOML` with the server it installs (every key, as the server reads it: a
file the server would refuse changes nothing on the VM) and that its `runner_uid`/`runner_gid`
are the SSH user's on the VM, creates `ROOT/bin` and `ROOT/dist`, copies
`bin/progon-server.pyz`, `dist/progon.pyz` and `server.toml` (mode 600) under
temporary names and renames each into place, then runs `hello` and `status` on the VM.
The temporary files of a failed or interrupted install are removed; a failure between
the renames names the files already replaced.

The server finds its root as the parent of the directory holding
`progon-server.pyz`; `--root DIR` on any command overrides that.

## 5. Verify

The end of `install.sh` prints two JSON lines:

- `hello`: `"ok": true`, `"protocol": 1`, `server_version` (`<version>+<commit>`),
  `client_version` and `client_path` (`ROOT/dist/progon.pyz`). Compare both versions
  with what the builds printed; `client_version: null` means the client pyz there is
  missing or unreadable. `hello` does not read `server.toml`;
- `status`: `"ok": true`, `capacity` (static capacity: total minus `reserve`), `room`
  (free now), `active_grants`, `own` (`[]` for the install's owner) and `draining`:
  `null` on a fresh root, `{reason, since}` on a root drained for an upgrade (§7); `now`,
  `host` (load average, cores, memory and the root's filesystem; `null` when the load
  average cannot be read) and `grants` (`[]` on a fresh root: the live grants of every
  owner, which anyone who can run `status` as the SSH user sees, as with `stats --full`);
  `waiting` (`[]` on a fresh root: the wait announcements of clients waiting for quota,
  every owner's, seen the same way) and `waiting_incomplete` (`false` on a fresh root);
  `disk_refusal` (`null` until the root refuses a step for disk, then its last refusal).
  A `config_invalid` error names the file and, when one is at fault, the key.

Each refusal for disk also writes one warning line to the host's log through `logger`
(util-linux), tag `progon-server`: alert on it in the VM's log collection, or read it with
`journalctl -t progon-server -p warning` on a host with journald. On a host without
`logger`, `disk_refusal` says `alert: "logger_missing"` and `status` is the only place.
An `acquire` refused only for disk counts as one (`acquire_disk_short`) when the root has no
live grant, so that no run's end will free any, at most once an hour. Only the root's own grants
are seen: with several roots on one disk, it can be noted while a grant of another root holds the
disk and will free it.

`status`, the first command of the root that reads `server.toml`, also tries to enable the
run history: `ROOT/state/history/meta.json` then exists and records when (protocol §2, "Run
history"). While the history lock is held or the file cannot be made, the next command that
reads `server.toml` enables it. An updated root is the same; one that has the file keeps it.

`status` reads `/proc` and the root's filesystem; on an empty root it does not call
Docker. Docker access, the image pull and the run container are proven by the first
real run: from a client configured for this VM
([agent-runbook.md](../../client/docs/agent-runbook.md)), run a project's kind (a
named run in its profile), or progon's own `progon client unit` from the root of its
checkout. That proves a basic run only: an image already cached is not pulled again,
and the broker, compose and BuildKit are exercised only by a kind that enables them.
Run such a kind for every feature you enabled on this VM. Again later, from your
machine:

```sh
ssh -o BatchMode=yes tester@vm1.example.com python3 /srv/progon/bin/progon-server.pyz status --protocol 1 --owner check
```

### Releasing a grant by hand

A grant whose client can no longer release it (the client lost the VM, or its machine) holds its quota until its
deadline. The client releases it itself at its next command on the same machine; the operator releases it at once
by its id, without its token:

```sh
python3 <root>/bin/progon-server.pyz release --protocol 1 --grant <grant_id> --force --reason "client gone"
```

The answer is the grant's state (`released`, or `expired` when it had expired); the grant's `diagnostics` events keep
the reason (`operator_release`). `status --owner <owner>` lists the owner's live grants and their ids in `own`, and
the live grants of every owner, with their ids and owners, in `grants`.

## 6. A second VM

Repeat 1–5 on it, with its own `server.toml` (its SSH user's uid and gid; `reserve`
for its size) and the same root path. Then add it to `vm.hosts` of every client. A
run asks every VM for its room and tries the ones that fit, most free memory first;
the full rules, and when a quota wait ends:
[configuration.md](../../client/docs/configuration.md).

## 7. Upgrade

Build both pyz again and run `install.sh` with the same arguments on every VM. A
command that starts during the install sees either the old or the new file; one that
runs already has every module and file of its own pyz loaded (a broker of a running
grant too). Only a command that starts within the moment of the rename itself may fail
to start (a Python import error); the client reports it like a lost connection. This
holds for a running server of a version that loads its pyz at start: one up to 0.5.7
reads modules later in a command, so upgrade from it with the VM drained and empty
(`rollout.sh` does).

During a mixed-version upgrade, server roots on the same Docker daemon share the image
store. An older root that admits image claims without taking the shared `evict.lock` can
publish a claim after the newer server has checked peer claims and before its current
candidate removal finishes. The newer server rechecks claims before each removal. A grant
admitted in that window can have less image backing than expected. Its image step can
return a disk refusal through protocol 1, with the grant's data intact.

During heavy eviction, you can drain the older root to keep it from admitting new grants
while that work runs. Undrain it when eviction subsides or after upgrading it.

From a server up to 0.5.7: those servers copied a run's packages into the shared NuGet
cache, so a package there may be one a run planted. The new server ignores the cache until
it holds the mark above: empty it (`rm -rf /srv/progon/cache/nuget`) or restore it again from
trusted feeds into an empty directory, then write the mark.

To upgrade with no run in flight, drain the root first, wait until
`drain --status` reports `"empty": true`, install, check the versions (§5), then
undrain ([server/README.md](../README.md#maintenance-drain-a-vm)); clients take the
other VMs meanwhile. `scripts/rollout.sh` does this for a pool, one VM at a time:

```sh
server/scripts/rollout.sh /srv/progon tester@vm1.example.com vm1.server.toml tester@vm2.example.com vm2.server.toml
```

`rollout.sh [--wait SECONDS] [--poll SECONDS] [--resume TOKEN] [--client-pyz FILE] [--server-pyz FILE] ROOT HOST
SERVER_TOML [HOST SERVER_TOML]...` takes the same pyz defaults as `install.sh` and runs the `install.sh` next to it.
From the files of a server release, download `rollout.sh` with them into the same folder (§4) and pass the client:

```sh
sh ./rollout.sh --client-pyz ./progon.pyz /srv/progon tester@vm1.example.com vm1.server.toml tester@vm2.example.com vm2.server.toml
```

Each walk makes an owner token of its own (`rollout-<16 hex>`) and drains with it (`drain --owner`): only that
token lifts the drain (`undrain --owner`), so a walk never lifts, or takes over, a drain it did not set, also one
another walk set ([server/README.md](../README.md#maintenance-drain-a-vm)). `--wait` and `--poll` are whole seconds,
read as decimal (`010` is ten).

Before anything changes the script checks that both pyz start, that `install.sh` is next to it, every
`SERVER_TOML`, and every VM's `drain --status`: a VM whose server has no drain owners (older than this script)
stops it, to be updated once with `install.sh` (or the earlier `rollout.sh`); so does any VM that is drained,
except the first one when it is drained by the walk that `--resume TOKEN` names (the token a stopped walk printed):
the walk then takes that drain over and goes on with the same token.

For each VM in turn it reads `drain --status` again: a VM drained meanwhile stops the walk, nothing changed on it;
a VM with a running grant whose lease ends more than `--wait` seconds from now, by the VM's own clock
(`lease_remaining_seconds`: the run's `timeout_seconds` plus `lease_grace_seconds` from its start, the latest it can
end), is skipped at once and not drained, with that grant named (a resumed first VM is not checked). Otherwise it
drains the VM (reason "rolling update"; a drain of another owner that came in between is refused by the server,
and the walk stops with nothing changed), runs `drain --status` every `--poll` seconds (default 30) until no grant
has a run under way or about to start (state `running` or `offered`), printing the grants it waits for (id, task,
state, deadline) on the first poll and again only when the set of awaited grants changes (a grant id or a state; a
changed deadline alone is not printed). A grant whose run is over (`exited`, its owner has not fetched the results
yet; or released or expired with its cleanup pending) has no running container and only files under `runs/`, which
an install does not touch: the script does not wait for it and says how many there are. Then it runs `install.sh`,
checks that `hello` names the versions of the pyz it installed and that `status` answers, and undrains it with its
token. While the walk's drain holds, nobody but the walk (or `undrain --force`) can lift it, so no new grant comes
during the install.

`--wait` (default 3600) counts on the monotonic clock from the drain, which runs a gc pass; no sleep goes past it,
a remote call under way is not cut short, and an empty answer counts only when it arrives within `--wait` (its
time is taken as its ssh ends); with `--wait 0` the first answer after the drain is the check of a VM that is
already empty, and installs it when it is. No poll is made in the last second of `--wait`: its answer would come
too late to count, so the VM is skipped then. Whether a running grant can end within `--wait` is decided once, before the drain, by its
`lease_remaining_seconds`. When a VM is not
empty within `--wait`, the script lifts its drain, names the VM as skipped and goes on with the next one. INT or
TERM while it waits for a VM's grants lifts its drain the same way and ends the walk; a second signal does not cut
that undrain short, nor does Ctrl+C, which reaches the undrain's ssh too (it runs with INT and TERM ignored). A
script started in the background by a shell without job control ignores INT: stop it with TERM. INT or TERM from
the install on lets the step under way end (`install.sh` is not cut short when only the script gets the signal),
then stops the walk with that VM drained by it, as below. A skipped VM, and one interrupted while the walk waits
for its grants, is not updated and not drained by the walk; one interrupted from the install on stays drained by
the walk, its files may already be the new ones (`install.sh` may have ended) and its versions are not checked:
go on with `--resume TOKEN`. Either way the script exits 1. When the walk's drain is gone or another
owner's when the script looks at it or lifts it (someone used `undrain --force`, or drained it after that), the
walk stops and leaves the drain state as it is. When any other step after the drain fails (`install.sh`, `hello`,
`status`, the undrain), the script stops (exit 1): that VM stays drained by the walk, the VMs after it are not
touched, and the script prints the token for `--resume TOKEN` (listing that VM first) and the
`undrain --owner TOKEN` command. A failure before its drain says so and prints no undrain command: nothing of the
walk is to be lifted there. A drain request that fails without an answer may or may not have been written: the
script says so, and names the token to look for in `drain --status`.

While a walk runs, do not lift its drain with `undrain --force` and do not start a second walk with the same
`--resume TOKEN`. The walk installs after a `drain --status` that shows its drain and no grant with a run under
way; from that answer to the end of the install nothing but the drain keeps new grants away. A drain lifted with
`--force`, or a second walk with the same token that finishes first and undrains, lets clients start runs while
the pyz and `server.toml` are replaced. A server-side lock of the install, taken with the drain's owner and held
until the checks after it, is planned to close that window.
Drain, admission bookkeeping and the preparation lock belong to
one root: a second root on the same VM (a staging one) has its own, but shares the
host's capacity and Docker daemon, so for maintenance of the whole VM drain every root.

### The source store

Every `gc` pass on a server that supports the source store cleans it, whether the root enables the
store or not (`server/docs/protocol.md` §3 `gc`, key `source_store`). The user timer runs this pass
periodically. A pass also runs after each `acquire` and, while the image store's snapshot is stale
or a live grant is past its deadline, with `status`.

- **An idle VM without the timer.** Run a pass as the server's SSH user with
  `python3 <root>/bin/progon-server.pyz gc --protocol 1 --root <root>`.
- **Equal values.** Give `source_keep_seconds` and `source_store_max_bytes` the same
  values on every root that names the same `source_store`: each root's pass applies its
  own, so the stricter one acts.
- **Turning it off.** Set `source_store_enabled = false` on every root. No root adds to the
  store any more; one `source_keep_seconds` after its last use (default a day) the first
  `gc` pass of any root removes its contents and then the store itself. A store that holds
  anything is never removed whole.
- **Something else in the store.** A store that holds anything its layout does not name
  (protocol.md §2 "Source store"), say a file put there by hand, is left whole: `gc`
  answers `source_store: {unusable: foreign}` and removes nothing in it (a grant that ends
  still ends its own operations of the store). Move the stranger
  out, and the next pass cleans the store again.
- **Changing the path.** The server keeps no former paths: once `source_store` changes,
  nothing cleans the former directory. Set the new path on every root of the server user.
  Then note on each root the grants live at that moment: `python3 <root>/bin/progon-server.pyz
  drain --status --protocol 1 --root <root>` lists them in `grants` (`grant_id`) without
  draining the root. Run it again until none of the noted ids is listed on any root (each
  ends by its release or its deadline), or drain the roots until `empty` is true. Then remove
  the former directory by hand (`rm -rf <former source_store>`).
- **Before a rollback.** A server older than the source store does not know it, and its
  `gc` leaves it as it is. Before the last root of the server user goes back to such a
  server, drain the roots until they are empty (`python3 <root>/bin/progon-server.pyz drain
  --protocol 1 --root <root>`, then `drain --status` the same way until `empty` is true),
  then remove the store by hand
  (`rm -rf <source_store>`).

### Periodic image collection

Each root's timer runs `gc --scheduled` under the same SSH user. It waits up to two minutes for the root's
`state/gc.lock`, also used by background passes from `acquire` and `status`. If it stays busy, the journal's
GC result shows `skipped: gc_running` and the path of the root in `holder_root`. The installer updates the
existing service and timer for the root on upgrade. Enable lingering for the SSH user as in §2 and re-run the
installer if the user manager was unavailable.
`systemctl --user list-timers 'progon-gc-*'` shows the timers. To move a root to another scheduler or retire the root,
identify its timer from the service's command and run `systemctl --user disable --now <unit>.timer`. Set
`PROGON_INSTALL_GC_TIMER=0` on future installs to skip setting it up again.

A pull keeps its original image ID and digest. Progon first records ownership when it observes a new ID from
its pull, with the exact repository references and Docker's tag timestamp when available. When refreshing the same
image, Progon can extend this record with the digest reported by its pull if the previous references and timestamp
match its ownership proof and the inventory contains the image ID. If the inventory is unavailable but the daemon
identity is verified, a successful refresh can advance the timestamp when the ID and every proven reference stay
the same. Build outputs carry
a root label. Classic grant-private builds also carry a grant label. The periodic collector checks age and
available space on the Docker image filesystem, starting with the
oldest eligible image. It defers a turn while a registered root has a live or closing grant. Images used by
stopped containers, images with extra references and images of unproven origin are retained. The legacy recovery
pass also removes proven dangling grant build steps using retained history and the original creation command.
It can reclaim a finished grant's steps while other grants are active. It checks recorded peer ownership and
the classic build fence independently of image store housekeeping. The timer logs the `legacy_recovery` result,
including a skip or error when it cannot proceed. `gc --dry-run` includes the latest recorded result when available.
When scheduled legacy recovery has candidates to remove, it gives current classic builds up to two minutes to
finish while new classic builds wait to enter the shared cache. Background GC passes still try these locks
without waiting. Older roots keep the original build fence. Their builds can still enter during the wait and
defer recovery until a later turn.
During that wait, the scheduled pass keeps this root's GC lock. It also keeps this root's preparation lock once
taken, so a newly requested pull, build, commit or load may wait for it.
While the GC lock is held, a grant that expires after the initial grant scan may continue to occupy quota until
the next pass. Space shown by `status` may also stay lower until GC refreshes the image-store snapshot.
If a grant's deferred image ancestry checks exhaust the cleanup turn, `gc` reports the affected grant and
ancestor image IDs under `build_cache.ancestry_budget_deferred`.
The classic Docker image store can omit the tag timestamp. A named pull with an absent or changed timestamp stays
because another client could have pulled the same ID and name again. `owned_images.retained_unproven_pull` in `gc`
and `gc --dry-run` counts images this check alone kept in that pass, when the count is nonzero.
Reusing a derived BuildKit image can restore a missing usage mark when its labels match the deriving root and
the expected base image. The periodic collector checks these recorded IDs individually, using each image's live
labels and references, so a busy Docker inventory does not stop cleanup of marked builders.

Progon inspects the image immediately before unforced removal by ID with `--no-prune`; an external Docker
client can still lose a single tag it adds between those operations. Operators who need the periodic collector
to report candidates only can set `image_gc_mode = "dry-run"`. Run `gc --dry-run --protocol 1 --root <root>`
for a read-only observation. Its legacy inventory count is a set of candidates for further verification.

### Rollback

Keep timer setup enabled during a rollback. The installer uses `gc --detached` if the server it installs
predates `gc --scheduled`. If timer setup is skipped, update or disable the existing timer before restoring an
older server.

A server older than project images (its `acquire` names no `image_build` feature) builds none:
clients with an `image_build` profile take the VMs that do. Two things the newer server kept stay on
the VM. The key images `progon-image:<key>` on the Docker daemon outlive grants on any version: no
release, expiry or gc removes them, only the newer server's eviction. The image store (`image_store`,
default `$HOME/.local/state/progon-image-store` of the server user) is a cache whose contexts,
roots and attempts the newer server's gc reclaims; the older server's gc does not know it, so what
was in it at the rollback stays until removed. Choose one of the two:

- remove them, as the server's SSH user, once no root on that Docker daemon runs a server with
  project images (drained and empty, as for an upgrade). Each tag goes by its name, unforced, so an
  image that another name still holds stays:

  ```sh
  docker image ls --filter reference=progon-image --format '{{.Repository}}:{{.Tag}}' | xargs -r -n 1 docker image rm
  rm -rf <image_store>
  ```

- or keep them and accept two things. The server's SSH user, like anyone with access to the Docker
  daemon, can read, run, retag or remove the key images directly (the SSH trust model, §1). The
  older server's broker does not reserve the repository `progon-image`, so to a run the key images
  are ordinary local images of the daemon under its ordinary rules: a run reaches one only through
  an image its own grant prepared (a profile `image` that names a key image is taken like any local
  image), never tags it, and never removes an image another grant may use
  ([SECURITY.md](../../SECURITY.md)). A newer server installed again later
  takes back what is left: a key image without its record, or a record whose image is gone, is
  built again, never adopted.

Clients update themselves: before a run, an installed client asks the VMs' `hello`
and replaces itself with a newer `ROOT/dist/progon.pyz` when it may (rules:
[configuration.md, "Updating progon"](../../client/docs/configuration.md#updating-progon)).
A server of another protocol refuses every command with `client_outdated`, whose
`details` name the protocol and the client it serves; the client turns that into a
line naming `progon update`.
