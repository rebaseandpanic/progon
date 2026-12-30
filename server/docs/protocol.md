# progon-server protocol 1

The contract between the progon client (`client/`) and progon-server (`server/`): the
layout of a root on a VM, the commands and their JSON, admission, image preparation and
the per-grant Docker broker. Code cites the sections as `protocol §N`. Installing a VM:
[install.md](install.md); the client's configuration:
[configuration.md](../../client/docs/configuration.md).

## 1. Overview

- progon-server is a one-shot CLI on the VM, run over SSH or by the GC user timer. Every
  control command prints one JSON object with stable error codes (§3).
- A run holds a grant: `acquire` is idempotent per `(owner, request_key)` (a replay
  returns the same grant with a new token, §3); admission measures the host's free
  resources minus reserves (§4). The client reads every VM's `status`, leaves out the
  VMs that are drained or can never fit the request, tries the others with the most
  free memory (then CPU) first, and may wait for room up to its quota wait
  ([configuration.md](../../client/docs/configuration.md)).
- A started grant has a lease: `timeout_seconds` of the runner spec plus
  `lease_grace_seconds`; a grant past its lease (or, before `start`, past its activation
  deadline) is stopped and cleaned up by the next command that opens it or the next gc
  pass (`gc`, `drain --status`, the detached pass `acquire` starts, and `status` while the image store's snapshot
  is stale, §4), so a killed client does not leak one. On an
  idle VM nothing runs until then. Before `start`, `upload`, `secret`, `image`, the heartbeats of `image-build` and
  `start` itself refresh the activation deadline, so a slow pull, build or upload does not lose
  the grant.
- A grant acquired with `--image-build` builds the project's images from the folders of `.progon/images/` before
  `start` (`image-build`, §3 "Image stage"; §5 "Image folders", "Building a folder"). Its images are shared by every
  root on the Docker daemon through the image store (§2 "Image store") and evicted when disk is short (§4).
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
  state/drain.json           {reason, since, owner}: present while the root is drained (atomic write); owner
                             is the token of `drain --owner`, null (or absent: written by an older server) without one
  state/grants/<gid>.json    one file per grant (atomic write: tmp + rename)
  state/grants/<gid>.lock    flock of every read-modify-write of the grant
  state/grants/<gid>.cleanup flock of one cleanup of the grant at a time, made with the grant; the only lock of a
                             cleanup (nothing a run can reach is locked)
  state/grants/<gid>.open    present while the grant is open; a cleanup removes it first (an unlink needs no room),
                             so the grant is closed to preparation and gc finds the cleanup again when a full disk
                             kept the record from saying so (grants recorded with `open_file`)
  state/preparation.lock     image preparation flock
  state/preparations/<job>.json  one file per image preparation job (§5)
  state/build-cache.json     the root's build cache: the untagged images its builds made (below, "Build cache")
  state/build-cache-gc.json  the last image cleanup turn GC started (a grant id or "old-cache"), under preparation.lock
  state/grant-image-recovery.json   the last legacy grant-image scan and its remaining candidates, under grant-image-recovery.lock
  state/grant-image-recovery-report.json  the last recovery result reported by ordinary GC
  state/disk-refusal.json    the root's last refusal for disk: {code, at, at_epoch, fs, available_bytes, required_bytes,
                             grant_id, alert} (atomic write; §3 `status`, `disk_refusal`); a refusal replaces it
                             only when none later is there, compared under state/disk-refusal.lock (flock)
  state/acquire-disk-short.stamp  its mtime: when an `acquire` short of disk was noted there last (at most hourly)
  state/image-checks/<sha256>.json  the last registry check of a floating image tag (§5)
  state/image-stages/<gid>.json  the grant's project image stage: its request, session, progress and outcome (§3
                             `image-build`); `<gid>.run` the flock its executor holds, `<gid>/` its logs,
                             `<gid>.heartbeat` the latest poll heartbeat and activation deadline (may be lost in a VM
                             crash); all removed at the grant's cleanup (release, expiry), which holds that flock
                             meanwhile; what of them is there after it goes with the next `gc`
  state/uploads/<gid>/       0700: where `upload` unpacks the sources before publishing them as repo/, and the
                             replaced tree before it is removed; `source-<op>/` the manifest and the tree of an
                             operation of the source store (§3 "Source store operations"); never mounted into a
                             container; removed at cleanup
  state/history/             0700: the run history of the root (below), only the server's user reads it
    meta.json                0600, {enabled_at, months} (atomic write): when the history was enabled on this root,
                             and every month (`YYYY-MM`) a line was ever written to, recorded before its first line
    lock                     0600, flock of every write of the history; last in the lock order global, cleanup,
                             grant, history
    YYYY-MM.jsonl            0600, the lines of one UTC month, appended
  state/waits/               0700: the wait announcements of the root (§3 `status`, `wait_announce`); metadata only,
                             never the request key, the task or a token; lost with the root, like the rest of state/
    <sha256>.json            0600, one per (owner, request key hash), named by the sha256 of `owner \0 request key
                             hash` (atomic write: tmp + rename): {v: 1, owner, project, kind, request_key_hash, cpu,
                             memory_mib, disk_mib, started_at, written_at, expires_at}, by the VM's clock; at most
                             1024 such files on a root, expired ones until a `gc` sweeps them included; removed by
                             the caller's `status --wait-withdraw`, by an `acquire` with that request key once it
                             returns a grant, and by `gc` once expired or not valid
    lock                     0600, flock of every write of an announcement and of `gc`'s sweep, taken without waiting
                             longer than 2 s by the monotonic clock from the first try (retried every 0.1 s, no try
                             after the 2 s); no other lock is taken under it, and it is none of admission's, a
                             grant's or the history's: reading and withdrawing take no lock at all
    refused                  0600, empty, made by a refused announcement only; its modification time, set by the
                             kernel when the refusal is recorded, marks the root's announcements incomplete for 300 s
  runs/<gid>/                workdir, mounted at /work in the run container
    .owner                   {grant_id, owner}; read without blocking and only as a regular file ≤ 4 KiB (the run
                             can write /work), else the workdir is not the grant's: `ownership_mismatch`
    repo/                    sources (upload); with the broker a mount of its own at /work/repo (§6, binds)
    results/                 written by the run; runner.log added by the server; with the broker a mount of its own
                             at /work/results
    home/                    $HOME of the run (netrc lives here, read-only mount)
  proxies/<gid>/             broker socket and tools
  cache/nuget/               shared NuGet cache, filled by the operator only (§3, `nuget_cache`)
```

The root is the parent of the directory holding `progon-server.pyz`, unless a command
is given `--root DIR`; nothing else is hard-coded. A second root (e.g.
`/srv/progon-staging`) runs side by side for verification. Drain, admission bookkeeping
and the preparation flock belong to one root; two roots on a VM share its CPU, memory,
disk and Docker daemon without seeing each other's grants.

A refused wait announcement sets `waiting_incomplete: true` in its own `status` reply
even if the refusal marker cannot be written. Other observers get the 300 s signal
when the marker was persisted. A later `status` cannot recover an unrecorded refusal
after storage access returns.

`server.toml` keys: `reserve.cpu` (number ≥ 0), `reserve.memory_mib`,
`reserve.disk_mib` (integers ≥ 0), `activation_seconds` (≥ 1, default 900),
`lease_grace_seconds` (≥ 0, default 600), `retention_days` (≥ 0, default 7),
`reclaim_image` (non-empty string), `runner_uid`, `runner_gid` (integers ≥ 0),
`logs_max_bytes` (≥ 4096), `image_check_seconds` (≥ 0, default 3600: how often a floating image tag is checked
with its registry, §5; 0 on every `image`), `cpu_floor` (number from 0 to 1, default 0.5: the share of its granted
CPU a live grant past its startup window keeps in the admission room, §4; 0 counts only what it measurably uses),
`history_months` (integer ≥ 1, default 6: how many whole months the run history keeps a month after its last moment,
below), `context_keep_seconds` (integer ≥ 0, default 604800: how long the image store keeps a project image folder's
content after its last use, below), `source_store_enabled` (boolean, default false: whether this root uses the source
store, below), `source_fallback_bytes` (integer ≥ 0, default 33554432), `source_keep_seconds` (integer ≥ 0, default
86400: how long the source store keeps a content after its last use), `source_store_max_bytes` (integer ≥ 0, default
21474836480: the bytes gc keeps the source store below; 0: no cap), `build_cache_keep_seconds` (integer ≥ 0, default
604800: how long the root keeps an image of its build cache after its last use, below), and the periodic collector
settings `image_gc_mode` (`enforce` by default, or `dry-run`), `image_gc_keep_seconds` (default 604800),
`image_gc_min_free_mib` (default 15360, clamped to ten percent of the image filesystem), and `image_gc_budget_seconds`
(default 5, zero disables the collector). A required key that is missing or an
invalid key → `config_invalid` (exit 12, `details{path, key}`); a missing, unreadable or
non-TOML file → `config_invalid` with `details{path}` only. One optional key:
`buildkit_image`, the pinned rootless BuildKit image of the per-grant daemon (§6, e.g.
`moby/buildkit:v0.35.1-rootless`); without it a runner spec with `buildkit` is refused with
`buildkit_unavailable` (exit 4). One optional boolean: `run_network_ipv6` (default false): a grant network (runner
spec `network = "grant"`) is created with `--ipv6`, a ULA subnet the daemon allocates and IPv6 egress through its
NAT66, while the host has an IPv6 default route (`/proc/net/ipv6_route`: `::/0` up, not a reject route, through a
device other than `lo`); on a host without one the key changes nothing: grant networks stay IPv4 only, `acquire`
names no `network_ipv6` feature, a grant that creates its network records `network_ipv6_unavailable`, and `status`
answers `network_ipv6: "unavailable"`. A `start` that finds the grant network an earlier start of the
grant made with IPv6 tells the run IPv6 only while the host still has the route and the key is on; otherwise it
records `network_ipv6_unavailable`. A run container an earlier start already made (its create got no answer) is
started as it was made: the grant says what it was told, and the event says so when the route is gone. One optional
string: `image_store`, an absolute path (another value → `config_invalid`), the image store below; one more:
`source_store`, an absolute path (another value → `config_invalid`), the source store below. The protocol check
comes before the config is read, and `hello` does not read it.

### Build cache

A build of the classic builder (a broker `docker build`, an `image` with `--setup`; §5, §6) leaves an image for each
step under its result, without a tag; a later build with the same steps on the same parent reuses them (the daemon's
layer cache). The builder gives each build label a step of its own, in the order of their keys: from `LABEL
progon.grant` up the steps carry the grant's label and go with the grant (§6 "Loading images", release); the steps
under them carry no label of progon, except one the project gave through a variable or inherited from a base image
(a `progon.` label written out is refused, §6): with a value other than the grant's it changes nothing, the step is
one of the build's like the others. The root keeps the ones its builds made in `state/build-cache.json` (0600, atomic
write): `{format: 1, entries: {<image id>: {parent, created_at, used_at, bytes, fs}}}`, `parent` the image's `Parent`
(or null), the moments in epoch seconds by the VM's clock, `bytes` an estimate of what the step itself adds (its
`Size` less its parent's), `fs` the `st_dev` of the filesystem the daemon keeps its images on (or null); an entry of
an earlier version without `bytes` or `fs` counts nothing in the estimate below.

- Recorded under the preparation flock right after each build, a failed one too: from the build's result and from
  the image each of its stages ended with, as the daemon names them in the `aux` messages of its output (so the stages a
  multi-stage build leaves beside its result are walked too), for a failed build also from the last step of the stage it
  stopped in (the classic builder writes ` ---> <12 hex>` after each step: the lines count while each image has the
  one before it as its `Parent`, from the stage's first line on); a build whose daemon named no stage is walked from
  every step its output reported; each down the chain of
  `Parent`s to the first image with a tag or a digest reference (a reported step that has one is no start), at most
  100000 steps a walk (a bound against a broken answer, ending also at an image the record saw); an untagged step without the grant's `progon.grant` that the daemon created (`Created`) at or after the moment
  the build started is an entry used now, unless the output reported it as a cache hit (` ---> Using cache` before its
  line and no container run between, and the build had not reported it before without one: a later stage that hits a step
  an earlier stage of the same build made keeps it the build's; of the ONBUILD triggers a stage inherits, which share
  one line, the steps of the first as many as were hits). If an inherited ONBUILD trigger fails before the
  daemon reports the first image of the stage, any images committed by earlier triggers in that stage stay
  unrecorded. The daemon has supplied no image id from which the server can establish that they belong to the
  build. An older image, or a cache hit that is an entry already, is marked used now. `fs`
  is null when the daemon does not answer `docker info` right after the build: the steps are recorded all the same. A step the root's builds did not
  make is never an entry: a step of another root's or another user's build stays theirs, also when a build of this
  root reused it. The output also carries what the build's commands print: what comes between ` ---> Running in <id>` and the
  line that says that container was removed is a command's and counts for nothing; of several such
  lines for one container the last is the daemon's, which prints it after all of the command's output (a build cut
  short while its command runs can lack it, and then what the command printed counts of the unfinished stage alone).
  If the daemon delays that line until a later step because removal had to be retried, the server discards the lines
  since that container began, since the text also could have been printed by a command. A stage that later fails can
  leave those intervening steps unrecorded. Of a build that reports more than
  4096 steps no new step is recorded: which of them were cache hits is not known. A record that cannot be written (a full disk) does not fail the build; its steps stay unrecorded.
- The file is at most 64 MiB: a longer one would read as none. A build that finds it past nine tenths of that first
  removes entries, least recently used first, none started later than 10 s; steps that still do not fit are not
  recorded, and the entries there are keep.
- Removed least recently used first, and an entry only while no other entry names it as its parent (the steps above
  it go first): by id, unforced and with `--no-prune`, once an inspect right before shows neither a tag nor a digest
  reference; the daemon refuses while a container uses the image or another image has it as its parent (a later build
  of anyone that reused it), and the entry stays for a later pass. A missing image is dropped from the cache.
  When someone names an image, the cache drops its entry and the entries of its ancestors, leaving those images
  in Docker. As at release (§6), a tag someone adds between that inspect and the
  removal can go with the image: only a user of the daemon tagging an untagged step of the root's builds meets it.
- An untagged image of a finished grant that its release could not remove (a container of another used it) becomes an
  entry with `used_at` 0 in the next `gc` pass (§6 "Loading images"), so every later removal tries it first.
- `gc` removes the entries unused for `build_cache_keep_seconds`, at most 64 in a pass and none started later than 2 s
  after it began (§3 `gc`, `build_cache`), so the flock below is soon free again.
- An ordinary preparation step short of disk removes them, before the source store's and the image store's data, until
  the step fits (§4 "Disk reserves"); so does an image step short of its line on the filesystem the daemon keeps its
  images on (the root of the system's containerd, `root` of `/etc/containerd/config.toml` or `/var/lib/containerd`,
  when the daemon's image store is containerd and its `Containerd.Address` that one's socket; else its
  `DockerRootDir`; when the optional absolute path `docker_image_dir` in `server.toml` is set, it overrides
  this detection), before the source store's contents, and a step that falls below its line while it
  writes, before the watch stops it (`image_disk_full`). An ordinary step on a VM whose daemon keeps
  its images on a filesystem other than the root's first removes them there too, until that filesystem has the
  step's threshold free (§5), never refusing for it. A grant event `build_cache_evicted` names what went:
  `details{removed, kept, freed_bytes}`.
- Written, and its images removed, only under the root's preparation flock: a build holds it; `gc`
  and an `acquire` take it without waiting, an image step or a load short of disk waits up to 5 s for it (longer than a
  `gc` pass holds it; an image step that materializes an external image already holds it, §4,
  and reclaims under it), and they leave the cache as it is while another holds it (`gc`:
  `build_cache{skipped: preparation_busy}`). Nor is anything removed while a classic build of another root on the
  daemon runs: it may have found a step of this root in the layer cache and be about to build on it. A build holds the
  image store's `builds.lock` shared from its admission to its end. Removal tries it exclusive once and leaves the
  cache as it is when the lock is held (`gc`: `build_cache{skipped: builds_running}`) or the store or lock cannot
  be verified or opened (`build_cache{skipped: build_lock_unavailable}`). A step short of disk goes on to the other
  stores, and may be refused. Grant image cleanup also defers untagging
  and adoption when this lock is unavailable. A root with no store path and no daemon store binding can still clean
  its cache. A server before it takes no such lock. `status` and the first check of an `acquire` read the file without the
  flock (it is replaced atomically) for the estimate they count in disk room (§4).

### Image store

Images built from a project's Dockerfile (key images, `progon-image:<key>`, `<key>` 64 lowercase hex digits) belong
to the Docker daemon, not to a root: every root on the daemon finds them, waits for their builds and records their use
through one directory, the image store: `image_store` of `server.toml`, by default
`$HOME/.local/state/progon-image-store` of the server's user. Every root on the daemon runs as one uid and names the
same directory.

```
<image_store>/               owned by the server's uid, writable by nobody else (made 0700 when absent)
  format                     `1`; another value is a store of another format: never read or changed
  anchor.json                {daemon_id, path}: the daemon (`ID` of `GET /info`) the store serves and its own path
  daemon.json                {image_store: containerd|classic, checked_at}: the daemon's image store, as the latest
                             `acquire --image-build` saw it; a classic one counts for 600 s (§3)
  health.json                {builder{ok, at, message}}: the latest start of a builder (§3)
  inventory.json             {measured_at, filesystems[{st_dev, evictable_bytes}]}: what eviction could free (§3)
  keys/<key>.json            the record of a key image: {key, image_id, ...}
  keys/<key>.lock            flock held by the build of the key: its holder alone builds it
  keys/<key>.attempt         the attempt `<a>` at the key that holder runs; only that attempt publishes (§5)
  keymeta/<key>.json         {key, config_digest, onbuild[], ...}: what the key's result is made of; kept when its
                             image is evicted
  externals/tags/<h>.json    {ref, manifest_digest, config_digest, checked_at}: the registry's latest answer for an
                             external reference, `<h>` the sha256 of its normalized name (below)
  externals/manifests/<x>.json  {config_digest, onbuild[], size, image_digest}: what the image of manifest
                             `sha256:<x>` is made of, known once its config has been read; `image_digest` is the
                             linux/amd64 image manifest that stands for it in `oci/` (`sha256:<x>` itself, or the
                             child of a multi-platform index pinned by its digest); both outlive the image's bytes
  externals/incoming/<r>.tar an image's export while it is added to `oci/`; never read
  externals/locks/<x>.lock   flock of the materialization of the image of manifest `sha256:<x>`, for every root
  contexts/<x>/              a received image folder of tree `sha256:<x>` (§5 "Image folders")
  contexts/meta/<x>.json     {tree, graph, counts, dockerfile_ignore}: folder metadata; kept when the folder is evicted
  contexts/incoming/<r>/     a folder while it is received; never read
  ledger.lock                flock of the disk ledger
  builds.lock                flock: shared by every root's classic builds while they run, exclusive while a root removes
                             steps of its build cache (§2 "Build cache")
  builds-admission.lock      flock: shared while a classic build enters builds.lock, exclusive while scheduled legacy
                             image recovery waits for builds.lock (§4)
  evict.lock                 flock: shared while an image is handed out or protected, exclusive while one is evicted
  reserves/<r>-<gid>.json    {grant_id, root, fs, budget_bytes, used_bytes, updated_at, marker_path}: the disk
                             budget of grant `<gid>` of root `<r>` (below) on the filesystem `fs` (§4 "Disk reserves")
  claims/<r>-<gid>.json      {grant_id, fs, bytes, marker_path}: space that grant was admitted on (§4)
  source-claims/<r>-<gid>.json  {grant_id, fs, bytes, inodes, marker_path}: what of the source store that grant was
                             admitted on (§4 "Source store room")
  source-writes/<r>-<gid>-<op>.json  {grant_id, fs, bytes, inodes, marker_path, pid, start_ticks}: a write into the
                             source store being made for operation `<op>` of that grant (§4 "Source store room")
  uses/<r>-<gid>.json        {grant_id, root, images[], trees[], inputs[], marker_path, updated_at}: what grant
                             `<gid>` of the root `<r>` (the first 16 hex of the sha256 of its resolved path) holds:
                             its final image (`images`) until its release; the folders (`trees`) of its running
                             stage and what that stage's builds read (`inputs`: the digests of its external bases,
                             a pinned index's and its linux/amd64 image's, the ids of its neighbours' key images and
                             the `oci/` roots `key:<key>` of those), both emptied when the stage ends; one whose
                             `marker_path` (the grant's open marker) is gone holds nothing
  oci.lock                   flock of the `oci/` index
  oci/                       one OCI image layout of the images a builder reads by digest (below)
  attempts/<key>/<a>/        one build of the key (§5 "Building a folder"): `df/Dockerfile`, `policy.json`, `out/` and
                             its log `build.*`, removed when the build ends; a failed attempt that is still the key's
                             keeps only `outcome.json` (its error) and its log, which the stages that waited for it
                             read
```

Binding. The daemon marks the directory its roots share with a volume `progon-image-store` labelled
`progon.image-store.path=<path>` and `progon.image-store.daemon=<daemon_id>`. A bind (each `acquire --image-build`,
§3) first checks what is there, writing nothing: the directory, `format`, `anchor.json`, the volume's labels. Only then
does the first one make the directory. Binders lock the directory and repeat the checks. The first bind creates and
verifies the volume before writing `format` and `anchor.json` when absent. Binders at different paths on the same
daemon contend for the volume name. The winner writes its store metadata, and the other path can be left empty.
The store cannot serve, and the root does not build project images, when:

| Reason | Cause (`details.cause`) |
|---|---|
| `image_store_unusable` | the directory cannot be made or written (`unavailable`), is not a directory (`not_directory`), belongs to another uid (`owner`), may be written by its group or others (`mode`), has another `format` (`format`), its `anchor.json` is unreadable (`anchor_unreadable`), the server user has no home for the default (`no_home`) |
| `image_store_conflict` | `anchor.json` names another daemon (`anchor_daemon`) or another path (`anchor_path`); the volume names another directory (`volume_path`, also a volume without the label) or another daemon (`volume_daemon`) |

Nothing is changed in a store that cannot serve.

A failed Docker query leaves the binding unknown. A new acquire that cannot verify its disk ledger returns
`insufficient_capacity` (`transient_shortage`, empty `resources`, the Docker error code in `details.cause`)
before recording a grant. Classic builds still take the configured store's shared `builds.lock` if its files allow
it. Cache removal and cleanup that would need to infer image ownership from peer roots wait for a later attempt.

Writes. Every file is written whole to a temporary file next to it and fsynced, then published, then its directory
is fsynced. A file written once (`format`, `anchor.json`, a blob of `oci/`) is published by a link, so an existing one
wins and is never replaced; every other file (records, `keymeta/`, `daemon.json`, `health.json`, `inventory.json`,
`oci/index.json`) by a rename over the previous one. A failed write (a full disk, a crash before the publication)
leaves the previous file as it was; a temporary file left behind is never read.

Records. A key's image is ready only when `keys/<key>.json` reads (a regular file, a JSON object whose `key` is the
key and whose `image_id` is `sha256:` and 64 hex digits) and that id is the image under `progon-image:<key>`. A
missing, unreadable, empty or diverging record, or the tag without a record, is no image: the key is built again, and
an existing tag is never adopted.

Locks. Store locks are flocks of their own open files: a holder in another root, process or thread conflicts alike.
A wait tries a held lock again every second and stops within that second when what it waits for ends (a cancel, the
grant closing, the session lost, the stage's limit); a wait that ends in the lock checks that once more and lets the
lock go when it ended meanwhile. The order is a key's lock, then an external image's lock, then `evict.lock`, then
`ledger.lock`, then `oci.lock`; a store lock is taken after any lock of a root and no root lock while one is held.

External references. A build's external image is named as the builder names it: registry and `library/` explicit,
`:latest` when it has neither tag nor digest (`docker.io/library/alpine:latest`). Before any key is computed, each one
gets the digest of its linux/amd64 manifest and of that image's config, without layers and without any disk step:

| Reference | Registry (`docker manifest inspect --verbose`, the server user's credentials) | Outcome |
|---|---|---|
| pinned by digest | not asked | that digest |
| a tag answered within `image_check_seconds` | not asked | the recorded digest |
| a tag | answers | its digest, recorded with the time |
| a tag | `no such manifest`, or no linux/amd64 manifest | `image_base_not_found` (`details.ref`), whatever was recorded |
| a tag | anything else: network, 5xx, refused or unauthorized, no answer in 120 s | the recorded digest, `registry_checked: false`; without one `image_registry_unavailable` (`details.ref`) |

A reference pinned by digest keeps that digest as the key's input whether it names an image manifest or a
multi-platform index, so a build of the pin has the same key before and after its image is materialized. A pinned
index stands for its linux/amd64 child, which the daemon names once the pin is pulled: `GET /v1.48/images/<name>@<index
digest>/json?manifests=1` gives the image's target (`Descriptor`, which must be the pin) and the children of that index
(`Manifests`), of which the one available baseline linux/amd64 image is taken (none is `image_base_not_found`).
An absent variant or `v1` matches Docker's baseline export. Higher amd64 variants are excluded. The daemon is
asked rather than the registry because it is the copy that is exported, and the export of one platform holds that
child as its root without the index. The record of the pin names the child as `image_digest`; a later resolution of
the pin reads that record and asks neither the registry nor the daemon.

The registry's answer is a list of manifests, one per platform, or a lone manifest object. A list needs a linux/amd64
entry, including a list with only one entry. An empty list produces `image_base_not_found`. A lone object can omit
its platform. A lone object that names a platform must name linux/amd64.

An image of the daemon is never an external image. Of the references known to be reachable, the worst outcome stands,
`image_base_not_found` before `image_registry_unavailable`. An inquiry is a child process killed within a second
when the stage stops. It uses the server user's Docker configuration and credentials in a private CLI config directory
that excludes locally staged manifest lists. An image whose `externals/manifests` record is missing, or names another config, has unknown
ONBUILD triggers: its bytes are fetched before any key that depends on it is computed.

Materialization. An external image's bytes are fetched only when a build needs them and `oci/` lacks them: for a key
that is not ready, or for an image whose config was never read. The stage pins all resolved inputs and ready
neighbours in the chain before any materialization can evict. The readiness checks under the shared eviction lock
stop when the stage stops, including the checks before and after protecting an image. When the daemon provides a
pinned index's child, the stage pins the child digest before publishing its export.
Under the root's preparation flock and then the
image's lock in the store (`externals/locks/<x>.lock`; both waits end when the stage stops), which one root of the
daemon holds at a time: a root that finds the image's root and record there reuses it if its config matches the one
the registry named, when supplied. A mismatch is `docker_error`. Otherwise, when the image is missing,
with the grant's line free on the daemon's filesystem and the store's (§4 "Disk reserves", evicting there first when
short): `docker pull --platform
linux/amd64 <registry>/<repository>@<resolved digest>` as the server user (a moved tag changes nothing), in a child
process killed within a second of a stop; the image it stands for read from the daemon (above: the digest itself,
or a pinned index's linux/amd64 child); `GET /images/get` of that name to `externals/incoming/`, whose root must be
that image and nothing else (the image's referrers, attestations the daemon writes into the archive's index next to
it with the annotation `io.containerd.manifest.subject`, are not roots and are not stored); removal of that
name from the daemon at once, unless the daemon had it before the pull (an earlier or another grant's copy is never
touched); the config and ONBUILD triggers validated before the export is added to `oci/` as the root
`ext:<image digest>` (the linux/amd64 image manifest); then `externals/manifests/<x>.json` under the digest
resolved or pinned and, for a pinned index, under its child's digest too. A neighbour's image `progon-image:<key>`
is exported into `oci/` as the root `key:<key>` without a pull and without being removed. A pull the registry
answers with `manifest unknown` or with no linux/amd64 manifest is `image_base_not_found`; any other failure of it
`image_registry_unavailable`. A malformed daemon inspection or export index is `docker_error`.

The OCI layout `oci/`. One layout for every root on the daemon: external images and neighbour images a build reads
from it by digest; an image's blobs are stored once, whichever images share them. An image is put in from the archive
of `GET /images/get` (§3 "Saving images"), never by unpacking the archive over the layout:

```
oci/oci-layout               {"imageLayoutVersion": "1.0.0"}
oci/index.json               the roots: an image manifest's descriptor each (linux/amd64), annotated
                             `progon.root=ext:<manifest digest>` or `progon.root=key:<key>`
oci/blobs/sha256/<hex>       a blob, by its digest
oci/incoming/<w>.lock        flock held by a writer `<w>` while it adds an image
oci/incoming/<w>.json        {digests[]}: the blobs that writer needs, kept while its flock is held
oci/incoming/<w>/            its temporary blob files
```

- A root is an image manifest whose image config says `os` linux and `architecture` amd64, whether the manifest is
  named by its digest or chosen from the archive's index; a config of another platform or of none is refused. A
  registry's multi-platform index, whose other platforms the archive does not hold, is never a root: its linux/amd64
  manifest is. A manifest named by digest can declare an OCI or Docker image manifest media type. Omitting the media
  type uses the OCI image manifest type.
- Adding: under `oci.lock` the writer registers (its flock, claim and directory) and sees which blobs are missing; it
  writes those outside the lock, each to a temporary file, checked against its digest and size and linked into
  `blobs/sha256/` (an existing blob is never overwritten); then under `oci.lock` again it checks every blob of the
  image and syncs the blob directories and their parent entries before adding the root to `index.json` (written whole,
  as above). This includes entries linked by another writer. A root already in the index is kept;
  the blobs it lacks are written again. A key export is reused only when its manifest matches the key's current
  image id. A rebuild with a different id replaces the old descriptor atomically once the new export is complete.
- Removing roots and sweeping run under `oci.lock`; eviction and `gc` (§4 "Eviction", "Lifecycle") hold
  `evict.lock` exclusive around it. A root a build
  reads (`uses/`) is not removed. A blob goes only when no root of the index and no living writer's claim reaches it
  through the descriptors (index, manifest, config, layers), so a layer another image shares stays.
- An OCI copy that aborts drops its claim and reclaims the blobs it claimed that no root or live writer reaches.
  If cancellation stops the wait for the OCI lock during cleanup, the next collection can reclaim them.
- Recovery: whoever takes `oci.lock` next removes what a dead writer left (its flock is free): its claim, temporary
  files and directory, and a temporary `index.json`; blobs it linked without publishing its root reach nothing and go
  with the next sweep. The index therefore never names a missing blob.
- A missing `index.json` is an empty layout. One that cannot be read whole (a read error, larger than 4 MiB, not JSON,
  not an image index, a root that is not a descriptor of a manifest or index by its `sha256:` digest) is an error:
  nothing is recovered, added, removed or swept while it is so, since what it names is unknown; the holder of
  `oci.lock` reads the index before it recovers anything. An index that would be larger than 4 MiB is never written.
- The unique size of a root, what evicting it frees on the store's filesystem, counts its blobs that no other root
  and no living writer reaches.

### Source store

The contents of the files of the projects' sources, by their sha256, kept for every root of the server's user: the
directory `source_store` of `server.toml`, by default `$HOME/.local/state/progon-source-store` of the server's user.
Every root that names the same directory shares it. Its contents are never mounted into a container, never placed in
a workdir, and no command reads a content by its hash.

```
<source_store>/              0700, owned by the server's uid, writable by nobody else
  format                     `progon-source-store 1` and a newline: the store's mark
  objects/<2 hex>/<sha256>   a content, 0400; `<2 hex>` the first two digits of its sha256; its mtime is its last use
  last_use                   an empty file whose mtime is the last use of the store by any root
  ops/<r>-<gid>-<op>.json    {grant_id, root, op, kind: ask|fill, state: active|tombstone, marker_path, grant_path,
                             pid, start_ticks}: an operation `<op>` of grant `<gid>` of root `<r>` (the first 16 hex
                             of the sha256 of the root's resolved path); `pid` and `start_ticks` its writer, if any;
                             optional `asker_pid` and `asker_start_ticks` identify the request that began an ask
  incoming/<r>-<gid>-<op>/   what that operation receives, before it is checked
  quarantine/<r>-<gid>-<op>-<sha256>  a content whose bytes did not match its hash when that operation read it
  pins/<r>-<gid>-<op>/<sha256>  a pin: a hard link to the content
  evictable.json             {format: 1, fs, bytes, inodes, updated_at}: the estimate of what eviction may free on the
                             filesystem `fs` (`st_dev`) of the store
  evicted.json               {files, bytes}: what eviction removed since the last gc pass
  lock                       flock of every change of the store
  busy                       present while a change is made
```

Making it. Only a root with `source_store_enabled = true` makes the store, and only when its path is absent: a
directory `<source_store>.tmp-<12 hex>` beside it (missing parents are made 0700) receives the mark, the
subdirectories, `last_use` and the estimate, and is renamed into place while the path is still absent; a creation that
lost to a concurrent one removes its own directory and uses the store that won. A path that is there is never made
again, adopted or changed.

Fitness. The path must be absent, or resolve to a directory of the server's uid that its group and others may not
write, with the mark of this format, that is not the root, the root's `runs/` or `state/grants/`, or the image store,
does not lie in one of them and holds none of them. Otherwise the store is unusable, with a reason: `not_directory`,
`owner`, `mode`, `no_marker` (no `format`), `format` (another mark), `overlap`, `unavailable` (it cannot be read; the
server user has no home for the default). Nothing in an unusable store is written or removed; that is checked again under the store's `lock` before every change, and that lock is made only in a directory with the mark. `gc`, the one that removes, also reads the whole layout under the store's lock before it removes anything: a store that holds anything the layout above does not name (a temporary file `<name>.tmp-<12 hex>` of a record written whole is the record's; in `incoming/<r>-<gid>-<op>/` the files `fill.<12 hex>` and `<sha256>.<12 hex>`), or an entry of another type than the layout's, is unusable to it with the reason `foreign`, and its pass touches nothing in it, `busy` and the estimate included (read before a change left by a holder that died is counted again) and makes no `lock` in it when it has none; a grant that ends in the same `gc` still ends its own operations of the store, as its release does.

Contents. A content is written to `incoming/` while its sha256 and size are counted by the server, and linked into
`objects/` only when both match the ones it was sent for (else `source_mismatch`); an existing content wins and is
never replaced. A content is read with its sha256 counted again: one that does not match moves to `quarantine/`, no pin
holds it any more, and it is `source_missing` (as is one that is not there). What a content holds of the disk is its
allocated blocks (`st_blocks * 512`) and one inode. Every use of a content (found when asked for, read into `repo/`,
received, written by `upload`) sets its mtime, and that of `last_use`, to the time of the use; so does the start of an
operation.

Pins. A content with `st_nlink > 1` is pinned and is never evicted; one with `st_nlink == 1` may be. An operation pins
the contents it is going to read by hard links in its own `pins/` directory, so two operations pinning one content
hold it until both have let it go. An operation is dead when its record is a tombstone, its `marker_path` (its grant's
open marker) is gone, its writer (`pid` with `start_ticks`) no longer lives, or, for an `ask` operation, its grant
(`grant_path`) is `released` or `expired`, or waits past its `activation_deadline`; a grant record that cannot be read, a marker
that cannot be looked at, and a writer recorded without its `start_ticks` while a process has its `pid` keep the
operation alive. An ask whose request process exited and whose operation was never recorded on the grant is also
dead. A dead operation holds nothing: the first holder of `lock` that sees it (the estimate,
eviction, a new operation or pin, gc) removes its pins; a `source-put` that goes on with an operation whose writer ended keeps them in what it evicts itself. Each change of the store for an operation (a content received,
linked, pinned) goes through only while its record is active and names that operation (else `source_stale`); a content
being received is checked so before each block of at most 1 MiB is written.

The estimate. `evictable.json` is what eviction may free: the blocks and the number of the contents with
`st_nlink == 1`. Every change keeps it: a decrease (a pin, a content removed) is written before the change on the
disk, an increase (a pin removed, a new unpinned content) after it, so it is never more than the fact. `busy` is
written before a change and removed after it; the next holder of `lock` that finds it, or an estimate that cannot be
read, counts the estimate again from `objects/`. Eviction and the removal of pins make nothing before they remove
(a full disk is what calls for them): they remove `evictable.json` instead of writing `busy`, then the contents or
links, then write the estimate and `evicted.json` again; a disk still too full for that leaves the estimate to be
counted again by its next reader. The estimate of a filesystem (§4) first removes the pins of dead
operations, then reads the file under `lock`. Waiting for the lock, recovering a dead change, removing dead pins and
recounting share a 2 s budget checked between filesystem operations. An estimate that runs out of time, an absent
or unusable store, another filesystem or a store that cannot be read give 0. A recount interrupted before it
finishes can be retried by the next reader. Eviction under pressure removes contents no pin holds,
the least recently used first, until both the bytes and the inodes asked for are freed, and adds what it removed to
`evicted.json`.

Locks. `lock` is held for every change of the store; once held it is checked to be the file at `lock` on the disk,
and a store removed and made again while it was waited for is locked anew. The order is the locks of a root, then
`ledger.lock` of the image store, then `lock`; `evict.lock` of the image store is never held with it, and
`ledger.lock` is never taken under it. A failure of the store's input or output is `source_store_unavailable`: the
store is set aside and the command goes on as without it.

### Run history

The history keeps the facts of grants after `retention_days` has removed their records. It is enabled once per root
by the first command that reads `server.toml` (every command but `hello`): that command creates `state/history/` and
`meta.json` with `enabled_at`, the moment of that command by the VM's clock, before it does its own work. It does not
wait for the history lock and never fails or changes the command: while the lock is held or the file cannot be made
(a full disk), nothing is done and the next command tries again. A `meta.json` that exists is never rewritten. On a new
root the first such command is the closing `status` of `install.sh`; on an updated root it is the same `status`.

A line is one compact JSON object (UTF-8, non-ASCII characters as they are) ending in `\n`, with `v: 1` and `kind`.
Within version 1 fields are only added. A line is never cut: with text fields of ASCII within the limits of the
protocol it is at most 3 KiB, longer with multibyte characters or with the very large numbers `acquire` takes. The
file of a line is the UTC month of its moment.

Writers append under the history flock with `O_APPEND`: a file that does not end in `\n` (a write cut short by a full
disk or a crash) gets one first, so a torn line never joins the next; a line goes out in one `write`, repeated for
what a short write left. The month is recorded in `meta.months` before its first line; when that fails no line is
written. Readers take only lines that end in `\n` (a line still being written is not seen) and bound no line's
length; they skip and count exactly three kinds of line: a torn one, one whose `v` they do not know, and one that is
not a JSON object. A line with a field they do not know is read.
`stats` also counts a known line with invalid fields in `skipped_lines` and excludes it from aggregation. An
outcome carrying `waited_seconds` outside the `report` range is invalid, including when it is embedded in a grant line.
From a grant record with an invalid outcome wait, `stats` omits that field and keeps the remaining data.

gc removes the file of month M from the first moment of month M + `history_months` + 1 (UTC), when the retention has
passed for the last moment of M.

Every line has `v`, `kind` and `at`. A grant's lines also have `grant_id`. The lines of a grant are written once its terminal state (`released` or `expired`) is on record, by the command that recorded it
(release, an expiry, a cleanup; `diagnostics` when the grant ended while it looked), or else by gc:

- `grant`: the grant's facts, every key below, `fseq`, and `outcome` when a client outcome was accepted before
  the grant ended. Its `at` and file are the terminal instant and its UTC month, including on deferred writes;
- `update`: the facts that changed since the grant's last `grant` or `update` line (a cleanup that finished, an OOM a
  later cleanup counted), and `fseq`;
- `outcome`: an outcome reported after the grant ended or after its `grant` line was written (`report`, §3):
  its `at` (when it was accepted), `oseq`, `written_at` (when the line was written), and its fields below.
  Update, outcome and refusal lines go in the UTC month when they were written. Updates and refusals use that instant
  for `at`.

The fields of an outcome: `verdict`, `waited_seconds`, the counters it has (`passed`, `failed`, `skipped`, `other`),
and the base as its difference with the grant's owner: `base_cut`, how many characters the base cuts from the end of
the owner when the owner starts with it, else `base` itself.

The facts, a closed list (metadata only: never the run's environment, secret, token, events, paths or output):

| Key | Value |
|---|---|
| `owner`, `project` | as `acquire` took them |
| `repository` | as `acquire --repository` took it; only in the facts of a grant acquired with one, so a grant without one never gets an `update` line for it |
| `run_kind` | the kind of the run: the middle word of a task `progon <kind> <run id>`, else null |
| `cpu`, `memory_mib`, `disk_mib` | the request |
| `acquired_at`, `started_at`, `finished_at`, `ended_at` | ISO 8601 UTC or null: the grant made, its run container started and ended, the grant's terminal record |
| `started` | the server saw the run start: `started_at` is recorded, or the recorded state of the run container is one other than `created` and `unknown` (then `started_at` may be null: the duration is not known). A run container id alone is no start |
| `end` | `released`, `expired:activation` (expired before its start), `expired:lease`, `unknown` (a record of an older server) |
| `exit_code` | of the run container, or null |
| `oom`, `oom_total` | whether any container of the grant was OOM-killed, and how many the grant counted |
| `cleanup_pending` | the cleanup is not complete |
| `broker_refusals`, `broker_refusals_incomplete` | the refusals of the grant's Docker API a client counts, among its recorded events, and whether older events were dropped (then the count is a lower bound) |
| `preparation_seconds` | seconds of the grant's finished image preparations by kind (`pull`, `build`, `commit`, `load`) |

`fseq` numbers a grant's `grant` and `update` lines from 1. Its record keeps `history_mark` {fseq, facts,
outcome_oseq, files}: the last `fseq` written with the facts it carried, the `oseq` of the last `outcome` line, and the
month files its lines went to. The mark moves with each line written and is stored with the record after them.
A later write compares the record with the mark and writes only what is missing. Before deleting a grant record,
gc checks for its marked rows in retained month files and syncs those files and the history directory. If an
older mark omits a month, gc can find the missing rows in other retained month files and syncs those files too.
An omitted initial row and its embedded outcome can expire with the grant's terminal month. The remaining rows
must still be present in their retained files. Before attributing missing rows to any expired month, gc checks
that no month in `meta.months` is missing its file while still retained: a legacy writer could have written
the initial row there.
Missing marked retained history keeps the grant record and is reported as `history_fsync_failed`. A fact's value is the one of highest rank: a line ranks with its `fseq`; the record ranks with `fseq` of
its mark when its facts equal the mark's, else that `fseq` + ½. A client outcome's order is `(at, oseq)`.

A `refusal` line is written for every `acquire` refused for a new grant, each call its own: `insufficient_capacity`
of any kind and `draining`, never a refusal of a replay (`grant_expired`, `idempotency_conflict`, `cleanup_pending`,
...) or of the arguments. Its keys, a closed list besides `v`, `kind` and `at`: `owner`, `project`, `cpu`, `memory_mib`,
`disk_mib` (the request, as `acquire` took it: a line with a very large number is longer, and written whole),
`refusal` (`transient_shortage`, `exceeds_static_cap`, `measurement_boundary` from `details.kind`, or `draining`) and
`resources` (`details.resources`, with `inodes` when they ran short; `[]` for `draining`). It is written after the
global lock is let go, trying the history lock once: while it is held, the history is not enabled or the write fails,
the line is lost and nothing says so (an accepted limit); the refusal is the same either way.

Release, cleanup, `diagnostics` and gc try the history lock once and never wait: while it is held, the history is not
enabled or a write fails, they write nothing, their answer and the grant's events stay as they would be, and gc writes
the lines later from the record.

## 3. Protocol

Transport: `ssh -o BatchMode=yes <host> python3 <root>/bin/progon-server.pyz <command> --protocol 1 [--root DIR] [args]`.

- Control commands print exactly one JSON object on stdout: success `{"ok": true, ...}`,
  failure `{"ok": false, "error": {"code", "message", "details"}}`; `details` is an object
  (never JSON inside a string). Exit codes: 0 ok, 3 credential/ownership, 4 state,
  10 capacity/pending (retryable, except an `insufficient_capacity` whose `details.kind`
  says the request can never fit, below), 12 infrastructure, 2 usage. Argument errors are
  JSON too.
- Stream commands (`upload` and `source-put` read stdin; `results` writes stdout) report
  errors as the same JSON on stderr with the same exit codes.
- Every command takes `--protocol N`. A mismatch (either way) → `client_outdated` (exit 4)
  with `details: {server_protocol, client_path: "<root>/dist/progon.pyz", client_version}`;
  `client_version` is null when that pyz is missing or unreadable.
- Credentialed commands take `--grant G --token T` (token returned by the last `acquire`
  of the grant; stored on the server only as a hash), or `--grant G --token-stdin`: the token
  is then the first line of stdin (ASCII, ending in a newline, at most 256 bytes with it), and
  the command's own input (`upload`'s archive, `start`'s spec, ...) follows that line, so the
  token is not on a command line other users of the VM can read in `/proc`. A server that takes
  it names `token_stdin` in `acquire`'s `features`; a client uses it only with such a server and
  `--token` otherwise. Both, neither, or a first line that is not a token → `invalid_arguments`
  (exit 2, `details.field: token`).

| Command | Input | Output (`ok` payload) | Notes |
|---|---|---|---|
| `hello` | — | `server_version, protocol, features, client_version, client_path` | no lock, does not read `server.toml`; `client_version` null as above; `features`: the optional capabilities that need no config (`export_paths`, `token_stdin`, `report`, `stats`, `repository`, `pool_status`, `wait_announce`, `stats_week`, `drain_no_wait`; `network_ipv6` only in `acquire`), absent from a server before them |
| `status` | `--owner O`, with `wait_announce` either all of `--wait-key-hash H --wait-project P --wait-kind K --wait-cpu C --wait-memory-mib M --wait-disk-mib D --wait-seconds S --wait-ttl T`, or `--wait-withdraw H` alone | `room{cpu, memory_mib, disk_mib}, capacity{cpu, memory_mib, disk_mib}, active_grants (count), own[{grant_id, project, repository, task, state, request_key_hash, cpu, memory_mib, disk_mib, created_at, activation_deadline, lease_deadline}], draining, network_ipv6, features`, and with `pool_status`: `now, host, grants[{grant_id, owner, project, repository, kind, state, overdue, request_key_hash, cpu, memory_mib, disk_mib, created_at, started_at, finished_at, activation_deadline, lease_deadline, timeout_seconds}]`, and with `wait_announce`: `waiting[{owner, project, kind, request_key_hash, cpu, memory_mib, disk_mib, started_at, expires_at, waited_seconds}], waiting_incomplete` | a snapshot without any lock: grant files are read as written (atomically), around a 1 s CPU sample; while the image store's snapshot is missing or stale it also starts the detached `gc` pass (§4), without waiting for it, and so it does when a live grant of the root (of any owner) is past its activation or lease deadline: that pass expires the grant, this answer still shows it `overdue`; one pass at most per call, requested after the sample and the observations for this answer; `room_provisional` (absent from an older server): the resources whose `room` is an estimate that may be too small, `["disk_mib"]` while the root's build cache holds entries on its filesystem (§4), else `[]`: a client asks a VM short of nothing else after those whose room holds the request; `capacity` is the static capacity (total minus reserves); `own` lists the caller's live grants only (`lease_deadline` null before start); `draining`: `null`, or `{reason, since}` while the root is drained; `network_ipv6`: `off`, `on`, or `unavailable` (§2 `run_network_ipv6`; absent from an older server); `image_build` (absent from an older server): `{state, reason, hint, evictable_mib, measured_at}`, whether this VM can build project images, below; `disk_refusal` (absent from an older server): null, or the root's last refusal for disk, for the VM's operator: `{code, at, fs, available_mib, required_mib, alert}`, `code` `insufficient_disk` (an ordinary preparation step, §5, or the broker's `load`, §6) or `image_insufficient_disk` / `image_disk_full` (an image step, §4 "Disk reserves"), each noted once what could be evicted went, or `image_pull_failed`, `image_build_failed`, `image_commit_failed`, `image_load_failed` when the daemon itself failed the admitted step for lack of space (`no space left on device`, `disk quota exceeded`), or `acquire_disk_short` when an `acquire` was refused for `disk_mib` alone while the root had no live grant (at most once an hour; `available_mib` the room then, `required_mib` the request's disk), the newest replacing the last; `at` its moment by the VM's clock, `fs` the filesystem (`root`, `docker` or `image_store`; null for a failure of the daemon's, which names none), the MiB as the refusal measured them (whole MiB, rounded down; null when it had none); each refusal also writes one line at warning level to the host's log, `logger -t progon-server -p user.warning`, for an alert of the VM's log collection, and `alert` says whether it did: `logged`, `logger_missing` (the host has no `logger`), `logger_failed`; a record that cannot be written (a full disk) leaves the previous one, and nothing of it changes the refusal; `features` (absent from an older server): the capabilities that need no config, as `hello` names them, so a client knows which optional keys of `acquire` it may send before it asks; `repository` of a grant: as `acquire` took it, null for a grant acquired without one. With `pool_status` (absent from an older server): `now` the moment of the answer by the VM's clock, cut to its whole second (`YYYY-MM-DDTHH:MM:SSZ`), the one moment on which `room`, the deadlines and the startup windows of the answer are counted; `host` the host's load from the same sample as `room`: `load1` (the 1-minute load average, a float), `cores` (an integer, the CPUs the sample counts), `memory_total_mib`, `memory_available_mib`, and of the root's filesystem, from the one `statvfs` the sample takes, `disk_total_mib` (`f_blocks × f_frsize`), `disk_free_mib` (`f_bfree × f_frsize`: free, the filesystem's reserve included) and `disk_available_mib` (`f_bavail × f_frsize`: what an unprivileged writer may use, the free space admission counts), all in MiB as measured, not rounded; `host` is null when the load average cannot be read (the rest of the answer stands; a failure of the sample itself fails `status` as before); `grants` one entry per live grant of the root, of every owner (the grants `active_grants` counts: a grant whose record has ended is not in it, whatever is left of its cleanup): `owner`, `project`, `repository` (null without one), `kind` (the kind of run when the task is `progon <kind> <run id>`, else null; never the task itself, which holds the run id), `state` (`offered`: not started; `running`; `exited`: the run ended, the grant not released), `overdue` (null, or `activation` / `lease` when `now` is past that deadline, strictly), `request_key_hash` (as in `own`), the budget `cpu`, `memory_mib`, `disk_mib`, the moments `created_at`, `started_at`, `finished_at` (null until then), `activation_deadline`, `lease_deadline` (null before start) and `timeout_seconds`, the run's timeout from its spec (null before `start` and for a grant of an older server); no token or its hash, spec, environment, workdir or event. Anyone who can run `status` on the VM sees them, as `stats --full`. With `wait_announce` (absent from an older server, which refuses the `--wait-*` arguments as unknown, so a client sends them only to a server that names it): a client waiting for quota announces its wait on the roots it asks, so that whoever runs `status` there sees who waits and for what. `--wait-key-hash` the `request_key_hash` of the request it waits to acquire (64 lowercase hex digits), `--wait-project` (the rules of `--project`), `--wait-kind` the kind of run (1..64 printable characters), `--wait-cpu` (a positive finite number in ASCII decimal notation, optionally with an exponent), `--wait-memory-mib` (≥ 6), `--wait-disk-mib` (≥ 1) the budget it asks for, `--wait-seconds` how long it has waited so far (0..2^31−1), `--wait-ttl` how long the announcement holds (1..300); whole numbers in decimal digits only (leading zeros allowed, no sign, point or exponent). The maximum published memory or disk budget in an announcement is 2^63−1 MiB so existing clients can read it. An `acquire` has no announcement ceiling and still refuses a budget beyond capacity as `insufficient_capacity`. A wait kind must contain only printable Unicode characters. An announcement missing one of the eight, `--wait-withdraw` with any of them, or a value out of its bounds is `invalid_arguments` (exit 2, `details.field` the argument, e.g. `wait_cpu`; the first missing one for an incomplete announcement) and writes or removes nothing. The announcement is written before the snapshot (§2 `state/waits/`): it replaces the caller's own for that key hash, begins `--wait-seconds` before now and expires `--wait-ttl` seconds after it, both by the VM's clock, now being the moment it is written: read under the lock of `state/waits/` once the place is taken, after any wait for that lock; `expires_at` is rounded up to its whole second (`started_at` and `written_at` are cut to theirs, as every moment), so the announcement holds at least `--wait-ttl` seconds after it is written; a new pair is refused while the root holds 1024 regular announcement files, as is any write while another holds the lock past 2 s, or one that fails (a full disk): a refusal is no error of the call, which answers as usual with `waiting_incomplete: true`, and attempts to record the refusal, which marks the root's announcements incomplete for 300 s if persisted. `--wait-withdraw H` removes the caller's announcement for that key hash, without a lock; one that is not there, or cannot be removed, is no error (it expires). An `acquire` that returns a grant withdraws the announcement of its request key on that root itself; a late announcement written after it (a slow call that crossed it) holds only until its own expiry. `waiting`: every announcement of the root, of every owner, not expired at `now` (`expires_at` after `now`), ordered by `started_at`, with `waited_seconds` from `started_at` to `now` in whole seconds; a file that cannot be read or is not valid is left out, never `state_corrupt`. `waiting_incomplete`: `waiting` may lack announcements: true while the root holds 1024 regular announcement files, expired ones included, or the refusal marker was recorded less than 300 s ago (by the kernel's time of `refused`, §2; a mark that cannot be read counts as one), and in the answer to a refused announcement. A root at that limit also starts the detached `gc` pass, which sweeps the expired ones (one pass per call, as above). Announcements are no part of admission (§4): they reserve nothing, take none of its locks and never change `room` or an `acquire`'s answer. A `status` without `--wait-*` arguments writes no announcement and removes none: of `state/waits/` it only reads. Anyone who can run `status` on the VM sees the announcements: owners, projects, kinds and budgets, and of the request only its key hash |
| `acquire` | `--owner --request-key --project --task --cpu --memory-mib --disk-mib [--image-build] [--repository R]` | `grant_id, token, workdir, activation_deadline, features, replayed`, and `activation_seconds` with `source_store` | `features` (in a fresh reply and a replay): the optional capabilities of this server, today `["export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce", "stats_week", "drain_no_wait"]` (the runner spec key below; the token on stdin, above; the commands `report` and `stats`; the key `--repository` of `acquire` itself, which a client learns from `status` before it asks; the fields `now`, `host` and `grants` of `status`; the wait announcements of `status`; the week of `stats`; `--no-wait` of `drain`), and `network_ipv6` while grant networks get IPv6 (§2 `run_network_ipv6`; the run container then has `PROGON_NETWORK_IPV6=1`, §3 below), and `image_build` for a grant acquired with `--image-build` (below), and `source_store` while this root offers the source store (the commands `source-ask` and `source-put`, "Source store operations" below; the reply then also has `activation_seconds`, the span each command that refreshes the activation gives), named with `source_publish` by a server whose `source-ask` takes `--publish` (below); a client sends such a key only to a server that names it, and a server without the field has none of them. owner, project, task 1..N printable characters, request key ≤ 256. `--repository`: where the run's sources come from, as the client names it (the client sends the URL it fetches the remote `origin` from without userinfo, query or fragment, also inside `<transport>::<address>`, else, for a local origin, one whose host cannot be told for sure, or none, the name of the repository's top-level directory, never a path; as one argument `--repository=R`, so a name that starts with `-` is not taken for an option), 1..256 characters with no control character and no line or paragraph separator (Unicode categories Cc, Zl, Zp: the same in every Unicode version; the client sends only printable ones), else `invalid_arguments` (exit 2, `details.field: repository`); kept in the grant's record as `repository` (absent without it), shown by `status` and `stats` and a fact of the run history (§2); it is no part of the request a replay compares, so a replay with another or no repository returns the grant as it was recorded. Once it returns a grant (a new one or a replay), `acquire` removes the caller's wait announcement for this request key on this root (§2 `state/waits/`, `status`), outside every lock of admission; a removal that fails changes nothing of the answer, and a refused `acquire` leaves the announcement. A grant record that cannot be read (only damage from outside: records are replaced atomically) refuses every acquire, and `status`, with `state_corrupt` (exit 12, `details{grant_id, path, reason}`): admission cannot count what that grant holds, so the root takes no grant until the operator repairs or removes the file; clients take the other VMs. Idempotent per (owner, request_key): a replay with the same project, task and budget returns the live grant with `replayed: true` and a new token, and the previous token stops working, so the caller keeps the token of the latest reply; a replay with other values → `idempotency_conflict` (exit 4); a replay of a released or expired grant → `grant_released` / `grant_expired` (exit 4), so is one past its activation or lease deadline that no gc pass has expired yet (`details.reason`), and one whose cleanup has begun (`cleanup_pending`, exit 10, while its end state is not recorded); none of these rotates the token, and a replay waits for the grant's own lock without holding up other acquires. A drained root refuses a new grant with `draining` exit 10, `details{reason, since, retryable: true}`, but still answers a replay. A refusal of a new grant (`draining`, `insufficient_capacity`) is also a `refusal` line of the run history (§2), unless the history is busy or failing: then it is lost silently. Refusal `insufficient_capacity` exit 10 with `details{kind, retryable, resources, room, capacity, requested, holders[≤8]{grant_id, task, cpu, memory_mib}}`, `kind` as below |
| `image` | cred, `--image REF` [`--setup` [`--network none\|grant`, default `none`], stdin `{"run": [shell commands]}`] | `image_id, pulled (bool), refreshed (bool), repo_digest (string or null), checked_at (string or null)`, `check_failed` (a pull reason, §5) when the registry could not be asked; with `--setup` also `image_tag, built: true` | before `start` only; pull if absent, and a floating tag checked with its registry (§5); refreshes activation. `image_id` is the image the run should start (the client names it as `image` in `start`, so a tag another grant's check moves meanwhile does not change the run's image); `repo_digest` its registry digest (`name@sha256:...`, null for an image built or loaded on the VM); `refreshed`: the check found a newer image; `checked_at`: the last successful check (null for a pinned reference); `check_failed`: the registry could not be asked and the image the VM had is used. Without `--setup` an image already in the daemon and checked within `image_check_seconds` (or pinned) is answered at once (`pulled: false`) without the flock, admission or a job record, so a run whose image is cached and fresh (checked within the interval, or pinned) never waits for another grant's pull or build; a check of a stale tag waits for the flock. With `--setup` the runner image is built from the pulled image by its id: `image_id` is then the built image, `repo_digest` the base's. With `--setup` the base image always goes through the flock (a cached base is a job too), then the runner image is built: `REF` plus the commands, each run by `sh -c` as root, under the same flock, with the network of `--network` (`grant`: the default bridge). Its CPU and memory are the grant's, minus 1 CPU and 512 MiB of headroom when what is left still builds. The image is the grant's own `pg-<first 12 of the grant id>/build:<job>` (removed with the grant, §6); the client names it as `image` in `start`. stdin is read up to 128 KiB: malformed JSON or no `run` → `invalid_arguments` (exit 2) before anything runs; after the base is ready, a `run` that is not 1..32 non-empty strings of 65536 characters in all → `invalid_setup` (exit 2) |
| `image-build` | cred, one of `--begin` (stdin JSON), `--context --tree T` (stdin tar.gz), `--poll [--seconds S] [--log-offset N]`, `--log --folder F [--offset N] --max-bytes M`, `--cancel` | as in "Image stage" below | a grant acquired with `--image-build`; `--begin` and `--context` before `start` only |
| `image-stage` | `--grant G` (no credential) | `grant_id, state` or `grant_id, skipped: stage_running\|stage_ended` | internal: the executor of the grant's image stage, started by `image-build` in a session of its own (stdio on /dev/null); one at a time per grant (the flock `state/image-stages/<gid>.run`), nothing for a stage that has ended |
| `upload` | cred, stdin tar.gz | `files, bytes` | before `start` only: refused (`grant_started`) once the run container is recorded, also after a start interrupted before `docker start`, and the sources are then left as they are; the archive is unpacked into `state/uploads/<gid>/` (never mounted into a container, so a run container that a concurrent `start` creates does not reach it) and published as `repo/` by a rename under the grant lock, which `start` holds while it creates the run container; a tree that replaces a published `repo/` first writes the replacement into the grant record (`repo_replacing`: where the previous tree goes in `state/uploads/<gid>/`, its inode and the new tree's), which leaves the record only with the upload recorded: a failure after the rename puts the previous tree back, and the previous tree is removed only once the upload is recorded; a replacement still in the record (the process lost, the record not written) is settled by the grant's next command that takes its lock (`source-ask`, `source-put`, `upload`, `start`; `start` once more when it takes the lock again to create the run container) before it reads the record: the previous tree back as `repo/` while it is there (when that fails, the command fails with `internal_error`, the replacement stays in the record and the next command tries again), else the record's upload dropped (`uploaded` null, an operation of the source store that had published cancelled), so no answer names sources that are not on the disk, and `start` is refused with `upload_required` (exit 4) until an `upload` or a publication of the source store succeeds; a tree of the source store whose publication recorded its intent is recorded as below; `state/` and `runs/` of the root must be one filesystem (`unsafe_path` otherwise); safe extract into `repo/` (no absolute paths, no `..`, no file or link in place of a directory, no links out: each link by its text as it arrives, and every link through every other in the whole tree before it is published, `unsafe_archive` otherwise; size cap from disk budget); creates `results/`, `home/`; refreshes activation. With the source store there or an operation of the grant, the grant's operation of the source store is ended first ("Source store operations" below). With the store enabled, every regular file is also copied into it as it is unpacked, before `repo/` is published ("Source store operations", the fill) |
| `source-ask` | cred, [`--publish`], stdin the manifest (gzip JSON, below), with `--publish` then the offered contents (gzip tar, below) | `action` (`none`, `need`, `archive`, `published`), `op` (not with `archive`), `need[sha256], need_bytes` (with `need`), `reason` (with `archive`: `manifest`, `ledger`, `line`, `miss`, `promised`), `files, bytes, sent_files, sent_bytes` (with `published`), `activation_seconds, activation_deadline` | a server that names `source_store` in `features`; before `start` only, refused as `upload` is; refreshes activation, before it reads its input and again once the manifest is read; the manifest's tree refused as `upload` refuses an archive of the same members; `--publish` only to a server that names `source_publish`: the manifest followed by offered contents, received as `source-put` receives them; an operation that then lacks nothing is published at once, as `source-put` publishes it; "Source store operations" below |
| `source-put` | cred, stdin a line with `op` of the last `source-ask`, then the contents of its `need` as a gzip tar of members named by their sha256 (nothing when `need` is empty) | `files, bytes, sent_files, sent_bytes, activation_seconds, activation_deadline` | builds the tree from the source store and publishes it as `repo/` as `upload` does (`grant_started` once the run container is recorded); refreshes activation at its entry, before it reads its input (while an operation of the grant waits for its contents), and when it publishes; holds the grant lock only then; "Source store operations" below |
| `secret` | cred, `--kind netrc`, stdin ≤64 KiB | `kind` | before `start` only; mounted read-only as `$HOME/.netrc`; refreshes activation |
| `start` | cred, stdin JSON runner spec (≤ 1 MiB) | `container_id, started_at, lease_deadline, replayed` | a publication of the source store begun before is settled first ("Source store operations" below); sources that were sent and lost since (`upload` above) → `upload_required` (exit 4), nothing created; a grant that was sent none runs without; spec below; idempotent: the same spec again → the same container, `replayed: true`, also after a start whose create got no answer (the container it made is taken, not counted against the budget); another spec → `idempotency_conflict` (exit 4) |
| `wait` | cred, `--seconds S` (0..300) | `state: running\|exited, exit_code, oom_killed, finished_at` | returns early on exit; the client loops (short SSH calls, no long streams) |
| `live` | cred, `--file REL` (repeatable, ≤ 32), `--max-bytes N` (0..4 MiB) | `state{status, running, exit_code, oom_killed, started_at, finished_at}, files{REL: {size, tail_b64}}` | read-only, no lock, no reconcile and no deadline check; refused for a released or expired grant. Paths relative to `results/`. `state.status` is `not_started` before start, `missing` when the container is gone, else Docker's. A missing or non-regular file is `{size: null, tail_b64: ""}`; a missing `runner.log` after start is read from the container's logs, with `source: "container_logs"` |
| `stop` | cred | `stopped (bool), state` | SIGTERM (the run container is created with it as its stop signal, whatever the image's `STOPSIGNAL`), stop timeout 10 s, then kill; `stopped: false` when no run is running, also when the run container ended before the Docker daemon handled the stop (the Engine API answers 304, already stopped) |
| `results` | cred | stdout: tar.gz of `results/`, with `export_paths` also `.progon-export/` | `runner.log` (container logs capped at `logs_max_bytes`) is written first once a run container exists; the archive holds regular files and directories only, never a symlink or a `.netrc`. A run started with `export_paths` gets the declared files too ("Declared exports" below); without the key the archive is exactly `results/` |
| `diagnostics` | cred | `grant_id, state, events[≤128]{at, kind, code, http_status, message, details?} (the newest, and the grant's first broker refusal a client counts, not routine: kept where it stood), refusal_digest{groups[{error_code, http_status, count, last_event_time}], dropped}, containers[≤128]{container_id (12), name, image, state, exit_code, oom_killed, recorded_at, removed}, containers_dropped, oom_killed_total, last_oom_container`, and `uploaded` for a grant that had an operation of the source store | read-only, no reconcile (one exception below); allowed after release while the grant file exists; `message` ≤ 500 characters; `details` (object): the refusal's `details` (§6, errors) on a `broker_refusal` that had them, kept while its compact JSON is at most 1000 characters, absent otherwise and from an older server; a client reads events with and without it; `containers`: the last state of each container of the grant, inspected live while it exists, else as recorded by the last reconcile, the broker's removal of it or the release (a container created and removed between those, e.g. `docker run --rm`, is not seen); `exit_code` is null while the container has not finished; `oom_killed_total` (int): how many containers of the grant were OOM-killed over its life, each counted once, counted where a container state is recorded, when diagnostics sees one live, and, while the broker runs, at the daemon's `oom` event of the container: the broker takes the daemon's clock (`SystemTime` of `GET /info`) when it starts, or at the latest before the first request that creates effects (refused with `docker_unavailable`, 503, while the clock cannot be read), opens every events stream of the grant's containers with `since` that position or the daemon's time of the last event it read, so the daemon replays what came while no stream was open, and when it stops (release, expiry) reads once more up to the daemon's clock at that moment (`until`) before the core removes the containers; so a container the daemon removes itself (`docker run --rm`) is counted too; never going down (not when records are dropped, `containers_dropped`, nor when a container is removed); every counted id is kept for the grant's life; a grant recorded before these fields starts from its recorded container states. Not counted: an OOM-killed container removed while no broker watches (a run without the broker has no such containers: the runner itself is waited for; a broker that died is not restarted), or one whose event the daemon no longer has when the broker replays (its event buffer is bounded), or one whose event comes after the final read at stop; `last_oom_container` (string or null): the `name` of the last container counted there (its `container_id` when it has no name). Diagnostics writes the grant only to count an OOM-killed container it sees live for the first time |
| `report` | cred, `--verdict V --waited-seconds N --base B` [`--passed N`] [`--failed N`] [`--skipped N`] [`--other N`]; arguments it does not know are taken and ignored | `grant_id, at, oseq, changed` | the client's outcome of the grant's run, sent only to a server that names `report` in `features`: `verdict` the label of its summary as printed (1..64 printable characters, kept as given; its bucket below), `waited_seconds` the seconds it waited for quota (whole, 0..2592000), `base` the owner's base (§2 run history; the rules of owner, 1..128, not starting with `-`), and the test counters it has, each optional (whole, 0..10⁹); numbers in decimal digits only. Anything else → `invalid_arguments` (exit 2), which changes nothing and is not an event of the grant; the grant is released as usual. Taken with the grant's credential before and after its end while its record exists (`unknown_grant` after gc deleted it), under its grant lock: the same outcome as the record holds (its `at` aside) changes nothing (`changed: false`, the recorded `at` and `oseq`); another one replaces it with `at` now and `oseq` + 1, so of two outcomes in one second the later taken wins (order `(at, oseq)`). `ok` means the record holds it: a record that cannot be written → `report_unrecorded` (exit 12). For a grant that has ended, its history lines follow without waiting (§2): an outcome taken before the grant line is inside it, one after is an `outcome` line. It changes neither the grant's state, deadlines nor release |
| `stats` | [`--since YYYY-MM-DDTHH:MM:SSZ`] [`--base B`] [`--full`], or `--week YYYY-MM-DD` alone (with `stats_week`); arguments it does not know are taken and ignored | the document below, or with `--week` the week below | what this root did in the window `[since, now)` (default: the last 7 days), by this VM's clock, sent only to a server that names `stats` in `features`: `--since` a moment in UTC in exactly that form, else `invalid_arguments` (exit 2); `--base` the caller's base (the rules of owner), for the grants that are the caller's; `--full` adds the grants and the aggregates by name. No lock is taken: not `state/lock`, not a cleanup or a grant lock, so it never holds up an `acquire`; it is not a credentialed command and leaves no event. A grant record that cannot be read → `state_corrupt` (exit 12, as `status` and `acquire`), never a document without that grant |
| `release` | cred, or (operator) `--grant G --force --reason TEXT` (1..200 printable characters) | `state: released\|expired` | wait for the executor of the grant's image stage to end (it sees the closed grant at its next look, within a second, and removes its builder) and keep any from running until the cleanup is done; stop containers, broker, gateway, relay; remove networks/volumes by label (the stage's builder container and network `pg-<12>-imgbuild`, `progon.role=image-build`, among them); reclaim + remove workdir (the `.owner` marker last, so a removal stopped half way goes on at the next cleanup); remove the stage's record and logs, the grant's line of `uses/` and its `reserves/`, `claims/`, `source-claims/` and `source-writes/` (§4); key images `progon-image:<key>` and their records are never the grant's and stay; idempotent (an expired grant keeps `expired`). Expiry cleans the same way. A cleanup that cannot finish → `cleanup_pending` (exit 10, `details{grant_id, cause, ...}`; `cause` `remove_failed` for a file the server could not remove, `image_stage_running` for an executor that has not ended within 30 s, `internal_error` for an unexpected failure); the grant keeps `cleanup_pending` and gc retries. A grant record that cannot be written (a full disk) does not stop the cleanup: the grant's objects are removed all the same, and the release answers `cleanup_pending`, cause `state_write_failed`, when the end could not be recorded; the next release, gc or command finds less to remove and records it |
| `gc` | [`--detached` [`--lock-fd N`]] or `--scheduled` or `--dry-run` | `removed[{grant_id, action: cleaned\|expired\|deleted, reason}], pending[{grant_id, code}], history{errors[{grant_id, code}], removed_months[]}, image_store{removed{contexts, meta, externals, keymeta, attempts, roots}\|null}` or `image_store{error}`, `source_store` (below), `owned_images` (§4), `build_cache{removed, kept}` or `build_cache{skipped: preparation_busy\|builds_running\|build_lock_unavailable}` or `build_cache{error}` (§2 "Build cache"); with `--detached` or `--scheduled` also `skipped: gc_running, holder_root: <root>` when the GC lock stays busy; `--dry-run` reports only image candidates (§4) | operator command, also run inside `drain --status`; `acquire` does not run it: it starts `gc --detached` in a session of its own (stdio on /dev/null) and goes on to admission at once, so another grant's cleanup (broker stop, `docker rm`, the reclaim helper and its image) never delays it, and what that pass frees is admitted by a later `acquire`; `status` starts the same pass, the same way, while the image store's snapshot is missing or older than 300 s (§4). `--detached` holds `state/gc.lock` without waiting: while another detached pass holds it, `acquire` starts none and a `gc --detached` does nothing (`skipped: gc_running`); `--scheduled` waits up to 120 seconds for the same lock. A plain `gc` does not take it. `acquire` takes the lock before it starts the pass and hands it over as descriptor 3 (`--lock-fd 3`, which must be that file of the root, `invalid_arguments` otherwise): the pass holds it to its end, so two acquires at once start one process. A lock file that cannot be opened (a full disk, a link in its place) skips the pass, as a start that fails does: `acquire` goes on to admission. The pass expires grants past a deadline (`reason`: `activation` or `lease`, with `expired` only), retries pending cleanups, deletes grant records `retention_days` after their release, and removes what is left of the image stage of a grant whose cleanup is done or whose record is gone (`state/image-stages/`, its line of `uses/`; not while an executor holds its flock), quietly; then, under the lock of `state/waits/` (not taken within 2 s: left to the next pass), removes the wait announcements expired at the pass's start or not valid, each read again under that lock, so one its owner replaced meanwhile stays, and their temporary files older than 300 s, quietly (§2; nothing of it is in the answer); `pending` names the cleanups it could not finish. Each grant is on its own: whatever fails for one (a full disk, a tree it cannot remove, an unexpected error: `code` `internal_error`) lands in `pending` and the pass goes on, so a cleanup that fails does not refuse `acquire` for the others. An unreadable record is `pending` too (`state_corrupt`), and refuses `acquire` and `status` as well (see `acquire`). A live grant recorded by an older server gets its lock files and open marker (§2) in this pass while the disk has room; one whose files cannot be made then (its first cleanup on an already full disk) is refused with `cleanup_pending`, cause `cleanup_lock_unavailable`, and waits until a file can be made, at the latest past its deadline: an accepted limit of the upgrade. A finished grant that Docker objects labelled for it still name (a start that raced its release) is cleaned again (`action: cleaned`); while Docker does not answer that inventory, every finished grant is `pending` with Docker's code (e.g. `docker_unavailable`) and no record is deleted, past its retention too. The run history (§2): the pass takes the history lock without waiting (it holds the grant's lock meanwhile) and writes the lines a finished grant's record holds and the history lacks, before it asks Docker about the grant; while another writer holds the history lock, the grant's lines, its deletion and the months wait for the next pass, and nothing is said; a record past its retention is deleted only under its grant lock, after the record read again has every fact and its client outcome in the history (missing lines written then) and the month files of its lines (`history_mark.files`) and `state/history/` are fsynced. When any of that fails the record stays and `history.errors` names it with `history_disabled` (no `meta.json`), `history_write_failed` or `history_fsync_failed`; such an error never lands in `pending` and changes nothing else of the pass (`drain --status` reads `pending` only). After the grants, the pass registers the current month and creates its file, then removes the months past `history_months` (§2): from `meta.months` first, then the file, a month only in one of them as well, a file already gone being no error; `removed_months` names them, and a failure there is a `history.errors` entry with `grant_id: null`. Then the pass runs the lifecycle of the image store (§4 "Eviction") and writes the store's snapshot `inventory.json` anew (§4; a write that fails is left to the next pass): `removed` counts what went, `null` when no store is bound yet; `error` is the store's `image_store_unusable`, `image_store_conflict` or `image_store_unavailable` (its files could not be read), and changes nothing else of the pass. Last, on every root of a server that knows the source store, whether the root enables it or not (§2 "Source store"), the pass cleans the store at `source_store` by this root's `source_keep_seconds` and `source_store_max_bytes`: `source_store` is `null` when the path is absent (nothing is made), `{unusable: <reason>}` when it is not a store or holds anything its layout does not name (`foreign`, §2 "Source store"; nothing in it is touched), else `{removed{expired, cap, pressure, leftovers}, bytes_held, removed_empty_store}`, each of `removed` `{files, bytes}`. Under the store's lock, in order: the pins of dead operations are removed; `leftovers`: the `incoming/`, `quarantine/` files, pins and record of each operation that is over for good (dead, and its writer not alive; never by age), the fill of an `upload` killed midway among them; `expired`: the unpinned contents unused for longer than `source_keep_seconds`; `cap`: while the allocated blocks of the whole store as the pass leaves it (each inode once, its own files and directories too) exceed `source_store_max_bytes` (not 0), the least recently used unpinned contents; a pinned content is never removed, so the store may stay above its ceiling until the grants that pin it end; the directories `objects/<2 hex>/` left empty are removed; `pressure`: what eviction removed since the last pass (`evicted.json`, read and removed by the pass; no file counts 0). The pass makes nothing before its removals, so it works on a full disk: the estimate is put aside first and counted again at the end; `bytes_held`: the store's allocated blocks after it. A store left with nothing but its files and empty subdirectories, read again before it goes, and whose `last_use` is older than `source_keep_seconds` is renamed aside and removed (`removed_empty_store: true`); no root removes a store that holds anything. Before the store's lock the pass removes the write records (`source-writes/`, §4) whose grant's open marker is gone or whose writer is not alive. When roots that share a path have different values, the stricter one acts. The server keeps no former paths: after `source_store` changes, the former directory is the operator's (`install.md`) |
| `drain` | [`--reason TEXT`] (1..200 printable characters), [`--owner TOKEN`] (1..128 printable characters) | `draining, reason, since, owner, live_grants, empty, grants[{grant_id, task, state, cleanup_pending, deadline, lease_remaining_seconds}], gc_pending[{grant_id, code}]` | operator command, no grant credential: from now on `acquire` on this root refuses new grants with `draining`; every existing grant keeps working to its end (upload, start, wait, release, gc, broker). `--owner` is an opaque token of the caller's choosing; a drain without it has no owner (`owner: null`). Idempotent for the same owner (no owner counts as one): a second drain keeps `since` and replaces the reason only when one is given. A drain while the root is drained by another owner (or by none when one is named, or by one when none is named) is refused with `drain_owned` (exit 4, `details{reason, since, owner, requested_owner}`) and changes nothing. The state is `state/drain.json`, written under the global lock, so it survives restarts and an acquire either sees it or created its grant before it; the owner check is made under the same lock. The payload is that of `drain --status` |
| `drain --no-wait` | [`--reason TEXT`] [`--owner TOKEN`], as for `drain` | `draining: true, reason, since, owner` | sent only when `hello` or `status` advertises `drain_no_wait`. The same write, owner check and errors as `drain`. After recording it under the root's state lock, the server asks for the detached gc pass used by `acquire` and acknowledges the drain without waiting for that pass. The pass is independent of the SSH call. Use `drain --status` for `empty` and `gc_pending`. Combining `--no-wait` with `--status` returns `invalid_arguments` (exit 2, `details.field: no_wait`). If the transport times out, the drain may already be recorded. Inspect `status` for its `draining` field without running a synchronous gc pass. |
| `drain --status` | — | as `drain` | runs a gc pass first, then reports; `live_grants` counts the grants not yet released or expired plus those whose cleanup is pending (`cleanup_pending`), `empty` is true when there are none and the gc pass left nothing in `gc_pending` (an inventory Docker did not answer is not an empty one): then no grant of this root has a container, network, volume or workdir on the host. `grants` lists them, `lease_remaining_seconds` the seconds until a started grant's lease ends by the VM's clock, rounded up to a whole second (≥ 0; null before `start`), the latest its run can still go on; `gc_pending` names the cleanups the gc pass could not finish; takes neither `--reason` nor `--owner` |
| `undrain` | [`--owner TOKEN` \| `--force`] | `draining: false, was_draining, owner` | operator command: `acquire` admits new grants again; idempotent (a root not drained answers `was_draining: false` for any caller). Only the drain's owner lifts it: `--owner` must name it, and a drain without an owner is lifted without `--owner`; anything else is refused with `drain_owned` (exit 4, details as for `drain`) and the drain stays. The check and the removal are made under the global lock. `--force` lifts the drain whatever its owner: the operator's way out (both together: `invalid_arguments`). `owner` is that of the drain lifted |
| `preparation-clear` | `--job ID` | `job_id, kind, image, grant_id, state, started_at, reason: operator_cleared` | operator command, no grant credential: writes `failed` with `reason: operator_cleared` on an `unknown` preparation job under the preparation flock (§5). Refusals: an ID that is not 24 lowercase hex characters → `invalid_arguments` (exit 2); no record, or an unreadable one → `unknown_job` (exit 2); a job in another state → `job_not_unknown` (exit 4, the job's details); the flock not free within 45 s → `preparation_busy` (exit 10) |

`release --grant G --force --reason TEXT` (operator, no token) releases a grant without its token (for one whose client lost it): every such call appends an `operator_release` event with the reason to the grant's events, then cleans up as the client's release does, idempotent too (an expired grant stays `expired`); `--force` with `--token`, `--force` without `--reason`, or neither `--token` nor `--force`: `invalid_arguments` (exit 2), nothing changed. A server before this form takes only `--token`. `--reason` is taken only with `--force`; `--reason` with `--token`, or with neither, is `invalid_arguments` too. The answer has `audit`: `recorded` when the event reached the grant's record (by the write before Docker is asked or the one after it), `not_recorded` when neither write could be made (a full disk): the cleanup is done all the same; a `cleanup_pending` refusal of the operator form has `audit` in its `details` too.

Whether this VM can build project images (images from a project's Dockerfile, §2 "Image store"). `status.image_build`
is read without Docker and without writing: from `server.toml`, the host's `/etc/subuid` and `/etc/subgid`, and the
image store's files (its directory, `format`, `anchor.json`, `daemon.json`, `health.json`, `inventory.json`); the rest of `status`
(the room's sample) is as without it.

- `state`: `ready`; `unavailable` (the operator must change something); `unknown` (a reason that passes: retry later).
- `reason` (null when ready) and `hint` (what to do, naming install.md):

  | `reason` | `state` | When |
  |---|---|---|
  | `buildkit_image_missing` | `unavailable` | `server.toml` has no `buildkit_image` |
  | `runner_is_root` | `unavailable` | `runner_uid` or `runner_gid` is 0 |
  | `no_subordinate_ids` | `unavailable` | `/etc/subuid` or `/etc/subgid` allots the runner user fewer than 65536 ids |
  | `image_store_unusable` | `unavailable` | the image store cannot serve (§2: owner, mode, format, unreadable anchor) |
  | `image_store_not_containerd` | `unavailable` | the Docker daemon keeps its images in the classic image store, not in containerd (`DriverStatus` of `GET /info` has no `driver-type` `io.containerd.snapshotter.v1`): its image export writes a new manifest, so a base image pinned to its registry's manifest digest cannot be put in `oci/`. `status` knows it from `daemon.json`, which the latest `acquire --image-build` wrote in an existing store, while its `checked_at` is less than 600 s old; an older record, or one without a readable `checked_at`, counts nothing (the next `acquire --image-build` asks the daemon again) |
  | `image_store_conflict` | `unavailable` | its anchor names another path; at `acquire` also another daemon, or the daemon's roots share another store |
  | `builder_failed` | `unknown` | a builder start failed less than 600 s ago (`health.json`) |
  | `check_unavailable` | `unknown` | `status`: a file of the image store could not be read (other than a missing one); `acquire`: Docker gave no answer |

- `evictable_mib`: what eviction of the image store could free on the filesystem of this root, from the snapshot
  `inventory.json` while it is at most 300 s old by `measured_at`; 0 for an older, missing or unreadable snapshot.
  `measured_at`: the snapshot's time, or null. `room.disk_mib` counts it less the claims and other roots'
  reserves (§4).

A store not made or not bound yet is `ready`: the first `acquire --image-build` makes and binds it. A builder image
missing from the VM is no reason: the image stage pulls it as a run with `buildkit` does.

`acquire --image-build` of a new request does not trust `status`: it reads `server.toml` and the id files again, asks
the daemon (`GET /info`) whether it keeps images in containerd, checks the image store as a bind does before it
writes (§2: the directory, `format`, `anchor.json` against the daemon, the volume's labels; a store that cannot serve
is refused for that, as `image_store_conflict` even when the daemon's store is classic, and left unchanged), records
the classic answer in `daemon.json` of an existing store (`{image_store: containerd|classic, checked_at}`; a store not
made yet is not made for it) and refuses it before any binding. With containerd it binds the image store with the
daemon before writing the answer to `daemon.json`. A classic answer is written again
at each such acquire, so `status` names it for the 600 s after the latest; a containerd answer over an unchanged
containerd record keeps the record as it is. The 600 s expiry clears only `image_store_not_containerd`: every other
reason of the table is checked as before. It does so outside the root's locks and before a grant is made.
Readiness ignores classic and builder failure records with timestamps in the future.
A refusal is `image_builder_unavailable` (exit 10, `details{reason, hint}`, with `cause` and `path` for a store reason)
and makes no grant; the reasons are those of the table. A replay of a request that has a grant is not checked: it
answers as that grant does (its token, `idempotency_conflict`, or the grant's own end), whatever readiness is now. A
grant so acquired names `image_build` in `features` (in a replay too, which must repeat the flag: it is part of the
request's fingerprint). An `acquire` without the flag does none of this, on a VM that cannot build too.

### Source store operations (`source-ask`, `source-put`)

A server that names `source_store` in `acquire`'s `features` (its root enables the source store, §2, the store is
usable or not made yet, and the disk ledger reads whole) takes the sources as a manifest and the contents the source
store lacks, instead of the whole archive of `upload`. With the store enabled but unusable, `acquire` records the
grant event `source_store_unusable` (its message the reason, §2) and does not name the feature. A command of these
two on a root that does not enable the store → `source_store_disabled` (exit 4).

The manifest is the gzip of one JSON document `{"format": 1, "entries": [...]}`, at most 64 MiB uncompressed, its
entries in the order of an archive: `p` the path (UTF-8) or `pb` (base64 of its bytes), `t` the type: `f` a file
with `h` (sha256 of its bytes, lowercase hex), `s` (size) and `x` (true when the owner may execute it); `d` a
directory; `l` a symlink with `l` (its text) or `lb` (base64); any other type is a member `upload` refuses. Its
`manifest_sha` is the sha256 of the uncompressed document. A manifest that cannot be read, is larger, has another
format, an entry without its fields, or one content with two sizes is answered `archive` with reason `manifest`. A
readable one is checked as `upload` checks an archive of the same members (paths, links, member count, the grant's
disk budget) and refused with the same codes.

`source-ask` answers:

- `published` when the grant's last operation had the same manifest and published it as `repo/`, and `repo/` is
  that tree still (its inode; a record that names another tree is asked for again as below): nothing to send,
  `files, bytes` of the tree and `sent_files, sent_bytes` of that operation.
- Otherwise the grant's previous operation is ended (below) and a new one begins, `op` (16 hex): `need` lists the
  contents the store lacks (each once, sha256) with `need_bytes`, their sum; `none` when it holds them all. The
  contents it holds are pinned for the operation, so they stay until `source-put` or the operation's end.
- With `--publish` (a server that names `source_publish` in `features`; an older one refuses the argument), the
  manifest may be followed on stdin by contents the client offers, a gzip tar as the contents of `source-put`
  (members named by their sha256, each a content of the manifest with its size; nothing when it offers none). For
  an operation that would be answered `none` or `need`, the offered contents are received as `source-put` receives
  them, those the store holds already read past (a member that is not a content of the manifest, one of another
  size or type, one sent twice: `source_mismatch`). When nothing is lacking then, the tree is built and published
  within the same command, as `source-put` publishes it, with its errors (`source_missing`, `source_mismatch`,
  `source_stale`, `source_store_unavailable`, the errors of the publication); it is answered `published` with its
  `op`, the `files, bytes` of the tree and the `sent_files, sent_bytes` of the contents it received, and refreshes
  the activation again when it publishes. Otherwise it is answered `need` with what is still lacking, and the
  `source-put` that follows sends that alone; its `sent_files, sent_bytes` count what the ask received too. An
  `archive` answer and an earlier `published` read nothing of the offered contents. The client offers the contents
  the store cannot hold yet, such as its runner script, which names the run: one call instead of two when the store
  holds every other content.
- `archive` with `reason` when the archive must be sent with `upload` instead: `manifest` (above), `ledger` (the
  ledger does not read whole), `line` (the store's filesystem has no room for the operation's record), `miss`
  (`need_bytes` above the root's `source_fallback_bytes`), `promised` (its pins would leave the store less to evict
  than the other grants were promised of it, §2).

An unusable store → `source_store_unavailable` (exit 12, `details{path, reason}`). `source-put` takes the line `op`
and then the contents of `need` as a gzip tar, each a regular member named by its sha256 (nothing when `need` is
empty). A member not asked for, one sent twice, one of another type or size, or bytes that do not match their name →
`source_mismatch` (exit 4); a content of `need` not sent, or one of the tree no longer in the store (§2) →
`source_missing` (exit 4, `details.sha256`); an `op` that is not the grant's current operation as `source-ask`
answered it (an operation ended by a later `source-ask`, `upload` or the release, or one published already), or one
another living `source-put` is receiving into (`details.reason: writing`; that one goes on) → `source_stale` (exit 4); no room on the store's filesystem → `source_store_unavailable`. Before its first member,
what the grant was promised of the evictable space is made free as at the entry of `upload` (§4). The tree is built from the
store (every file copied, never linked, its bytes checked) and published as `repo/` as `upload` publishes, with its
errors; a later `start` runs on it. `uploaded` of the grant (`diagnostics`) is then `{files, bytes, at, via:
"source_store", sent_files, sent_bytes}`; an `upload` on a root that enables the store, or of a grant that had an
operation, records `via: "archive"`. The client records the way on its side as the run's `upload`
(`progon show <run>` and its `--json`); after a `source-put` or a publishing `source-ask` without an answer and a
failed `upload` it takes the way from this `uploaded.via`.

An `upload` checks its 900 s server deadline while making room, unpacking the archive and before publication.
Expiry stops its eviction and returns `upload_timeout` (exit 12). Release closes the grant's open marker and stops
the upload's eviction and writes with `grant_released` (exit 4). An interrupted upload keeps the previous sources.
Source transfers use the same release check. The server budgets 60 s for `source-ask` and 300 s for `source-put`
or `source-ask --publish`. These commands and `upload` check for release or expiry while waiting for input from a
connected peer. Once the source transfer budget expires, room-making stops and the call returns
`source_store_unavailable` (exit 12, `details.reason: timeout`).
Rebuilding a tree from cached contents checks the same stop signal between entries and file chunks,
including on a root whose source store is on a separate filesystem.
When a source ask falls back to the archive, cleanup of its unannounced operation has at most 2 s within the
call deadline. If the store is still busy, its pins and record can be reclaimed after the request process exits.
A release with the grant's token and a forced release take ownership of cleanup before waiting for the grant lock.
They close the open marker if the grant has one. A transfer on a legacy grant without a marker checks whether
its cleanup lock is held for exclusive use. An in-flight transfer can see the closure while it holds the grant
lock and stop before recording a publication. Cleanup and the forced-release audit still wait for the grant lock.

The fill: on a root that enables the store, `upload` takes the sha256 of each regular file of the archive as it
writes it; once the file is written whole, a content the store holds is used (nothing written) and one it lacks is
copied from the written file into the store (its own copy, never a link to `repo/`); the store is made first when it
is absent. The work the fill adds (making the store and its record, the copies) takes at most `max(2 s, 30 %)` of the
time the unpacking took beyond it, checked before and after each file and at its end, and none past 600 s after the
command began; a fill past it stops (`time`), the files already in the store stay. A refusal of the store (unusable, the ledger not whole, no room on
its line, an input or output error) or the copy out of its time stops the fill of this upload only: the upload ends
as it would without the store, with the same answer, codes and tree, and records one grant event
`source_store_skipped` (`code`: `unusable`, `ledger`, `line`, `io`, `time`; `details{files_skipped, bytes_skipped}`).
A later cold `upload` of the same tree adds what was left. Nothing of the fill outlives the command, nor the grant: its
cleanup ends the fill of an `upload` still running. The fill checks the grant's open marker before each copy
block and again when it commits a file, including when its tombstone could not be written. A root that does
not enable the store adds nothing to it and copies nothing out of it on `upload`; it may still evict from it, as
every root of this version does when its admission or a write needs the room (§4 "Source store room").

One operation at a time per grant, held in its record: a `source-ask` or `upload` ends the previous one, and so does
the grant's cleanup: its process, when still writing, is stopped (SIGTERM, then SIGKILL after 5 s, waited for 10 s
at most), and removal of its tree, received files and pins is attempted independently. Its record in the store
is removed once both the received files and pins are gone. What fails is left to the next end or `gc` (§2), the
operation a tombstone when that could be written. A publication cut short is settled by the grant's next command that takes
its lock (`source-ask`, `source-put`, `upload`, `start`): `published` when `repo/` is its tree, else ended. An I/O error
checking or restoring the previous tree fails the command and leaves the replacement on record for a retry.

### Image stage (`image-build`)

A grant acquired with `--image-build` builds the project images of its run before `start`: the folders of
`.progon/images/` that its final folder reaches (§5 "Image folders"). The stage runs in an executor of its own
(`image-stage`), so a broken connection does not stop it; the client calls the server in short SSH calls only.
The server persists the stage and counts the executor start before spawning it, then records the executor's identity.
`start` and the image stage share the grant's resources. Under the grant lock, `start` refuses a running image stage
with `image_stage_running` (exit 10). A new `--begin` refuses a grant whose start request was already recorded with
`grant_started` (exit 4).
The credentialed image-stage commands use one `invalid_credential` response (exit 3) for an absent grant or invalid
credentials.

- `--begin`, stdin `{final, folders:[{name, tree, bytes, entries}], timeout_seconds}` (≤ 64 KiB; 1..64 folders,
  names as folders of `.progon/images/`, trees `sha256:<64 hex>`, `timeout_seconds` 60..86400; `bytes` and
  `entries` counted for the first folder of each distinct tree, together within the limits of one folder in §5,
  else `image_build_invalid` with
  `transfer_limit` or `member_count_limit`) → `stage_id, state, need[tree], replayed`. A malformed request is
  `invalid_arguments`. The same request again joins the stage and answers the same fields with `replayed: true` (the
  outcome comes from `--poll`); another request → `idempotency_conflict` (exit 4). `need`: the folders whose
  graph or Dockerfile-specific ignore-file information the server lacks.
- `--context --tree T`, stdin one folder as gzip tar (§5 "Image folders"), `T` one of the stage's trees → `tree,
  stored`. Folder names identify build inputs and can share one content tree. The limits of §5 count each tree once:
  a tree sent again replaces its own transfer count. Uploads are serialized per grant while heartbeats and cancellation
  remain available. Unpacked bytes and entries of other trees include verified counts from the shared image store.
  After a folder is published, the server gives the advisory eviction inventory refresh a 5 s budget. A scan that
  reaches that budget leaves the previous inventory in place and the upload can still succeed.
  An upload stopped by expiry of the session, cancellation or grant closure returns `image_grant_closed` (exit 4)
  with `details.reason` `session_lost`, `cancelled` or `grant_closed`, including while waiting for the upload lock
  or receiving bytes. If grant cleanup has removed the stage, the interrupted upload still reports `grant_closed`.
  The server checks for a stop under the grant lock before accepting the transfer counts and returning success.
  A stopped upload does not renew the session or commit its transfer counts. A validated folder already published
  in the shared store remains available for reuse.
  A context refused because the stage has ended returns `invalid_arguments` with `details.state` set to
  `succeeded` or `failed`. The client polls for the stage outcome and reads its logs.
- `--poll --seconds S` (0..25, default 0) `--log-offset N` → `stage_id, state: running|succeeded|failed, need[tree],
  current{folder, step, steps, mode, elapsed}, log{offset, data_b64}`, and `outcome` once the stage has ended. The
  answer comes as soon as something changed (state, `current`, `need`, the log past `N`), else after `S` seconds.
  Polling reads local stage and folder metadata without consulting Docker or acquiring image-store locks. A folder whose
  graph is cached but whose other key inputs are missing is requested when the executor finds it needs them.
  A poll refuses an expired grant and requests detached cleanup, without renewing the grant or waiting for cleanup.
  `mode`: `resolving` (the keys and the registries), `waiting` (another stage builds the key), `building` (`step` of
  `steps`, `steps` null until known), `evicting` (a step the stage runs for the folder frees disk, of the image store's data or
  the source store's, §4 "Eviction", "Source store room";
  then the mode it was in again; an eviction while `--context` receives a folder shows no mode), `materializing` (a
  base pulled and stored, a neighbour exported), `awaiting_context` (a folder the client must send: in `need`, also when its content was evicted while the key must
  be built), `present`; `folder` the folder of the chain it is at, `elapsed` the seconds in this mode and folder.
  `log` is the stage's own log from `N`, at most 64 KiB: `offset` is where `data_b64` starts (past a dropped middle
  of a long log, the start of what is kept), the next call asks from `offset` plus its length.
  The executor adds a status line at least every 10 seconds while waiting for image preparation or image-store locks.
- `--log --folder F --offset N --max-bytes M` (1..4 MiB) → `folder, offset, size, complete, data_b64`: exactly the
  bytes `[N, N + M)` of the folder's full log (at most 16 MiB: past that its first 8 MiB, a line that says so and its
  end); `complete` once the folder is done or the stage has ended, `size` then final.
- `--cancel` → `stage_id, state, cancelled`: the executor stops within a second.
  The builder image pull and derivation observe cancellation, grant close, the stage deadline and session expiry.
  A stopped builder pull kills and waits for its Docker CLI within a bounded interval, then closes its output pipes
  without waiting for other writers to release them.
  Cancellation and grant close checked before the terminal stage result is written take precedence over success.
- `outcome` on success: `images[{folder, key, image_id, result: built|present|waited, seconds, registry_checked,
  evicted{count, bytes, estimate_bytes, keys[]}}]` (the folders of the chain, neighbours first; `evicted` is what
  the folder's steps evicted of the image store's data, §4 "Eviction": the source store's contents they evicted, in
  mode `evicting` as well, are not counted in it), `image_id` (the final folder's),
  `seconds`, `logs[{folder, size, complete}]` (the size of each log to read with `--log` before `release`). On failure
  `error{code, message, details{folder, step, tail[≤ 20 lines of ≤ 200 characters], ...}}`, the same `logs` and
  `seconds`, and `images` for the folders finished before the failure. Older servers can omit `images` and `seconds`
  from a failed outcome. Errors include
  `image_build_timeout` with `details.mode` `build` or `wait` and `started_steps`; `image_grant_closed` with
  `details.reason` `cancelled`, `grant_closed` (the grant's record says `closing`, or its open marker is gone) or
  `session_lost`; `image_insufficient_disk` (a step's check before it writes) and `image_disk_full` (a filesystem
  that fell below the line while a step wrote, or after it) with `details.fs` (`docker`, `image_store` or `root` for a
  builder bootstrap pull),
  `available_bytes` and `required_bytes` (§4 "Disk reserves").

When the image stage frees image-store data, its success or failure grant event includes the cumulative
`details{evicted, estimate_bytes, freed_bytes, keys}`, including context uploads and unfinished folders. The keys
belong to the grant's project and the list is limited by the event size. An upload that evicts after the stage
outcome was recorded is accounted for in its own `image_evicted` event.

`--begin` checks that the grant is open under the grant lock before publishing a stage. Once cleanup starts,
`--begin` is refused and an executor that has yet to start work leaves the store unpinned.

The session: `--begin`, a `--context` while it reads (at least every 10 s) and before and after the inventory
refresh, and the entry and the answer of `--poll` are its heartbeats. The client can replay the same begin and
retry a context with the original archive after a lost reply. An answered context refreshes the client's session
window, including after a long transfer.
If the transport fails near or beyond that window during a context transfer before the build deadline, the
client polls immediately and retries transport failures every 5 s. This recovery ends at the earlier of the
build deadline and 50 s from the failed transfer, with each poll bounded to 20 s or the time left. A reply
lets the client follow the outcome or send any folders the stage still needs.
While the last heartbeat is less than 60 s old the stage runs, and each one moves the grant's activation
deadline to at least `max(now + activation_seconds, now + 65 s)`. Polls publish both times together without
waiting for a disk sync while the executor lives. If the update is lost in a VM crash, the last surviving times
apply. The executor stops at once on `--cancel`, when the grant closes, when 60 s pass without a heartbeat and
when `timeout_seconds` pass from `--begin`, also while it waits for a lock or a folder (it asks every second).
Late heartbeats do not renew an expired session or restart its executor.
An active executor finishes stopping. If the executor has already gone, the next call records `session_lost` as the
terminal outcome. During a live session an executor that died is started again by the next call (`--begin`,
`--poll`), from its pid and the pid's start ticks; after 3 starts the stage fails with `docker_error`.
Source store eviction also checks for cancellation while scanning pins and contents and while recounting a missing
estimate. A filesystem call or sort already in progress finishes first. An interrupted recount leaves the
estimate for the next reader.

The executor's order: the folders' graphs; the builder's id (`buildkit_image` as the daemon has it, pulled only when
absent, and its derived image, §6); the keys of the chain (§5; an external base whose ONBUILD triggers are unknown is
stored first, its config being new). A final key whose image is ready is `present` then, with nothing pulled, exported
or waited for (the registries unasked when the tags were checked within `image_check_seconds`, the bases neither
stored nor asked otherwise). Else each folder of the chain, neighbours first: a ready key is `present`; a key another
stage builds is waited for (`waited` when it got ready, below); else its bases are stored (§2 "Image store"; a base whose
registry cannot be reached and that is not stored whole is `image_registry_unavailable`), its neighbours' images
exported, and it is built (`built`). A folder that fails ends the stage: its dependants are not built, and the error
names it. Each key the stage uses gets the grant's project and folder in its record (`projects`) and its `used_at`.
What a build reads is pinned in the grant's `uses/` line (`inputs`) under `evict.lock` (shared) before the stage
relies on it, and stays pinned until the stage ends: an external base's digest before it is stored (its root is
protected the moment it is published) and a pinned index's linux/amd64 image once stored, checked before and after
(gone in between, it is stored again); the image of a folder that another one is built on, under its key's lock as
it is settled (present, waited for or built), checked before and after; that image's root `key:<key>` before it is
exported. The final image is handed out under `evict.lock` (shared): its key checked, the grant's line in `uses/` written, the
key checked again; it stays protected until the grant is released. Record, logs and outcome stay until then.

One build of a key at a time on a daemon, from any of its roots: the holder of `keys/<key>.lock` builds it, every other
stage of the key waits for the lock (`mode: waiting`). A waiter that gets the lock uses the key's ready image first
(`waited`, its `used_at` written), including when a later attempt made it ready. Without a ready image, the waiter
uses the failure of the attempt it observed (`outcome.json`): it ends with that code, message and log and does not
build the key again. A stage arriving after a failure can build the key. If the waiter finds neither an image nor
an observed failure, it builds the key itself from the start.
A pointer left by an earlier success or stop does not keep a waiter from observing the next attempt. An observed
failure that occurs during the wait is retained for that waiter even if another holder replaces the pointer.
A waiter's own leaving (its cancel, its grant closed, its time limit) never stops or restarts the build it waits for.
A waiter whose `timeout_seconds` pass ends at once with `image_build_timeout`, `details.mode: wait`: its folder's log
gets what the observed attempt logged so far when it reached a numbered step (`started_steps: true`). Until then,
the message says that the build had not started its steps, including when the holder is resolving or storing bases.

Codes of a project image's stage, with their exit classes: `image_build_invalid` (2), `image_base_not_found`,
`image_build_failed`, `image_build_timeout`, `image_grant_closed`, `image_unusable` (4), `image_registry_unavailable`,
`image_builder_unavailable`, `image_insufficient_disk`, `image_disk_full` (10).

A `report` verdict's bucket, the one `stats` counts it in; any other label is `other`, kept as it is:

| Verdict label | Bucket |
|---|---|
| `INFRASTRUCTURE FAILURE` | `infra` |
| `TIMEOUT` | `timeout` |
| `CANCELLED` | `cancelled` |
| `GREEN` | `green` |
| `FAILED` | `failed` |
| `CONFIGURATION ERROR` | `configuration` |
| `NOT GREEN (...)`, each of its four forms | `not_green` |
| `BASELINE NOT CONFIRMED...`, each of its two forms | `baseline_not_confirmed` |

The `stats` document. Sources are read in one order: the grant records, then the host (capacity), then the run
history (§2) from the month the window starts in; gc makes a grant's lines durable before it deletes its record, so a
grant is counted once, merged by its id: each fact from the highest rank (a line's `fseq`; the record at its mark's
`fseq` while its facts equal the mark's, past it otherwise; a line wins a tie), the client outcome the one of the
greatest `(at, oseq)`. A grant belongs to the window, its day and the order of grants by the end of the grant (UTC).
Units: seconds, CPUs, MiB, CPU·h and GiB·h of what was requested; a value without a measurement is `null`, a counter
0 is a measured zero, and a share is left to the reader as numerator and denominator (`verdicts` over
`with_outcome`; `oom` and `expired` over `ended`; projects over `mine.confirmed`). Within `format` 1 fields are only
added. Every part is present in every `ok` answer, an empty window included:

- `format` (1), `window{since, now}`;
- `coverage{history{enabled_at, since}, records{since}, data_since, incomplete[{month, source, reason}],
  skipped_lines, refusals{since, incomplete_months} | null}`: the history covers from when it was enabled on the root,
  not before the oldest month it keeps (`history_months`); the records the last `retention_days`; `data_since` is the
  start of their union when that is later than the window, else null. A month the history wrote (`meta.json`) whose
  file is missing (`reason: missing`) or unreadable (`unreadable`) is incomplete, never a zero; a quiet month without
  a file is covered. Refusals are the history's only: null while it is not enabled;
- `ended` (grants that ended in the window), `live` (grants not ended), `with_outcome` (of `ended`);
- `verdicts{infra, timeout, cancelled, green, failed, configuration, not_green, baseline_not_confirmed, other}`: the
  outcomes of `ended` by the bucket of their label (table above, the exact label; any other is `other`);
- `oom`, `expired{activation, lease}` of `ended`;
- `mine{confirmed, inferred, cpu_hours}`: the caller's grants of `ended`, and the CPU·h they and the caller's live
  grants held in the window. A grant is the caller's when its base is `--base`, whole: confirmed, the base of its
  client outcome; inferred (no outcome), the owner without a last segment `/label=value(,label=value)*` (each part
  `[A-Za-z0-9_.:-]{1,64}`), the owner itself without one; an owner cut to `…/id-<32 hex>` without an outcome has no
  base and is nobody's;
- `projects{items[{project, grants}], rest, truncated}`: the projects of the caller's confirmed grants, the 100 with
  the most grants (ties by name), the others one sum in `rest`;
- `repositories{items[{repository, grants}], rest, truncated}`: the same of their repositories, the 20 with the most
  grants; a grant without one is in neither `items` nor `rest` (absent from an older server);
- `wait`, `preparation`, `run`: distributions of the seconds waited for quota (the client outcomes), of the grant's
  preparation (`started_at` − `acquired_at`: from the grant to its start, a grant without a start has none; the
  image jobs stay apart in `preparation_seconds`) and of its run (`finished_at` − `started_at`), over `ended`: `{n, max, exact[[second, count]],
  geometric[[k, count]], exact_limit: 20, alpha: 0.05}`, whole seconds up to 20 kept exactly, above them bucket k
  holds (20·1.05^(k−1), 20·1.05^k]; `n` and `max` exact, `max` null when `n` is 0. The maximum and each bucket's
  upper bound must fit in a finite double. A percentile is nearest-rank: the
  value of rank ⌈q·n⌉ (at least 1), a bucket standing for its upper bound, never above `max`; distributions of
  several VMs add up by their cells;
- `capacity{cpu, memory_mib, disk_mib}`: total minus reserves now; `peaks{cpu, memory_mib, disk_mib, grants}`: the
  greatest sum of what the holding grants requested, and their number, over the moments of the window: a grant holds
  over `[acquired, end)` (a live one to now), cut by the window, so a grant ended at the moment another is acquired
  is not held with it.

Stats reads the host totals needed for capacity without sampling dynamic admission usage. History reuses a grant's
preparation totals once cleanup has fenced preparation and the totals are in its history mark. Garbage collection
uses a shared snapshot of preparation jobs for grants known clean before the snapshot. Its history sync reads
fresh jobs for a grant that finishes cleanup during the pass.

The short document carries no grant, owner or project but the caller's: its filter is about noise and courtesy, not
protection (anyone who can run `stats` can run `--full`). Of ASCII names it stays within 64 KiB. `--full` adds
`days[{day, grants}]`; `verdicts_by_project[{project, started, not_started}]`, `verdicts_by_repository[{repository,
…}]` and `verdicts_by_kind[{run_kind, …}]`,
each side `{verdicts{…buckets}, other_labels{label: count}, no_outcome}` (started: the server saw the run start,
§2); `expired_by_project[{project, activation, lease}]`, `expired_by_repository`, `expired_by_kind`; `usage{by_base[{base,
belonging, cpu_hours, gib_hours}], by_project, by_repository, by_kind}` (a grant without a repository is the row
whose `repository` is null; the `…_by_repository` parts are absent from an older server); `refusals[{refusal, count}]` (the history's `acquire` refusals in the window);
`broker_refusals{count, incomplete}`; `grants`, the facts of each ended grant with its `outcome`, `belonging` and
`base`, in the order of their end.

Usage measurements are nonnegative and must fit in a finite double. An invalid `mine.cpu_hours` makes the
reply unusable. If the caller's pooled CPU-hours are out of range, the client displays `-` in text and `null`
in JSON. A malformed full usage breakdown is ignored on its own. For compatibility, absent hour fields
in the base, project and kind breakdowns count as zero. A usage row whose pooled total is out of range is omitted
from the pool breakdown. Per-VM breakdowns still show their representable totals.
The client rejects malformed required coverage or full sections for their VM. The remaining VMs still form the pool.

`stats --week D`, sent only to a server that names `stats_week` in `features`: the pool's week on this root, for a
view of the pool, with no grant listed. `D` is the first of 8 representable UTC days, `YYYY-MM-DD` (else
`invalid_arguments`, `details.field: week`); with `--since`, `--base` or `--full` it is `invalid_arguments` too
(`details.field: week`). The answer is `{format: 1, week}` alone, read in one pass over the sources above (the window
of the pass starts at the earlier of `D` and `now` − 7 × 24 h), without any lock:

- `now`: the moment of the answer by the VM's clock, cut to its whole second: the one moment every window, holding
  and end of a grant of the answer is counted on, so a live grant holds to the `now` written and a grant that ended
  at it is not in the window it ends; `capacity_cpu`: the static CPU capacity (total minus reserve, as
  `capacity.cpu`);
- `days`: exactly 8 entries, `D` to `D`+7 in order, each `{day, since, until, cpu_hours, wait, coverage}`: the
  window of the day is `[start of the day, min(end of the day, now))`; `cpu_hours` the CPU·h requested by the grants
  of every owner, with or without a client outcome, over their holding cut by the window (a grant holds from its
  acquisition to its end, a live one to `now`; a grant past its deadline holds until the gc pass that ends it, so
  its CPU·h at any moment before that pass are the same before the pass, after it and after its record is deleted),
  rounded to 6 decimals; `wait` the distribution (as `wait` above) of the seconds waited for quota of the client
  outcomes of the grants that ended in the window; both null when the day's `coverage` is `none`; a day fully covered
  without a grant is `cpu_hours: 0` with an empty `wait`;
- `top{since, until, projects[{project, cpu_hours, cpu_seconds}], coverage}`: the window `[now − 7 × 24 h, now)`,
  separate from the 8 days. It lists every project with positive usage, ranked by exact CPU-seconds, ties by name.
  `cpu_seconds` is the unrounded contribution, a positive decimal integer or a fraction of positive decimal
  integers separated by `/` (a string of at most 1024 characters, e.g. `"3602"` or `"1/1000"`). Its value in
  CPU-hours must be within the finite range of a double. Clients sum it
  across VMs before rounding to CPU-hours. `cpu_hours` is rounded to 6 decimals and is the fallback contribution
  for an older server without `cpu_seconds`;
- `coverage{state, reasons}` of a window: `state` `full` (no reason), `partial` or `none`; `reasons` of
  `before_data` (the window starts before the sources' `data_since`; `none` when it ends at or before it),
  `history_month_missing`, `history_month_unreadable` (a month of the window in `incomplete`), `skipped_lines` (the
  pass skipped history lines whose day cannot be told: every window of the months it read is incomplete) and
  `after_now` (the window does not start before `now`: `none`). With missing or unreadable history, a window is
  `none` when it has no usable history, falls outside the grant record retention window and no surviving grant
  contributes to it.

The answer holds 8 days and one entry per project of the 7 × 24 h window, however many grants the root had.

`report` and `stats` take and ignore arguments they do not know, so a newer client can send more; every other
command refuses them (`invalid_arguments`), and none of these two takes an abbreviation of a known one. An
incompatible change of either is a new feature name.

`kind` of an `insufficient_capacity` refusal (`resources` names the resources concerned):

| `kind` | When | `retryable` | Client |
|---|---|---|---|
| `transient_shortage` | below the static capacity, but not within the room now (or fewer than 1000 free inodes) | true | may wait for capacity |
| `exceeds_static_cap` | above the static capacity of the host (total minus reserves) for some resource | false | stops waiting at once on this host |
| `measurement_boundary` | equal to the static capacity for some resource: measured use of a host is never zero, so it never fits | false | stops waiting at once on this host |

A request at or above the static capacity is refused with one of the two non-retryable
kinds even when the room would admit it at that moment. The client ends its quota wait
early only when at least one host refused for capacity, every such refusal is
non-retryable, no host is drained, and no host was skipped, failed or left without an
answer; otherwise it waits to the end of the quota wait.

Runner spec (`start` stdin), a plain run:

```json
{"image": "python:3.12.16-bookworm", "command": ["sh", "/work/repo/.progon-run/run.sh"],
 "cpu": 2, "memory_mib": 2048, "pids_limit": 2048, "environment": {"K": "V"},
 "network": "none", "broker": false, "gateway": false, "relay": false,
 "nuget_cache": false, "timeout_seconds": 900}
```

and one with Docker and a BuildKit daemon:

```json
{"image": "python:3.12.16-bookworm", "command": ["sh", "/work/repo/.progon-run/run.sh"],
 "cpu": 1, "memory_mib": 1024, "network": "grant", "network_alias": "runner", "broker": true,
 "timeout_seconds": 900, "buildkit": {"cpu": 1, "memory_mib": 1024}}
```

| Field | Type, range | Default | Notes |
|---|---|---|---|
| `image` | image reference | required | present on the host (`image` first), else `image_missing`; the id of the grant's own image stage's final image starts a project image (below); a reference to the repository of project images in any spelling (`progon-image:<t>`, `library/progon-image:<t>`, `docker.io/library/progon-image:<t>`, `progon-image@sha256:...`, the registry host in any case) → `invalid_spec` with `details{field: image, reason: reserved}` |
| `command` | non-empty list of strings | required | |
| `timeout_seconds` | integer 1..86400 | required | the lease is this plus `lease_grace_seconds` |
| `cpu` | number > 0, a whole number of nanoCPUs (at most 9 decimals) | the grant's | |
| `memory_mib` | integer ≥ 6 | the grant's | |
| `pids_limit` | integer 32..4096 | 2048 | |
| `environment` | object of names to strings | `{}` | reserved names below |
| `network` | `none` \| `grant` | `none` | `grant`: the grant's own bridge network |
| `network_alias` | DNS label | none | needs `network: grant` |
| `broker`, `gateway`, `relay`, `nuget_cache` | booleans | false | `gateway` and `relay` need `broker: true` and `network: grant` (§6) |
| `buildkit` | `{cpu > 0 (as `cpu`), memory_mib ≥ 256}` | none | the grant's BuildKit daemon (§6); needs `broker: true` and `network: grant` |
| `export_paths` | list of 0..64 patterns, each 1..512 characters | none | files of the run's `repo/` that `results` adds to its archive under `.progon-export/` (below); every pattern starts with `repo/`, its components are names with `*` (any characters but `/`) and `?` (one character), or `**` alone (any directories, none included); no absolute path, no empty, `.` or `..` component, no other glob syntax (`[`, `]`, `{`, `}`, `\`) → `invalid_spec` with `details{field: "export_paths", index}`. Part of the spec, so of its fingerprint: `start` again with another list → `idempotency_conflict`. Announced by `features` in `acquire` |

Unknown keys → `invalid_spec`, as is every value outside the table. `cpu`/`memory_mib`
must fit the grant (Σ caps of the grant's containers incl. broker-created ones), and the
runner's caps plus the BuildKit daemon's must fit it too.

The run container runs as `runner_uid:runner_gid`. Before it starts, the server adds to its `/etc/passwd` and
`/etc/group` (in the container's own layer, through `docker cp`; the image is not changed) an entry of the runner's
uid (`progon`, home `/work/home`, shell `/bin/sh`) and of its gid where the image has none, so a tool that asks who
the user is (getpwuid, Node's `os.userInfo()`) gets an answer whatever uid the runner has on the VM. A name the image
has is passed over for the next free one (`progon-<id>`, `progon-<id>-2`, ...); an id the image already has an entry
of is left as it is; each file keeps its mode and owner. Each file is taken on its own: one the image does not have,
one over 4 MiB or one not read in time is named in a `runner_user_skipped` event, and the other still gets its entry.
Reading and writing them take at most 45 s of `start`; with no time left for the write, nothing is written (event
`runner_user_skipped`). A copy that fails is undone by writing the image's own files back (event
`runner_user_skipped`), and the container starts as before. When they cannot be written back, the container is
removed and `start` fails with `docker_error` (event `runner_user_failed`); a container the server began to write and
did not finish (a crash, a removal that failed) is made again from the unchanged image by the next `start` of the
grant, while one whose create got no answer is taken as before. No run starts with a damaged `/etc/passwd`. It gets
from the server, besides `environment`:
`HOME=/work/home`, `PROGON_GRANT_ID` (the grant id, the value of its `progon.grant` label),
`PROGON_SHARED_GID` (the server's primary gid, the only group the broker accepts in a container's
`GroupAdd`: `docker run --group-add "$PROGON_SHARED_GID"` gives a sibling container the runner's group),
with the broker `DOCKER_HOST`, with `nuget_cache` `NUGET_PACKAGES`, on a grant network with IPv6 (§2
`run_network_ipv6`) `PROGON_NETWORK_IPV6=1` (glibc and a JVM still pick IPv4 first over the network's ULA source
address; a tool told so can prefer IPv6), with `buildkit`
`PROGON_BUILDKIT_HOST` (`tcp://<daemon IP>:1234`), `BUILDX_BUILDER=progon` and `BUILDX_CONFIG=/work/home/.docker/buildx`. When
`runner_gid` is not the shared gid, the run container gets the shared gid as a supplementary group
(`--group-add`), so it always has it. With `nuget_cache` the server copies the completed packages of the shared
cache `cache/nuget/` into `/work/nuget` before the run; nothing the run writes there goes back: a package's
`.nupkg.sha512` there is the run's own, so the shared cache holds only what the operator put in it
([install.md §3](install.md#3-servertoml)). Servers up to 0.5.7 copied a run's packages into it, so the cache is
read only while it holds the operator's mark `cache/nuget/.progon-cache-version` with `1` (a regular file of the
server user; the server never writes it); without it nothing is copied and the grant records a
`nuget_cache_untrusted` diagnostics event. `environment` may not set `HOME`, `PROGON_GRANT_ID`,
`PROGON_SHARED_GID` or `PROGON_NETWORK_IPV6`, nor the names the server sets for an enabled feature (`invalid_spec`). It may set
`PATH`: with the broker the tools directory is put in front of it (in front of the image's own `PATH`
when `environment` has none).

A project image: when `image` is the `image_id` of the outcome of this grant's own image stage (`image-build`,
state `succeeded`), the run container is made as for any image, and besides: the image's ENTRYPOINT is not run
(`Entrypoint []`) and its HEALTHCHECK is off (`Healthcheck {Test: ["NONE"]}`); its USER, WORKDIR and CMD never apply
(the runner's user, `/work/repo` and `command`, as for any image); its ENV stays and `environment` is set over it. Each
`VOLUME` of the image that no mount of progon's has: a path under `/work` is a bind of the same directory of the
grant's work directory (made empty when absent; one that is not a directory, a symlink included, refuses
`unsafe_path`), so no anonymous volume hides the run's files; any other path a volume `pg-<12>-vol-<n>` (by the
paths' order) labelled for the grant, which Docker fills from the image and the grant's release removes. The same id
named by another grant, or any other image of this grant, is an image like any other. When the image is no longer on
the host, `image_missing` with `details{image, hint}`: the run is made again, nothing takes the image's place. When
its container cannot start because the image lacks the command's executable (the OCI runtime's `exec: "<name>":
executable file not found`, or `stat <path>: no such file or directory` for a path), the container is removed and
`start` fails with `image_unusable` (exit 4) and `details{image, missing: [<name>], hint}`: a project image needs a
POSIX `sh` and progon's utilities in its PATH. Any other failure to start, and this one for any other image, keeps its
code.

Declared exports (`results` of a run started with `export_paths`), in two steps:

1. The server walks the run's `repo/` with a walk of its own: one directory descriptor at a time, each opened
   below its parent with `O_NOFOLLOW|O_DIRECTORY`, entries listed on it (`os.scandir`), a directory entered only
   when a pattern can match below it. A file matching a pattern is taken when it opens with `O_NOFOLLOW` as a
   regular file with a single link and is not named `.netrc`; it is copied into `state/uploads/<gid>/.export-*`
   (never mounted), at most the size it had when its budget was checked; after the copy its size, mtime, ctime
   and link count are compared with that check, and its name must still be the file copied: any difference lists
   it in `changed`.
   Nothing outside `repo/` is reached: not the `.owner` marker, `home/` or the runner's other directories. After each
   copy every directory on the way down must still be the entry of its parent it was opened as: a file read through
   a directory the run moved meanwhile (out of `repo/` too) is not taken (`skipped`, reason `moved`).
2. The archive: `results/` as without the key, except that the run's own `results/.progon-export` is left out
   and every file goes through a copy too; then the copies under `.progon-export/repo/<path>`; then, as the last
   member, `.progon-export/export.json`. The staging directory is removed in any case.

Limits of step 1 (one export, all patterns together): 500 000 entries listed (every entry counts as it is read
from its directory, matched or not, and no directory is read past the limit), 100 000 files, 256 MiB. Reaching
one stops the walk: the archive keeps the files taken before it. An empty `export_paths` reads nothing of `repo/`.

`export.json`: `format` (2; absent from a server before it, whose marker names a directory it could not open
without the final `/` and no link standing where a directory could be), `declared` (the patterns),
`matched_per_pattern` ({pattern: files matched, taken or skipped}),
`unmatched` (patterns that matched nothing), `exported` (files in the archive), `skipped` ([{path, reason}]; a
path ending with `/` is a place below which a pattern could match that the walk did not enter: a directory it could
not open, or a link standing where such a directory could be, never followed; a link one pattern matches and another could
match below (`logs` and `logs/*.log`) is named once, as the place, and that entry is the skip of both, counted once;
at most 1000; `reason` is `netrc`, `symlink`, `hard link`, `not a regular file`, `moved` or `unreadable: <error>`),
`skipped_total`, `changed` (paths, `repo/...` and `results/...`, of files that changed while they were copied:
what was read is archived, never padded), `limit_hit` (`scan`, `files`, `bytes` or null), `failed` (null, or why
the export failed: step 1, among it a `repo/` that cannot be opened as a directory, the staging directory that could not be made or opened, or a copy into it that failed;
then no declared file is in the archive, and `results/` is whole: its files are read directly, as without the
key). The `results` call itself does not fail for any of these: of the run's directories it needs only `results/`.

The client's side: the adapter's patterns are decided when the run is prepared and kept with the run's spec; the
client puts `export_paths` (possibly empty) into the runner spec only when the grant's `acquire` reply names
`export_paths` in `features`, before the first `start`, so a repeated `start` sends the same spec. With a server
without the feature it sends no key and notes that the declared files are not available. It reads
`.progon-export/` and its marker only from a server it sent the key to; from another, whatever is there (the run's
own `results/.progon-export`) is ignored. A missing marker means the export was cut; a file named in `skipped` or
`changed` is not whole.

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
one; the grant keeps `cleanup_pending` and the next release or gc pulls again.

Grant states: `offered` → `running` → `exited` → `released`; `expired` when the
activation deadline or the lease passes (the server then cleans up as in `release`).
The credentialed commands other than `live`, `diagnostics` and `release` take the grant
through `reconcile` (label scan for that grant) and the deadline check first; `release`
reconciles and cleans up. The workdir goes at release or expiry; the grant record stays
`retention_days` longer, for `diagnostics`.

Operator commands (`gc`, `preparation-clear`, `drain`, `undrain`) take no grant credential: the trust boundary is
SSH access to the server's user on the VM, as for every command. A client never calls them.

## 4. Admission

The installer schedules `gc --scheduled` for each root every ten minutes (see [install.md](install.md)). It waits
up to 120 seconds for that root's GC lock. The pass
reports periodic image eviction in `owned_images{eligible, removed, retained_unproven_pull?, skipped?, error?, partial?}`.
The optional `retained_unproven_pull` counts otherwise eligible named pulls with an absent or changed Docker tag
timestamp, in both ordinary and dry-run reports. Pulls can be eligible only after the server records the new image
ID, references, and tag timestamp of its own pull. A floating-tag refresh that keeps the image ID can add the
manifest it reports to that record when the prior references and timestamp prove ownership and the inventory
contains the image ID. If listing the IDs fails after verifying the daemon, the refresh can advance the timestamp
only when the ID and all recorded references match both observations and the prior timestamp matches the record.
The collector can
consider one tag and multiple proven digests from its repository. The
collector also considers labelled build outputs with a matching key record or derived BuildKit tag. Docker
checks references and container use before removal, and the collector defers while any registered root has a live
grant. Legacy grant-image recovery uses its own binding, build fence and peer-ownership checks. It can remove
verified dangling steps of finished grants while other grants are live, before image store housekeeping runs.
With candidates ready, scheduled recovery uses one 120 s wait budget for `state/preparation.lock`, then
`builds-admission.lock` exclusive, then `builds.lock` exclusive. Classic builds take the locks in that same order,
with shared store locks. They release admission after taking `builds.lock`, which they keep through the terminal
job record. The collector releases admission when it takes the build fence or its wait expires. It verifies
ownership and removes steps only while holding the build fence. Older roots share `builds.lock` and may still start
during the wait. Other GC modes try the preparation and build locks without waiting.
The scheduled pass holds the root's GC lock through recovery, so requests skip starting another background pass
during the wait. Once recovery has the root's preparation lock, native preparations on that root wait for it too.
Ordinary GC returns `legacy_recovery{eligible, removed, protected?, skipped?, error?}`. `protected` counts images
excluded by recorded ownership. With no removal the report names the skip or error, such as `builds_busy`,
`recent` or `no_safe_candidates`. A candidate whose grant record or image history cannot be read is retried in a
later turn. The next hourly inventory still adds newly found candidates to the queue. The timer logs this result.
`gc --dry-run` reports the periodic plan, the legacy
dangling-image inventory candidates and the last recorded `legacy_recovery` result, when available, without
changing state. These operator options preserve the client-server protocol version.

`room = measured free − reserves − startup debt − CPU floor debt` per resource, with reserves
from `server.toml`. A live grant in its startup window (its first 60 s after `start`, or not started yet) owes
its whole CPU and memory budget less what its containers measurably use, an `exited` one too (the grant's state
follows its run container only; another of its containers may still run). Past the
window a `running` grant owes `cpu × cpu_floor` (`server.toml`, §2) less the CPU it measurably uses, and no memory:
it counts with max(measured, granted × `cpu_floor`) CPU; an `exited` one owes no CPU. A long run in a quiet phase
thus lets in less than its idle cores: with `cpu_floor` below 1 the grants' CPU can still add up to more than the
cores once all are busy again, by at most `cpu × (1 − cpu_floor)` per such grant; 1 rules that out, at the price of
idle cores. A usage that cannot be measured counts as none; finding the containers' cgroups (`docker container inspect`)
gets at most 10 s per request, grants left past that are counted unmeasured. Disk room also subtracts the
unused part of disk budgets of live grants. Admission counts the grants of its own
root only, and measures the filesystem of the root only. No server queue: the client polls
`status`/`acquire` on all hosts and waits up to its `quota_wait_seconds`.

Disk room (in `status` and `acquire`) adds what eviction could free there: the evictable space on the root's
filesystem in the image store's snapshot `inventory.json` (at most 300 s old; an older one, another filesystem's
entry or no snapshot adds nothing), less every live image claim on that filesystem and the unclaimed unused part of
every live reserve there of another root's grant (below), never less than 0, and the root's build cache on its filesystem as its
entries estimate it (§2 "Build cache"; an estimate only, read from `state/build-cache.json` without Docker). A grant
that the free space does not hold gets the build cache back first: before anything is claimed,
the cache goes least recently used first until the missing bytes are free or nothing more can go (the preparation
flock taken without waiting; a daemon on another filesystem keeps it; no removal starts later than 20 s after it
began, so the acquire answers within its client's wait), and the free space is measured again; the grant is
admitted only on what that measure and the claims below hold, never on the estimate. An estimate may count too
little (a layer of many small files frees more blocks than its size): an `acquire` refused only for disk
or inodes (`transient_shortage`, `resources` of `disk_mib` and `inodes` alone; no estimate counts the cache's inodes)
while the root's build cache holds entries on its filesystem is
decided again so, the cache given back first. When the measured inodes are already below the admission floor,
the cache is tried before the workdir and markers are made, then the regular ledger check measures again.
`status` names the room as provisional meanwhile
(`room_provisional`, §3), so a client asks. To claim image space, admission holds `evict.lock` shared while Docker
measures the evictable space and a fresh snapshot is written. The inventory gets up to 30 s. Admission then
reads the ledger and measures the free space again under `ledger.lock` before it publishes the grant. The
part of its budget the free space does not hold is written as
its claim `claims/<r>-<gid>.json`; when that part is more than the evictable space less the claims and other
roots' unclaimed unused reserves now, the acquire is refused as `insufficient_capacity` (`transient_shortage`, `disk_mib`)
and no grant is made, so two acquires of any roots never count on the same bytes. A grant that fits without it
writes no claim; its reserve is still written under `ledger.lock`, after the root's free space is measured again
there (below, "Source store room"). Each eviction for the grant's own steps makes its claim on that
filesystem smaller by the bytes it freed as measured (not as estimated), and removes it at zero; the cleanup
removes it with the reserve. The snapshot is written by every check an image step makes of its filesystems below
(whether it evicts or not; receiving a folder writes it once, when the folder ends, not for each file), after every
eviction of a step, by an acquire that claims, and by every `gc` pass after the image store's lifecycle (a
snapshot that cannot be written then is left to the next pass and changes nothing of the pass's answer), so the pass each `acquire` starts keeps it
fresh; `status` reads it and asks Docker nothing for it. A `status` that finds the snapshot of a bound image store
missing or older than 300 s starts that detached `gc` pass as `acquire` does (§3 `gc`: one at a time, none while one
runs) and answers at once with the room it has: on a VM no `acquire` reaches because its room counts nothing
evictable (clients choose VMs by `status`), the pass measures the evictable space and a later `status` (the client's
quota wait polls again) counts it. A fresh snapshot, or a store not bound or not usable, starts none. An `acquire` refused only for disk (`transient_shortage`,
`resources` `[disk_mib]`) while the snapshot of a bound image store is missing or older than 300 s is decided again
on fresh measures as for a grant that claims. Docker measures the evictable space if the free space cannot hold
the budget. A grant that fits then
gets its claim, and otherwise the refusal stands with the room of those measures. Only that refusal asks Docker;
without the source store on the root's filesystem a fresh snapshot is never measured again. So a VM left idle with
its disk full of evictable images admits again.
With the source store on the root's filesystem, a refusal for disk, inodes or both is decided again so whatever the
snapshot (its estimate moves as the store is used and evicted; below, "Source store room").

Disk reserves. Every grant of every root on the Docker daemon, with or without `--image-build`, publishes its disk
budget in the image store (§2) at `acquire`, before its record: `reserves/<r>-<gid>.json` {grant_id, root, fs,
budget_bytes, used_bytes, updated_at, marker_path}, `fs` the `st_dev` of its root's filesystem; `used_bytes` (what
its workdir holds, as admission counts it) is rewritten after each preparation step, and the cleanup removes the
record (an acquire that fails before its record removes it too; a replay writes none). A new acquire waits up to 2 s
per attempt for `ledger.lock` and retries within a 10 s budget, releasing the root's state lock between attempts.
An acquire that needs to measure image backing uses the same wait budget for `evict.lock`.
The budget starts after the root's state lock and preliminary admission checks on the first attempt.
Each attempt checks for a replay and rechecks draining and capacity. If the lock stays busy, the answer is
`insufficient_capacity` (`transient_shortage`, empty `resources`,
`details.cause: disk_ledger_busy`). A record whose `marker_path`
(the grant's open marker) is gone, or that cannot be read, holds nothing. `claims/<r>-<gid>.json` {grant_id, fs,
bytes, marker_path} is space a grant was admitted on that eviction must free for it. The steps of the image stage
must leave free on the filesystem they write the line: the root's `reserve.disk_mib` (server.toml) plus the unused
part of every other live reserve on that filesystem (`budget_bytes − used_bytes − image claim bytes`, at least 0).
Preflight and the watch count the claimed part in the image eviction pool only to the extent it is still backed by
eligible data. The backing measurement only scans candidate data on the filesystem being checked. When the local
inventory alone fully backs the claims, the line needs no Docker discovery. A shortfall
must stay in free space, up to the reserve bytes discounted by the claims. An inventory
interrupted by its local deadline, a transient Docker failure or an unresolved Docker image filesystem is retried
once with a fresh deadline. A completed measurement still counts if its last operation finishes after the local
deadline, subject to cancellation of the step itself. The Docker discovery and disk-usage checks get their own
inventory budget after the local scan. If the Docker filesystem remains unresolved on the retry,
a completed image-store scan counts only its verified bytes. When more backing is needed and Docker is known to
share that filesystem, the Docker disk-usage scan must also finish. If the backing still cannot be established, those bytes
are required in free space. The line also
includes every other grant's live claim on the source store there
(`source-claims/`, its `bytes`) and every other grant's live write into it there (`source-writes/`, its `bytes`, its
writer living: §4 "Source store room"). Folder uploads use the same write records on the image store's filesystem.
The grant's own records are not in the line, and records of another filesystem
never are. The check before a step and the watch during it use that one line. The
ordinary preparation steps (pull of a plain `image`, build, commit, load) keep their threshold, the preparation floor
(5 GiB) plus the grant's own budget on the root's filesystem, whatever the other reserves.

For an image step of unknown size, the server verifies the ledger's Docker binding before realizing a grant's
source byte claim. The claim is published at admission and can only shrink. If no claim can apply on the
filesystem the step writes, this part of preflight needs no Docker binding lookup.

Each image step checks the filesystem it writes before it writes: receiving a folder (the image store's, the line
plus a write window), materializing an external image (where the daemon keeps its images, §2 "Build cache", and the image
store's, before the pull), exporting a neighbour (the image store's), copying an export into `oci/` (the image
store's, again after the export), building a folder (the daemon's and the image store's, before the builder starts),
importing the built image (the daemon's, before the load). The final preflight reads the line under
`ledger.lock`. A folder upload reserves a window under that lock and reuses it across files. The window is up to
4 MiB when files fit inside it, or one larger file. Each file checks available blocks and spends part of the window.
When the window runs out or free space falls below its line, the server checks the backing again and reserves a
new window. The reservation counts for competing grants until the upload ends or its writer exits.
The inventory used to verify backing is measured before the final ledger check, under a shared eviction lock.
If eviction already holds the lock, the check uses the full reserve line.
When the free bytes cannot meet even the discounted line, source eviction may begin before taking the lock.
The final check always follows source eviction. Short of the line, it evicts there
(§4 "Eviction") up to the line and no further. Grant-driven image
eviction waits for `evict.lock` exclusive for up to 120 s, then has up to 120 s for eviction. Any earlier
caller deadline or cancellation still applies. It takes `ledger.lock` to
read the other grants' claims, recheck the image step's free-space line before each candidate removal, and settle the
requesting grant's own claim by the measured space freed.
Candidate scans, Docker calls and removals run with the ledger available. Ordinary preparation and source
uploads follow the same order. A candidate is skipped if its removal would leave fewer estimated eligible bytes on that
filesystem than other grants' live image claims. When there are recorded key images, folders count as backing for
an OCI removal only after the Docker image filesystem has been verified. Before each deletion, eviction rechecks
the claims and recalculates its candidate if new claims need backing. A root running an older server can still publish a claim during one
deletion because its admission does not take the shared eviction lock. An indivisible candidate can leave the step short
even when the total estimate looks large enough. Before it refuses, the server reads the line and the free space
again: the inventories take as long as a loaded daemon needs, and a grant that ended meanwhile holds nothing. Room
that another writer took during an inventory is evicted for once more, in the same order. An image step still
short returns `image_insufficient_disk`
with `details{fs: docker|image_store, available_bytes, required_bytes, evictable_bytes, eviction_limit}`.
`eviction_limit` (it may be absent) says what limited eviction: `no_candidates` (nothing that may go is
left), `busy` (nothing but build cache may be left, and another preparation or build holds it), `unavailable` (the
same, and the daemon did not answer), `claimed` (what is left backs other grants' claims, or could not be removed),
`room_taken` (eviction made the room and other writers took it again) or `timeout` (its 120 s ran out). Only once that check
passed is the step watched: the pull, the export, the copy into `oci/` (at each chunk), the build and the import have
the filesystems they write measured every 2 s (the first time when they start; the waits for locks before the check
ask only for a cancel, a closing grant, a lost session or the time limit). An OCI copy checks the disk watch before
retrying a contended lock so a backing measurement can take the inventory lock itself. One below the line first gets the root's
build cache there back (§2 "Build cache"; the watch evicts nothing else; a cancel meanwhile ends that after the
Docker call under way and stops the step) and is measured again, its line too; still below, it stops the step with
`image_disk_full`, `details{fs, available_bytes, required_bytes, eviction_limit}` of that filesystem as measured,
`eviction_limit` (it may be absent) being what kept the build cache from freeing enough: `no_candidates`, `busy` or
`unavailable`, its partial result
removed and nothing published (between two measures a step may briefly go below the line). Before a copy into `oci/`
publishes its root, the image store's filesystem must be at the line, and after the import both filesystems of the
build, evicting when short; otherwise nothing is published (the new image goes, no record is written under the key)
and the step fails with `image_disk_full`, `details{fs, available_bytes, required_bytes, evictable_bytes,
eviction_limit}` as above. At the
transition from build to import, the import preflight can evict on either filesystem before the import starts its
own disk watch. A build's preflight runs within its shared attempt. An `image_disk_full` or
`image_insufficient_disk` refusal, details
included, is the failure of that attempt, which the
stages waiting for that build get as theirs (§3). A builder bootstrap pull uses ordinary preparation admission.
If that admission refuses for disk, the image stage reports `image_insufficient_disk` with `fs: root` and the
preparation disk measurements, so the client can try another VM. The ordinary
steps, short of their threshold, evict on the root's filesystem before they refuse (the root's build cache first, §2
"Build cache", then the source store's and the image store's data): the step goes on in the same
call, or `insufficient_disk` carries `details{available_bytes, required_bytes, evictable_bytes}`; a grant event
`image_evicted` counts what went (`details{evicted, estimate_bytes, freed_bytes, keys}`). The broker's `load` (§6
"Loading images") is admitted by that threshold before the first byte of its body is read, and the threshold is
watched while the body is spooled. A root without a usable
image store (no home for the default, a directory others may write) publishes and reads nothing. A store bound
to another daemon is excluded at `acquire` and left untouched by grant operations. The Docker-free
`status` estimate can still reflect that store's snapshot. Grants of an older server on the same
daemon publish no reserve.

Source store room. The contents of the source store (§2 "Source store") that no pin holds are evictable as the image
store's data is, on the store's filesystem, in bytes (their blocks) and inodes; a root of this version counts them
whether `source_store_enabled` is on or not, and whether the image store is there, bound or not. On the root's
filesystem `fs`, with `free` and `ifree` the free bytes and inodes, `src_ev` and `src_ev_i` the store's estimate
(`evictable.json`, read under the store's `lock` with its dead operations' pins removed first, so the first call
after an idle time sees what a `gc` pass would; 0 when the lock is not free within 2 s, on another filesystem or
without a usable store), `img_ev` the image store's evictable space (its snapshot, as above), `img_cl` the live
`claims/`, `src_cl` and `src_cl_i` the live `source-claims/` (bytes, inodes), `writes` the live `source-writes/`
there and `others_unused` the unused part of the other roots' live reserves there, less the bytes of each
reserve's own live claims from the pools counted here (at least zero per reserve). A claim is matched by its
grant ID and open marker on the same filesystem. Its bytes are still charged to its own eviction pool:
`img_net = max(0, img_ev − img_cl − others_unused)` and `src_net = max(0, src_ev − src_cl − writes − max(0,
others_unused − max(0, img_ev − img_cl)))`, `src_net_i = max(0, src_ev_i − src_cl_i − writes_i)` with `writes_i` the
inodes of those writes. What of the live writes that net does not cover, `writes_left = max(0, writes − max(0,
src_ev − src_cl − max(0, others_unused − max(0, img_ev − img_cl))))` and `writes_left_i = max(0, writes_i − max(0,
src_ev_i − src_cl_i))`, the free space itself must hold: it is taken off `free` and `ifree`, so each write counts
once. Disk room in `status` and admission adds `img_net + src_net` less those uncovered writes (so it may fall below
what the free space alone gives); admission takes `ifree + src_net_i` less the uncovered inodes for the free inodes
it checks against its floor of 1000. Admission can rebuild a missing or invalid source estimate before taking
the root and ledger locks, if it takes the source-store lock within 2 s. The recheck under the ledger and the
status estimate budget at most 2 s each for both the lock wait and recovery. While a directory of
the ledger cannot be read, nothing evictable is counted. Measured free bytes and inodes are reduced by the
live writes in the readable records. If `source-writes/` itself is unreadable, writes reserved there may be
undercounted, and admission uses the measured space. If the required reserve cannot be published, no grant is made.

The ledger of the image store (§4 "Disk reserves") has two more directories, which a server of the previous version
does not read: `source-claims/<r>-<gid>.json` {grant_id, fs, bytes, inodes, marker_path} and
`source-writes/<r>-<gid>-<op>.json` {grant_id, fs, bytes, inodes, marker_path, pid, start_ticks}. A root of this
version makes all four directories (mode 0700) with every reserve it writes. Its `acquire` writes every reserve under
`ledger.lock`: there the free bytes and inodes and `src_ev` are measured again. When the free bytes do not hold
the budget, Docker measures `img_ev` before the ledger check. The part of the budget the free bytes do not hold is
claimed: `min(short, img_net)` in `claims/`, the rest in `source-claims/` (`bytes`), with the inodes short of the
floor (`inodes`), the free bytes and inodes taken less the uncovered live writes whether the budget is short or not (the writes read before the free space, so one that ends meanwhile is never missed by both); when that cannot be covered, the acquire is refused as `insufficient_capacity`
(`transient_shortage`, `resources` `disk_mib`, `inodes` or both) and no grant is made. An admission refusal for those
resources alone is decided again so while the source store is on the root's filesystem. A cleanup removes the
grant's records of both directories with its reserve; each eviction for the grant makes its claim of that pool
smaller by what it freed as measured (a disk too full to write that leaves the claim as it was). For a source store
eviction both measurements are made under its lock, so each claim is paid down by its own eviction.

Every write into the source store (making it, an operation's record, that record written again with its writer, its `incoming/` directory, its pins, each file
received or copied into it) is reserved first, under `ledger.lock`: the ledger must be complete (the image store
usable; its directory and `reserves/` there; every directory and record readable, each record with its fields; every
live grant of the root with its reserve, on whatever filesystem: otherwise the root keeps a separate ledger; an
open marker that cannot be checked also makes the ledger incomplete), else
nothing is written. The free space of the store's own filesystem (which need not be the root's; for a store not made
yet, that of the nearest directory above its path) after the write must stay at `max(L, P) + W` bytes, `L` the larger of
the preparation floor (5 GiB) and the root's `reserve.disk_mib`, plus the unused part of every live reserve on that
filesystem and every live claim of either pool there; `P` is the largest threshold of the ordinary preparation
steps of a live grant there (the floor plus its whole budget, a grant of the previous version's root too), and
`W` is the sum of the live source write reservations there. The free inodes must stay at the inode floor
plus the live claims and writes in inodes. Short, the store's unpinned contents are evicted once with the ledger
available. The reservation checks the line again under the ledger lock. If the space is still short, nothing is
written. A reservation refuses a source store that was replaced while it waited for
the ledger lock. For a store that was absent, it accepts creation at the same configured location on the same
filesystem, including creation of an intervening directory. An eviction operates in the directory whose store lock it holds. The write's record is in
`source-writes/` until the write is made; one whose
marker is gone or whose process (`pid`, `start_ticks`) has ended holds nothing. The files `source-put` receives and
the files an `upload` copies into the store are reserved a portion at a time: one record claims the next files up to
64 MiB and 1024 inodes (for `source-put`, no more than the rest of what it was asked for; a single file larger than
that, the whole file), and the files are written under it until it is used up, so each is written under a reservation
that covers it. A file's need counts the directory `objects/<2 hex>/` it makes when the store lacks it; one that
`gc` removed since is reserved before the file is linked, and what a portion claims ahead counts the directories the
store lacks when the portion is reserved.
Pinning cached contents against other grants' promises has a 2 s budget for the ledger and source-store locks
and for checking and pinning the contents. If it cannot finish in that budget, `source-ask` releases the ledger
and falls back to the archive with `reason: ledger`.
Starting an ask and cleaning up its previous operation each have a separate 2 s budget for source-store work.
If cleanup is deferred, the previous operation is cancelled on the grant record before the archive answer.
A retried `source-put` can record its new writer early if the reservation fits without eviction. Otherwise it
makes the grant's promised room free first, settling its claims, and then reserves the writer's record.

Before the sources of a grant are written by `upload`, with the source store on the root's filesystem or a claim of
the grant on it, what the grant was promised is freed: until the free bytes reach the line without the grant's own
records plus the unused part of its own budget, and the free inodes the inode floor plus the other grants' claims in
inodes, the store's unpinned contents (least recently used first) and then the image store's data are evicted. The
image eviction before reading the archive gets a total of 240 s from the first attempt, including lock waits,
Docker queries and retries after partial progress. The server releases `evict.lock` before reading archive bytes.
If the budget runs out, the upload proceeds to the writer, which evicts when short of space. The writer of the tree
goes on through a full disk: before each file the file's size is freed, a directory, link, file,
the staging directory, the run directories or the rename that publishes the tree that fails with `ENOSPC` or `EDQUOT`
evicts and is done again, and the data a write did not take is written after an eviction from where the file is.
Only once nothing is left to evict does the error stand, as it was. Without the store on the filesystem and without
such a claim, `upload` is as before. An ordinary preparation step short of its threshold evicts the store's unpinned
contents on the root's filesystem first, then the image store's data; so does an image step of the grant short of
its line on a filesystem that holds the store (its received folder, its build), each eviction of the store making
the grant's claim in `source-claims/` smaller by what it freed as measured. A step that names no size of its own and
then writes under the watch, which evicts nothing of the store (a build, a pull, an import), first makes free what the grant was
promised from the store there, as `upload` does: with a live claim of bytes of the grant on that filesystem, the
store's unpinned contents there are evicted until its line plus the unused part of the grant's budget is free, or
nothing is left. When the archive entry check or an image step's source-claim check cannot verify an existing ledger's
Docker binding, the check returns Docker's error before writing the sources or starting the step. A root of the previous version sees none of
this: the store's blocks and inodes are space in use to it, and its `gc` leaves the estimate alone.

Eviction. What the feature keeps may go to make room, on the filesystem that needs it, and only that: exported
neighbour images (roots `key:` of `oci/`, image store's filesystem), saved external images (roots `ext:` of `oci/`,
image store's filesystem), key images `progon-image:<key>` with their records (the filesystem the daemon
keeps its images on, §2 "Build cache"), and the content of received folders `contexts/<x>/` (image store's filesystem; its syntactic graph
in `contexts/meta/` stays). A plain `image`, a fixture, a grant's image or any other image of the daemon is never
touched. Eviction inventories candidate data only on the filesystem it needs to free. Candidate selection can
take an eligible OCI root at the head of the local order without looking up the Docker filesystem when the
remaining local candidates alone back other grants' claims. Before taking a folder ahead of recorded key images,
eviction must establish whether those images lie on the target filesystem using the configured directory or
current daemon information. Eviction for an image step reports `docker_error` with
`details.cause: docker_image_dir_missing` if the daemon gives no image directory. If that directory or the
configured override cannot be inspected, `details.cause` is `docker_image_dir_unavailable` and
`details.directory` names it. Ordinary preparation and source-room recovery handle discovery failure as a
shortage if the available space still does not meet their target.
Order: neighbour roots (the daemon's key image gives one again without a registry), then external images,
then key images, then folders' content, the least recently used first within each (a neighbour root by its key's
record's `used_at`, before any other when the key has no record, an external image by the time of its manifest
record, which every stage that resolves the base or reads it touches, the record of the image a pinned index stands
for too, a key by its record's `used_at`, a folder by its graph), until the filesystem has the room asked for or
nothing is left to try. Never evicted, whichever root of the daemon holds it: an image, `oci/` root or folder a live `uses/` record names
(a grant's final image from its hand-out to its release, even before `start`; a running stage's folders and the
inputs it pinned, §3 `image-build`: an external image whose digest is pinned, a neighbour's key image and its root
`key:<key>`), a key whose build is held and its root `key:<key>` (removed under the key's flock, tried without
waiting), and the root `key:<key>` of a key whose image is so protected. A record whose open marker is gone protects
nothing. A hand-out holds `evict.lock` shared (check the key's
record and tag, write `uses/`, check again; a record changed meanwhile gives no id); eviction holds it exclusive and
reads every root's `uses/` again before each removal; a key image the daemon refuses to remove (`image rm
--no-prune`) is in use and the next candidate is taken. An image-stage stop interrupts its lock waits and daemon
requests and prevents further candidates from being removed. What an eviction did is counted (`evicted`), estimated
(`estimate_bytes`: an image's `Size − SharedSize`, what an `oci/` root alone reaches, what a folder holds) and
measured (`freed_bytes`, the filesystem's free space before and after each removal). Preparation records completed
removals even when a later inventory fails; source-room recovery uses those removals as progress. `keys` names an evicted key
only when the grant's project is among its record's projects. `inventory.json` {measured_at, filesystems[{st_dev,
evictable_bytes}]} in the image store estimates what is eligible for eviction per filesystem. It excludes locked
keys and their exports, dangling or mismatched key records, and OCI blobs held by live writers. When key records
exist but the Docker image filesystem is unresolved, the snapshot and fresh backing measurements omit folders.
Each scan reads the key records it finds and samples which keys are held at the time it checks them. A record
published or a key released during a scan may first be seen on a later scan. One Docker disk-usage response
supplies the key tags, ids and sizes. Eviction rechecks the tag while holding the selected key's
lock before removing it.

Lifecycle. `gc` runs it only on an image store bound to this root's Docker daemon: it checks the binding first and
writes nothing (not even a lock); a store not made or not bound yet is left alone (`removed: null`), and one that
cannot be used or is another daemon's is left as it is with `image_store{error}` (§3 `gc`). On a bound store, `gc`
(under `evict.lock` exclusive, the protection above read under it) removes: a folder's content
unused for `context_keep_seconds` (its graph stays); a graph (`contexts/meta/`) and an external image's records
(`externals/tags/`, `externals/manifests/`) unused for 90 days, except a manifest record whose `oci/` root is there or
that a live grant names; a key's `keymeta/` 90 days after its record went (never while the record is there: a warm key
stays `present` with its ONBUILD triggers); an attempt's directory once no build of the key runs and nothing reads it
(an attempt other than the key's current one at once, the current one once no stage of any root runs); a root
`key:<key>` of `oci/` once the key has no record (its image was evicted, so the export is of an image that is gone;
a stage that builds on the key again settles it first and exports it anew), unless a live `uses/` record pins it or a
build of the key holds its flock (each tried without waiting and held until the root is gone; `roots` counts them).
Then the blobs of `oci/` that no root and no living writer's claim reach go, with what dead writers left (the sweep
and recovery of "The OCI layout"); an `index.json` that cannot be read is left as it is, and so is every manifest
record while it is. Roots `ext:` have no age: they go by eviction only. A folder's use
is its graph's time (every stage that uses the folder sets it), an external image's the time of its manifest record
(every stage that resolves it sets it).

## 5. Image preparation contract

- A pull, build, commit or load is a job: its record `state/preparations/<job>.json`,
  naming the grant, is the intent, written under the preparation flock before any
  native work. A build's terminal record has `grant_steps`: the ids of the images with the label `progon.grant` that
  the walks of its record met (§2 "Build cache": its result, the steps from `LABEL progon.grant` up, every step of a
  build on one of the grant's own images), from the top down; `[]` when it ended before native work. With
  `grant_steps_complete: false` they are the ones met, not all: an output that did not end with the daemon's verdict
  (a timeout, a broken connection: the daemon may build on), more steps reported than the record walks. Without `grant_steps` (a
  walk the daemon did not answer, a build that ended with its process, a server before it) none is known. Either
  way the release looks for the grant's images itself (§6 "Loading images").
- Pull/build/commit/load hold `state/preparation.lock` from publishing the job until the
  terminal result is stored. A request waits up to 900 s for the flock (less when its
  grant closes meanwhile); `preparation-clear` waits 45 s; then `preparation_busy`
  (exit 10). Classic builds use the same wait budget for the admission and build locks.
  The broker reports these waits in the Docker build stream. One exception: the `image` command without
  `--setup` answers an image already in the daemon and checked within the interval (below)
  without the flock and without a job (nothing is pulled; a job record would only make the
  image one of the grant's, and the runner image is shown to the broker through the run spec
  and the run container). A broker pull keeps the record, so the run sees the image it pulled.
- A floating reference (a tag: `rust:latest`, `python:3.12`; any reference without a digest) is
  checked with its registry at most every `image_check_seconds` (§2), by the `image` command and a
  broker pull alike: a `docker pull` under the flock (it compares the manifest digest with the
  registry's and downloads only what changed). A reference pinned by digest (`name@sha256:<64>`,
  a bare image ID `sha256:<64>`) is never checked. A bare image ID is local to the selected VM.
  The broker also recognizes Docker's normalized spelling `docker.io/library/sha256:<64>` as an ID.
  When neither that ID nor the matching config digest can be resolved in the VM's daemon,
  preparation fails without a registry pull with `image_pull_failed` (exit 12),
  `details.reason = "local_image_missing"`. The message names the VM and recommends
  `name@sha256:<manifest digest>` or `name:tag` for a pullable reference.
  The last check of each floating reference is
  `state/image-checks/<sha256 of the reference as Docker names it>.json` (`rust`, `rust:latest`,
  `docker.io/library/rust:latest` share one: Docker Hub's prefixes and `library/` off, `:latest` for a
  bare name; `reference, image_id, checked_at, checked_epoch, repo_digest`, and `failed_at, failed_epoch,
  failure` after a failed one: a success writes the record anew without them), written atomically;
  a record that cannot be read counts as no check. A successful check is bound to the image it found
  (`image_id`): the record answers only while the daemon has that image under the reference, so a
  tag moved meanwhile (by another name of it, `docker.io/library/rust:latest`) is checked again;
  a failure after the last success makes it stale too, whatever the clocks said. A stored digest answers
  only while the image still holds it. Under the flock the check is looked at again,
  so grants waiting on one tag pull it once. The reply is one snapshot: `image_id` and
  `repo_digest` are of one image; the digest is the manifest the pull reported (`Digest:`), when the
  image holds it for the reference's repository, else the image's one digest of that repository, else
  null (none, several, or only another repository's); a pinned `name@sha256:...` is its own; `refreshed`:
  another image, or another manifest of the same one. A check that fails, or a pull stopped at its
  deadline with the reference still on the image it had, while the daemon still has the image it had
  before (looked up by its id: the tag may have moved) is no check: that image is the reply's, the reply
  says `check_failed` (the pull's reason: `registry_unreachable`, `registry_auth_denied`,
  `registry_rate_limited`, ..., `pull_timeout`), the job is `succeeded` with `check_failed`, and the
  next preparation of the reference asks the registry again. Without that image a failed pull fails as
  before (`image_pull_failed`); a pull past its deadline that moved the reference or took it away stays
  `unknown` (below). The grant's `image_ready` event names `refreshed=`, `digest=`, `checked_at=` and
  `check_failed=`. A broker pull says it in its stream: `Digest:` the registry digest, and with
  `check_failed` the status `Using the image this VM has ... (check_failed: <reason>)` instead of
  `Image is up to date`, and a grant event `image_check_failed`. A container the broker creates gets
  the image it checked by its id (`Image` of the create body), not the reference; a tag the grant
  pulled is the image that pull answered (its job's `image_id`, the grant's last pull of the tag),
  while the daemon has it, though another grant's check moved the tag meanwhile (`docker save` and
  inspect keep the tag's own meaning). The container still shows the image as its create named it (a tag,
  `tag@digest`, a digest, an id as given, the name the run gave an image of its own), as Docker shows it: `Image` of
  its `GET /containers/json` entry and `Config.Image` of its inspect; the id is `ImageID` and inspect's `Image`. The
  server keeps that reference in the grant record (`container_images`: container id -> reference, at most 1000, the
  oldest dropped first; a removed container's entry goes with it), never in a Docker label, which events, filters and
  commits would carry; a container without an entry (created by a server before this, or dropped) shows the daemon's
  value, whatever labels it has. A pull stopped at its deadline
  leaves the daemon's own pull running maybe: it may move the tag after the reply; the run, started from the id it
  was answered, is not moved, a later `image` checks again.
- Under the flock, before a job is published: recovery (below), then one pending job per
  root (`preparation_pending`); when the daemon keeps its images on a filesystem of its own, the root's build cache
  there goes until that filesystem has the same threshold free (§2 "Build cache"; never a refusal: the daemon's own
  error answers a pull or build that runs out there); then the ordinary steps' threshold (§4 "Disk reserves"): the root's filesystem must
  have 5 GiB plus the grant's disk budget free; short of it, the root's build cache goes first when the daemon keeps
  its images on that filesystem (§2 "Build cache", a grant event `build_cache_evicted`), then the source store's
  contents no pin holds on the root's
  filesystem (§4 "Source store room"), then the image store's data there (§4 "Eviction", a grant
  event `image_evicted`), and still short is `insufficient_disk` (exit 10,
  `details{available_bytes, required_bytes, evictable_bytes}`).
- Recovery only by the holder of that flock, of `running` jobs as follows and of `unknown` ones as in the
  next item. A build, commit
  or load runs inside the request holding the flock and records `holder: "inprocess"`
  plus a request token, not a pid; a `running` in-process job is abandoned (the flock
  holder is never that request) and becomes `failed`. A pull records its `docker pull`
  child's pid and start ticks: no pid, a dead pid or different start ticks →
  `failed`; a live pid whose ticks were never stored is left alone. No kill, no lock
  removal.
- `unknown` (native outcome not observed: a pull stopped past its deadline whose tag may
  have moved; the record keeps `unknown_epoch`, when it became unknown) blocks preparation
  on the root while the daemon operation may still run. Recovery ends it as `failed` with
  `reason: unknown_expired` and a `preparation_unknown_expired` event in its grant's log
  once its process is gone (as for `running` above) and 900 s have passed since
  `unknown_epoch` (for a record without it, since the record was last written). The
  operator can end it earlier: `progon-server preparation-clear --protocol 1 --job ID`
  (§3) writes `failed` with `reason: operator_cleared` under the flock and prints the
  job's summary.
- `preparation_pending` (exit 10) names the blocking job in `details`: `job_id`,
  `kind`, `image`, `grant_id`, `state`, `started_at`, and, when admission refuses,
  `same_grant` (whether it is the caller's own grant's job).
- Release and expiry never wait for that flock. If it is held by another preparation,
  their physical image removal is deferred to GC (§6). Before the broker
  cleanup they close the grant to preparation (`closing` in the grant record; the
  broker and preparation treat the grant as closed), wait for the image stage if present (including its builder
  bootstrap pull), then run the recovery above only if
  the flock is free at that moment, and refuse `preparation_pending` while the grant
  has a pending job (the grant keeps `cleanup_pending`; an expiring grant becomes
  `expired`; gc retries). A `running` job whose process is gone, found so under the free flock, does not hold
  the cleanup even when a full disk keeps its `failed` record from being written (the next recovery writes it). A pull, build, commit or load checks that its grant is open
  after it has written its intent, so either the release sees the job or the job ends
  `failed` with `grant_closed` before any native work. One cleanup of a grant runs at
  a time: a second one is refused with `cleanup_pending`, cause `cleanup_running`.
- A `docker pull` that exits non-zero while the daemon has no image for the reference (none before it,
  or the one before it gone by its id) fails with `image_pull_failed` (exit 12), message
  `docker pull failed (<reason>): <cause>` and `details`: `reason` (classified from the pull's
  stderr as for `reclaim_image`, §3: a registry refusal, a refused anonymous token included, is
  `registry_auth_denied`), `exit_code` and `cause`: the last non-empty stderr line on one line,
  without the `Error response from daemon: ` prefix, with URL credentials, query strings, `Bearer`/`Basic`
  credentials, `token=`/`password=`-style values, JWTs and personal tokens replaced by `***`, at most
  300 characters (`: <cause>` is left out when stderr is empty). The `image` command (§3) refuses with
  that error; a broker pull (`POST /images/create`, §6) answers as a broker stream (§6, "Errors").
- A failed build is `image_build_failed` (exit 12) with message `Image build failed: <cause>` (the
  daemon's stream ended with an error) or `Docker refused the build: <cause>` (an HTTP error, with
  `details.http_status`), and `details.cause`: the daemon's error message on one line, sanitized and bounded
  as a pull's cause. Any other failure is `Image build failed: <exception type>` without `details`.
  A broker build (`POST /build`, §6) forwards the daemon's own build output as it comes (not
  sanitized), then ends as a broker stream (§6, "Errors").

### Image folders

A project image's folder (`.progon/images/<name>/`) reaches the image store as a gzip-compressed tar, one folder per
`image-build --context`. The server checks it member by member while it streams, before it writes any of a member's
bytes. Before publishing, the server verifies the tar end marker, up to one tar record of zero padding, and the gzip
trailer, and applies the transfer limit through EOF. A breach is `image_build_invalid` with `details{rule, path}` and
nothing of the folder is kept:

| Rule | Breach |
|---|---|
| `transfer_limit` | more than 128 MiB sent |
| `unpacked_limit` | the folder's files hold more than 512 MiB |
| `member_count_limit` | more than 10000 entries (files and directories) |
| `link` | a symbolic or hard link |
| `device` | a device or a fifo |
| `setuid_setgid_mode` | a setuid or setgid bit |
| `absolute_path`, `parent_traversal`, `nul_in_path` | a path that starts with `/`, has a `..` component or a NUL byte |
| `duplicate_member`, `sparse_member`, `malformed_archive` | a path twice, a sparse file, no gzip tar |
| `dockerfile_missing`, `dockerfile_too_large` | no regular `Dockerfile` at the top, or one over 1 MiB |
| `tree_mismatch` | the folder's tree is not the one declared (`details{declared, received}`) |

A `Dockerfile` the server's parser refuses is `image_build_invalid` with that refusal's `details{rule, line}`.
Non-string JSON arguments to `COPY` or `ADD` are refused with rule `copy_arguments`. Their standalone `--`
ends flag parsing. The arguments of an ONBUILD trigger come from its header, with heredoc bodies kept as content.
The server writes a file only while the image store's filesystem keeps the grant's line (§4 "Disk reserves") free beyond it,
evicting there first when short (§4 "Eviction"), else `image_insufficient_disk` (`details{fs: image_store,
available_bytes, required_bytes, evictable_bytes}`).
Disk or quota exhaustion during extraction or publication returns `image_disk_full` with `details.fs: image_store`
and the available bytes when measured. The graph is published before the folder content so a retry can reuse a
published graph, and a failed graph write leaves the new folder unpublished.

The canonical `tree` of a folder is `sha256:` and the hex sha256 of its records, sorted by path as UTF-8 bytes, each
ending with a NUL byte:

```
a file                           <path> NUL <mode> NUL <hex sha256 of its bytes> NUL
a directory that holds a file    <path>/ NUL <mode> NUL
```

`<path>` is relative and `/`-separated, without `./`; `<mode>` the permission bits as four octal digits (`0644`), a
directory without an entry of its own in the archive counting `0755`. An empty directory is no record, and neither
times nor owners are: two folders with the same files, names and modes have one tree.

A folder received is kept as `contexts/<hex of tree>/`: its files and its directories that hold files, each with its
mode, mtime 0 and the server user as owner; and its syntactic graph (stages and classified image references) as
`contexts/meta/<hex of tree>.json` `{tree, graph, counts:{unpacked, entries}, dockerfile_ignore}`. When an image
reference is split by continuations, `graph_with_spans` replaces `graph` and older servers treat the record as a
cache miss. The boolean
`dockerfile_ignore` records whether there is a regular `Dockerfile.dockerignore` beside the Dockerfile. For older
metadata without that field, the server checks the cached folder if its contents are still present. If the contents
were evicted, the client uploads the folder to determine its key format. A stage checks the limits against the
distinct trees' recorded counts before building. Older graphs without counts stay usable. The next upload records
the verified counts and the ignore-file flag.
A folder already there is kept as it is (`stored: false`). While it streams, the stage's session gets a heartbeat
at least every 10 s.

What a build reads is what its last stage reaches once the ONBUILD triggers of the bases are unfolded: a stage's base
runs its triggers at the start of the stage, so an image, a neighbour folder or a stage a trigger names
(`COPY --from=<stage>`) is reached in its turn, until nothing is added. Only what is reached (and the `# syntax=`
frontend) is resolved and goes into the key; a reference of a stage nothing reaches never goes to a registry. The
triggers of a base come from metadata, never from an image: an earlier stage's ONBUILD instructions, an external
image's `externals/manifests` record, a neighbour's `keymeta`; a base whose triggers are not known yet is fetched, or
built, before the key that depends on it. Refused as `image_build_invalid`:

| Rule | Cause |
|---|---|
| `folder_missing` | a `progon.local/<name>` reached, in the Dockerfile (`details{folder, line}`) or in a base's trigger (`details{folder, base, trigger}`), names a folder that was not sent |
| `chain_cycle` | a folder reaches itself through its neighbours (`details.folders`) |
| `chain_depth` | the chain is more than 8 folders deep (`details.folders`) |
| `stage_cycle` | a stage needs itself, through its references or its base's triggers |
| any rule of the Dockerfile's own | a trigger the parser refuses, with `details{base, stage}` |

The key of a folder's image is the hex sha256 of the compact JSON (sorted keys, no spaces, ASCII) of
`{format, builder: <id of buildkit.runner_image>, platform: "linux/amd64", tree, refs: {<normalized reference>:
<manifest digest>}, neighbours: {<folder>: <key>}}`: `refs` every external image the build reaches (the frontend and
the references of its bases' triggers included), `neighbours` every neighbour folder it reaches. The format is 2 for
a folder with `Dockerfile.dockerignore` beside its Dockerfile, and 1 for every other folder. Keys are computed from
the bottom of the chain up, from the folder metadata, the registry's metadata and `keymeta`, without an ancestor's
image. A neighbour's triggers are its keymeta's, or before its first build the ONBUILD instructions of its last stage.
An edit to a folder, or a change to its format, changes its key and the keys of the folders that reach it. One
folder used by two projects has one key. Images recorded under old keys remain eligible for ordinary eviction once unused.

### Building a folder

The stage that holds the key's flock builds the folder in one attempt `<a>` (16 hex digits):

- Fence. Every container labelled `progon.image.keyhash` of the key with another `progon.image.attempt` (any grant,
  any root of the daemon: a builder whose executor died runs on) is removed, and listed again until none is; only
  then is `<a>` written to `keys/<key>.attempt` and the attempt started. The image is loaded, tagged and recorded only
  while that file names `<a>`, so a late output of an earlier attempt is never published. The attempt's log is also
  `attempts/<key>/<a>/build.*`, which its waiters read.

- Inputs. The Dockerfile, rewritten in place so that each image it names is a synthetic name
  `progon.invalid/x<n>` (no stage can be named so), goes to `attempts/<key>/<a>/df/Dockerfile`; the folder's own file
  is not changed. A continued reference is rewritten across its physical spans with its continuations kept.
  The folder's `Dockerfile.dockerignore`, when present, is copied beside it so BuildKit applies it
  before the context's `.dockerignore`. Each image the build reaches is a named context of the image store's layout,
  `context:<name>=oci-layout://store@<manifest digest>`: an external image as stored in `oci/`, a neighbour as the
  root `key:<key>` exported from the daemon (`progon-image:<key>`), never an attempt's output; a reference of a base's
  ONBUILD trigger is named as the trigger writes it, unless a stage has that name. The source policy
  `attempts/<key>/<a>/policy.json` denies `docker-image://*`: the builder reaches no registry.
- The container `pg-<12>-imgbuild`, created by the server like the grant's BuildKit daemon (§6): the builder image
  (`buildkit_image` derived for the runner) as the runner, the same confinement, capped by the `cpu` and `memory_mib`
  of the grant whose stage builds (memory without swap), on its own network `pg-<12>-imgbuild`, labelled
  `progon.grant`, `progon.owner`, `progon.role=image-build`, `progon.image.attempt=<a>` and
  `progon.image.keyhash=<sha256 of the key>`. buildkitd listens on the container's loopback, TCP 1234. Mounted:
  the folder (`contexts/<x>/`), the Dockerfile's directory and the policy read-only, `attempts/<key>/<a>/out/`
  writable. A build with named image contexts also mounts `oci/` read-only and passes `--oci-layout` to buildctl.
  Nothing else of the host is mounted. A start that fails within 30 s is
  `image_builder_unavailable` (exit 10, `details.reason` `builder_failed`) and is recorded in `health.json`, so
  `status` says `builder_failed`; the next start that succeeds records that it did.
- The build: `buildctl build --frontend dockerfile.v0` with `--opt platform=linux/amd64` and
  `--opt label:progon.image.format=1` and a `progon.image.root` ownership label, run with `docker exec` in that
  container as the server's uid and gid. buildctl
  is the client that reads the folder, the Dockerfile and `oci/` and sends them to buildkitd, so only it needs the
  image store's files; buildkitd and every RUN step stay the runner's, in the runner's user namespace. Its
  `--progress rawjson` output is the folder's log as plain lines (`#<n> <step>`, what a step prints, `#<n> DONE`,
  `#<n> ERROR: ...`, and the lines buildctl prints at its end), with every synthetic name given back as written; the
  numbered step started last (`[<i>/<n>]`) is the stage's `step` of `steps`.
- Failures. A source the policy denied is `image_build_invalid` with `details{rule: source_denied, ref, folder}` (an
  image the Dockerfile reaches that the server's parser did not see); a refusal before any numbered step started (the
  frontend) is `image_build_invalid` with `details{rule: frontend_refused, message}`; a failed step is
  `image_build_failed` with `details{step, steps, instruction, error}`; any other failure `image_build_failed`. An
  image for another platform than linux/amd64 (set by `ARG` or `--platform`) is `image_build_failed` with
  `details{reason: platform, platform}`.
- The import. The build writes an image archive (`type=docker`) to `out/`; it must hold one image, for linux/amd64. It
  is loaded (`POST /images/load`) under a temporary name `progon-attempt:<a>`, and the loaded image's `Id` must be
  the digest of the archive's root manifest (how the containerd image store names an image), else `docker_error`
  with `details.reason` `image_mismatch`. Only then is it tagged `progon-image:<key>`, replacing whatever that name
  named (a tag without a record is never adopted), the temporary name removed, and `keymeta/<key>.json` and the
  record `keys/<key>.json` {key, image_id, projects, built_at, used_at, build_seconds, root, builder} written. Periodic
  GC checks `root` against the image's root label and protects a builder while a key record names it.

However an attempt ends, its container, network and directory are removed (what cannot be removed carries the
grant's labels and goes with the grant), except that a failed attempt still the key's (`keys/<key>.attempt`) keeps
its directory with `outcome.json`, `steps.json` when it reached a numbered step, and its log `build.*` until gc. A
waiter uses the numbered-step record from the attempt it observed, including when that attempt just failed. Its
banner alone does not count as progress. The stages that waited for it read
them by the attempt id they observed, even if a later attempt became current. One that failed or was stopped leaves
no image under the key, no record, no keymeta and no temporary name.
The key record is committed under the grant lock after a stop check. A stop after an attempt committed may end
the stage while leaving that completed image available for reuse.

## 6. Broker

Per grant, started by `start` when `broker: true`, a process in its own session,
liveness by pid + `/proc` start time + cmdline; stopped by `release`/expiry. Socket
`proxies/<gid>/docker.sock`, mounted into the run container with a `docker` shim and
the compose plugin. Existing broker directories keep their modes. They must be owned and fully accessible by
the server user, and writable by nobody else. The mounted tools directory and its `docker-cli/` subdirectory
must also allow group and other users to traverse them. Policy: an allow-list of Docker API calls, a create policy, Σ caps over the grant's
containers, and the grant's labels on every object. The broker hides foreign images
(`/images/json` lists only images in use or pulled by the grant, plus the runner image) and
filters `/info`. An image's `RepoTags` (list and inspect) are the names the run gave its own images and the VM's
shared tags, its `RepoDigests` the VM's shared ones and `<repository of a name the run gave>@<digest>` for those of
the grant's own repositories: never a reference of another grant's namespace (`pg-<12>/`), though that grant made the
same image. A reference in another grant's namespace is `not_found` to the run (inspect, removal, create, save).

Project images. The repository of key images (`progon-image`, §2 "Image store") is the server's, in every spelling
Docker reads as it (`progon-image[:<t>]`, `library/progon-image:<t>`, `docker.io/library/progon-image:<t>`,
`index.docker.io/library/progon-image:<t>`, `progon-image@sha256:...`, `progon-image:<t>@sha256:...`), its registry
host in any case (`DOCKER.IO/library/progon-image:<t>`, `INDEX.DOCKER.IO/library/progon-image:<t>`). Under such a
name an image is absent to a read, `not_found` (404): inspect, create (so `docker run` and `docker create`), save and
`history`; and a change is refused `reserved_name` (403, `details{name}`) before the requested image operation
reaches the daemon: a pull
(`fromImage`), a build's tag (`t`), a commit's `repo`, a load whose archive names it (in `index.json` or
`manifest.json`, with disk admission before the archive is checked), a removal, and `tag` (the image, or `repo`
as the new name) and `push`, which otherwise stay outside
the allow-list (`unsupported_endpoint`). A grant whose run image its image stage made (`start` with the stage's image
id, §3) sees that image by its id as its runner image: inspect, list, create from it and save it. No answer names the
repository: it is left out of `RepoTags` and `RepoDigests` in list and inspect, and of a save's archive (below). A
list's `reference` filter never reaches the daemon, which would match it against the names left out: the broker
applies it to the names the list shows, as Docker does (each value a Go `path.Match` pattern over a name's familiar
and full forms, with and without its tag or digest; several values match any; only the matching names are shown and
an image with none is left out); a malformed pattern is `invalid_filters` (400). Other filters go to the daemon. Another
project's key image is not one the grant sees: `not_found` by its id too. A name outside the repository goes the
ordinary way, though its image is a key image (its id that of the run image): its own names are shown, never the key's.
The config of a key image carries `progon.image.format=1` and `progon.image.root` beside the labels of its base and the
project's `LABEL`s; key, folder and project are in the image store's record only, since the config's digest is the
image's id. A broker build reads its base images from the daemon's local images as before: a Dockerfile's `FROM`
is not checked against these names.

`gateway` and `relay` need `broker: true` and `network: grant`; either one starts the
relay. With `gateway`, `ExtraHosts: NAME:host-gateway` resolves to the gateway of
the grant's bridge instead of the VM's. With `relay`, the broker listens on the gateway of
each of the grant's bridge networks at every TCP port that a running container of the grant
publishes on 127.0.0.1, and forwards connections from the grant's containers on that
bridge to it, so Testcontainers-style `<bridge gateway>:<mapped port>` addresses work within
the grant. UDP is not relayed. The relay listens at 64 (gateway, port) pairs at most. Each listener requests a kernel
accept backlog of at most 256 entries and at most the grant's relay connection limit. The sum of requested backlogs
can therefore exceed the limit for connections already accepted, up to 16,384 entries per grant. The host can cap each
backlog further with `net.core.somaxconn`. The relay relays up to 1024
connections of the grant at once; a connection accepted over them waits, unread, for a slot (first come, first served)
at most 30 s, in a queue of 1024 places. Both numbers shrink when the broker's limit of open files leaves less room
(the broker raises its soft limit toward 8192 within the hard one at its start; it keeps 512 descriptors for itself, a
relayed connection takes two, a waiting one one). A waiting connection gets a slot only while the grant still publishes
its port and it is still one of the grant's containers; otherwise it is closed without an event. A connection that finds
the queue full, waits out its 30 s, or gets no socket for the published port (the broker out of open files), is
closed: the broker logs it and records a diagnostics event `broker_refusal`, code `relay_busy`, no HTTP status,
`details{refused, wait_timeout, queue_full, no_socket, limit, waiting_limit, wait_seconds, ports}` (`ports`: up to 8
of the ports those connections asked for); refusals within 5 s of the last recorded one go into the next event, so `refused`
counts connections and the event counts bursts. A client counts it like any other refusal (`broker_refusal = "fail"`
stops the run at the first one). Connections from other addresses are closed without an event.

TCP connection establishment is handled by the host. A full kernel accept queue can delay the caller's connect
or delay its first response after the caller sees a successful connect. This happens before the relay accepts the
socket and emits no `relay_busy`. Time connect and the first application response separately. Response time can
include time in the kernel accept queue, in the relay's queue, and at the destination. `relay_busy` specifically
identifies an accepted connection the relay refused.

A listener setup failure leaves that gateway and port unavailable. The broker warning gives `address`, `port`
and `errno`. Setup continues for the other ports and the next sync tries the failed listener again if the port
is still published.

The `docker` shim sends `docker build` (and, without `buildkit`, `docker buildx build`) to the broker as a classic API
build: with the run image's `python3` through the build transport, else through the real CLI with
`DOCKER_BUILDKIT=0`. A build that names a label of the `progon.` namespace, in its query or written out in a `LABEL`
(also `ONBUILD LABEL`) of its Dockerfile, is refused before the daemon sees it: `invalid_build` (400,
`details{field: labels}`), and so is a Dockerfile longer than 4 MiB (`details{field: dockerfile}`), which is read whole for
them. A quiet build (`q=1`) is asked of the daemon as any other, whose output names the steps
to record (§2 "Build cache"); the broker answers as the daemon answers a quiet one: on success the image's id alone
(one `stream` line, and the `aux` message every build's answer ends with), on failure the end of the build's output, at
most 1 MiB of it, and the error. `docker compose` runs with `DOCKER_BUILDKIT=0` unless the run sets it. The real CLI is
the host's; when it cannot run in the image (a glibc build in a
musl image), the image's own `docker` further on PATH is used, and without one the shim exits 127
saying why. On `POST /containers/create` only a missing image answers 404: the Docker CLI takes any
404 from create for a missing image and pulls it again, so a missing network, volume or container
named by the request answers 400 (`not_found`).

Removing images (`DELETE /images/{name}`), never forced (`force` is refused, `unsafe_image_delete`) and never pruning
(the daemon is asked with `noprune=1`, whatever the run asked: an untagged parent may be another's). A name the run
gave one of its images (a tag of its build, commit or load) is untagged; its grant-local tag goes with its last such
name, and the name only once the daemon has removed that tag. What goes is the binding the removal read (the name
as the job that gave it recorded it), so a build or load that gives the name again meanwhile keeps it; like a Docker
tag, a name is the image the grant's latest job gave it, and once removed it does not go back to an image an earlier
job gave it. The grant's removals run one at a time. An id (in full, with or without `sha256:`, or a prefix
of at least 4 the daemon resolves, unless the image has a tag of that name) of the grant's own image (built,
committed or loaded by it) is answered as Docker 29 answers an unforced removal by id, counting only the names the
run sees on it (its own and those of the VM's public cache): one name, it is untagged and the image goes with its
last reference; several names, 409 `{"message": "conflict: unable to delete <id12> (must be forced) - image is
referenced in multiple repositories"}`. The answer of a removal is `[{"Untagged": "<name>"}]` for the name the run
gave, followed by `{"Deleted": "<id>"}` when an inspect after the removal no longer finds the image (whatever the
daemon's own answer said); a hidden key tag or another grant's tag keeps the image, and the answer has no `Deleted`.
The daemon removes the grant-local tags, never the image by id, so another grant's tag stays. An image of the grant
with no grant-local tag left is not removed by id either: Docker has no conditional removal, and a reference another
grant or a pull put on it between a check and the removal would go with it. It answers 409 `{"message": "conflict:
unable to delete <id12> (must be forced) - image has no name of this run's to remove"}`, a conflict like Docker's
(no refusal, nothing changes); whatever still names the image keeps it.

An image a container uses is Docker's 409 conflict, told from what the grant sees and never the daemon's text
(which may name another grant's container or the grant-local tag): a container of the grant by its id, as Docker
names it (by name: `conflict: unable to delete <name> (must be forced) - container <cid12> is using its referenced
image <id12>`; by id: `conflict: unable to delete <id12> (must be forced) - image is being used by stopped container
<cid12>`, `(cannot be forced) ... running container` for a running or paused one); another grant's container
without anything of it: `conflict: unable to delete <name or id12> (must be forced) - image is being used by a
container`. Conflicts are Docker's answers, not refusals: no `broker_refusal` event, and nothing changes, but for a
removal by id whose image has several grant-local tags: the names of the tags the daemon removed before it refused
the last one go with them. Any other failure of the daemon is its status with the message `Docker API <status>: image
removal failed`, nothing of the daemon's text. Any other image (the VM's cache, the runner image), by name or by id,
is refused 409 `shared_image`; one the grant cannot see, or a reference in another grant's namespace, is `not_found`.

Errors: a request the broker refuses before answering gets an HTTP error status (400 usage, 403
ownership, 409 state or capacity, 503 infrastructure, unless a code names its own, e.g. 413) with
the body `{"message": "<code>: <message>", "code", "details"}`. A streamed answer (pull, build,
load) has already sent HTTP 200, so its failure is the stream's last JSON line,
`{"error": "<code>: <message>", "errorDetail": {"message": "<code>: <message>"}}`, which the Docker
CLI prints. Both are recorded as a `broker_refusal` diagnostics event with the HTTP status of the
error's class (`image_pull_failed` and `image_build_failed`: 503), the message
`<METHOD> <route>: <message>` and the error's `details` when it has them (bounded, §3 `diagnostics`), e.g.
`budget_exceeded` with `used_cpu`, `used_memory_bytes`, `requested_cpu`, `requested_memory_bytes`, `limit_cpu` and
`limit_memory_bytes`. A request line that is not HTTP/1.x is refused 400 `invalid_request`, its first
64 characters named in the message, escaped.

A broken connection is told by its side. The run's client going away (it closed its socket, reset it or fell silent
for 30 s before the whole request arrived or before the answer was written, as a test harness tearing down does) is
no refusal: the request is done at the daemon or not, and nobody is left to answer; it is a `broker_client_gone`
event (code `client_disconnected`, no HTTP status, the stage in `message`), not in `refusal_digest.groups`. When the
daemon had failed the request (an answer of 500 or above) it is also the `broker_refusal` `docker_api_error` with
the daemon's status: the run would have seen it. A build whose client goes away while it writes its output goes on
to its end; its outcome is recorded as without a client (a failed build stays `image_build_failed`). A relayed
stream the client leaves ends without an event. The connection to the daemon (code `broker_error`, 503, `details`
`{side: "daemon", error, sent, retried}`): a request whose connection could not be made (nothing was sent,
`sent: false`) is tried once more when it is a `GET` or `HEAD`, by the broker's own calls and by the relay alike; a
request that may have reached the daemon (its sending failed, or the daemon closed or reset the connection before a
byte of the answer, `sent: true`) is never sent again, whatever its method, and its effect is not known. Once a
relayed answer or a stream (pull, build, load) has begun, its failure can no longer be a status: a relay ends, a
stream ends with its last JSON line.

The broker serves the Docker API over HTTP/1.1 only. A connection that opens with the HTTP/2 preface (h2c with prior
knowledge: a gRPC client of the Docker socket, such as Docker Compose 5.8 asking the engine's jobs API when a stack
goes down) is never relayed to the daemon, since its streams would pass the policy: its first request is answered
gRPC status `UNIMPLEMENTED` (12), as by an engine without that service, then GOAWAY ends the connection. Only the
exact preface counts: `PRI * HTTP/2.0` followed by anything else is a malformed request line (400 `invalid_request`).
The client's first frame must be its SETTINGS. Until the answer the broker reads at most 256 KiB within 10 s, then
at most 64 KiB within 2 s while it closes; past them, or on a protocol error, GOAWAY with its error ends the
connection, so it never holds its slot of short requests longer. It is recorded as a `broker_http2` event (code
`grpc_unimplemented`, no HTTP status, the outcome in `message`), which is no `broker_refusal` and is not in
`refusal_digest.groups`; a grant records one while one is kept in its `events`.

### BuildKit daemon (runner spec `buildkit`)

The broker cannot give BuildKit features (OCI exporter, provenance and SBOM attestations, an OCI image
index): its builds are classic, and proxying the daemon's own BuildKit (`/session`, `/grpc`) is refused, since
its RUN steps would escape the grant's caps, network, quota and cleanup. A run with `buildkit` gets its own
daemon instead ([buildkit.py](../progon_server/buildkit.py)), created by `start` after the broker and before
the run container:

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
- rootless BuildKit needs relaxed confinement, given to this one trusted container only (BuildKit's
  [rootless documentation](https://github.com/moby/buildkit/blob/master/docs/rootless.md)):
  `seccomp=unconfined` (`unshare` for runc, snapshotter mounts), `apparmor=unconfined`
  (mounts), `systempaths=unconfined` (a fresh `/proc` per RUN step), and SETUID/SETGID without
  `no-new-privileges` (newuidmap/newgidmap carry file capabilities to map the build user namespace). Every other
  capability is dropped. RUN steps never run as host root (a classic build's RUN runs as host root). The host must
  allow unprivileged user namespaces; nothing is changed on the host for it. The broker's rules for the containers
  a run creates are unchanged;
- runs as the runner (`--user <runner_uid>:<runner_gid>`): the image's own user is uid 1000 with the
  subordinate ids 100000-165535, which on the host may belong to another account. buildkitd starts from an image
  derived from `buildkit_image`, `progon-buildkit:<16 hex>` labelled `progon.buildkit.base=<base image id>`, whose
  user `user` has the runner's uid and gid, owns its home and runtime directory and has as subordinate ids the
  first range the host's `/etc/subuid` and `/etc/subgid` allot to the runner user (by login name or number). A RUN
  step as root is the runner uid on the host; a step's other users are ids of the runner's own ranges. The server
  builds that image with `docker build --network none` when the host has none for this base, runner and ranges,
  records `buildkit_image_derived`, and reuses it afterwards. Reuse updates the image's collection age and can
  restore a missing usage mark when the image's root and base labels match this build. A runner
  uid or gid 0, or a range of fewer than 65536 ids, refuses `buildkit_unavailable` (exit 4, `details.reason`
  `runner_is_root` / `no_subordinate_ids`); a failed build is `buildkit_failed` with `details.reason`
  `derive_failed` and the build's stderr. The server does not check that ranges of different accounts
  do not overlap;
- ready when its log says it listens (30 s), else `buildkit_failed` with the exit code or the wait and the log
  tail. A grant whose release started meanwhile has the daemon removed and `start` refused.

The broker hides the daemon and its volume (`progon.role=buildkit`): to the run they look absent (inspect, exec,
stop, remove, network disconnect, mount, lists), a volume of that name cannot be created (`reserved_name`), and the
end-of-run fence does not count the daemon among the run's containers; its caps still count in Σ caps.

The tools directory then also holds the host's buildx plugin as `docker-buildx`, copied as is. `docker buildx ...`
runs it standalone against the daemon: on first use the shim creates the
remote-driver builder `$BUILDX_BUILDER` for `$PROGON_BUILDKIT_HOST` in `$BUILDX_CONFIG`. When that buildx cannot
run in the image (a glibc build in a musl image), the image's own `docker buildx` is used, and without one the
shim exits 127. `docker build` and
`docker compose build` stay classic broker builds (compose: unless the run sets `DOCKER_BUILDKIT`). What works: the
exporters that write a file
(`--output type=oci|docker|tar|local,dest=...`) with provenance and SBOM attestations; progon does not restrict
`--push` or registry caches (they use the run's own network and registry credentials). `--load` (and `type=docker`
without `dest`) loads the image into the daemon through the broker's `POST /images/load` ("Loading
images" below): the broker's `/info` names the image store kind (`DriverStatus` holds only its `driver-type`), so
buildx sends the OCI image index with its attestations when the host uses the containerd image store
([install.md §1](install.md#1-host-requirements)); with the classic store the image loads without them. The run uses
the image like a classic build result. `--resource` (per-step limits, buildx 0.38) is refused by the shim (exit 2):
the rootless daemon has no cgroup per RUN step and does not apply it; every RUN step runs within the daemon
container's `buildkit.cpu` and `buildkit.memory_mib`.

### Loading images (`POST /images/load`)

`docker load -i x.tar` and `docker buildx build --load` send an image archive; a loaded archive names its images
daemon-wide, so the broker never passes one through as sent ([imageload.py](../progon_server/imageload.py)):

- before the first byte of the body is read, the disk is admitted by the ordinary preparation threshold (§4 "Disk
  reserves": the floor plus the grant's disk budget free on the root's filesystem), evicting there when short; still
  short, `insufficient_disk` (`details{available_bytes, required_bytes, evictable_bytes}`) and nothing is spooled.
  Disk admission takes precedence over checking reserved archive names. Successful admission may evict even when
  the later archive check returns `reserved_name`; that refusal prevents the image load itself.
- the body is spooled to `proxies/<gid>/load/` (not mounted into any container, so the run cannot change it after the
  check). Before each write and at EOF, free space plus the blocks already allocated by this spool on the
  root's filesystem must meet that threshold. The credit is capped at the grant's disk budget and also applies
  when the checked archive enters preparation. Below the threshold during spooling the root's build cache goes
  first (§2 "Build cache", preparation flock waited for up to 5 s), and
  still below, the spool stops with `insufficient_disk` (`details{available_bytes, required_bytes}`) and the
  partial archive is removed. Its size, and the sum of the sizes of its regular members, are at most the grant's disk budget not used by
  its workdir (spools of the grant waiting for their load count too) and 16 GiB; beyond that `load_too_large` (413,
  `details.limit_bytes`). Spools of a grant run one at a time: one that waits 900 s for another is refused with
  `load_busy` (409);
- the archive (plain or compressed tar) must be an OCI image layout, as Docker 25 and later save it and buildx
  exports it: only directories `blobs/`, `blobs/<alg>/`, regular files `blobs/<alg>/<hex digest>` (`sha256` or
  `sha512`), `oci-layout`, `index.json`, `manifest.json`, `repositories`; `oci-layout` and `index.json` required,
  each JSON file at most 4 MiB, at most 20000 members, 1..64 images in `index.json`, each a
  descriptor whose blob is in the archive. Links, devices, absolute paths, `..`, duplicate or other members (a classic
  `<id>/layer.tar` archive included) are refused before the daemon sees anything: `unsafe_load_archive` (400,
  `details{rule}`, plus `entry` when one member is at fault); options other than `quiet` are refused
  (`unsupported_load_option`);
- the load is an image preparation job of kind `load` (§5: under the preparation flock, `image_load_failed` on
  failure). Every image of `index.json` is named `pg-<12>/load:<job>-<n>`: its `io.containerd.image.name`
  annotation becomes `docker.io/pg-<12>/load:<job>-<n>` and its `org.opencontainers.image.ref.name` the tag
  `<job>-<n>`; `manifest.json` keeps only those names, `repositories` is left out, so no name
  outside the grant's namespace is set and no tag of anyone else changes (blobs are content-addressed: a load adds
  content, it cannot alter another image). The name the archive gave an image (`io.containerd.image.name`, or an
  `org.opencontainers.image.ref.name` holding a `/` or `:`), in the Docker CLI's form (`docker.io/library/own:1` is
  `own:1`; `:latest` also without its tag), becomes the grant's alias of it, as the tags of a build do: the run
  creates, runs, inspects, saves and untags `own:1` through the broker (an untag reaches the daemon with
  `noprune=1`, whatever the run asked: an untagged parent of the image may be another's). A name by digest or one Docker would not
  accept gives no alias. An archive the run saved from its own images names them by their grant-local tags: those
  load under the names the run gave them. An image without a name is the grant's by
  its id. Only this grant sees them (other grants get `not_found`);
- the answer is a stream like the daemon's: `{"stream": "Loaded image: own:1\n"}` per named image,
  `{"stream": "Loaded image ID: <id>\n"}` per image without a name; a failure is the stream's error line
  ("Errors" above);
- release, expiry and gc remove only references of the grant: every tag of its namespace `pg-<12>/`, by tag,
  unforced and with `--no-prune` (an untagged parent, which may be another's, stays), so an image goes with its last
  tag and stays while anything else names it: a tag, or a digest reference in another repository (the daemon drops
  the digest references of a repository with its last tag, and the grant's namespace is its own); a tagged image is
  never removed by id. An image of the grant without a tag that carries its label `progon.grant=<grant id>` (an
  untagged step of its builds: the classic builder gives each build label a step of its own, in the order of their
  keys, so the step `LABEL progon.grant` has no `progon.owner` yet) is removed by id, unforced, with `--no-prune`,
  when an inspect right before shows neither a tag nor a digest reference nor another `progon.owner`. The grant's
  images are the ids its job records name (§5): each build's `grant_steps`, the image of a build or a commit (a
  commit's as the daemon answered it, also when the job failed after that), the
  images of a load, newest job first; they are found without a listing filtered by label (a daemon of the containerd
  image store reads the configuration of every image to answer one, tens of seconds with thousands of them; the
  listing of the namespace's tags filters by reference, which reads none of the images it does not name). When a
  build of the grant has no complete `grant_steps`, the steps are walked down before the untag (each `Parent` while
  it carries the grant's label and no tag) from the ids the records name and from the images the namespace's tags
  name (a build whose record lost its result). The label fallback lists only untagged heads (`docker image ls
  --filter dangling=true`). With incomplete records, images named by another root's build cache or preparation
  records are protected, including candidates from the grant's own records or parent walk. Once a peer grant ends
  and completes its cleanup, its preparation history protects only images still awaiting cleanup by ID or by a
  pending tag. When its grant record is missing,
  the preparation record still protects the image. Release or GC removes a
  grant tag on a peer-owned image only while another reference will keep the image. Otherwise GC retries the tag
  after a later change in references or ownership. A lower tag or step held by a peer-owned descendant also stays
  queued while the peer holds it. If an external name still holds the descendant after the peer gives up ownership,
  its ancestors stay with it. The shared image
  store's `roots.json` lists the absolute paths of the roots that have run
  `gc` with the store present and validated against its Docker daemon. `gc` adds its path under `ledger.lock`
  without waiting for a busy lock. Missing
  roots are skipped, and roots that have yet to register are unknown. An unreadable or malformed peer cache or job
  record leaves images in place when the grant's ownership records are incomplete. The grant's record keeps the
  tags and unverified candidates; GC resumes discovery once peer ownership is readable and retries a failed Docker
  listing. When a peer hold changes during discovery, GC checks the affected image's names again before deciding
  whether its ancestors can be reclaimed. GC batches missing listings outside the builder locks and uses
  `discovery.retry_at` to wait 300 seconds after a failure while continuing the known work. A failed listing,
  unreadable registry or ambiguous peer record is
  recorded as an `image_list_failed` diagnostics event and does not fail the cleanup.
  For a legacy head found only by label, the grant records its parent as a follow-up candidate. Once the head is
  no longer waiting for removal, a later shared listing must also report the parent as dangling before it can
  enter cleanup. A parent with another child or a recorded peer owner is kept.
  Children go first, tags too: of two tagged images of the grant, one made from the other, the upper one's tag goes
  before the lower one's, which stays while the upper is refused, and for good when something outside the namespace
  names the upper one. This ordering follows parent links through unlabelled steps and loaded images.
  An untagged image goes once no other image of the grant has it as its `Parent`, and what an image of the
  grant that stays (named meanwhile, another owner's) was built on stays with it. A pass goes on with the step a
  removal (or an image gone meanwhile) freed and is repeated while it removes something, so an image Docker refused is tried again then. The steps
  under the grant's label are the root's build cache (§2 "Build cache"), not the grant's. A reference added between that inspect and the
  removal goes with it (the daemon has no conditional removal: an accepted limit). The server never prunes. Before
  removing references or image IDs, release and expiry try the root's preparation flock and the shared image
  store's classic build fence without waiting. If either is busy, the grant still ends and its image references
  and steps are recorded for GC. While holding both, release and expiry stop starting peer reads and Docker calls
  after 2 seconds and record the candidates for GC. A call already started can finish after that limit. A tag or
  an image Docker still refuses to remove is recorded as an `image_remove_failed` diagnostics event and does not fail
  the cleanup: the grant's record keeps it (`images_left{tags[], images{id: parent}}`), and the `gc` passes after it
  try again: the tags from that record while it exists; once none of them is left, the untagged images as entries of
  the root's build cache (§2 "Build cache") that were never used. The tags go in the order of a release, what someone
  named since stays with what it was built on, none goes while a build of another root runs or later than 2 s into the
  pass, and the grant's record outlives its retention until then. The record's `incomplete` flag says if the grant's
  ownership was incomplete. For such grants and old records without the flag, every GC turn checks peer ownership
  again under the classic build fence before it removes a tag or adopts an image. If that check fails, the turn
  leaves the pending work for GC to retry. Optional `tag_plan` records each pending tag, its
  image id and ancestors at release. Old records without it build the plan on retry. GC retains the ancestry of
  tags it has already removed, since another root can still own the tagged image. Optional `parents` retains
  links through inspected images, including peer-held descendants that have already lost the releasing grant's
  tag. Optional `peer_wait` keeps images whose grant tag was removed and any locally owned steps below them
  that a peer also holds directly. GC reconsiders these entries after the peer releases them. A repeated
  release preserves this queue and its ancestry for GC. These entries do not
  themselves create peer ownership. Before release or deferred GC removes a shared image's local tag, it writes the
  image's ID and ancestry to the grant record, then rechecks the tag and its other references before starting the
  removal. If the record cannot be written or the cleanup budget is spent, the tag waits for a later GC turn.
  The optional `retry` object saves image identity and ancestry checks, tag order, the cursor and ancestors
  blocked by a refusal or a peer hold.
  Before untagging or adopting a family, GC inspects the relevant image names within the current turn. A moved
  tag is planned again before it is removed. If an inspect spends the remaining budget, only previously verified
  work can be completed in that turn. The next turn can resume at an independent family while the deferred
  family's ancestors remain pending. A nonzero `build_cache.inspect_budget_deferred` counts the grant turns
  whose final inspect spent the remaining budget.
  When that inspect was checking a descendant's names, `build_cache.ancestry_budget_deferred` lists the
  affected ancestors as `{grant_id, image_id}` entries. The entry is omitted when no ancestry check exhausted
  the turn. Even a descendant that was previously absent needs a fresh check because its ID can reappear under a name.
  Inspecting a finished peer's pending tags uses the same turn budget during grant cleanup. GC records
  completed peer tag lookups in `peer_scan` when the scan or cleanup spends the budget. Each turn still reads live
  preparation records and build caches. A fresh name check that finds a pending peer tag on a different
  image restarts the scan. The next scan starts over after a cleanup attempt returns within the budget.
  Each pass resumes under the same time limit and atomically saves its progress. A tag whose removal was
  refused has its names and ancestry checked again on the next attempt. GC rotates through grants with pending
  images and through the build cache. A pass starts after the last turn attempted by the previous pass, even
  when that turn spent the remaining budget without removing an image.
- For classic builder steps abandoned by older cleanup, GC periodically inventories untagged images on the bound
  daemon outside the builder locks. It checks for a retained, completed build grant of this root, the image's
  creation during that grant, and the builder's reserved grant or owner label as the image's creation command.
  The scan runs at most once an hour per root and saves candidates for later passes. GC takes both builder fences
  for removal, excludes images claimed in the registered roots, and checks for names again before removing by id.

### Saving images (`GET /images/get`, `GET /images/{name}/get`)

`docker image save` exports images the grant can see (others are `not_found`), by the names the run gave them; at
most 16 names. Of the query only `names` and `platform` are taken (another option: `unsupported_save_option`, 400).
`platform` (`docker image save --platform linux/amd64`, Docker API v1.48) is one JSON-encoded OCI platform; every
image on the VM is linux/amd64, so it must name that (`{"architecture":"amd64","os":"linux"}`, fields with empty
values ignored): another platform, a variant or two values → `unsupported_image_platform` (400), a value that is not
an OCI platform in JSON (an unknown or repeated field, a field of the wrong type) → `invalid_platform` (400). The
daemon gets the broker's canonical `{"architecture":"amd64","os":"linux"}`, never the caller's text. A save with `platform` goes to the daemon at v1.48 when the
caller's version is older; a daemon whose `ApiVersion` (`GET /version`) is older refuses it with
`docker_engine_too_old` (503, `details{api_version, required: "1.48"}`, "Docker Engine 28.0+ required for image save
--platform").

Save takes a stream slot before it opens the daemon's connection or waits for headers. The broker retries a failed
connection once when the request could not have been sent. Grant closure interrupts the daemon wait starting at
connection setup. Each socket write to the reader can stall for up to 300 s, so a save piped to a load
can wait for disk admission. A write that times out ends the response without the final chunk and records
`client_disconnected`.

The archive is the daemon's, passed on member by member as it arrives, with its names filtered: a name of the
repository of key images or of another grant's namespace is left out of `manifest.json` (`RepoTags`) and of
`index.json` (an image's `io.containerd.image.name` with its `org.opencontainers.image.ref.name`, which is that name's
tag), and `repositories` keeps the other names or, with none left, is left out. Every blob, the config among them, is
the daemon's byte for byte, so an image's id is what it was. A daemon's error before the archive is its status and
message, as before; the archive is sent `Transfer-Encoding: chunked` (`application/x-tar`) and ends with its last chunk
only once the daemon's archive has ended: its tar's two end blocks, then nothing but zeros up to the end of the
daemon's answer. An archive the daemon breaks off (at a member's boundary too), one with a header that is not a tar
header, one end block or none, or more than zeros after them (an error the daemon writes once its answer has
started), or one that its grant's end stops (checked every 5 s, the connection to the daemon then shut), ends without
it, which the Docker CLI reports as an error, and is the `broker_refusal` `broker_error` or `grant_closed` in the
diagnostics.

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

Capabilities: a container gets the base set `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID`, `SETUID`, minus what
`HostConfig.CapDrop` names (`ALL`: all of them; any Linux capability may be named, in any case, with or without
`CAP_`; another value is `unsafe_hostconfig`, `details{field: CapDrop}`), plus the extras `HostConfig.CapAdd` asks
for: `SYS_PTRACE`, and for a root container `SYS_CHROOT` too (anything else is `unsafe_hostconfig`,
`details{field: CapAdd}`). The daemon gets `CapAdd` with only those extras (null when none is asked for, as from a
plain `docker run`) and a `CapDrop` that narrows its built-in default set to the result: the default set minus the
container's capabilities, or `["ALL"]` when the request drops all. Docker's default set is built into the daemon
(moby `caps.DefaultCapabilities`) and is not a daemon setting, so the result does not depend on the host's
configuration (the set is fixed; whether dockerd holds all of it is a matter of its service, below); a daemon whose
default set held a capability outside Docker's would leave it in the container. The daemon refuses a `CapDrop` that names a capability dockerd itself lacks ("capability not supported by your kernel or
not available in the current environment"), so dockerd must hold Docker's whole default set, as a rootful dockerd
does unless its service limits its capabilities (`server/docs/install.md`).

Binds: a bind source is the broker socket (`/var/run/docker.sock`, `/run/docker.sock`), passed as a bind of the
grant's socket, or an existing path below `/work/repo` or `/work/results` (or the same path below the grant
workdir on the host) whose every component is neither a symlink nor, at the end, a socket (`unsafe_mount`
otherwise). Such a path is sent to the daemon not as a host path but as a mount of one of the grant's bind
volumes, with the rest of the path as `VolumeOptions.Subpath` (none for the directory itself) and
`VolumeOptions.NoCopy` (else the daemon fills an empty directory with the image's files at the target, as for any
volume, even a read-only one). A bind volume is a local volume of driver options `type=none,o=bind,device=<dir>`,
labelled with the grant and `progon.role=workdir-binds`, made on first use and removed with the grant:
`pg-<12>-bind-repo` of `repo/` and `pg-<12>-bind-results` of `results/`, never one of the whole workdir (it would hold
`home/` with the netrc and the server's files). The daemon resolves a volume's `device` at every start, so the
directory must not be replaceable. With the broker, `start` mounts `repo/` and `results/` into the run container as
mounts of their own at `/work/repo` and `/work/results` beside the workdir at `/work`: a mount point cannot be
renamed, removed or replaced from inside the container (EBUSY), whatever the runner's uid, and the server renames
neither once the run container exists (`upload` is refused then; a rename from the host's mount namespace would
detach the mount). `rename(2)` and `link(2)` between `/work/repo` and `/work/results` are then across mounts and
fail with EXDEV: `ln` fails, and `mv` falls back to copying and removing, which is not atomic; for an atomic result
write the file inside `results/` under a temporary name and rename it there. Without the broker `/work` is one mount. The broker checks those two mounts on the
run container (`Mounts`, sources under the grant workdir) before the first bind below the workdir and refuses the
bind without them (`binds_unavailable`, 503, `details{missing}`: a run container that lacks one, or no run
container recorded); it never falls back to a wider volume.

At every start of the container the daemon resolves the subpath below the volume's directory with symlinks
followed and refuses a result outside that directory (moby `safepath`: `EvalSymlinks`, then openat2
`RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS` on the result, or a walk with `O_NOFOLLOW` per component on a kernel without
openat2, bind-mounting the object it opened). A component the run
swaps for a symlink after create therefore fails that start when it leads out of the volume's directory, and is
followed when it stays inside. A subpath needs API v1.45 (Docker Engine 26.0): a create with one goes to the daemon
at v1.45 when the caller's version is older, and only then; every other request keeps the caller's version, so a
caller older than the daemon's minimum API version (`MinAPIVersion` in `GET /version`) is refused by the daemon on
those regardless. A daemon that reports an older `ApiVersion` in `GET /version` refuses a bind below `repo/` or `results/`
(one with a subpath) with `docker_engine_too_old` (503, `details{api_version, required: "1.45"}`, "Docker Engine
26.0+ required for binds") before the container is created (the grant's default network or a volume named earlier in
the same request may exist by then; they are the grant's and go with it); a bind of `/work/repo` or `/work/results` itself and of the
broker socket needs no subpath. The bind volumes are the server's: like the BuildKit volume they are absent for the
run (inspect, list, remove), and `bind-repo` and `bind-results` are reserved volume names (`reserved_name`). A volume of such a name that is not the one the broker
makes (labels, driver or options differ) refuses the bind (`ownership_mismatch`, 409).

Container inspect and list present bind sources in the run container's paths, so they match what create
accepted and show no host path of the grant: a source under the grant workdir as `/work/...`, the broker
socket as `/var/run/docker.sock` (whichever socket path the request named: one container path stands for
all), the tools directory as `/work/.progon-tools`. This holds for `Mounts`, `HostConfig.Mounts` and the
sources of `HostConfig.Binds`. A bind below the workdir (a bind volume and a subpath for the daemon) is shown
as the bind create accepted: `Type: bind`, `Source: /work/<path>`, without the volume, matched by the target as the
daemon cleans it (`/data/` and `/data` are one target); a list entry whose container is gone by the time the broker
inspects it is left out. Named volumes keep the
daemon's `Source`.

The `name` filter of the container, network and volume lists matches the names the caller knows, as Docker matches it:
a regular expression found anywhere in the name, so `^name$` finds exactly `name` and no text of the prefix is found; a
slash in a container's pattern stands for the start of the name (`^/name$`). A pattern that contains the grant's whole
prefix is matched against the daemon's names.

Container names: the daemon knows a container as `pg-<12>-<name>`, but Docker makes a container's name a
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
short requests (create, start, inspect, list, remove, ...). A compose stack started with `up`
attached holds about two streams per service (attach and wait) plus its events and any
`logs -f` or exec streams. A full pool is refused with HTTP 503
`broker_busy`, `details{pool: request|stream, limit}`, and recorded as a diagnostics event.
A body above 2 MiB (a build context, an archive for `docker cp`) stays in the broker's memory, outside the grant's
cgroup, until its request ends: one such body is read at a time. A second one waits for it in a queue of its own (8
places), so it holds no slot of the request or stream pool, at most 900 s (as a build waits for the image
preparation lock), and is then refused the same way, `details{pool: large_body, limit: 1}`; a full queue is
`broker_busy` at once, `details{pool: large_body_wait, limit: 8}`. Requests are served in parallel, but a Σ caps check and the
create, start or restart it admits run one at a time, as does a build's reservation of its caps, so parallel
creates (`docker compose up`), a build next to a create, or a create while a container restarts never both count
the same room. A start of a stopped container and every restart count the container's caps against the others.

The socket is `0660`, of the server's uid and primary group (the shared gid): the run container reaches it as
either, a container it starts as root (with `DAC_OVERRIDE`, which it has unless it drops it) or with
`--group-add "$PROGON_SHARED_GID"`; other users of the host cannot.
