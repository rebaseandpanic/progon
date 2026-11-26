# progon-server protocol 1

The contract between the progon client (`client/`) and progon-server (`server/`): the
layout of a root on a VM, the commands and their JSON, admission, image preparation and
the per-grant Docker broker. Code cites the sections as `protocol §N`. Installing a VM:
`server/docs/install.md`; the client's configuration: `client/docs/configuration.md`.

## 1. Overview

- progon-server is a one-shot CLI on the VM, run over SSH: no daemon, no cron job. Every
  control command prints one JSON object with stable error codes (§3).
- A run holds a grant: `acquire` is idempotent per `(owner, request_key)`; admission
  measures the VM's free resources minus reserves (§4); the client waits for room and
  picks the VM with the most room.
- A started grant has a lease: `timeout_seconds` of the runner spec plus
  `lease_grace_seconds`; past it the server stops and releases the grant, so a killed
  client does not leak one. Before `start`, every credentialed call (upload, image pull)
  refreshes the activation deadline, so a slow pull or upload does not lose the grant.
- The run container is created hardened (dropped capabilities, `no-new-privileges`, pids
  limit, labels, the runner uid, its ID recorded before start); after a crash the server
  reconciles by labels.
- A run that talks to Docker gets a per-grant broker (§6); image pulls and builds follow
  the preparation contract (§5).

## 2. Layout on a VM

```
<root>/                      e.g. /srv/progon (site data, from config)
  server.toml                server config (required)
  bin/progon-server.pyz      the server
  dist/progon.pyz            the client, for `progon update` / first install
  state/lock                 flock for admission, grant creation and the drain state
  state/drain.json           {reason, since}: present while the VM is drained (atomic write)
  state/grants/<gid>.json    one file per grant (atomic write: tmp + rename)
  state/preparation.lock     image preparation flock
  runs/<gid>/                workdir, mounted at /work in the run container
    .owner                   {grant_id, owner}
    repo/                    sources (upload)
    results/                 written by the run; runner.log added by the server
    home/                    $HOME of the run (netrc lives here, read-only mount)
  proxies/<gid>/             broker socket and tools
  cache/nuget/               shared NuGet cache
```

The root is the parent of the directory holding `progon-server.pyz`; nothing else
is hard-coded. A second root (e.g. `/srv/progon-staging`) runs side by
side for verification.

`server.toml` keys: `reserve.cpu`, `reserve.memory_mib`, `reserve.disk_mib`,
`activation_seconds` (900), `lease_grace_seconds` (600), `retention_days` (7),
`reclaim_image`, `runner_uid`, `runner_gid`, `logs_max_bytes`. Missing key → the
server refuses with `config_invalid` (no silent defaults, except the numbers in
parentheses which are defaults of the format, documented). One optional key:
`buildkit_image`, the pinned rootless BuildKit image of the per-grant daemon (§6, e.g.
`moby/buildkit:v0.35.1-rootless`); without it a runner spec with `buildkit` is refused with
`buildkit_unavailable` (exit 4).

## 3. Protocol

Transport: `ssh -o BatchMode=yes <host> python3 <root>/bin/progon-server.pyz <command> --protocol 1 [args]`.

- Control commands print exactly one JSON object on stdout: success `{"ok": true, ...}`,
  failure `{"ok": false, "error": {"code", "message", "details"}}`; `details` is an object
  (never JSON inside a string). Exit codes: 0 ok, 3 credential/ownership, 4 state,
  10 capacity/pending (retryable, except an `insufficient_capacity` whose `details.kind`
  says the request can never fit, below), 12 infrastructure, 2 usage. Argument errors are
  JSON too.
- Stream commands (`upload` reads stdin; `results` writes stdout) report errors as the
  same JSON on stderr with the same exit codes.
- Every command takes `--protocol N`. A mismatch → `client_outdated` (exit 4) with
  `details: {server_protocol, client_path: "<root>/dist/progon.pyz", client_version}`.
- Credentialed commands take `--grant G --token T` (token returned by `acquire`; stored
  on the server only as a hash).

| Command | Input | Output (`ok` payload) | Notes |
|---|---|---|---|
| `hello` | — | `server_version, protocol, client_version, client_path` | no lock |
| `status` | `--owner O` | `room{cpu, memory_mib, disk_mib}, capacity{cpu, memory_mib, disk_mib}, active_grants (count), own[...], draining` | 1 s CPU sample taken before the lock; `capacity` is the static capacity (total minus reserves); no other owners' grants; `draining`: `null`, or `{reason, since}` while the VM is drained (since 0.5.2) |
| `acquire` | `--owner --request-key --project --task --cpu --memory-mib --disk-mib` | `grant_id, token, workdir, activation_deadline` | idempotent per (owner, request_key); a drained VM refuses a new grant with `draining` exit 10, `details{reason, since, retryable: true}`, but still answers the replay of an existing one; refusal `insufficient_capacity` exit 10 with `details{kind, retryable, resources, room, capacity, requested, holders[≤8]{grant_id, task, cpu, memory_mib}}`, `kind` as below |
| `image` | cred, `--image REF` [`--setup` `--network none\|grant`, stdin `{"run": [shell commands]}`] | `image_id, pulled (bool)`; with `--setup` also `image_tag, built: true` | pull if absent, preparation flock contract (§5); refreshes activation. Without `--setup` an image already in the daemon is answered at once (`pulled: false`) without the flock, admission or a job record, so a run whose image is cached never waits for another grant's pull or build (since 0.5.6). With `--setup` it then builds the runner image: `REF` plus the commands (1..32, 64 KiB), each run by `sh -c` as root, under the same flock, with the whole grant's CPU and memory and the network of `--network` (`grant`: the default bridge). The image is the grant's own `pg-<grant>/build:<job>` (removed with the grant); the client names it as `image` in `start`. Refusal `invalid_setup` (exit 2) for a bad command list |
| `upload` | cred, stdin tar.gz | `files, bytes` | safe extract into `repo/` (no absolute paths, no `..`, no links out, size cap from disk budget); creates `results/`, `home/`; refreshes activation |
| `secret` | cred, `--kind netrc`, stdin ≤64 KiB | `kind` | before `start` only; mounted read-only as `$HOME/.netrc` |
| `start` | cred, stdin JSON runner spec | `container_id, started_at, lease_deadline` | spec below; idempotent (same spec → same container) |
| `wait` | cred, `--seconds S` (≤ 300) | `state: running\|exited, exit_code, oom_killed, finished_at` | returns early on exit; the client loops (short SSH calls, no long streams) |
| `live` | cred, `--file REL` (repeatable), `--max-bytes N` | `state{...}, files{REL: {size, tail_b64}}` | read-only, no lock; paths relative to `results/` |
| `stop` | cred | `stopped` | stop timeout 10 s, then kill |
| `results` | cred | stdout: tar.gz of `results/` incl. `runner.log` | `runner.log` = container logs capped at `logs_max_bytes` |
| `diagnostics` | cred | `events[≤128], refusal_digest{groups[{error_code, http_status, count, last_event_time}], dropped}, containers[≤128]{container_id, name, image, state, exit_code, oom_killed, recorded_at, removed}, containers_dropped` | read-only; allowed after release while the grant file exists; `containers`: the last state of each container of the grant, inspected live while it exists, else as recorded by the last reconcile, the broker's removal of it or the release (a container created and removed between those, e.g. `docker run --rm`, is not seen); `exit_code` is null while the container has not finished |
| `release` | cred | `state: released` | stop containers, broker, gateway, relay; remove networks/volumes by label; NuGet publish; reclaim + remove workdir; idempotent |
| `gc` | — | `removed[...]` | operator/cron-free: also run implicitly inside `acquire` |
| `drain` | [`--reason TEXT`] (1..200 printable characters) | `draining, reason, since, live_grants, empty, grants[{grant_id, task, state, cleanup_pending, deadline}], gc_pending[{grant_id, code}]` | operator command, no grant credential (since 0.5.2): from now on `acquire` refuses new grants with `draining`; every existing grant keeps working to its end (upload, start, wait, release, gc, broker). Idempotent: a second drain keeps `since` and replaces the reason only when one is given. The state is `state/drain.json`, written under the global lock, so it survives restarts and an acquire either sees it or created its grant before it. The payload is that of `drain --status` |
| `drain --status` | — | as `drain` | runs a gc pass first (as `acquire` does), then reports; `live_grants` counts the grants not yet released or expired plus those whose cleanup is pending (`cleanup_pending`), `empty` is true when there are none: then no grant has a container, network, volume or workdir on the host. `grants` lists them; `gc_pending` names the cleanups the gc pass could not finish |
| `undrain` | — | `draining: false, was_draining` | operator command: `acquire` admits new grants again; idempotent |
| `preparation-clear` | `--job ID` | the cleared job | operator command, no grant credential: writes `failed` with `reason: operator_cleared` on an `unknown` preparation job under the preparation flock; refused with `job_not_unknown` otherwise (§5) |

`kind` of an `insufficient_capacity` refusal (`resources` names the resources concerned):

| `kind` | When | `retryable` | Client |
|---|---|---|---|
| `transient_shortage` | below the static capacity, but not within the room now (or too few free inodes) | true | may wait for capacity |
| `exceeds_static_cap` | above the static capacity of the host (total minus reserves) for some resource | false | stops waiting at once on this host |
| `measurement_boundary` | equal to the static capacity for some resource: measured use of a host is never zero, so it never fits | false | stops waiting at once on this host |

A request at or above the static capacity is refused with one of the two non-retryable
kinds even when the room would admit it at that moment. The client stops its quota wait
as soon as every host that refused for capacity refused with a non-retryable kind.

Runner spec (`start` stdin):

```json
{"image": "python:3.12.16-bookworm", "command": ["sh", "/work/repo/.progon-run.sh"],
 "cpu": 2, "memory_mib": 2048, "pids_limit": 512, "environment": {"K": "V"},
 "network": "none|grant", "broker": false, "gateway": false, "relay": false,
 "nuget_cache": false, "timeout_seconds": 900, "buildkit": {"cpu": 1, "memory_mib": 1024}}
```

Unknown keys → `invalid_spec`. `cpu`/`memory_mib` must fit the grant (Σ caps of the
grant's containers incl. broker-created ones). `buildkit` (optional, since 0.5.0) asks for the grant's
BuildKit daemon (§6) with these caps (`cpu` > 0, `memory_mib` ≥ 256); it needs `broker: true` and
`network: grant`, and the runner's caps plus the daemon's must fit the grant.

The run container runs as `runner_uid:runner_gid` and gets from the server, besides `environment`:
`HOME=/work/home`, `PROGON_GRANT_ID` (the grant id, the value of its `progon.grant` label),
`PROGON_SHARED_GID` (the server's primary gid, the only group the broker accepts in a container's
`GroupAdd`: `docker run --group-add "$PROGON_SHARED_GID"` gives a sibling container the runner's group),
with the broker `DOCKER_HOST` and `PATH` (tools first), with `nuget_cache` `NUGET_PACKAGES`, with `buildkit`
`PROGON_BUILDKIT_HOST` (`tcp://<daemon IP>:1234`), `BUILDX_BUILDER=progon` and `BUILDX_CONFIG=/work/home/.docker/buildx`. When
`runner_gid` is not the shared gid, the run container gets the shared gid as a supplementary group
(`--group-add`), so it always has it. `environment` may not set these names (`invalid_spec`).

Reclaim on release and expiry: when the workdir holds a directory of another uid (left by a
run container), a helper container from `reclaim_image` (network none, root with CHOWN and
DAC_READ_SEARCH only, 120 s) gives every directory back to the server uid before the workdir is
removed. `reclaim_image` is a tag on the host that anyone may remove: when it is absent, the server
pulls it (`docker pull --platform linux/amd64`, host registry credentials, bounded to 300 s, no
preparation flock), records `reclaim_image_pulled` and continues. A failed or timed-out pull fails
the cleanup with cause `reclaim_failed` and `details`: `image`, `reason` (from the pull's stderr:
`registry_auth_denied`, `registry_rate_limited`, `reference_not_found`, `local_disk_failure`,
`image_platform`, `registry_unreachable`, `unclassified`; or `pull_timeout`, `docker_unavailable`,
`absent_after_pull`), `pull_error` and the pull's bounded `stderr` when there is
one; the grant keeps `cleanup_pending` and the next release or gc pulls again (since 0.4.8).

Grant states: `offered` → `running` → `exited` → `released`; `expired` when the
activation deadline or the lease passes (the server then cleans up as in `release`).
Every command takes the grant through `reconcile` (label scan for that grant) first.

Operator commands (`gc`, `preparation-clear`, `drain`, `undrain`) take no grant credential: the trust boundary is
SSH access to the server's user on the VM, as for every command. A client never calls them.

## 4. Admission

`room = measured free − reserves − startup debt` per resource, with reserves
from `server.toml`. Disk room also subtracts the
unused part of disk budgets of live grants. No server queue: the client polls
`status`/`acquire` on all hosts and waits up to its `quota_wait_seconds`.

## 5. Image preparation contract

- A pull/build job is written to the grant only after `image_build_intent`.
- Pull/build/commit/load hold `state/preparation.lock` from publishing the job until the
  terminal result is stored. One exception (since 0.5.6): the `image` command without
  `--setup` answers an image already in the daemon without the flock and without a job
  (nothing is pulled; a job record would only make the image one of the grant's, and the
  runner image is shown to the broker through the run spec and the run container). A broker
  pull keeps the record, so the run sees the image it pulled.
- Recovery only by the holder of that flock, and only of `running` jobs. A build or
  commit runs inside the request holding the flock and records `holder: "inprocess"`
  plus a request token, not a pid; a `running` in-process job is abandoned (the flock
  holder is never that request) and becomes `failed`. A pull records its `docker pull`
  child's pid and start ticks: no pid, a dead pid or different start ticks →
  `failed`; a live pid whose ticks were never stored is left alone. No kill, no lock
  removal.
- `unknown` (native outcome not observed) is never rewritten by recovery: the daemon
  operation may still run. It blocks preparation on the VM until the operator runs
  `progon-server preparation-clear --protocol 1 --job ID` (no grant credential;
  refused with `job_not_unknown` unless the job is `unknown`), which writes `failed`
  with `reason: operator_cleared` under the flock and prints the cleared job.
- `preparation_pending` (exit 10) names the blocking job in `details`: `job_id`,
  `kind`, `image`, `grant_id`, `state`, `started_at`.
- Release and expiry do not take that flock: a pull or build of another grant may
  hold it for up to its deadline, and must not delay or fail them. Before the broker
  cleanup they close the grant to preparation (`closing` in the grant record; the
  broker and preparation treat the grant as closed), run the recovery above only if
  the flock is free at that moment, and refuse `preparation_pending` while the grant
  has a pending job (the grant keeps `cleanup_pending`; an expiring grant becomes
  `expired`; gc retries). A pull, build or commit checks that its grant is open after
  it has written its intent, so either the release sees the job or the job ends
  `failed` with `grant_closed` before any native work. One cleanup of a grant runs at
  a time: a second one is refused with `cleanup_pending`, cause `cleanup_running`.
- A `docker pull` that exits non-zero fails with `image_pull_failed` (exit 12), message
  `docker pull failed (<reason>): <cause>` and `details`: `reason` (classified from the pull's
  stderr as for `reclaim_image`, §3: a registry refusal, a refused anonymous token included, is
  `registry_auth_denied`), `exit_code` and `cause`: the last non-empty stderr line on one line,
  without the `Error response from daemon: ` prefix, with URL credentials, query strings, `Bearer`/`Basic`
  credentials, `token=`/`password=`-style values, JWTs and personal tokens replaced by `***`, at most
  300 characters (`: <cause>` is left out when stderr is empty). The `image` command (§3) refuses with
  that error; a broker pull (`POST /images/create`, §6) writes `image_pull_failed: <message>` as the
  stream's error, which the Docker CLI prints, and records it as a `broker_refusal` diagnostics event
  (http status 503, message `POST /images/create: <message>`) (since 0.5.3).
- A build that fails fails with `image_build_failed` (exit 12), message `Image build failed: <cause>` (the
  daemon's stream ended with an error) or `Docker refused the build: <cause>` (an HTTP error, with
  `details.http_status`), and `details.cause`: the daemon's error message on one line, sanitized and bounded
  as a pull's cause. A broker build (`POST /build`, §6) streams the daemon's output, its error line included,
  then `image_build_failed: <message>`, and records it as a `broker_refusal` diagnostics event (http status
  503, message `POST /build: <message>`) (since 0.5.5).

## 6. Broker

Per grant, started by `start` when `broker: true`, a process in its own session,
liveness by pid + `/proc` start time + cmdline; stopped by `release`/expiry. Socket
`proxies/<gid>/docker.sock`, mounted into the run container with a `docker` shim and
the compose plugin. Policy: an allow-list of Docker API calls, a create policy, Σ caps over the grant's
containers, and the grant's labels on every object. The broker hides foreign images
(`/images/json` lists only images in use or pulled by the grant, plus the runner image) and
filters `/info`. With `gateway`, `ExtraHosts: NAME:host-gateway` resolves to the gateway of
the grant's bridge instead of the VM's; with `relay`, the broker listens there at every port
the grant's containers publish (published on 127.0.0.1 only) and forwards to it, so
Testcontainers-style `<bridge gateway>:<mapped port>` addresses work within the grant.

The `docker` shim sends `docker build` (and, without `buildkit`, `docker buildx build`) to the broker as a classic API
build: with the run image's `python3` through the build transport, else through the real CLI with
`DOCKER_BUILDKIT=0`. The real CLI is the host's; when it cannot run in the image (a glibc build in a
musl image), the image's own `docker` further on PATH is used, and without one the shim exits 127
saying why. On `POST /containers/create` only a missing image answers 404: the Docker CLI takes any
404 from create for a missing image and pulls it again, so a missing network, volume or container
named by the request answers 400 (`not_found`).

### BuildKit daemon (runner spec `buildkit`, since 0.5.0)

The broker cannot give BuildKit features (OCI exporter, provenance and SBOM attestations, an OCI image
index): its builds are classic, and proxying the daemon's own BuildKit (`/session`, `/grpc`) is refused, since
its RUN steps would escape the grant's caps, network, quota and cleanup. A run with `buildkit` gets its own
daemon instead (`progon_server/buildkit.py`), created by `start` after the broker and before the run container:

- the container `pg-<12>-buildkit` from `buildkit_image` (pulled when absent, like `reclaim_image`: §3,
  failure `buildkit_failed` with `details.reason`), created by the server, not through the broker policy;
- labelled `progon.grant`, `progon.owner`, `progon.role=buildkit`, recorded in the grant's containers, so
  admission measures it and release, expiry and gc remove it; its state and cache live in the grant's volume
  `pg-<12>-buildkit` (same labels), removed with the grant;
- capped by `buildkit.cpu` and `buildkit.memory_mib` (memory without swap), pids 4096, core dumps off, under the
  daemon's default cgroup parent like every container of the grant: every RUN step runs in this container's
  cgroup and within these caps. The caps are the grant's: the server's budget check adds them to the runner's,
  and the broker counts the container in Σ caps of the grant;
- on the grant network only (no host network), listening on TCP 1234 there; RUN steps share its network
  namespace (the grant network with its egress). buildkitd starts without `--allow-insecure-entitlement`, so
  `network.host` and `security.insecure` are refused for every build;
- rootless BuildKit needs relaxed confinement, given to this one trusted container only (moby/buildkit
  `docs/rootless.md`): `seccomp=unconfined` (`unshare` for runc, snapshotter mounts), `apparmor=unconfined`
  (mounts), `systempaths=unconfined` (a fresh `/proc` per RUN step), and SETUID/SETGID without
  `no-new-privileges` (newuidmap/newgidmap carry file capabilities to map the build user namespace). Every other
  capability is dropped. RUN steps never run as host root (a classic build's RUN runs as host root). The host must
  allow unprivileged user namespaces; nothing is changed on the host for it. The broker's rules for the containers
  a run creates are unchanged;
- runs as the runner (`--user <runner_uid>:<runner_gid>`, since 0.5.5): the image's own user is uid 1000 with the
  subordinate ids 100000-165535, which on a host are whoever's they are there. buildkitd starts from an image
  derived from `buildkit_image`, `progon-buildkit:<16 hex>` labelled `progon.buildkit.base=<base image id>`, whose
  user `user` has the runner's uid and gid, owns its home and runtime directory and has as subordinate ids the
  first range the host's `/etc/subuid` and `/etc/subgid` allot to the runner user (by login name or number). A RUN
  step as root is the runner uid on the host; a step's other users are ids of the runner's own ranges. The server
  builds that image with `docker build --network none` when the host has none for this base, runner and ranges,
  records `buildkit_image_derived`, and reuses it afterwards (a host image like `buildkit_image`, kept). A runner
  uid or gid 0, or a range of fewer than 65536 ids, refuses `buildkit_unavailable` (exit 4, `details.reason`
  `runner_is_root` / `no_subordinate_ids`); a failed build is `buildkit_failed` with `details.reason`
  `derive_failed` and the build's stderr;
- ready when its log says it listens (30 s), else `buildkit_failed` with the exit code or the wait and the log
  tail. A grant whose release started meanwhile has the daemon removed and `start` refused.

The broker hides the daemon and its volume (`progon.role=buildkit`): to the run they look absent (inspect, exec,
stop, remove, network disconnect, mount, lists), a volume of that name cannot be created (`reserved_name`), and the
end-of-run fence does not count the daemon among the run's containers; its caps still count in Σ caps.

The tools directory then also holds the host's buildx plugin as `docker-buildx` (a static build: it runs in
musl images too). `docker buildx ...` runs it standalone against the daemon: on first use the shim creates the
remote-driver builder `$BUILDX_BUILDER` for `$PROGON_BUILDKIT_HOST` in `$BUILDX_CONFIG`. When that buildx cannot
run in the image, the image's own `docker buildx` is used, and without one the shim exits 127. `docker build` and
`docker compose build` stay classic broker builds. What works: the exporters that write a file
(`--output type=oci|docker|tar|local,dest=...`) with provenance and SBOM attestations; progon does not restrict
`--push` or registry caches (they use the run's own network and registry credentials). `--load` (and `type=docker`
without `dest`) loads the image into the daemon through the broker's `POST /images/load` (since 0.5.4, "Loading
images" below): the broker's `/info` names the image store kind (`DriverStatus` holds only its `driver-type`), so
buildx sends the OCI image index with its attestations to a containerd image store, and the run uses the image like a
classic build result. `--resource` (per-step limits, buildx 0.38) is refused by the shim (exit 2, since 0.5.4): measured with
`moby/buildkit:v0.35.1-rootless`, the rootless daemon has no cgroup per RUN step and does not apply it (a step held
300 MB under `--resource memory=64m`); every RUN step runs within the daemon container's `buildkit.cpu` and
`buildkit.memory_mib`.

### Loading images (`POST /images/load`, since 0.5.4)

`docker load -i x.tar` and `docker buildx build --load` send an image archive; a loaded archive names its images
daemon-wide, so the broker never passes one through as sent (`progon_server/imageload.py`):

- the body is spooled to `proxies/<gid>/load/` (not mounted into any container, so the run cannot change it after the
  check), at most the grant's disk budget not used by its workdir (spools of the grant waiting for their load count
  too; spools of a grant run one at a time) and 16 GiB; beyond that `load_too_large` (413, `details.limit_bytes`);
- the archive (plain or compressed tar) must be an OCI image layout as Docker 25+ saves and buildx exports: only
  directories `blobs/`, `blobs/<alg>/`, regular files `blobs/<alg>/<hex digest>`, `oci-layout`, `index.json`,
  `manifest.json`, `repositories`; `oci-layout` and `index.json` required, 1..64 images in `index.json`, each a
  descriptor whose blob is in the archive. Links, devices, absolute paths, `..`, duplicate or other members (a classic
  `<id>/layer.tar` archive included) are refused before the daemon sees anything: `unsafe_load_archive` (400,
  `details{rule, entry}`); options other than `quiet` are refused (`unsupported_load_option`);
- the load is an image preparation job of kind `load` (§5: under the preparation flock, `image_load_failed` on
  failure). Every image of `index.json` is named `pg-<12>/load:<job>-<n>` (annotations `io.containerd.image.name` and
  `org.opencontainers.image.ref.name`); `manifest.json` keeps only those names, `repositories` is left out, so no name
  outside the grant's namespace is set and no tag of anyone else changes (blobs are content-addressed: a load adds
  content, it cannot alter another image). The name the archive gave an image (`io.containerd.image.name`, or a
  `org.opencontainers.image.ref.name` naming a repository), in the Docker CLI's form (`docker.io/library/own:1` is
  `own:1`; `:latest` also without its tag), becomes the grant's alias of it, as the tags of a build do: the run
  creates, runs, inspects, saves and untags `own:1` through the broker. An image without a name is the grant's by
  its id. Only this grant sees them (other grants get `not_found`);
- the answer is a stream like the daemon's: `{"stream": "Loaded image: own:1\n"}` per named image, `Loaded image ID:
  <id>` per image without a name; a daemon refusal is the stream's `error` (`image_load_failed: ...`) and a
  `broker_refusal` diagnostics event;
- release, expiry and gc remove every tag of the grant's namespace `pg-<12>/` by tag, unforced (after the labelled
  images of its builds): the image goes with its last tag, an image another tag still names stays.

The host CLI is installed in the tools directory as `docker-cli/docker`: a process is named after the file it
runs, so the CLI's processes show `comm` `docker` and the cmdline `/work/.progon-tools/docker-cli/docker <args>`
(the shim is a POSIX sh script and cannot set `argv[0]`; a probe matching `docker` by `comm` or by the base name
of the first word finds them).

Exec in an owned container may run as any user, `uid[:gid]` or `name[:group]` (`invalid_exec_user`
otherwise): root exec and creating a container with any `User` are allowed, so another user adds no power.
Privileged exec and `CapAdd` stay refused (`unsafe_exec`).

Create forces `no-new-privileges` on every container unless `HostConfig.SecurityOpt` holds
`no-new-privileges=false` (the Docker CLI's `--security-opt no-new-privileges=false`; the older
`no-new-privileges:false` is taken too): the broker then sends `no-new-privileges=false` to the daemon, so
setuid binaries (`sudo` in a test fixture) work in that container and in exec into it (an exec runs with the
container's setting). `label=disable` may be added; any other option, or one given twice, is refused
(`unsafe_hostconfig`, `details{field: SecurityOpt}`). Capabilities, users, mounts, devices and networks follow
the same rules either way; the run container itself always has `no-new-privileges`.

Container inspect and list present bind sources in the run container's paths, so they match what create
accepted and show no host path of the grant: a source under the grant workdir as `/work/...`, the broker
socket as `/var/run/docker.sock` (whichever socket path the request named: one container path stands for
all), the tools directory as `/work/.progon-tools`. This holds for `Mounts`, `HostConfig.Mounts` and the
sources of `HostConfig.Binds`. Named volumes keep the daemon's `Source`.

Container names (since 0.5.1): the daemon knows a container as `pg-<12>-<name>`, but Docker makes a container's name a
DNS name in every user-defined network it is on, so `docker run --name core --network n` answers as `core` there. The
broker therefore adds the caller's name as an alias of the container's endpoint in every network the caller named:
the network of `HostConfig.NetworkMode` and each `NetworkingConfig.EndpointsConfig` entry at create (after the
caller's own aliases, once), and the new endpoint of `POST /networks/{id}/connect`. Not on the default bridge
(`default`, `bridge` or no network named: the grant's default network stands in for Docker's bridge, where Docker
resolves no container names), not with `NetworkMode` `none` or `container:<x>`, and not for a create without a name.
`docker rename` does not change the aliases of existing endpoints (that needs a new endpoint). Container inspect and
list leave the daemon name out of an endpoint's `DNSNames`; `Aliases` show what the endpoint has.

`POST /networks/{id}/connect` for a container that already has an endpoint in that network (the broker
puts a container on the grant network at create) answers 200 without a daemon call when the endpoint
already has every requested alias (its `Aliases` and `DNSNames`; the container's own name counts as one). Other aliases are refused with 409
`already_connected`, `details{network, aliases}` (the missing ones): giving an endpoint new aliases needs a
disconnect and a new endpoint, which drops the container's connections and may change its address, so the
broker leaves that to the caller (`docker network disconnect`, then connect). Static addresses stay refused
on every connect.

Connections are admitted in two pools. Every connection takes a slot of the request pool
(64) while its request is read and decided. A request that streams (exec/attach start,
container wait, followed logs and streamed stats, events, pull and build output) then moves
to the stream pool (128) and frees its request slot, so streams never take the capacity of
short requests (create, start, inspect, list, remove, ...). 128 holds a compose stack of
about 20 services with `up` attached (attach and wait per service, events) and `logs -f`
beside it, with room for exec streams. A full pool is refused with HTTP 503
`broker_busy`, `details{pool: request|stream, limit}`, and recorded as a diagnostics event.
