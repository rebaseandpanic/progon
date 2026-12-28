# progon-server

The VM-side part of progon: quotas and grants, the Docker broker, image
preparation, transfer of sources and results, cleanup. The client is
the progon CLI (`../client`), the only caller.

## What it is

`progon_server/` is a one-shot command line, run over SSH as `python3
<root>/bin/progon-server.pyz <command> --protocol 1`; every command prints one JSON
object (contract: [docs/protocol.md](docs/protocol.md)). The root is the parent of the directory holding
the pyz; site data comes only from `<root>/server.toml` (keys: [docs/install.md](docs/install.md),
section 3, and [docs/protocol.md](docs/protocol.md) §2). There is no daemon and no cron job: `gc` and
`drain --status` run the cleanup of expired grants (and move the facts of finished grants into the run history,
`state/history/`, before their records are deleted; protocol §2) and clean the shared image store's cache (protocol §4 "Lifecycle"; key images go only by eviction, below), `acquire` starts it in the background (`gc --detached`), and so does `status` while the image store's snapshot of evictable space is missing or stale (protocol §4) or a live grant of the root is past its deadline or the root holds its limit of wait announcements (1024, protocol §2 `state/waits/`; the pass sweeps the expired ones), a command on a grant past its deadline ends that grant, and a
grant's broker process lives as long as the grant. On an idle VM a grant whose client died therefore stays until
the next of these calls, or until the operator releases it by its id: `release --grant ID --force --reason TEXT`
(no token; the grant's events keep the reason, `operator_release`).

`status` also shows the pool, so a client sees what a VM is busy with: `now` (the moment of the answer, on which the
room and the deadlines are counted), `host` (the 1-minute load average, the cores, the memory and the root's
filesystem, from the same sample as `room`) and `grants`, the live grants of the root of every owner (owner,
project, repository, kind of run, state, whether past a deadline, the request key's hash, the budget, the moments and
the run's timeout; never the task, a token, the spec or a path). A server that gives them names `pool_status` in
`features` (protocol §3).

A refusal for disk (a preparation step's `insufficient_disk`, an image step's `image_insufficient_disk` or
`image_disk_full`, each once what could be evicted went), and a pull, build, commit or load the daemon failed for lack
of space, and an `acquire` short of disk alone on a root without live grants (at most hourly), is noted for the VM's operator: `status` shows the root's
last one as `disk_refusal` (its code, moment, filesystem and numbers; `progon top` shows it), and each writes one
warning line to the host's log, `logger -t progon-server`, for an alert of the VM's log collection; `alert` says
whether it was written (`logger_missing` on a host without `logger`).

A client waiting for quota announces its wait through `status` (`--wait-*`, protocol §3), and `status` shows every
announcement of the root that has not expired as `waiting` (owner, project, kind of run, the request key's hash, the
budget, when the wait began and how long it has lasted), with `waiting_incomplete` when some may be missing. They
live in `state/waits/` (protocol §2), one per owner and request key, at most 1024 on a root and each for at most
300 s; the client withdraws its own, `acquire` withdraws the one of the grant it returns, and `gc` sweeps the expired
ones. They reserve nothing and never change admission. A server that takes them names `wait_announce` in
`features`.

`scripts/build-pyz.sh` builds `dist/progon-server.pyz`. `scripts/install.sh HOST ROOT
SERVER_TOML [CLIENT_PYZ [SERVER_PYZ]]` installs it (default: `progon-server.pyz` next to
the script, else `dist/`) with the client pyz (default: `../client/dist/progon.pyz`) and a local `server.toml` into a root on a VM,
each file renamed into place, then runs `hello` and `status` there; it refuses a
`server.toml` whose `runner_uid`/`runner_gid` differ from the ssh user's uid/gid on
the host (`PROGON_INSTALL_OTHER_RUNNER=1` allows it), a `server.toml` the server
would refuse (checked before anything is copied), and a non-empty directory that
is not already a progon-server root. `scripts/rollout.sh ROOT HOST SERVER_TOML
[HOST SERVER_TOML]...` updates a pool of VMs one at a time: drain with an owner token of its own, wait until
empty, install, check, undrain with that token. A VM with a running lease longer than `--wait` is skipped without a
drain; past `--wait`, or on INT/TERM while it waits, the walk lifts its own drain and skips the VM (exit 1); any
other failure after the walk drained a VM leaves that VM drained by the walk and prints its token for `--resume`;
a failure before that (the pool check, §7 of docs/install.md) changes nothing. Host requirements, a commented `server.toml`,
verification, a second VM and upgrades: [docs/install.md](docs/install.md).

A run's results are its `results/`; a run started with declared exports (`export_paths`, patterns under `repo/`:
the files a tool writes in the project as it goes) also gets those files of `repo/`, under `.progon-export/repo/`,
with the marker `.progon-export/export.json` last: what was declared, taken, skipped or changed while read, and
whether a limit cut the walk. `acquire` names the capability in `features`, and a client sends the key only to a
server that names it, so clients and servers of either age work together (protocol §3, "Declared exports").

A root that enables the source store (`source_store_enabled`, protocol §2) also takes a grant's sources as a manifest and the
contents the store lacks: `source-ask` answers what to send, `source-put` receives it, builds the tree from the store
and publishes it as `repo/` as `upload` does; `source-ask --publish` receives the contents the client offers after
the manifest and does that itself when the store holds every other content, one call instead of two. `acquire` names
`source_store` and `source_publish` in `features` while the store serves; one operation per grant, which the next `source-ask`, `upload` or the grant's cleanup ends (protocol §3, "Source store
operations"). Every `gc` pass of every root, whether it enables the store or not, cleans it by its own
`source_keep_seconds` and `source_store_max_bytes`: the leftovers of operations that are over, contents unused for
longer than the keep time, the least recently used unpinned contents above the ceiling, and the store itself once it
is empty and unused (`gc`'s key `source_store`; operator procedures: [docs/install.md](docs/install.md) section 7).

A client tells the server how its run ended with `report` (verdict, seconds it waited for quota, the owner's base,
test counters), with the grant's credential, before or after the grant's end; the record keeps it and the run
history gets it with the grant's facts. A server that takes it names `report` in `features` (protocol §3).

`stats [--since T] [--base B] [--full]` answers what the root did in a window (default 7 days): grants that ended,
verdict buckets, OOM and expiries, your grants, projects and repositories, distributions of wait, preparation and
run, capacity and peaks; `--full` adds the grants and the aggregates by name (project, repository, kind, base). It
reads the grant records and the run history without a lock, and a server that has it names `stats` in `features`
(protocol §3). `stats --week D` answers the pool's week instead, without listing a grant: the CPU·h requested and
the distribution of the quota wait for each of the 8 UTC days from `D`, the CPU·h of every project of the root over
the last 7 × 24 h, the static CPU capacity and how much of each window the sources cover; a server that has it names
`stats_week` in `features`.

`acquire --repository R` names where the run's sources come from; the grant's record keeps it, `status` shows it
with the caller's grants and with every live grant of the root, and `stats` groups by it. `status` and `hello` name `repository` in `features`, and a
client sends the key only to a server that does (protocol §3).

A grant acquired with `--image-build` builds its project images before `start` with `image-build`: `--begin` records
the stage (`state/image-stages/<gid>.json`) and starts its executor in a session of its own (`image-stage`), so a
broken connection does not stop it; the client sends the folders the server lacks (`--context`), follows the stage
with short `--poll` calls (each a heartbeat: 60 s without one stops it), reads the full logs (`--log`) and may
`--cancel`. A final key whose image is ready is present at once; what the stage's builds read (external bases,
neighbours' images) is pinned in the image store's `uses/` while the stage runs, the final image until release, and the stage's record, logs and outcome stay until then (protocol §3 "Image stage").
Release and expiry wait for the executor to end (within 30 s, else `cleanup_pending`) and then remove the builder's
container and network, the stage's records and the grant's `uses/`, `reserves/`, `claims/`, `source-claims/` and `source-writes/` lines; key images stay,
for the next run to find `present` (protocol §3 `release`).
Each folder is built by `buildctl` in a container of its own, `pg-<12>-imgbuild`, capped by the grant and with
no registry reachable; its image is loaded into the daemon and tagged `progon-image:<key>` only once its id is checked
(protocol §5 "Building a folder"). `start` of that final image's id runs it without its ENTRYPOINT and HEALTHCHECK,
each VOLUME a volume of the grant or, under `/work`, the same directory of the work directory (protocol §3 `start`).

Project images belong to the Docker daemon, not to a root: every root on the daemon, run by one uid, shares the image
store (`image_store` in `server.toml`, default `$HOME/.local/state/progon-image-store` of the server user; bound to
the daemon by the first `acquire --image-build`), which holds the key records and locks, the received folders, the
external images and neighbours a build reads in one OCI layout, and the disk reserve of every live grant of those
roots (protocol §2 "Image store", §4 "Disk reserves"). `status` says in `image_build{state, reason, hint,
evictable_mib, measured_at}` whether the VM can build project images, and its room counts what the store could
evict. Short of disk, the image steps and the ordinary preparation steps evict the feature's data on the filesystem
that lacks room (neighbour roots, external images, key images, folders' content), least recently used first, never
what a live grant of any root uses (protocol §4 "Eviction"). Eviction is how the server removes a key image; a key
whose image or record is gone (evicted, removed from the daemon, or a build that never completed) is built again
under the same key by the next stage that needs it (protocol §2 "Image store", records). `gc` never removes key
images: it cleans the store's cache, that is folders' content unused for `context_keep_seconds`, graphs and external images'
records unused for 90 days, a key's metadata 90 days after its record went, attempts no build reads, and the `oci/`
roots of keys without a record (protocol §4 "Lifecycle"). Through the broker the repository `progon-image`
does not exist (protocol §6).

A broker `docker build` and an `image_setup` build run in the classic builder, which leaves an untagged image for
each step; later builds with the same steps reuse them. The steps that carry the grant's label go with the grant;
the root records the steps under them its builds made in `state/build-cache.json`, and removes them least recently
used first: `gc` those unused for `build_cache_keep_seconds`, and a preparation or image step short of disk before
anything else, never an image another image is built on, a container uses or someone named (protocol §2 "Build
cache"). Admission counts the cache in `status` room as an estimate; an `acquire` that needs it gets it back first
and is admitted only on the free space measured after that (protocol §4).

`reclaim_image` and `buildkit_image` are tags on the host that anyone may remove:
the server pulls them (`linux/amd64`, the host's registry credentials) when they
are absent (protocol §3, §6).

A run's image given by a tag (`rust:latest`) is checked with its registry at most every `image_check_seconds`
(`server.toml`, default 3600) and pulled again when the registry has a newer one; a reference pinned by digest
never. The last check of each tag is `state/image-checks/` (protocol §5).

## Maintenance: drain a VM

Work that needs a VM without runs (a Docker or kernel upgrade, a `daemon.json` change) drains it first. On the VM,
as the server's user, for each root on it (`R` is the root, e.g. `/srv/progon`):

```sh
python3 R/bin/progon-server.pyz drain --protocol 1 --reason "docker upgrade"
python3 R/bin/progon-server.pyz drain --protocol 1 --status   # repeat until "empty": true
# ... the maintenance ...
python3 R/bin/progon-server.pyz undrain --protocol 1
```

From `drain` on, new grants are refused with `draining` (retryable): clients take the other VM, or wait in their
quota wait while every VM is drained or full, and show `vmN: draining (<reason>)`. Grants that exist run to their
end. `drain --status` runs a gc pass and prints `live_grants` (with `grants`: id, task, state, deadline and
`lease_remaining_seconds`, the lease left by the VM's clock) and
`empty`; a grant's lease bounds the wait. `empty: true` means no grant of that root holds a container, network,
volume or workdir. A VM with two roots (production and staging) is empty when both say so. The drain survives
restarts (`state/drain.json`); `status` shows it as `draining`. Leave no VM drained: `undrain` is the last step.

`drain --no-wait` acknowledges the recorded drain and starts garbage collection in the background. Use
`drain --status` to check whether the root is empty and see pending cleanups. If a drain gets no reply, inspect
the `draining` field of `status --owner TOKEN` before assuming either outcome.

`drain --owner TOKEN` gives the drain an owner (any token you choose; `scripts/rollout.sh` makes one per walk): a
`drain` or `undrain` that does not name the same owner is refused with `drain_owned` and the drain stays, so
nobody lifts or takes over a drain by mistake; `drain --status` shows `owner`. `undrain --owner TOKEN` lifts it;
`undrain --force` lifts any drain, whatever its owner: use it only for a drain whose owner is gone (a stopped
rollout prints its `--resume TOKEN` instead, which lets the next walk take its drain over).

## The end-of-run fence (`progon-quiesce`)

Inside a run with the broker, `progon-quiesce` (in the tools directory, needs the image's `python3`) talks to
the grant's broker. Each call prints one JSON line and exits 0, or exits 1 with the refusal code on stderr.

| Call | Meaning |
|---|---|
| `close` | atomic and final (no reopen): from its ACK the broker refuses the requests that create effects (container create/start/restart/exec, exec start, pull, build, commit, network and volume create, network connect) with `admission_closed`. Reads, removals, stops, kills and the quiesce calls stay allowed. Returns `closed_at` and `in_flight`; waits for nothing; idempotent |
| `wait [--timeout S]` | needs `close` (`not_closed`). Waits (default 300, at most 900) until no request admitted before the close and no preparation job of the grant is in flight. Refusals: `quiesce_timeout`, `quiesce_unknown` (a job in state unknown), `fence_uncertain`. Records `waited_ok_at` |
| `verified` | the project's attestation, after its own final verification. Checks the CURRENT state: closed, waited, nothing in flight, no running or unknown job, not uncertain, the protected run container (the grant's recorded run container, with `progon.role=run`) present and no other container of the grant in any state (`containers_remain`, `runner_changed`). Records `verified_at` |
| `status` | read-only: the three timestamps, `in_flight`, `uncertain`, job states, `containers` (`runner_ok`, `others`, `others_running`) |

A request counts as in flight from its entry into the broker until it ends with a definite outcome. A transport
failure after the request was sent to the daemon, a relay that did not end with the daemon's EOF, an unclassified
exception, or a broker restart with requests in flight sets `uncertain`; it is never cleared automatically and
refuses `wait` and `verified` for the rest of the run. `verified` proves the order close, wait, verified and that
the caller reached that point, not that the caller's own verification was right. State: `proxies/<gid>/fence.json`
and the journal `fence-journal.json`.

## Container networks through the broker

`docker inspect` of a container shows `NetworkSettings.Networks` as the daemon has it, with the grant's name prefix
dropped: one endpoint, one entry (`{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}` gives each address
once). The grant's default network stands in for Docker's `bridge` only by name: `GET /networks/bridge`,
`docker network connect ... bridge` and `--network bridge` reach it; a container's networks do not list it a second time
as `bridge`, so templates that range over the networks see each endpoint once.
`docker network connect NET C` for a container that is already on `NET` (a container is put on the grant network
at create) succeeds without changing anything when the endpoint already has the requested `--alias`es; other
aliases are refused (`already_connected`, 409): disconnect the container first.

## Exec, inspect and the CLI's processes through the broker

`docker exec -u` takes any user (`4321`, `4321:4321`, `nobody`); `--privileged` and added capabilities stay
refused. `docker inspect` and `docker ps` show bind sources as the run container sees them: `/work/...`, the
broker socket as `/var/run/docker.sock`, the tools as `/work/.progon-tools`, never a host path. A bind below
`/work/repo` or `/work/results` reaches the daemon as a subpath of a hidden bind volume of `repo/` or `results/`,
which the daemon resolves inside that directory at every start; the run container has both as mount points of their
own, so the run cannot replace them (Docker Engine 26.0 or newer for a path below them; protocol §6). The Docker CLI in
the run container runs as `/work/.progon-tools/docker-cli/docker`, so its processes are named `docker`
(protocol §6).
