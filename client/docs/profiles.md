# Profiles

A profile describes one project: what to snapshot, which image runs the tests,
which fixtures they need, and one table per test kind. It is a TOML file named
`<project>.toml`, found through the profile search path (`progon help
configuration`; `./.progon/` is always searched) or given with `--profile FILE`
(any path, but the file name must be `<project>.toml`: `progon api unit --profile /path/to/api.toml`).
Run kind `unit` of it with `progon <project> unit`. A project cannot be named after a progon command
(`show`, `status`, `wait`, `cancel`, `accept`, `list`, `clean`, `stats`, `top`, `check`, `update`, `version`,
`help`): the loader refuses it.

The loader validates the top level, `[defaults]` and the kind being run (not the
other kinds), its options, narrowing and mutation targets. `progon check <project>
<kind>` does only that and contacts no VM. A run does it, with its arguments and the
configuration, before it contacts any VM; then a pyz or an installed package asks the
VMs for their client version (auto-update, `progon help configuration`). The snapshot
and checks that read the snapshot (e.g. the .NET runner detection) come after, at the
start of the run, still before the grant. An error names the file and the key, e.g. `demo.toml:
kind.integ.fixture[0].ready: must be a list of non-empty strings`, exit code 64.

## Minimal profiles

Each one is `<repo>/.progon/<project>.toml`, run from `<repo>`. `root = ".."`
makes the directory above `.progon/` (the repository) the snapshot. The VM pulls
the image when it does not have it yet (`prepare_image`), and an image given by a tag (`rust:latest`) is checked with its registry at most every `image_check_seconds` of the VM's `server.toml` (server/docs/install.md) and pulled again when the registry has a newer one; one pinned by digest (`name@sha256:...`) never; anything that downloads
(modules, packages) needs `network = "grant"`.

Go (`go test -json ./...`; `go mod download` runs first):

```toml
schema = 1
root = ".."
[defaults]
adapter = "go"
image = "golang:1.24"
network = "grant"
[kind.unit]
```

.NET (`dotnet restore`, then `dotnet test` with TRX):

```toml
schema = 1
root = ".."
[defaults]
adapter = "dotnet"
image = "mcr.microsoft.com/dotnet/sdk:9.0"
network = "grant"
nuget_cache = true
memory_mib = 4096
[kind.unit.options]
project = "MyApp.sln"                          # relative to workdir; omit to let dotnet find it
[kind.unit.selection]
filter = "Category!=Integration"               # optional, always applied
```

Python (unittest discovery; for pytest see the commented lines):

```toml
schema = 1
root = ".."
[defaults]
adapter = "python"
image = "python:3.12-bookworm"
[kind.unit.options]
mode = "unittest-discover"                     # or "pytest", or the default "unittest-files" (*_test.py)
start = "tests"
pattern = "test*.py"
# pytest: mode = "pytest", plus in [kind.unit]:
#   network = "grant"
#   prepare = ["python3 -m pip install --user -r requirements.txt"]
```

JS/TS (`npm ci`, then vitest; `runner = "jest"` for jest):

```toml
schema = 1
root = ".."
[defaults]
adapter = "js"
image = "node:22-bookworm"
network = "grant"
[kind.unit.options]
runner = "vitest"
```

A kind needing a database adds a fixture, reachable by its `name` as host. This is
an addition to one of the profiles above; a kind's `options` replace those of
`[defaults]` as a whole and do not come from another kind, so repeat the adapter
options the stack needs in `[kind.integ.options]` (`mode = "pytest"`,
`runner = "jest"`), or put them in `[defaults.options]`:

```toml
[kind.integ]
env = { DATABASE_URL = "postgres://postgres:test@pg:5432/postgres?sslmode=disable" }
[[kind.integ.fixture]]
name = "pg"
image = "postgres:17-alpine"
pull = true
cpu = 1
memory_mib = 512
env = { POSTGRES_PASSWORD = "test" }
tmpfs = ["/var/lib/postgresql/data"]
ready = ["pg_isready", "-U", "postgres", "-h", "127.0.0.1"]
```

A kind inherits `[defaults]`; `[kind.<name>]` must exist even when empty. Run
keys, adapter options and narrowing are in the reference below.

## Top level

| Key | Type | Default | Meaning |
|---|---|---|---|
| `schema` | int | required | must be `1` |
| `root` | string | `"."` | base directory for `source` paths: relative to the profile file, or absolute |
| `[[source]]` | array of tables | one source `repo = "."` | git working trees in the snapshot |
| `[snapshot]` | table | | snapshot limits |
| `[limits]` | table | | ceilings for the profile and for command-line overrides |
| `[defaults]` | table | | run keys shared by every kind |
| `[kind.<name>]` | table | | one test kind; same keys as `[defaults]`. A key set in the kind replaces the default value, except `env` and `netrc_env`, whose entries are merged over the defaults' |

### `[[source]]`

| Key | Default | Meaning |
|---|---|---|
| `repo` | `"."` | a directory inside a git working tree (its root or a subdirectory), relative to `root`; only that directory's files are taken, placed at `dest` |
| `dest` | `"."` | where it lands under `/work/repo` (unique after normalizing the path, so `.` and `./` collide) |
| `exclude` | `[]` | glob patterns; a pattern also excludes everything under a matching directory |

A snapshot holds tracked files plus untracked files that are not ignored
(`git ls-files -co --exclude-standard`). `.git`, `.owner`, `.mcp.json` and
`.netrc` are never included; files deleted in the working tree are left out. The
directory `accepted/` next to the profile (the registry of accepted mutants, its
lock and temporary files) is never included either, when the profile lies in a
source's tree: that exact path (the profile's directory by its real path, then
`accepted`), never a pattern, so `[` or `*` in a directory name stay characters,
an `accepted/` elsewhere in the tree is a file like any other, and a link in its
place is left out itself; a source whose `repo` is that directory or lies below it is left out whole. Nor is it
among the inputs of `--since` (its changed
files, targets and patch): a change of the registry alone is nothing to mutate.
A run of a temporary profile in no git working tree (a copy with other limits) has the registry of the repository it
snapshotted, `.progon/accepted/<project>.json` at its root, as a run of that repository's own profile does
(`progon help setup`, "Accepting survivors"); that repository's `.progon/accepted/` is left out of its snapshot and
of the inputs of `--since`, in every source that holds it, as the profile's own would be.
The history bundle (`git_history`) carries the committed history as it is, the
registry's commits included. A
symlink of a source is taken as a link, with its own text, when it points inside
that source: a relative path that stays below the source's root, by its text and
as it resolves through every link on the way, step by step as the system resolves
it (a `..` after a link goes up from where that link led); it may name a file the
snapshot does not have (as a checkout keeps it). A symlink that points outside its
source (absolute, `../` above its root, a chain that leads out at any step) or at
`run.netrc_file` (under any name of that file) is refused with its name and text,
exit 64, before anything is sent, also by `progon check`; exclude it to leave it
out. A target is read as a POSIX path, as the VM reads it: `C:\x` is a name. A
source is read without going through a link: a file below a link that took a
tracked directory's place is no file of the tree (git, too, takes it for deleted).
If one source's file or link blocks another source's path, progon names both
entries and refuses the snapshot with exit 64. Where two regular files land at
the same path, the later source's file is used. A snapshot whose links lead out
of it through one another's sources' links is also refused. A place on a link's way that the tree does
not have (or that is a file) is read by its text, as the run may make it a
directory; a `..` back from it looks at the tree again, so `missing/../up` follows
the link `up`. The archive sent holds each link with the
text that was checked, and the tree as a whole is checked again as it is packed. The
same holds for both sides of a `--since` change: a link counts one line (its text)
and what it names is never read; the base the run makes (the snapshot with the
patch reverted) is checked as a whole, every link through every other as that base
has them, and a link there that names `run.netrc_file` by its path in the tree is
refused (a file's identity at a past commit is unknown, so another name of it is
not). The history bundle (`git_history`) carries git's objects as they are, links
of past commits included, which no run checks out. Kept tool state holds no link:
a state with one is not saved (the summary warns once, the previous state stays),
and a link in a kept state, a single file too, stops the run. A git submodule is
not entered: its files come only from a `[[source]]` of its own (`repo` = the
submodule's directory, `dest` = its path). The snapshot is taken when the run
starts, before it asks for a grant: an edit made while it waits is not in it. The run
records each repository's HEAD and whether the source had changes to paths it includes, both read
before and after its files are copied, and the summary names them in its `source:` line:
a HEAD that moved while they were copied stops the run (stage `snapshot`), and a directory
with such changes at either time is marked dirty. Excluded files and submodules
that are not sources of their own do not contribute to the mark.

### `[snapshot]`

| Key | Default | Meaning |
|---|---|---|
| `max_mib` | 256 | refuse a snapshot larger than this |

### `[limits]`

| Key | Default |
|---|---|
| `max_cpu` | 8 (runner, fixtures and broker room) |
| `max_memory_mib` | 16384 (runner, fixtures and broker room) |
| `max_timeout_seconds` | 7200 |
| `max_test_timeout_seconds` | 3600 |

## Run keys (`[defaults]` and `[kind.<name>]`)

| Key | Type | Default | Meaning |
|---|---|---|---|
| `adapter` | string | required | stack adapters `go`, `dotnet`, `python`, `robot`, `js`, `shell`; mutation adapters `gomutants`, `stryker-js`, `stryker-net`, `mutmut`, `cosmic-ray` (below) |
| `image` | string | required unless `image_build` | runner image; the VM pulls a registry reference when it does not have it yet, and checks a tag with its registry at most every `image_check_seconds` of its `server.toml` (a digest reference never; `prepare_image`). A bare `sha256:<64 hex>` image ID is local to the selected VM |
| `image_build` | string | — | instead of `image`: the name of a folder `.progon/images/<name>/` whose Dockerfile builds the runner image on the VM ("Building the runner image" below); one path component that is also a component of a Docker reference, `[a-z0-9]+([._-][a-z0-9]+)*`, 1 to 64 characters. A kind has `image` or `image_build`; a kind's own one replaces the other inherited from `[defaults]` |
| `image_build_timeout_seconds` | integer | 5400 | only with `image_build`: the longest the whole image stage may take, sending the folders, waiting for another run's build of the same image and the builds of the chain included, 60 to 86400; inherited only with the `image_build` it is set with |
| `prepare_image` | bool | true | progon-server pulls the runner image before start when the VM does not have it, or when its tag was not checked with the registry within `image_check_seconds` (`image`; without `image_setup` a cached image checked within that time, or pinned by digest, is answered at once, without waiting for another run's image preparation; a check waits for it). The run starts from the image id the VM answered; when the registry cannot be asked, the image the VM has is used and the summary says `registry not checked`. `false`: no pull, the image must already be on every VM, else `start` is refused with `image_missing`; only for an image built or loaded on the VMs by hand that is in no registry the VMs can pull from |
| `cpu` | number | 2 | runner CPUs |
| `memory_mib` | int | 2048 | runner memory. With cgroup v2 memory readings, a kernel OOM kill during recognized mutation startup stops the run and reports the phase and limit (see `model.md`, "Verdict") |
| `disk_gib` | int | 4 | disk allowance of the whole request |
| `network` | `"none"` / `"grant"` | `"none"` | `grant` gives the runner outbound network (downloads); fixtures and `broker = true` imply it |
| `netrc` | bool | false | the kind needs credentials for downloads (private Go modules, a private pip index or npm registry): progon sends the netrc file named by `run.netrc_file` / `PROGON_NETRC_FILE` of the machine running progon (`progon help configuration`), and the runner finds it as `$HOME/.netrc`. See "Credentials for downloads" |
| `runner_alias` | string | unset | a stable DNS name of the runner in the request network (`runner_alias = "itest-runner"`): containers the run starts through the broker (a compose stack) reach the runner by it, e.g. a service calling back the tests. Needs `network = "grant"` or the broker. The runner cannot `docker network connect` itself (the broker refuses it, `runner_protected`); put the stack in `$PROGON_NETWORK` instead: in the compose file `networks: { default: { name: "${PROGON_NETWORK}", external: true } }` (or `docker run --network "$PROGON_NETWORK"`) |
| `netrc_env` | table | `{}` | needs `netrc = true`: `NAME = "host"` exports `NAME` in the runner with the password the netrc holds for the machine `host`, for tools that read a token from the environment (npm: a project `.npmrc` with `_authToken=${NAME}`). The value is in the runner's shell and its children only, never in the plan or the logs; a host without a password is logged in `progon/netrc.log` and `NAME` is not exported by progon (a value it already has from `env` or the image stays). Kind entries merge over defaults |
| `port_relay` | bool | `false` | needs `broker = true`: the mapped-port relay. The broker publishes every container port on the VM's `127.0.0.1` only; the relay listens on the gateway IP of the request network at each port the run's own containers publish and forwards to it, so code that uses the Testcontainers address `<gateway>:<mapped port>` (the default `Host`) from inside the runner reaches the container. Only the run's own containers may connect. It runs inside the broker process and reserves no CPU or memory of the run's budget. It relays up to 1024 connections of the run at once (fewer when the VM's limit of open files is low: protocol §6); a connection over them waits for a free one, first come, first served, at most 30 s in a queue of 1024 places (fewer likewise); one that waits out its 30 s, or finds the queue full, is closed and counted as a broker refusal `relay_busy` (one event per burst, the number of connections and why in its details; the summary and `progon status` give their sum, `broker refused 340 relay connection(s) in 3 relay_busy event(s)`; `broker_refusal = "fail"` stops the run at it). Without it, reach a service by its network alias instead |
| `host_gateway` | bool | `false` | needs `broker = true`: `ExtraHosts: ["NAME:host-gateway"]` of a container the run creates is rewritten to the request network's gateway IP (with `port_relay`, the published ports of the run's containers are served there), so a sibling container can reach ports published by other containers of the run. Without it such a request is refused (`gateway_not_enabled`) |
| `git_history` | bool | `false` | puts the commit history of HEAD of the first source into the run as a git bundle, `/work/repo/.progon-run/history.bundle` (the snapshot has no `.git`). A script that needs commits (a merge-base or ancestor check) restores it: `git init -q && git fetch -q /work/repo/.progon-run/history.bundle HEAD && git update-ref HEAD FETCH_HEAD` in a scratch directory, or in the workdir. The bundle holds the committed history only; uncommitted changes are in the snapshot files as always |
| `internal_network` | bool | `false` | needs `broker = true` or a fixture: the run creates a network with no route out (`docker network create --internal`) and `$PROGON_NETWORK_INTERNAL` names it. Containers on it have no egress and no external DNS; they resolve each other and the fixtures placed there by name and `aliases`. The runner is never on it (it is on the request network, which has egress for downloads). See "Stubbing an external API" |
| `image_setup` | list of strings | `[]` | not with `prepare_image = false`: shell commands run as root on top of `image` to make the runner image (`["apt-get update && apt-get install -y poppler-utils qpdf"]`). progon-server builds it before the run, as the grant's own image (removed with the grant; the daemon's layer cache makes the next run fast: the VM keeps the setup's steps until they are unused for its `build_cache_keep_seconds`, 7 days by default, or it runs short of disk). The build has the network when the kind does (`network = "grant"` or a broker), else none |
| `skipped` | `"warn"` / `"fail"` | `"warn"` | `fail` turns every skipped test into a failure, with its skip reason as the message, so a layer that skips when its environment is missing (an integration layer without its database) fails the run instead of passing quietly. Test kinds only |
| `skipped_allow` | list of strings | `[]` | with `skipped = "fail"`: globs on a test's name or `suite/name` that may skip |
| `ignore_tests` | list of strings | `[]` | globs on a test's name or `suite/name`: matching tests are left out of the results (a precondition marker that always passes would make a run without a real test look green); the summary says how many were not counted. Test kinds only |
| `files` | list of strings | `[]` | files of the project the run leaves in its tree that the results get, at most 32 globs relative to `workdir` (`artifacts/test-results/*.log`, `**/usage-*.txt`): components are names with `*` and `?`, or `**` alone for any directories; no `..`, `.`, empty component, absolute path or `[ ] { } \`. See "Project files" below |
| `timeout_seconds` | int | 1800 | how long the runner container may run, 60..86400; waiting for a grant, image preparation, the upload and collecting the results come on top |
| `test_timeout_seconds` | int | 600 | below `timeout_seconds`; each adapter applies it its own way: Go `go test -timeout`; .NET the hang timeout (on MTP only with the HangDump package); Python per file or per discover run (needs `timeout` in the image), pytest only with `timeout_plugin`; Robot Framework the whole run (TERM to Robot and its child processes, KILL 5 s later); shell per script (default of `script_timeout_seconds`, needs `timeout` in the image); JS does not use it |
| `stall_timeout_seconds` | int | 0 | 0 (off), or 60..86400: stop the run when it has made no progress this long. The usual verdict is `TIMEOUT` (its stage has `stalled: true`), with what it measured until then. A stalled legacy gomutants baseline diagnostic keeps the confirmed `FAILED` verdict. Progress is any change of what the runner writes live: a stage, the phase, the activity line or the size of the log it comes from, a counter, a failure, a mutant, a survivor. A tool may rightly be quiet a long time (mutmut's stats and clean tests: 15 to 90 min seen between two words), so set it above the longest quiet stretch of a healthy run of the kind; no effect when not below `timeout_seconds`. Without it the run is not stopped, but `progon status`, the heartbeat lines and a `TIMEOUT` reason say how long it has made no progress |
| `quota_wait_seconds` | int | 0 | wait this long for capacity, or for a VM the network kept from answering, instead of failing at once (default 0; parts of `--split` or `--group` wait 900 s unless this is positive or `--quota-wait` is set). The wait ends at once when every VM refused the budget as beyond its capacity and none was unreachable, unanswered or draining; no round begins after it (client/docs/configuration.md) |
| `progress_interval_seconds` | int | 15 | live poll interval, 1..30 |
| `workdir` | string | `"."` | directory under `/work/repo` where commands run, relative, no `..`; read without empty or `.` components for every path made from it (`./app` and `app/` are `app`); the run's context in `plan.json`, which accepted mutants are matched in, keeps the text as written (docs/model.md) |
| `env` | table | `{}` | environment of every stage; kind entries are merged over defaults. Not `R`, `P`, `W`, `HOSTNAME`, a `PROGON_*` or a `progon_*` name: those are the runner script's own (also for `netrc_env`). Unless the image or `env` names one (`XDG_RUNTIME_DIR = ""` keeps it unset) or names a session bus (`DBUS_SESSION_BUS_ADDRESS`: systemd's user scope reads the variable first), every stage has `XDG_RUNTIME_DIR` set to a directory of the run's own (mode 0700): the run's uid has no passwd entry in most images, and a tool that looks its runtime directory up there fails without it (the .NET 8 SDK: `NuGet-Migrations` at its first `dotnet` command) |
| `prepare` | list of strings | `[]` | commands run in `workdir` after fixtures, before tests (stage `preparation`), after the adapter's own preparation (e.g. Go's `go mod download`). Each runs as `sh -c "set -u; cd <workdir> && <command>"` with the run's environment; the first one that fails stops the stage. Output goes to `progon/preparation.log`. Each command has its own shell, so what it exports is lost; to hand a value to the tests, append `NAME=value` to the file `$PROGON_ENV` (`echo "IMAGE=$ref" >> "$PROGON_ENV"`): when the stage ends, every such line (one per line, no newlines in a value, a valid variable name) is exported for the tests, except the names the profile may not set either (`R`, `P`, `W`, `HOSTNAME`, `PROGON_*`, `progon_*`, and with `buildkit = true` `BUILDX_BUILDER`, `BUILDX_CONFIG`), which are skipped with a line in `progon/preparation.log`. `$PROGON_NARROWING` names the file of the run's narrowing arguments, one per line, empty without narrowing ("Narrowing in prepare steps"), so a step can bring up only what the selected tests need |
| `broker` | bool | false | give the runner the request's Docker broker (the `docker` CLI with the compose plugin) without fixtures; fixtures imply it. `docker image save` works for images the request pulled or built (or uses); `docker load -i x.tar` (an OCI image layout, as `docker save` on the VMs writes) loads its images as the request's own |
| `broker_cpu`, `broker_memory_mib` | number, int | 0 | room in the request for the containers and image builds the run starts itself through the broker (`docker run`, `docker compose`, `docker build`), beyond the runner and the fixtures; needs `broker = true` or a fixture |
| `broker_refusal` | `"report"` / `"fail"` | `"report"` | needs `broker = true` or a fixture: what a request the broker refuses does to the run. `report` lists it in the summary; `fail` stops the run at the first one and fails it as an infrastructure failure. See "Broker refusals" below |
| `buildkit` | bool | false | needs `broker = true` (or a fixture): the request's own BuildKit daemon, so `docker buildx build` has BuildKit features (OCI exporter, provenance and SBOM attestations). See "BuildKit" below |
| `buildkit_cpu`, `buildkit_memory_mib` | number, int | 1, 1024 | with `buildkit = true`: the daemon's CPUs and memory (memory ≥ 256), added to the request's budget; every RUN step of a build runs within them |
| `nuget_cache` | bool | false | start from a copy of the progon-server shared NuGet cache (.NET); the VM's operator fills it, a run's restored packages never go back into it |
| `pids_limit` | int | progon-server default (2048) | runner PID limit, 32..2048 (the server default is 2048: 4 mutation workers plus a browser need far more than 512; `spawn ps EAGAIN` in a log means this limit) |
| `incremental` | bool | true | allows a `--full --baseline` run (or `options.baseline = true`) to keep and reuse the tool's results, for adapters that have them (see "Incremental state"); false refuses `--baseline` and ignores `options.baseline`. Other runs never use state |
| `options` | table | `{}` | adapter options |
| `selection` | table | `{}` | default selection and allowed narrowing (adapter-specific) |
| `[[kind.<name>.fixture]]` | array of tables | `[]` | fixture services |

The budget of the grant (`acquire`) is the runner plus all fixtures plus the
broker room (`broker_cpu`, `broker_memory_mib`), plus the BuildKit room (`buildkit_cpu`,
`buildkit_memory_mib`) with `buildkit = true`. progon-server refuses a container
or a build through the broker that does not fit what is left of it
(`budget_exceeded`, `build_budget_exceeded`); the runner and the fixtures use
their full share, so a run that builds images or starts its own containers
declares that room.

A bare image ID can only resolve to an image already in the selected VM's daemon. Use
`name:tag` or `name@sha256:<manifest digest>` to let any VM with registry access pull it.
For a service or test image without a registry, ship an OCI image tar in the snapshot.
Set `broker = true` and load the archive with `prepare = ["docker load -i test-image.tar"]`.
Start the service from a later `prepare` command or from the tests, since fixtures start
before `prepare`. Set `broker_cpu` and `broker_memory_mib` for the service.

### Building the runner image

`image_build = "<name>"` takes the runner image from the folder `.progon/images/<name>/` of the profile's
directory instead of a registry: the folder (its Dockerfile and what it copies) goes to the VM, the VM builds its last
stage for linux/amd64, and the run starts from that image. The build is the run's first step; one folder's image is
kept on a VM under a key and built again only when the key changes: the folder's content, the digests its
external images resolve to, the keys of the folders it names, the VM's builder and the key's format. An image
of that key the VM no longer has is built again under the same key.

Such a kind goes only to a VM whose progon-server says it can build project images now (`status`): an older
progon-server (update it), one whose builder is not set up (its reason and what to set up, install.md) and one whose
reason passes (a builder that failed to start, a check it could not make) are passed over, and the VM is chosen among
the rest by the usual rule. With none ready the run is refused before any grant, `image_builder_unavailable` with
each VM's reason; a passing reason keeps a quota wait going (`--quota-wait`), the others end it at once. Kinds without
`image_build` go to every VM as before.

On that VM the image is a stage of the run, `image`, before the sources go up: the VM is told the image's folders and
sent only those it lacks (also one whose stored copy it dropped meanwhile); it uses an image it already has for the
same key, waits for one another run on the VM is building, or builds the chain, neighbours first. The run starts from
the final image by its id, never a tag, and the tests' `timeout_seconds` is theirs whatever the stage took.
`progon status` shows image activity from before the first request through log collection:
`building image <folder> (step <i>/<n>, <elapsed>)` (`/<n>` once the
number of steps is known), `waiting for image <folder>: built by another run on this VM (<elapsed>)`, `freeing disk
for image <folder> (<elapsed>)` or `image <folder>: present`. Each folder's whole build log is read before the grant
is released, into `image/<folder>.log` of the run directory (the stage's own log in `server/image-stage.log`); a log
that could not be read whole is noted in `server/calls.log` and in the summary. A stage that fails ends the run at
stage `image` with its code, the folder and the step, and the summary adds the last 20 lines of its build output;
nothing is uploaded or started. A stage that fails for a resource of its VM, `image_builder_unavailable` (the builder failed to start
after the grant was made), `image_insufficient_disk` (the disk was short even after eviction) or `image_disk_full`,
moves the run on: the grant is released, that VM is left out, and the same call acquires on the rest of the pool
(within what is left of `--quota-wait`); the summary notes `vm1: image_insufficient_disk on docker (free 812 MiB,
needed 5632 MiB, evictable 0 MiB); ran on vm2`. The fallback also leaves out VMs whose status or acquire reply
reported a disk shortage on their latest capacity check, and includes their measurements in the summary.
A failure of the project's description (`image_build_invalid`, `image_base_not_found`, `image_build_failed`) or a
closed grant (`image_grant_closed`) is never tried on another VM, nor is a grant whose release failed. With no VM
left, the run fails at stage `image` with the last failure, `tried on every VM that could take it:` each VM with its
numbers, and why the rest of the pool took no grant. Past `image_build_timeout_seconds` the line says which limit ran out: `image
<folder>: image_build_timeout (the build took longer than image_build_timeout_seconds)`, or `... while it waited for
another run's build of the image (...; that build goes on)` with what that build had logged so far. Ctrl-C or
`progon cancel` during the stage cancels it on the VM, reads any remaining build log bytes from the last saved offset,
then releases the grant
(`CANCELLED`, the line `image <folder>: image_grant_closed (the run was cancelled)`). A poll of the stage that gets no
answer is tried again every 5 s; with no answer for 50 s (the VM stops the stage 60 s after its last heartbeat, protocol §3) the run
fails at stage `image`, `no answer of the image stage for 50 s`, and the grant is released. A long folder upload may
keep the stage live even if the client loses its reply. The client then polls to recover the stage for up to 50 s,
bounded by the build deadline, and resends only folders still requested. If recovery gets no answer, the failure
identifies the lost upload reply. While the client uploads an image folder, progress and `progon status` show its name.
The summary has a line per folder of the chain: `image <folder>: built <key12> in
<N>s`, `image <folder>: present <key12>` or `image <folder>: waited <key12> <N>s` (`, registry not checked` when the
VM could not ask a base's registry); a split's group summary has them once when every part has the same, else per
part. `progon show <run> --build-log` prints each folder's log, says that nothing was built (with the key) for an
image the VM had or another run built, that the build had not started its steps, or, for a log that did not
arrive, the failure's code and its last lines. A previously saved log the run directory no longer holds is marked
`(not on disk)`. For a group, logs are shown per part. Of a failed stage only the folder the failure
names is `not built`; the VM reports no result of the others, so their log is headed `result not reported`. `report.json` has the stage in
`meta.image_build` (model.md).

The folder is the one beside the profile file (for `--profile <file>`, beside that file), whatever `root`,
`[[source]]`, `dest` and `exclude` say, and must lie in a git working tree. It sends what a snapshot would take from
it: tracked files (ignored ones too) and untracked files that are not ignored; never `.git`, `.owner`, `.mcp.json`,
`.netrc`, nor the configured netrc under any name. An empty directory is not sent; a directory that holds a file is,
with its mode. Only regular files and directories: a symlink, a device or fifo, a setuid or setgid file, a folder
without a `Dockerfile` at its top, or the folders of one image together past 128 MiB compressed, 512 MiB of files or
10000 entries are refused with the rule and the path, exit 64. Folders with the same tree share one upload and count
once toward the content limits. Each file is read once, before any VM is asked: a
file changed afterwards waits for the next command. The folder's identity (`tree`) is its paths, file contents and modes
(directories' too), never times or owners. `.progon/images/` is in no snapshot of the sources and no `--since` diff.
`Dockerfile.dockerignore`, when present beside the Dockerfile, takes precedence over `.dockerignore` in the build.

A Dockerfile may name another folder as `progon.local/<name>` in `FROM`, `COPY --from` and `RUN --mount ...,from=`:
written as a literal, without a tag or digest; a folder the build reaches is built first and goes with this one.
Image references split by Dockerfile line continuations need a VM whose server supports them.
`COPY` and `ADD` accept `--` before a source name that looks like a flag. Their JSON argument arrays contain strings.
The client follows references from the final stage, including triggers inherited from stages of the same Dockerfile.
If a reachable stage inherits from another image or folder, that base's ONBUILD triggers can reach more stages.
The client then still collects the Dockerfile's local references from all stages, and the VM resolves which are used.
A chain reaches no folder twice and is at most 8 folders deep, an image has at most 64 folders, and a folder named by several others is
sent and counted once. `progon check` and the start of every run refuse before any VM is asked, exit 64, with the
code `image_build_invalid`, the rule, the place and a hint: a missing folder or `Dockerfile`, a folder outside git, a
`progon.local` reference to a missing folder, with a tag or through a variable, a cycle or a chain too deep, a
Dockerfile its parser refuses (syntax, an `ARG` without a default in a reference, a `COPY --from` index past the
stages, a reference that is no image reference, `RUN --network=host`, `--security=insecure`, `--network` or
`--security` without `=value`, a literal `--platform`
other than `linux/amd64`), and the content rules above; what only a base image shows (its ONBUILD triggers, a
frontend that refuses the Dockerfile) comes from the VM with the same code before any step runs. The folders are
read once, by that check: a run in front, one with `--background` and every part of a group take that one copy (kept
in the run's or the group's directory). `progon check` names the image as `image_build <name>: <n> folders, tree
sha256:<hex>`.

Inheritance (the same for `progon check`, a run in front or with `--background`, and the parts of a group):

- `image_build` in a kind replaces an `image` of `[defaults]`, and an `image` in a kind replaces an `image_build` of
  `[defaults]`: with `image = "golang:1.27"` in `[defaults]` and `image_build = "ci"` in `[kind.unit]`, `unit` builds
  `ci` and every other kind runs in `golang:1.27`;
- `image` and `image_build` in one table are refused;
- `image_build_timeout_seconds` goes with its `image_build`: a kind's `image` drops one inherited from `[defaults]`;
  one with no `image_build` to apply to is refused;
- `image_setup` and `prepare_image = false` are about a pulled image: with an `image_build` they are refused, and the
  refusal names the table each key came from (`[defaults]` or the kind).

The image and its Dockerfile:

- the image's PATH has a POSIX `sh` and the utilities of progon's runner script, at least `mkdir`, `date`, `cut`,
  `mv`, `rm`, `cat`, `tail`, `wc`, `sleep`, `kill`; `git` for `--since`; `git` or `patch` for a baseline; with
  `broker = true` glibc (the broker's Docker CLI) or a `docker` of its own; and what the kind's adapter needs (its
  section below). The runner of such a kind looks for the utilities it runs before anything else (also `cp` for a
  tool's state, `chmod` and `env` for `--since`, `awk`, `sort` and `head` for a selection of lines, `awk` and `chmod`
  for netrc): the run fails at its start, stage `image`, with `image_tools_missing`, the missing ones named with
  what needs them, and this list as the hint; an image without `sh` is refused by the server, `image_unusable`, with
  the same hint;
- everything the tests need is readable and executable by any uid; tools go to system paths and `ENV PATH`, not to a
  home directory (a run's HOME is `/work/home`); the runner's groups are its own gid and, when that is not
  progon's shared gid, the shared gid: never the supplementary groups the image gives a user;
- with `broker = true` the broker's tools come first in PATH at every step: the PATH of the image's `ENV`, of the
  kind's `env` or the one a prepare step gives through `$PROGON_ENV` follows them, so the tests find what such a
  directory holds, and `docker` is looked up in the broker's tools first (a kind without `image_build` keeps the
  PATH its `env` or `$PROGON_ENV` sets as it is);
- nothing under `/work`: the project's sources come to `/work/repo` with every run. A `VOLUME` outside `/work`
  becomes a volume of the run, filled from the image; one under `/work` is the same directory of the run's work
  directory;
- the build context is the folder alone; ignored untracked files are not in it; keep secrets out of it: the folder
  goes to the VM whole;
- the last stage is built; every `ARG` needs its default;
- `USER`, `WORKDIR`, `ENTRYPOINT`, `CMD` and `HEALTHCHECK` do not apply to a run (an initialization done by an
  entrypoint goes into the kind's `prepare`); no setuid files or capabilities; no `RUN --network=host` nor
  `--security=insecure`; linux/amd64 only;
- the build has the network, a run only as its kind says (often none): install what the tests download into the image;
- pin what `RUN` downloads and a remote `ADD` (`ARG` with the version, `ADD --checksum`): an update then comes from a
  change of the folder;
- base images come from a registry the VMs can pull from, or `progon.local/<name>` for another folder's image.

A minimal folder, `.progon/images/ci/Dockerfile`:

```dockerfile
FROM python:3.12-bookworm
ARG RUFF_VERSION=0.6.9
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils && rm -rf /var/lib/apt/lists/*
RUN python3 -m pip install --no-cache-dir "ruff==${RUFF_VERSION}"
```

A Dockerfile from CI or a devcontainer moves as a folder of its own: copy it and the files it copies into
`.progon/images/<name>/`, make the stage the run needs the last one, give every `ARG` a default, and move what its
entrypoint initializes into `prepare`.

### Project files

`files` names what the project writes beside its reports and wants to read after the run: a log of its own, a
usage dump, a screenshot directory.

```toml
[kind.integration]
files = ["artifacts/test-results/*.log", "artifacts/screens/**/*.png"]
```

The run's results get every regular file that matches, at its path in the workdir, under
`results/<adapter>/files/` (`results/shell/files/artifacts/test-results/usage-product.log`). progon-server reads
them out of the run's tree when the results are fetched, as declared exports (server/docs/protocol.md), so they
come however the runner ended: its end, a cancel, the run's timeout, a broker refusal that fails the run, a kill.
It reads only below the run's tree (nothing of the runner's other directories), never through a link, never a
hard link or a `.netrc`, and at most 100 000 files and 256 MiB together with the files the adapter declares itself.

The summary, and `progon show <run>`, name the directory and the first files (`(as in the snapshot)`: the run
left the file as the snapshot had it, e.g. a log committed to the repository), what did not arrive whole (a
skipped link, a file that changed while it was read, a limit reached), and the patterns that matched nothing;
`report.json` has them in `meta.files` (client/docs/model.md). A green run keeps `results/<adapter>/files/` while its
other results are removed. When the run itself wrote `results/<adapter>/files/`, its files stay there (removed with the
results of a green run) and the declared ones go to `files/` of the run directory, kept as well (the summary says so). A server without declared exports
(progon-server before 0.8.0) gets no patterns, and the summary says the files were not exported.

### Broker refusals

The broker refuses what a run may not do on a shared VM (`--network host`, sysctls, privileged
options, unsupported endpoints) with an error code, an HTTP status and a reason. progon reads the
grant's diagnostics during the run (at most every 30 seconds) and once more after it releases the
grant; routine refusals (the Docker CLI's ping, a client that went away, the `not_found` before a pull
or a network create) are never counted. With `broker_refusal = "report"` (the default) refusals are
listed (`broker refused N request(s) ...`) and the run goes on to its own verdict. `progon show <run> --infra` also prints the
message of the latest refusal of each code, e.g. `image_build_failed 503, latest: POST /build: Image build
failed: <the build's error>` for a `docker build` through the broker that failed, followed by the refusal's details
in parentheses when the server keeps them (`budget_exceeded`: `(limit_cpu=2.0, limit_memory_bytes=..., requested_cpu=...,
requested_memory_bytes=..., used_cpu=..., used_memory_bytes=...)`); the stop's reason ends with them too, at most 300
characters: the message is shortened first, and the details are cut at their end only when they alone do not fit. Code under test that
retries a refused request then keeps the run going until `timeout_seconds`. With
`broker_refusal = "fail"` the first refusal stops the run, as `progon cancel` does (the grant is
released), and the verdict is an infrastructure failure, exit 2:
`infrastructure failure: stage=<stage> reason=broker refused unsafe_network 403: POST /containers/create:
Host networking is forbidden log=<stage log>`, the stage being the runner stage (`fixture`,
`preparation`, `test`, ...) the run was in when the broker refused; its log shows what the code did about it. A stop of
the test stage (this one, `progon cancel`, the run's `timeout_seconds`) still puts into the results what the adapter
would have copied there at its end: the reports the profile names (the shell adapter's `junit` files, the jvm
adapter's JUnit reports) that the tests wrote before the stop. The tests are stopped first (every process of the
runner, also a script `timeout` runs in a group of its own), then the reports are copied within the stop's time:
docker stop KILLs the runner 10 s after its TERM, and the runner's grace for the tests, this copy (at most 4 s) and the
removal of the fixtures all fit in it. The summary counts the reports' tests; `progon show <run> --failed` lists the
failed ones, a report the stop cut off while it was written as `(report) <path>`, and the shell adapter's script the
stop ended as `<script> (stopped)`, in every mode, with the end of its own output as the message. A report of the
snapshot the run could not remove (a directory it may not write) takes every report out of the run's results: the
collection fails naming it, rather than count it as the run's. The verdict stays what the stop makes it. A refusal that comes
after the last read during the run fails the run too, also one that would be green, red or timed out.
Set it in the kind's table when some kinds of the profile have no broker: `progon check` refuses it
(exit 64) on a kind without one.

### Fixtures

Fixtures are containers started next to the runner, inside the same request,
through the request's Docker broker. Each one is reachable from the runner by
its `name` as host name, on the request's own network.

| Key | Default | Meaning |
|---|---|---|
| `name` | required | host name and identifier (`[a-z0-9_.-]`) |
| `image` | required | must be cached, or set `pull = true` |
| `cpu`, `memory_mib` | required | its share of the budget |
| `env` | `{}` | container environment |
| `command` | `[]` | arguments after the image |
| `tmpfs` | `[]` | container paths mounted as tmpfs (e.g. a database data directory) |
| `pull` | false | `docker pull` the image first |
| `ready` | `[]` | readiness command run inside the container, retried (pause 1 s) until it succeeds |
| `ready_timeout_seconds` | 60 | elapsed time after which waiting gives up and fails the `fixture` stage. It bounds the whole wait: an attempt still running then is stopped (SIGTERM, SIGKILL 2 s later; `ready attempt stopped at the ready timeout` in `progon/fixture.log`), and so is the check that the fixture still runs; no attempt begins after it |
| `init` | `[]` | commands (each a list of arguments) run inside the container once it is ready |
| `aliases` | `[]` | more DNS names of the fixture in the network(s) it is on, e.g. `["api.example.com"]`: a stub of an external API answers under the real name |
| `network` | `"request"` | `"request"` (the request network, reachable from the runner), `"internal"` (only the `internal_network`: invisible to the runner, no egress), `"both"` (on the request network and connected to the internal one: the bridge between them). `internal` and `both` need `internal_network = true` |

After every failed readiness attempt (and once after start when there is no
`ready`), progon checks that the container is still running. One that has exited
fails the `fixture` stage at once: `fixture.log` gets the last 30 lines of its log,
and the summary line names its exit code.

A run with fixtures (or with `broker = true`) gets the request's Docker broker: the `docker` CLI (with the
compose plugin) is mounted into the runner whatever its image, talking only to
this request's containers. In `prepare` commands and in the tests, `PROGON_FIXTURE_<NAME>` holds a
fixture's container name (`<NAME>` is the fixture name upper-cased, with every
character other than a letter or digit replaced by `_`: `pg-main` → `PG_MAIN`),
so a file from the snapshot can be fed to it:
`docker exec -i "$PROGON_FIXTURE_PG" psql -U postgres < migrations/001.sql`.
Every runner gets from progon-server `PROGON_GRANT_ID` (the request's grant id; the broker sets the label
`progon.grant` on every container of the request itself and refuses labels in the `progon.` namespace, so a label
of your own goes elsewhere, e.g. `--label test.grant="$PROGON_GRANT_ID"`) and `PROGON_SHARED_GID`, the one group the broker
lets a container add. The runner always has that group (it is normally its primary group), so
`docker run --group-add "$PROGON_SHARED_GID" ...` (compose: `group_add: ["${PROGON_SHARED_GID}"]`) gives a sibling
container that runs as another user the runner's group, e.g. to share the checkout: files the runner makes
group-writable (`umask 002`, `chmod -R g+rwX`; `chgrp -R "$PROGON_SHARED_GID"` first for files that came with the
snapshot) are writable from it. Any other `--group-add` is refused (`unsafe_group`). The profile's `env` cannot set
these names.
The broker starts every container with `no-new-privileges`, so setuid binaries (`sudo`) do not work in it; a
container that needs them (a fixture that tests `sudo` itself) opts out with
`docker run --security-opt no-new-privileges=false ...` (compose: `security_opt: ["no-new-privileges=false"]`),
which also holds for `docker exec` into it. Besides it only `label=disable` is accepted; other options are refused
(`unsafe_hostconfig`). Capabilities: a container gets at most `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETGID` and
`SETUID` (5 of Docker's 14 default capabilities), less what its `--cap-drop` names (`--cap-drop ALL`: none of them),
plus `--cap-add SYS_PTRACE`, and for a root container `--cap-add SYS_CHROOT`; any other `--cap-add` is refused
(`unsafe_hostconfig`). The broker expresses the 5 by dropping the rest of Docker's default set, so a container that
adds nothing shows an empty `HostConfig.CapAdd`, as after a plain `docker run` (protocol §6).
`-v` / `--mount type=bind` take an existing path under `/work/repo` or `/work/results` with no symlink on the way
(`unsafe_mount` otherwise), and the broker socket; the daemon resolves the path again at each start of the
container and fails that start when a directory replaced by a symlink after `docker create` leads out of `repo/` or
`results/`. A bind's directory keeps its contents: the image's files at the target are not copied into it. With the
broker `/work/repo` and `/work/results` are mounts of their own: `ln` from one into the other fails (EXDEV,
"Invalid cross-device link"), and `mv` copies and removes instead of renaming, so it is not atomic; for an atomic
result write it inside `results/` under a temporary name and rename it there. A bind
below `/work/repo` or `/work/results` (not of the directory itself) needs Docker Engine 26.0 or newer on the VM
(`docker_engine_too_old` otherwise).
`PROGON_NETWORK` holds the request network, which the runner is on (fixtures and `broker = true` put it
there): a container started in `prepare` joins it to be reachable by name,
`docker run -d --name s3 --network "$PROGON_NETWORK" --network-alias s3 IMAGE`. Without fixtures it is looked
up at the start of the `preparation` stage. Fixtures are removed when the
runner exits, fails or is stopped (SIGTERM, as `docker stop` sends on a cancel or
timeout, or SIGINT: every other process of the runner's process group gets
SIGTERM, then SIGKILL after 3 s, so no tool of it works while its fixtures are
removed; a process that made a process group or session of its own ends with the
container; the stage is marked `stopped`), and progon-server removes everything of
the request when it releases it; a SIGKILL of the runner skips its own cleanup.

`docker build` through the broker uses the classic builder (no BuildKit features; for them see "BuildKit" below). It runs with the image's
`python3` when there is one, else with the Docker CLI and `DOCKER_BUILDKIT=0`. The broker's Docker CLI is the
VM's own, built for glibc: in an image without glibc (Alpine, e.g. `golang:*-alpine`) it runs only if the image
brings its own `docker` CLI (e.g. `docker:*-cli`), which is then used instead.

### BuildKit

With `buildkit = true` (and `broker = true` or a fixture), progon-server starts for the
request its own rootless BuildKit daemon, and `docker buildx ...` in the runner talks to it through a ready
builder (`BUILDX_BUILDER=progon`, created on first use from `PROGON_BUILDKIT_HOST`). The VM needs a BuildKit
image in its `server.toml` and subordinate ids for the runner user ([install.md](../../server/docs/install.md)), else the run is
refused with `buildkit_unavailable`. A kind that builds with a script, added to a profile:

```toml
[kind.image]
adapter = "shell"
image = "docker:27-cli"
broker = true
buildkit = true            # buildkit_cpu = 1, buildkit_memory_mib = 1024 by default
[kind.image.selection]
default = ["scripts/build-image.sh"]
```

```sh
# scripts/build-image.sh
docker buildx build --output type=oci,dest=/work/results/img.tar --provenance=mode=max --attest type=sbom .
```

`/work/results` comes back to `<home>/runs/<run>/results/`; a green run removes it unless it ran with `--keep`
(`progon <project> image --keep`), and the run cache removes it 2 days after the run by default (`run.keep_results_days`,
[configuration.md](configuration.md#run-cache)): copy the image out before.

- Works: exporters that write a file (`--output type=oci|docker|tar|local,dest=...`), `--provenance`,
  `--attest type=sbom` (the OCI archive holds a real image index with the attestation manifests), multi-stage
  builds, `RUN --mount=type=cache`. `--push` and registry caches are not restricted by progon (they use the
  runner's network and registry credentials).
- `--load` (and `type=docker` without `dest`): the image goes into the VM's Docker as the
  request's own, an OCI image index with its attestations (the attestations only when the VM's Docker uses the
  containerd image store, [install.md](../../server/docs/install.md#1-host-requirements)), so the run uses it like a
  `docker build` result:
  `docker buildx build --load --provenance=mode=max -t own:1 .`, then `docker run own:1`, `docker image inspect own:1`,
  `docker save own:1 -o /work/results/own.tar`. Only the request sees it under `own:1`; no tag of the VM changes
  (in the daemon it is `pg-<request>/load:...`), and progon-server removes its tags when the request is released
(a refusal by Docker is recorded as a diagnostic event, not an error). `docker load -i`
  works the same way for an OCI image layout archive (as `docker save` on the VMs and buildx write).
- Refused: `RUN --network=host` and `--security=insecure` (the daemon grants no insecure entitlement);
  `--resource` (the rootless daemon has no cgroup per RUN step and would not apply it: every step runs within
  `buildkit_cpu` / `buildkit_memory_mib`). Other builders (`docker buildx create --driver docker-container`, the
  `default` builder) are refused by the broker.
- Every RUN step runs inside the daemon's container: within `buildkit_cpu` / `buildkit_memory_mib`, on the
  request network (its egress, never the VM's host network). The daemon and its cache live until the request is
  released, then progon-server removes them. The runner cannot see or touch the daemon through the broker.
- `docker build` and `docker compose build` stay classic broker builds. `docker buildx` uses the VM's buildx,
  a static build that runs in Alpine images too; `BUILDX_BUILDER`, `BUILDX_CONFIG` and `PROGON_BUILDKIT_HOST`
  are set by progon-server, the profile's `env` cannot set them.
- Include trusted CA certificates in the runner image so `docker buildx` can verify TLS when contacting a
  registry or its authentication service. Minimal base images may need the `ca-certificates` package.

### Credentials for downloads

`netrc = true` in a kind sends a netrc file to the run: the file named by `run.netrc_file` (or
`PROGON_NETRC_FILE`) on the machine that runs progon. Keep that file outside every `[[source]]` tree: the
name `.netrc` is always left out of the snapshot, and the configured file is refused before any grant with a
configuration error (exit 64), whatever the kind's `netrc`, wherever a run would upload it: as a file of the
snapshot under any name (tracked, or untracked and not ignored by git or `exclude`; the file's identity is
compared, so a hard link counts, and each file is checked on the descriptor it is copied from), as a kept state
file, as the `--baseline-without` patch, as a changed file of `--since`, as the base side of a file `--since`
changed or deleted (a base version with the file's content; only for a tool that takes the patch, gomutants or
Stryker.NET, and not with a line range, whose patch is made from the checked snapshot), or in the history `git_history = true` sends (the configured path or its current content among the
objects the bundle's tip reaches, merge commits included). A configured file whose identity cannot be read is a
configuration error too. A kind
with `netrc = true` and no such file configured (or one that cannot be read, is empty, or is larger than
64 KiB) fails before any grant with a configuration error (exit 64). The file goes to progon-server with
its `secret` call before the runner starts; that copy is not logged or kept in the run directory, and the
runner sees it read-only as `$HOME/.netrc` (do not set `HOME` in `env`). The tools find it there:

- Go: `go` fetches private modules with `git` over https, which reads `$HOME/.netrc`. Unless `env` (or the
  image) sets `GOPRIVATE` or `GONOSUMDB`, a Go kind (`go`, `gomutants`) gets `GONOSUMDB` = the netrc's `machine`
  hosts: a private module missing from `go.sum` (e.g. one a test's nested `go build -mod=mod` needs) is
  otherwise checked against sum.golang.org, which cannot see it and fails with `could not read Username …
  terminal prompts disabled`. Set `GOPRIVATE` (e.g. `"github.com/acme/*"`) to also skip the public proxy for
  them; `GOFLAGS` is left alone;
- child processes (a test that runs `go build`, `git`, …) keep the netrc even with another `HOME` or `GOPATH`,
  as long as they inherit the environment: the runner exports `NETRC` (its absolute path, read by `go` and
  curl-style tools), a git credential helper that reads it through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/
  `GIT_CONFIG_VALUE_0` (not set when `GIT_CONFIG_COUNT` is already set), and Go's `GOMODCACHE` (absolute, so a
  child with another `GOPATH` reuses the downloaded modules). These put only paths and host names into the
  environment, never the credentials (only `netrc_env` exports a password, by name). A child started with a cleared environment (`cmd.Env = []string{...}`) must pass
  these variables on itself;
- pip: reads `$HOME/.netrc` for the index URLs (`--index-url`, `--extra-index-url`) by itself;
- npm does not read a netrc: when the image has `node` and there is no `$HOME/.npmrc`, progon writes one with
  each netrc `machine`'s login and password as that host's registry credentials (`//<host>/:username`,
  `:_password`). Point npm at the registry as usual (`.npmrc` of the project, or `--registry`).

```
machine github.com
  login x-access-token
  password <token>
```

## Command-line overrides

`--cpu`, `--memory-mib`, `--timeout`, `--test-timeout` change one run within
`[limits]`. `--keep`, `--background`, `--fresh` (see "Incremental state"), `--quota-wait S`,
`--profile FILE` and `--baseline-without PATCH` are run options; mutation kinds also take `--since REF`, `--full`,
`--baseline` (see "Mutation adapters"), `--split N|auto` and `--no-split` (below). Any other `--...` before `--` is refused, so an argument of
the tool that starts with `--` goes after `--` (`progon api unit -- --filter-class Ns.FooTests`). The rest is
narrowing, interpreted by the adapter and limited by its `selection.allow` where the adapter has one (shell and
mutation adapters take targets only).

`--baseline-without PATCH`: after the test stage the runner reverts PATCH on the snapshot (`git apply -R` from
the snapshot root when the image has git, else `patch -R -p1`, so the patch is relative to the snapshot root
and must revert cleanly) and runs the same selection again; the baseline holds when the run is green with
the patch, red without it, and some test that passed with the patch fails without it (`fail_to_pass`; a failed
subtest stands for its test): failures without the patch that no test of the main run answers for are named, and
the baseline does not hold (`BASELINE NOT CONFIRMED`, exit 1, otherwise); unittest tests read from the text
without the runner's records and named only by where their lines stand make it `CANNOT TELL`. Not with `--split`.
If a legacy gomutants diagnostic uses the remaining budget before the comparison starts, progon reports the
comparison as skipped and keeps the main baseline failure. A comparison that starts is subject to the run deadline.
If it reaches that deadline after a legacy gomutants diagnostic, progon reports the unfinished comparison and
keeps `FAILED` when the main baseline failure is confirmed.

### Running several profiles or kinds together

```sh
progon --group --quota-wait 120 \
  --part api unit ./internal/search/ -run TestFind \
  --part workers unit tests.test_jobs \
  --part app integration --keep
```

Each `--part PROJECT KIND` names one run. Its options and narrowing use the same syntax as
`progon PROJECT KIND`. Use `--` within the part for test-tool options. `--part` starts a new
part even after `--`. To pass a literal `--part` as a tool argument, write `'\--part'` after
`--`. For a literal backslash before it, add an extra backslash.

The parts enter the VM pool independently, each with its own grant and quota deadline. A
part's `--quota-wait S` overrides the option before the first part. With neither, a positive
`quota_wait_seconds` in that part's profile applies, with 900 seconds as the fallback. Pass
`--quota-wait 0` to fail immediately when quota is unavailable. Each part is one run even if a
mutation estimate would normally split it. Run `--split` as a separate command.

Local validation and preparation finish before the group launches. A failing run or expired
quota wait leaves the other parts going. By default the command waits for every part and prints
the overall verdict and one line per part with its profile, kind, run id, counters and failure
cause when available. In descending precedence, the verdicts are configuration error,
infrastructure failure, timeout, failed tests or other non-green result, and green.
A finished part with an unreadable report is a collection failure. The group still shows
the results of its other parts.

Put `--background` before the first `--part` to return the group id after launch. Use
`progon status <group>`, `progon wait <group>`, `progon show <group> --failed`, or
`progon cancel <group>`. Each part's id works with `progon show <run>` for its full report and
with the mutation views and `progon accept` for that run's own registry.

### Narrowing in prepare steps

Every stage of the runner (`prepare` steps, the tests, the baseline of `--baseline-without`) has
`PROGON_NARROWING`: the absolute path of a file that holds the run's narrowing arguments as the adapter took them,
one per line, in the order given, UTF-8; arguments before and after `--` are one list. Without narrowing the file
is empty (`[ -s "$PROGON_NARROWING" ]` tells), and the profile's `selection.default` is never written to it. The
arguments are the caller's words, not the adapter's rendering of them: .NET's `--filter X` and `X` arrive as
written and the profile's default filter does not appear; a shell glob is not expanded. The adapter has checked
them (an argument it refuses ends the run before it starts), and a narrowing argument with a line break, or
not valid UTF-8, is refused (exit 64) by `progon` and `progon check`. The file is `progon/narrowing.txt` of the run's
results: it comes back with them and stays in `<home>/runs/<run>/results/` of a run that is not green or ran with
`--keep` until the run cache removes them (`run.keep_results_days`, [configuration.md](configuration.md#run-cache)),
as does `progon/preparation.log` when a step prints it. Never pass a secret as narrowing. Mutation kinds have the same file (see "Mutation
adapters").

```sh
# scripts/prepare-it.sh, the prepare step of a Go `kind.integration` (`prepare = ["sh scripts/prepare-it.sh"]`):
# only the billing stand when every narrowing argument is a package under ./internal/billing/
scope=all
if [ -s "$PROGON_NARROWING" ] && ! grep -qv '^\./internal/billing/' "$PROGON_NARROWING"; then scope=billing; fi
sh scripts/integration-test.sh up "$scope"   # brings the stand up and appends its addresses to $PROGON_ENV
```

## Go adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `parallel` | go default | `go test -p` (use 1 for a shared database) |
| `flags` | `[]` | fixed extra `go test` flags, e.g. `["-race"]`; not `-json`, `-timeout`, `-p` |
| `mod_download` | true | run `go mod download` in preparation, before the profile's `prepare`, when there is a `go.mod` and no `vendor/`. For a module without a complete `go.sum`, set it to false and put `go mod tidy` in `prepare` |
| `goflags` | unset | `GOFLAGS` |
| `wrapper` | `[]` | a command that runs `go test` for progon, e.g. `["sh", "scripts/harness.sh"]`: progon runs `<wrapper> go test -json [-fullpath] -timeout ... <flags> <packages>` in `workdir`, once, with its usual narrowing and report (the places' metadata, `go list`, comes from the runner's own go, not through the wrapper). The wrapper prepares what the tests need (a compose deployment through the broker placed in the runner's network `$PROGON_NETWORK`, e.g. compose
`networks: { default: { name: "${PROGON_NETWORK}", external: true } }`, migrations) and ends with `exec "$@"` or runs `"$@"` and returns its exit code. Its stdout must be the `go test -json` stream and nothing else: its own messages go to stderr (kept as `results/go/stderr.txt` in the run directory when the run is not green or ran with `--keep`). `$PROGON_NETWORK` and the broker are available when the kind uses the broker |

`[kind.X.selection]`:

| Key | Default | Meaning |
|---|---|---|
| `default` | `["./..."]` | packages when the caller names none |
| `allow` | `["-run", "-skip", "-count", "-short", "packages"]` | narrowing the caller may pass; also known: `-tags`, `-race`, `-shuffle`, `-failfast`, `-cpu` |

A package that does not build is one `(build)` failure with the compiler or `go` command output (its first
40 lines), shown in the summary under the failure line and by `progon show <run> --failed`; this includes a
package whose dependency does not compile or whose module cannot be fetched (e.g. a private module without
credentials, see `netrc`).

The adapter sets `GOCACHE`, `GOPATH` and `GOMODCACHE` under `/work/.progon/go`
and `GOTOOLCHAIN=local` for every stage, `prepare` included, so preparation and
tests share one module cache.

## .NET adapter keys

`dotnet test` with the TRX logger (`--results-directory` under the report
directory) and the console logger at normal verbosity for live progress.
The per-test timeout is `--blame-hang --blame-hang-timeout <test_timeout_seconds>s
--blame-hang-dump-type none`: a test that runs longer stops the test host and is
reported as `timeout`; a test host that crashes reports the running test as
`crashed`. For package restore use `network = "grant"` and `nuget_cache = true`.

**Microsoft.Testing.Platform (MTP).** With the .NET 10 SDK, a `global.json`
`{"test": {"runner": "Microsoft.Testing.Platform"}}` switches `dotnet test`
into MTP mode, where the VSTest arguments above are refused (the test
application exits 5). progon reads the `global.json` dotnet finds (the first
one from `workdir` up to the snapshot root) and in MTP mode runs
`dotnet test --project|--solution <project> --results-directory <report dir>
--no-progress --no-ansi --output Detailed`, plus the test application's
options:

- TRX: xUnit v3 (a `xunit.v3` package in the project files) writes its own,
  `--report-xunit-trx`; any other framework gets `--report-trx`, which needs
  the package `Microsoft.Testing.Extensions.TrxReport` (MSTest includes it,
  NUnit does not). A refused option fails the run with what progon passed:
  MTP's exit code 5 does not name the option.
- per-test timeout: `--hangdump --hangdump-timeout <test_timeout_seconds>s
  --hangdump-type None` when a project file references
  `Microsoft.Testing.Extensions.HangDump` (2.1 or later for `None`); the
  extension stops the test host after that long without test activity and
  the tests it names as running are `timeout`. xUnit's own TRX is not written
  when the test host is stopped, so the tests that finished before the hang
  are missing from the report (live progress counted them); MTP's
  `--report-trx` streams results to disk from MTP 2.3 on. Without the
  package there is no per-test timeout: `timeout_seconds` bounds the run.
- `--ignore-exit-code 8`: a run that selects no test is reported as "no test
  executed", not as a broken command.

A refused option fails the run with its name when the test application names it (MTP 2.x:
`unknown option --x`), else with what progon passed.

**MTP applications on the .NET 8/9 SDK.** Without an MTP `global.json`, `dotnet test` drives
MTP test applications in its VSTest mode when a project sets `TestingPlatformDotnetTestSupport`
(TUnit's package sets it itself); it ignores the VSTest arguments and passes the
application's own after `--`. progon then runs (`runner = "mtp-bridge"`, chosen by itself
when the test projects of the run are MTP applications (TUnit, xUnit v3, `EnableMSTestRunner`,
`EnableNUnitRunner`, `IsTestingPlatformApplication`, `MSTest.Sdk` without `UseVSTest`) with the
property on (TUnit and `MSTest.Sdk` set it themselves). This is a heuristic: per project, from the files
read below in MSBuild's order, the last value winning, `false` too, a `Condition` not evaluated;
projects without tests (no `IsTestProject`, no test package) do not count; when the test projects
differ, the run takes `vstest` and its line says `runner chosen: vstest (set options.runner to
override)`) `dotnet test <project>
-p:TestingPlatformCaptureOutput=false -- --results-directory <report dir> --no-progress --no-ansi
--output Detailed` with the same TRX, hang dump, exit code and filter options as in MTP mode,
and `options.args` after them, so they too go to the test application. The .NET 10 SDK refuses
this mode for MTP 2.x applications (xUnit v3 4.x, TUnit, the MSTest and NUnit runners): the run
fails asking for the `global.json` above. Checked on the .NET 9 SDK; the .NET 8 SDK has the same
mode, untested here.

Packages and properties are read from the projects the run tests: the project file named by
`project`, the projects a solution (`.sln`, `.slnx`, `.slnf`) lists, or the one project or solution
file in the directory, as dotnet takes it (a listed project outside the snapshot is not read); with each, the nearest `Directory.Build.props`,
`Directory.Build.targets` and `Directory.Packages.props` from the project's own directory up to the
snapshot root and the files they import by a plain relative path. A directory with several or no
project and solution files: every project file, `.props` and `.targets` under it. xUnit v3 and MSTest/NUnit projects in one MTP run are
refused, as are TUnit and another framework: point `project` at one framework's projects. MTP mode (the `global.json`)
needs an image with the .NET 10 SDK or later; `mtp-bridge` needs a .NET 8/9 SDK. A VSTest project
under an MTP `global.json` fails with the projects named.

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `project` | none | project, solution or directory, relative to `workdir` |
| `configuration` | dotnet default | `--configuration` |
| `restore` | true | `dotnet restore` in preparation, then `--no-restore` |
| `runner` | `"auto"` | `"auto"`: MTP when the `global.json` says so, else `mtp-bridge` for MTP applications (above), else VSTest; `"vstest"`, `"mtp"` or `"mtp-bridge"` to force one |
| `args` | `[]` | extra `dotnet test` arguments (with `mtp-bridge`: the test application's); not `--logger`, `--results-directory`, `--filter`, `--blame-hang-timeout`, `--report-trx`, `--report-xunit-trx`, `--hangdump*`, `--ignore-exit-code` |

`[kind.X.selection]`:

| Key | Default | Meaning |
|---|---|---|
| `filter` | none | test filter always applied, e.g. `"Category!=Integration"` |
| `allow` | `["filter"]` | the caller may pass filter expressions; they are combined with the profile filter by `&` |

Narrowing: `progon <project> <kind> 'FullyQualifiedName~SessionTests'` (several
expressions are combined by `&`; `--filter EXPR` after `--` works too). The same
on MTP with MSTest or NUnit.

xUnit v3 on MTP does not take VSTest filter expressions (a `selection.filter`
or an expression is a usage error); narrow with xUnit's own options after `--`:

```sh
progon api unit -- --filter-class Api.Tests.SessionTests             # a class (several: OR)
progon api unit -- --filter-method Api.Tests.SessionTests.Expires     # a method
progon api unit -- --filter-class Api.Tests.SessionTests Api.Tests.TokenTests
progon api unit -- --filter-trait Category=Fast                       # also --filter-namespace, --filter-not-*
progon api unit -- --filter-query '/*/Api.Tests/SessionTests/*'       # query language, not with the others
```

Names are full (`Namespace.Class`, `Namespace.Class.Method`), `*` works at
either end. A fixed filter goes into `args`, e.g. `["--filter-not-trait",
"Category=Integration"]`; xUnit applies it together with the narrowing (a
`--filter-class` with that `--filter-not-trait` runs the class without the
excluded trait).

TUnit (a `TUnit` or `TUnit.Engine` package; MTP mode or `mtp-bridge`) narrows only with the
tree-node filter `/<assembly>/<namespace>/<class>/<test>`; a VSTest expression or
`selection.filter` is a usage error:

```sh
progon api unit -- --treenode-filter '/*/*/SessionTests/*'           # a class
progon api unit -- --treenode-filter '/*/*/SessionTests/Expires'     # a test
progon api unit -- --treenode-filter '/*/*/*/*[Category=Fast]'       # a property; also !=, (A)|(B), (A)&(B)
```

One tree-node filter per run: a fixed one goes into `args` (`["--treenode-filter",
"/*/*/*/*[Category!=Integration]"]`), and then a narrowing with another is refused. The `TUnit`
package brings the TRX extension; `TUnit.Engine` alone needs
`Microsoft.Testing.Extensions.TrxReport`. TUnit prints a test's own name without its class, so
live progress counts its tests under one suite `tests`; the summary takes the classes from the TRX.

Frameworks checked by real runs (`client/tests/samples/dotnet-*`): xUnit v2, xUnit v3, NUnit,
MSTest, Expecto (F#; its `a/b` names come as `a.b`, the suite is the test list) and Reqnroll on
xUnit v2 (a scenario is a test, its feature the suite; a missing step definition fails the
scenario) on VSTest; xUnit v3, MSTest, NUnit and TUnit in MTP mode; MSTest and TUnit with
`mtp-bridge` on the .NET 9 SDK.

## Python adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"unittest-files"` | `unittest-files`: each matching file runs on its own (`python3 <file> -v`, the file calls `unittest.main()`); `unittest-discover`: `python3 -m unittest discover` (narrowed: `python3 -m unittest -v <names>`; each test and subtest is named by its id from the runner's records (a subtest: its message in brackets and its parameters, its test the one it belongs to), whatever the text shows, in both unittest modes; without them the text is read, and a test that writes to stderr is still read, and a run where unittest's `Ran N` exceeds the tests read fails as `(unparsed tests)` instead of staying green); `pytest`: `python3 -m pytest -v` with a JUnit report (pytest's exit 5, no tests collected, is "no test executed" when its JUnit report says zero tests and pytest's summary line counts no test that ran (`4 deselected in 0.07s`, `4 deselected, 1 warning in ...`, `no tests ran in ...`, framed or, quiet, not) and nothing stopped it (`!!!`); a run a plugin stopped with 5, or one whose report holds tests, fails the `pytest` stage; any other exit without a failed test fails the run; the live progress also reads pytest-xdist's output, `-n` in `args` with pytest-xdist installed in the run). Both unittest modes run through progon's runner, the same run and output, which also records each outcome and each failure's exception as unittest holds them (client/docs/adapters.md) |
| `start` | `"."` | directory searched for test files (files and discover modes) |
| `pattern` | `"*_test.py"` (files), `"test*.py"` (discover) | file name pattern |
| `python` | `"python3"` | interpreter: for the unittest modes Python 2.7, or 3.6 and newer (progon's runner runs on them, checked on 2.7.18, 3.6.15 and the latest; an older one is not taken care of), on Python 2 usually `"python"`; for `pytest` the Python of the image's pytest, which progon adds no code to |
| `args` | `["-v"]` (files), `[]` otherwise | extra arguments of each test command |
| `timeout_plugin` | false | pytest only: pass `--timeout=<test_timeout_seconds>` (needs pytest-timeout) |

`test_timeout_seconds` bounds each file in `unittest-files` mode and the whole
invocation in `unittest-discover` mode, including a narrowed run (with `timeout`
from coreutils or busybox when the image has it). A file timeout names the
running test if available. A discovery timeout is a suite failure and gives
the last active test as context when its ID can be read from the text. A known
open test takes precedence over ordinary output that resembles an unfinished
result. See [the text fallback rules](adapters.md#the-python-adapter-unittests-outcomes-and-a-failures-message-progonadapterspythonpy)
for ambiguous headers. A file that fails
before running its tests (e.g. an import error) is a `(file)` failure with the
cause; a file that executed no test that was not skipped adds a skipped
`(file)` record, so it never counts as passed.

`[kind.X.selection]`: `default` (paths), `allow` (`"paths"`, `"-k"`; `-k` needs pytest). What a positional
target is depends on `mode`: pytest takes node ids (`tests/test_a.py::test_x`) and paths; `unittest-discover`
takes test names (`tests.test_a.TestA.test_x`); `unittest-files` takes files or directories. `"paths"` in `allow`
admits all of these.

With pytest's `--keep-duplicates`, the live counter may miss a repeated
execution's skip or setup error. The final result comes from JUnit and
includes those executions.

## Robot Framework adapter keys

`adapter = "robot"` runs `python3 -m robot` in `workdir` with `--console quiet`, progon's listener (one line per
finished test, so live progress counts tests per suite) and `--output` into the report directory (`--log NONE
--report NONE`); the results come from `output.xml` (Robot Framework 6.1 and 7). Robot Framework itself is the
project's: install it in `prepare` or the image.

`[kind.X.options]`: `python` (default `"python3"`), `args` (Robot options before the narrowing, e.g. `["--variable",
"ENV:ci"]`). `[kind.X.selection]`: `default` (test files or directories, default `["."]`), `allow` (default all of
`"paths"`, `"--test"`, `"--suite"`, `"--include"`, `"--exclude"`). Narrowing after `--`: `progon <project> <kind> --
--include smoke -t 'Login*' tests/login.robot` (`-t`, `-s`, `-i`, `-e` and `--test=X` work too).

A test's suite is its suite's full name (`Tests.Login`), its place the suite file and the test's line; a failure
lists the keywords that failed, outermost first. `SKIP` and `NOT RUN` count as skipped. A test's own `[Timeout]` is a
failure of that test. A failed suite teardown fails every test of its suite that passed (Robot's own result model
does so; `output.xml` keeps the status from before the teardown), also with `--nostatusrc`. `test_timeout_seconds`
bounds the whole run: at the deadline a watchdog marks the run timed out and sends TERM to Robot and every process
below it (a library's child that holds the output open is stopped too), and KILL to what is left 5 s later. The
timeout is that mark, never the exit code (Robot exits with its number of failed tests, 124 among them). Robot stops
at the first SIGTERM and still writes `output.xml`, and the test it was running is reported as `timeout`; without
`output.xml` (killed, or stuck in native code) or without such a test the run gets a `(robot)` timeout. A selection
that matches no test (exit 252, `contains no tests` or, for tasks, `contains no tasks`) is "no test executed"; 252
for invalid options or data fails the run with Robot's message. Narrowing values reach Robot as literal arguments.

## Rust adapter keys

`adapter = "rust"` runs cargo-nextest (`runner = "nextest"`, the default) or `cargo test` (`runner = "cargo-test"`) in
`workdir`, over the whole workspace unless narrowed to packages (`--workspace`, not cargo's own `default-members`).
The toolchain is the image's (`rust:latest`; an image pulled earlier can lag the latest stable:
`image_setup = ["rustup update stable --no-self-update && rustup default stable"]` builds it with the latest);
`CARGO_HOME` and `CARGO_TARGET_DIR` are in the grant's working directory (`/work/.progon/cargo`,
`/work/.progon/target`), so a run builds from scratch and no grant sees another's. `CARGO_TERM_QUIET=false`: a cargo
configuration's `term.quiet` would print a dot per test. Downloading crates needs `network = "grant"`.

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `runner` | `"nextest"` | `nextest` or `cargo-test` |
| `install` | nextest: the latest cargo-nextest binary when `cargo nextest` is not there or older than 0.9.131; cargo-test: `""` | shell run in preparation (`""` for none); with `PATH` holding `$CARGO_HOME/bin` |
| `doctests` | `true` | nextest: run `cargo test --doc` after nextest; cargo-test: `false` adds `--tests` (no doctests) |
| `args` | `[]` | cargo arguments for every step (`["--all-features"]`, `["--manifest-path", "rust/Cargo.toml"]`, `["--cargo-profile", "ci"]`: cargo's own commands get `--profile ci`, nextest's `--cargo-profile ci`); a target selection (`--lib`, `--tests`, ...) leaves the doctests out, as cargo does; progon's own flags (`--profile`/`-P`, `--tool-config-file`, `--color`, `--message-format`, `--no-tests`, `--status-level`, `--no-fail-fast`, `--doc`, `--format`, `-q`, `--`, ...), the narrowing (`-p`, `-E`, `--run-ignored`) and nextest's own flags are refused |
| `nextest_args` | `[]` | `cargo nextest run` options, each in its own form (`["--retries", "2"]`, `["--config-file", "ci/nextest.toml"]`, `-j`, `-j4`, `--test-threads`, `--partition`, `--platform-filter`, `--ignore-default-filter`, `--flaky-result`, `--no-capture`, `--failure-output`, `--success-output`, `--build-jobs`, ...); nextest only; anything else is refused: cargo's flags (`--manifest-path`, `--features`, a target selection: they go in `args`), another form of a filter (`--filter-expr`, `-Eexpr`, a test name: the narrowing is the selection's), `--stress-count`/`--stress-duration` (a stress run is not one run's report), `--max-fail` (progon runs with `--no-fail-fast`); with `--partition`, the first partition runs the doctests, the others none |

`[kind.X.selection]`: `default` (narrowing arguments, default none: the whole workspace), `allow` (default all of
`"filters"`, `"-p"`, `"-E"`, `"--run-ignored"`). Narrowing: `progon <project> <kind> -p words -E 'test(short) &
package(words)' adds` and, after `--`, `-- --run-ignored only|all` (`ignored-only` is `only`). Positional arguments
are test name filters (substrings; cargo test takes one), `-p`/`--package` package specs (`words`, `words@0.1.0`),
`-E`/`--filterset` a nextest filterset (nextest only).

Every run builds first: `cargo test --no-run --message-format json` with the same cargo arguments and packages. Its
JSON names each test binary's package and target (the suites) and each compiler error's package: a build that fails
is a `(build)` failure per package with its own first error and place, nothing else runs; one that fails without a
package's error (a dependency it cannot get) fails the `build` stage.

nextest: progon runs `cargo nextest run --profile progon --tool-config-file progon:<file>`; its own file sets only
`[profile.progon.junit]`: the report in progon's scratch directory, `flaky-fail-status = "failure"`. The project's
`.config/nextest.toml` (at the workspace's root, or the `--config-file` of `nextest_args`) is not changed and wins
over progon's file; the `progon` profile inherits the project's `[profile.default]` (its retries, timeouts,
overrides). A project whose configuration defines `[profile.progon]` itself is refused (exit 64). cargo-nextest
0.9.131 or newer is needed; an older one, or none (`install = ""`), fails the `nextest` stage. The report has a suite
per test binary as nextest names it (`calc`, `words::api`, `words::bin/words`); a retried test that passed is flaky
with its attempts, one that failed every try failed with its attempts, one that passed a retry but is failed by
`flaky-result = "fail"` failed, flaky, with its attempts. nextest's summary line is checked against the report: no summary line, fewer tests or
failures in the report (a per-test `junit` override of the project), or exit 100 without a failed test fail the
collection: a run whose steps are not all shown to have reported is never green. The ignored tests of a run
come from `cargo nextest list --run-ignored only` with the run's selection: an ignored test the narrowing leaves out is
not the run's; their message is `ignored` (nextest gives no `#[ignore = "..."]` reason). Doctests (nextest does not run
them) come from `cargo test --doc` with the same cargo arguments, packages, name filter and `--run-ignored`, in suites
`<crate> (doctests)`; a filterset that only names packages (`package(calc) | package(words)`, `+` and `or` too, in
parentheses or not; `all()`) takes those packages' doctests (with `-p`, the packages both select; without what
`--exclude` of `args` leaves out), any other leaves them out (said in the verdict line: `(no doctests: a filterset)`);
the doctests do not follow nextest's `default-filter` (said too); an `--exclude` that is a glob or a package ID with
named packages leaves the doctests out (said); a package without a library has none. Each step is
judged by its own exit and log: 4 (no test selected) is "no test executed"; any other exit than 0 and 100 a failed
`nextest` stage with nextest's error and its log (94: a filterset nextest cannot parse; 96: a `.config/nextest.toml`
nextest cannot read); the doctests' 101 is their failed doctests only when cargo says nothing else (a `Caused by:`, an
error), any other exit, exit 0 without a test result, or no exit of a planned step a failed `doctests` stage, the
failed doctests kept. Every step's report must be whole: the build's JSON is cargo's messages only, one a line, and ends with
`build-finished`; `cargo metadata` reported the workspace; nextest's summary line is there (for exit 4 too), counts the whole run (`5/21 tests run`: it
stopped early) and matches the report; the list of the ignored tests reported, the same as the run showed it; every crate's
doctests and (cargo test) every test binary the build made has its block, each block ends with its `test result:` and
holds the tests it counts. Anything less fails the collection: a binary with `harness = false` whose output is not
libtest's does too.

cargo test: libtest's human output is read (its JSON, `--format json`, needs `-Z unstable-options`, a nightly
toolchain): `test NAME ... ok|FAILED|ignored, <reason>`, a failure's `---- NAME stdout ----` section; the tests read are
checked against libtest's `test result:` counts (fewer fail the collection). The suite is the test binary as nextest
names it, from `cargo metadata` (its package and target: `calc`, `words::bin/words`, `words::api`), the doctests'
`<crate> (doctests)`; a binary is known by its file (`api-0123abcd`), also when cargo prints its path relative to
its directory (`--target-dir target`). There are no retries.

Places: a failure's place is its panic (`thread '...' panicked at crates/calc/src/lib.rs:37:9:`: a helper's line,
not the call, when the helper panics; the block given where a test macro is used), a path from the workspace root made
one from the repository root (an absolute path outside the repository, a dependency's, is no place); its message is the
panic's text (`assertion \`left == right\` failed` with `left:`/`right:`). A `#[should_panic]` test that returned is
placed where libtest says (`note: test did not panic as expected at ...`; Rust 1.80 gives no place). A test that
returns `Err` has no panic: its message is `Error: ...` and it has no place; nor has one nextest stopped
(`test timeout`). A failed doctest's place is its file and the line of its fence (from its name, `src/lib.rs - half
(line 16)`): the panic points into the doctest's own text. A build that fails is a failed test `(build)` per package
that did not compile, with its own first compiler error (`error[E0308]: ...`, its package from cargo's JSON) and its
primary span's place.

Live progress counts tests per binary as nextest or libtest prints them (every end nextest 0.9.152 prints: `PASS`,
`LEAK`, `TIMEOUT-PASS` pass; `FAIL`, `FAIL + LEAK`, `XFAIL`, `LEAK-FAIL`, `TIMEOUT`, a signal's `SIGSEGV` fail; `TRY n`
with the short form is a try), with the total they announce (`Starting 15 tests`, libtest's `running N tests`) and the
ignored tests the run skips; a retried test counts by its last try (one failed by `flaky-result = "fail"` counts as
passed until the report).

## PHP adapter keys

`adapter = "php"` runs PHPUnit (`runner = "phpunit"`, the default) or Pest (`runner = "pest"`) from the project's
`vendor/bin`, in `workdir`, with the project's configuration as the tool finds it. Preparation installs the
dependencies (`composer install`; Composer's installer, checked against the SHA-384 Composer publishes, when the image
has no `composer`),
with `COMPOSER_HOME` and `COMPOSER_CACHE_DIR` in the grant's working directory (`/work/.progon/composer`), so no grant
sees another's. The PHP is the image's (`php:latest`): it lacks `ext-mbstring`, which PHPUnit needs, so build it in:
`image_setup = ["apt-get update && apt-get install -y --no-install-recommends unzip git libonig-dev &&
docker-php-ext-install mbstring"]`. Downloading packages needs `network = "grant"`.

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `runner` | `"phpunit"` | `phpunit` or `pest` (`vendor/bin/<runner>`; none there fails the `php` stage) |
| `args` | `[]` | runner arguments for every run (`["--configuration", "ci.xml"]`, `["--fail-on-risky"]`); `--log-junit`, `--log-events-text`, `--log-events-verbose-text`, `--teamcity`, `--colors`, `--no-output`, `--list-*` are progon's |
| `install` | `composer install --no-interaction --no-progress` (with Composer's installer if the image has no `composer`, as Composer documents it: an HTTP error, or an installer whose SHA-384 is not the one `installer.sig` publishes, fails the preparation; the installer checks the PHAR it fetches) | shell run in preparation (`""` for none); with `PATH` holding `$COMPOSER_HOME/bin` |

`[kind.X.selection]`: `default` (narrowing arguments, default none), `allow` (default all of `"--filter"`, `"--group"`,
`"--exclude-group"`, `"--testsuite"`, `"paths"`). Narrowing: `progon <project> <kind> tests/Unit -- --filter
'testHalves@five' --group slow`; paths are test files or directories relative to `workdir`; a flag needs a value that
is not empty, one that starts with `-` as `--filter=-value`.

Results come from the JUnit report (`--log-junit`): a suite per test class (`Sample.Tests.Unit.CalcTest`; Pest's
`Tests.Unit.CalcTest`), a data set a test of its own (`testHalves with data set "five"`, `with data set #1`; Pest's
`it halves with data set "dataset "five""`, `(2, 5)`), `rawStatus` `failure` (an assertion) or `error` (an exception).
PHPUnit's event log, with telemetry (`--log-events-text --with-telemetry`, or `--log-events-verbose-text` for a PHPUnit
without it: each event's lines told apart from the next's, whatever its message holds) adds what the report leaves out: the reason of a skipped test, an incomplete
test (status `other`, `rawStatus` `incomplete`: not green, client/docs/model.md), Pest's todo (skipped, `todo`; Pest's
test names matched as Pest names its methods; a PHPUnit class Pest runs is named by its TestDox, `testPasses` as
`Passes`, matched in the order its tests ended, with no file: Pest's report gives none), each test's issues (`extra.issues`: risky, deprecation with its
`trigger` self/direct/indirect/unknown, warning, notice, PHPUnit's own deprecation, notice and warning, with where
they were triggered and an `ignored` mark: suppressed, by the test, by a filter, by the baseline), a class whose
`setUpBeforeClass()`/`tearDownAfterClass()` errored or failed (a failed test `(setUpBeforeClass)`, `rawStatus` `error`
or `failure`, its message; its place from PHPUnit's TeamCity message for setUpBeforeClass, which neither
tearDownAfterClass nor Pest gets: none) or skipped it (a skipped test `(skipped class)` with the reason), and the run's
own issues that fail nothing (a stage `phpunit-issues` that did not fail, naming each, `events.txt` its log holding them
whole).

Every report must be whole: the tool's exit recorded (`php-exit.txt`); the event log ending with `PHPUnit Finished
(Shell Exit Code: N)`, N that exit; the JUnit report holding every test the log saw end. Else the collection fails,
unless PHP stopped (a fatal error, a file that does not parse: what ran is what the console shows). A run a `stopOn*`
setting ended early with no failed test fails the `php` stage.

The tool's exit is judged from these: a failed test explains it; a selection of none (exit 1, an empty report) is no
test executed. An issue fails its test only when it is all a failed run (exit 1) has, nothing else failed: the
settings PHPUnit 13.4.8 fails on are computed as PHPUnit does (Merger, ShellExitCodeCalculator) from the
configuration the run read (`--configuration`/`-c` a file or a directory, `-cci.xml` too, else phpunit.xml,
phpunit.dist.xml, phpunit.xml.dist in workdir; none with `--no-configuration`; read when the tool starts, after the
preparation, into `phpunit-config.txt`: its root's `failOn*`/`stopOn*` and its `<source>` attributes, never the whole
file) and the args: each setting is `--fail-on-X` when given, else the XML's `failOnX` (false; `failOnPhpunitWarning` true);
`true` in any case is true, anything else false; `failOnAllIssues` turns all on; `--do-not-fail-on-X` turns its own
off, last; a deprecation by its trigger; an issue ignored by the test, a filter or the baseline never fails, a
suppressed one (`@`) only when `<source>`'s `ignoreSuppressionOf...` of its kind is true. Its message is `risky: ...`, its `rawStatus` the category; a run-level issue the settings
fail on is a failed test `(phpunit)` with the whole message. Beside a failed test (exit 1 or 2), which issues PHPUnit
counted is not known: they stay listed and fail no test. An exit nothing explains fails the `php` stage. Not followed:
`<source>`'s `restrictNotices`, `restrictWarnings`, `ignoreSelfDeprecations`, `ignoreDirectDeprecations`,
`ignoreIndirectDeprecations` (which issues PHPUnit counts by where they come from): when one is set an issue of its
category explains no exit, and the `php` stage names it. `<source>`'s `<deprecationTrigger>` (the functions and methods
that trigger deprecations) is not read at all: the trigger is the one PHPUnit's event gives. A configuration that could
not be read explains no exit either.

Places: a failure's place is the first `path:line` of its trace in the tests' own tree (the top directory of the test's
file: an assertion in a trait or a helper of the tests is placed there, an exception thrown in `src/` where the test or
its `setUp()` called it), else the first one in the snapshot, never `vendor/`; a path from the repository root (Pest's
`at path:line` too). Every test with an outcome is one case of the report: one PHPUnit settles before it runs (skipped
for a failed dependency, skipped or incomplete in `setUp()`) and one whose `setUp()` fails too. The message is the first line after the test's name (Pest writes them together). A selection
that matches nothing (PHPUnit's "No tests executed!", Pest's empty run: exit 1 with an empty `<testsuites/>`, or 0) is
"no test executed". A test file that does not parse stops PHPUnit before any test (exit 255): a failed test `(load)`
at the error's `Location`; Pest's bootstrap (tests/Pest.php) that does not parse: `(load)` at Collision's `at
path:line`. A PHP fatal error stops PHP without a whole report: the console's TeamCity messages give the tests that ended (beside
those a report PHP wrote names), and the test PHP stopped in fails with the error at its own frame (else, in a bootstrap, a failed test `(fatal)` where
the error is).

Live progress counts the TeamCity messages (`--teamcity`), with the total the tool announces (`testCount`: `tests:
<done>/<total> done`): a test by its first outcome, a risky test (PHPUnit's
`testFailed` without details, Pest's `testIgnored` with the risky message) as passed, a PHPUnit incomplete test or
skipped class as skipped, a Pest todo or incomplete test as passed, a Pest risky test of another kind (output, global
state: its `testIgnored` carries that reason) as skipped (the report says what they are); a suite is named with PHP's
`\` live, with dots in the report, a data set's tests in the suite of their test; a name keeps TeamCity's escapes live
(`|'`). The total counts every test of the run; a class whose setUpBeforeClass() errored or skipped it gets one TeamCity
outcome for the class: done then stays below the total, and the report has the class's record.

## JS/TS adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `runner` | `"vitest"` | `vitest` (verbose + JUnit reporters), `jest` (`--verbose --json`), `node` (`node --test`: progon's reporter, its records into the results, the report's tests; its lines on the console, the live progress) or `playwright` (`playwright test`: the `list` reporter for people, the JSON report, progon's reporter for the live progress) |
| `install` | `"npm ci --no-audit --no-fund"` | dependency installation in preparation; `""` skips it (a Node test runner project without dependencies). The npm cache lives under `/work/.progon/npm`; installing needs `network = "grant"` |
| `args` | `[]` | extra runner arguments (`["--import", "tsx"]` for a TypeScript loader under `node`) |

`[kind.X.selection]`: `default` (file filters), `allow` (`"files"`, `"-t"` — a test name pattern in the runner's own
flag —, `"--project"`).
Narrowing, in each runner's own terms: vitest and jest `progon <project> <kind> -- src/lib/ -t 'renders'` (one
pattern); node `-- test/a.test.js --test-name-pattern 'adds'` (repeatable: a test runs when it matches any); playwright
`-- tests/a.spec.ts:12 --grep 'title' --project chromium` (files or `file:line`, one `--grep`, `--project` repeatable;
progon writes the files before the projects). Another runner's flag is refused, and so is a flag where a value is due
(`--grep=-x` for a value that starts with a dash). A selection that matches no
test is "no test executed" (playwright runs with `--pass-with-no-tests`, so that is no failure of the run).

The runner's own per-test timeout applies (vitest, jest and Playwright have one in their
configuration); `timeout_seconds` bounds the whole run. vitest's verbose output
does not list skipped tests, so live progress counts them only at the end.
All four runners publish complete live snapshots after each of the first four test outcomes, then after each
batch of 32 outcomes, on a one-second timer between console lines, and at the end of the stream. The console is
forwarded line by line. The filter retries a failed publication on the next update.

**Node test runner** (`runner = "node"`): `node --enable-source-maps --test` with progon's reporter, which records
each test as Node completes it into the run's results (the report is made of these records) and prints one line per
finished test (the live progress). Each file runs in a process of its own (Node's default; `--test-isolation` other
than `process` in `args` is refused): a test is told by its file's process and its id there, whatever its name (a
test named like its file is a test). The suite of a test is the file it runs in, from the repository root (also with
a `workdir`), its name its describes and parent tests and its own (`outer > inner > test`); a describe or a test with
subtests is no test, its subtests are (an empty describe is nothing), unless it failed by itself: a hook of it that
threw, or its own body, is one failure named for it. A file's own top-level `after` hook that threw is `(file)`. A
failure's place is the frame of the file that defines the test in its error's stack (a helper that registers a
subtest: the helper's line), else of the file it runs in, else the first frame inside the snapshot; a frame's `file:`
URL is decoded (a path with a space or parentheses), a path the message mentions is no frame. Its message is the
assertion's (Node's "failed running beforeEach hook" with the hook's error after it). A todo test counts as passed
whatever its body did (its reason is the message), so a selection of todo tests alone is green; a skip keeps its
reason. A file that does not load is `(file)` in that file's suite, at the line its error names (none for a module it
imports that is not there), next to the other files' results; a file none of whose tests ran (nothing matched the
selection) is no test. The run answers for its tests only when the records say Node ended the run, each file whose
process passed said what it ran (a file that calls `process.exit()` before its tests does not), and as many tests and
describes were recorded as each file's process ran: otherwise the run fails (a failed `test` stage). A
`--test-name-pattern` reaches Node as one argument (`--test-name-pattern=-x`). TypeScript: Node's own type stripping
(`.ts` files), or the project's loader in `args` (`--import tsx`): with source maps the places are the TypeScript
file's lines. Node has no retry within one run. The records answer for the run only when they are whole: the
reporter's end of the run says how many records of each kind it wrote and Node's own count of the run (its tests,
and the entries of files that ran none) matches them; an unreadable or doubled record, a Node whose test events carry
no `entryFile` (checked with 26.13.1), or any other gap fails the run. The live progress of Node is in the order
tests finish. The live progress reads only the lines of the run's runner (Node's and Playwright's from progon's
reporters); in a Vitest or Jest run, output of the tests that looks like their own lines (a `PASS` line and a `✓`)
is counted live too, never in the report.

**Playwright Test** (`runner = "playwright"`): the image is the Playwright image of the project's `@playwright/test`
version, `mcr.microsoft.com/playwright:v<version>-noble` (its browsers and their system libraries are in it; a
different version's browsers do not start: the tests that need one fail and the run fails with "the browser did not
start", told by Playwright's own launch error on an attempt's first line, from Playwright itself (no location, no
frame of the project: a test that throws the same words fails as itself), whatever the test's outcome; the image's
`latest` tag is not the newest version's image, so name the version); `network = "grant"` for `npm ci`, `memory_mib` 3072 or more. One test per spec and project: its suite is its
file with the project in brackets (`tests/app.spec.ts [chromium]`), its name its describe titles and its own. A test
that passed on a retry is a pass, `flaky`, with its attempts; one that failed on every attempt is one failure with its
attempts (a timeout, `timedOut`, too); its place is the failed assertion's (or the hook's) location. A test marked to
fail (`test.fail()`) is a pass when it fails (`expected-failed`) and a failure when it passes (`unexpected-pass`). A skip keeps its reason, `fixme` is skipped with
the reason `fixme`. The config's `webServer` starts inside the run container; when it does not start, no test runs and
the run fails. The files and `file:line` of the narrowing come before the profile's `args` and every `--project`. The live progress comes from a reporter of progon's: each attempt, pass or fail against what the test expects, by test id (each `repeatEach` copy is a test). If the updated failure list cannot be published, live readers keep seeing the previous complete list until the next successful publication. The filter retries on the next test event or at the end of the reporter stream. A test that failed and was skipped on its retry (`test.skip` on `testInfo.retry`), which Playwright counts flaky, is a failure: no attempt of it passed. A browser that did not start is told also from a fixture of the project's that launches one, by Playwright's own diagnosis (`Executable doesn't exist`, missing dependencies). `--grep` reaches Playwright as one argument (`--grep=-x`). The traces of a test marked to fail that passed are not copied (its attempts passed). The sample's `@playwright/test` and image are a pair kept to the newest release by hand. The attachments of failed attempts (traces, screenshots), wherever the config's `outputDir` puts them,
are copied into the run's results and named by `progon show <run> --failed` (`attachments:`, local paths; a group's
part's under that part's run), never in the summary; a flaky test's failed attempt's are in the results too, and
`progon show <run> <test>` names them.

## JVM adapter keys

Gradle or Maven (Surefire and Failsafe) running tests on the JUnit Platform: JUnit 5/6, Kotest, Spock 2. The results
are every JUnit XML file (`TEST-*.xml`) the run wrote, wherever the build puts it (`build/test-results/**`,
`target/surefire-reports`, `target/failsafe-reports`, a configured directory), at any depth; the JDK is the image's.

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `build` | found from `workdir` | `"gradle"` (a `settings.gradle(.kts)` or `build.gradle(.kts)`) or `"maven"` (a `pom.xml`), in the snapshot's files (with each source's `dest` and `exclude`); a directory with both or neither needs it set |
| `wrapper` | `"auto"` | `"auto"`: the project's `./gradlew` / `./mvnw` when it has one (run through `sh`: an executable bit lost in a checkout does not matter), else the image's `gradle` / `mvn`; `true` the wrapper (missing, the run fails), `false` the image's tool. The console's first line names the one the run used (`progon: build tool ./gradlew`) |
| `tasks` | `["test"]` | Gradle tasks (`["test", "integrationTest"]`); narrowing task paths replace them |
| `goals` | `["test"]` | Maven goals or phases (`["verify"]` runs Failsafe too; its reports are read with Surefire's) |
| `args` | `[]` | extra arguments of the build tool; Maven's `-q`/`--quiet` and `-l`/`--log-file` are refused for a Maven build (in `goals` and `.mvn/maven.config` too, a `#` comment line there aside): they hide the console progon checks the reports against; Gradle's `--quiet` keeps it and is taken |

`[kind.X.selection]`: `allow` (`"tests"`, `"modules"`; both by default).
Narrowing in the build's own terms; an empty pattern or module list is refused (it would select everything):
- Gradle: task paths and `--tests PATTERN` (a bare pattern is `--tests`; `Class#method` is taken as `Class.method`).
  Patterns narrow the task paths written right before them: `-- :core:test :twin:test --tests 'pkg.Calc*'` narrows
  both, `-- :core:test --tests A :twin:test --tests B` each its own; patterns before the first task path narrow every
  task of the run (the profile's `tasks` when no path is given). progon writes each task's patterns after it, as Gradle
  applies an option to the task before it.
  Kotest registers its tests while a spec runs, after Gradle's filter: `--tests` selects a spec class, not one of its
  tests (`--tests 'pkg.CalcSpec.add fails'` matches nothing: "no test executed").
- Maven: `-Dtest=PATTERNS` (a bare pattern joins it) selects Surefire's tests and no integration test (Failsafe is
  skipped, `-DskipITs`); `-Dit.test=PATTERNS` selects Failsafe's and no unit test (Surefire gets `-Dtest=!*`); both
  select both. `-pl MODULES`, with `-am` only next to it.

A selection that matches no test is "no test executed", never green.

How it runs:
- Gradle: `--no-daemon --console=plain --continue --init-script <progon's>`: every module's tests run although one
  fails; the init script, written outside the project, changes no file of it. Every test task writes its JUnit report,
  every execution of a test a case of its own (progon sets no `reports.junitXml.mergeReruns`). Each finished execution
  prints one line with its task, its test executor (a test-retry retry runs in a new one) and Gradle's own name of the
  test (a method, or a method and its index: one per test in an executor, where two dynamic tests may share a display
  name); each test task that runs writes its path, its project's directory and whether it has `--tests` patterns into
  the run's results (a `TestListener` and an action class: no closure, as the configuration cache wants; Gradle 6.8 or
  later). A task with patterns (the ones Gradle bound to it, abbreviated paths resolved) may match no test
  (`filter.failOnNoMatchingTests = false`, set when the task starts, after the project's own setting); every other task
  keeps the project's policy, and a filter of the project's own that matches nothing fails its run as the project
  wants. The project's own test configuration (filters, system properties, retry plugins) stays as it is.
  `GRADLE_USER_HOME` is in the run's scratch directory.
- On a grant network with IPv6 egress (a server with `run_network_ipv6`, server install.md §3)
  `-Djava.net.preferIPv6Addresses=true` goes after the profile's own value of `MAVEN_OPTS` for every mvn of the run
  (Maven; also after a value a prepare step gives through `$PROGON_ENV`), or of `JAVA_TOOL_OPTIONS` for progon's own Gradle command only (Gradle downloads in the daemon it forks,
  which `GRADLE_OPTS` does not reach; each JVM of that build then prints `Picked up JAVA_TOOL_OPTIONS` on stderr; a
  prepare step's gradle downloads over IPv4), so the JVM that downloads uses IPv6 (a JVM takes IPv4 first otherwise);
  elsewhere they stay as the profile sets them.
- Maven: `-B -fae -Dmaven.test.failure.ignore=true`, with the local repository (`-Dmaven.repo.local`, and `MAVEN_ARGS`
  for every other mvn of the run, a prepare step's) and `MAVEN_USER_HOME` in the run's scratch directory: a failed test
  stops neither the build's later phases (Failsafe) nor the other modules; the verdict comes from the reports.
  `-Dsurefire.failIfNoSpecifiedTests=false` (Failsafe's alike) only with progon's narrowing of that plugin: a selection
  of the project's own keeps its policy. What Maven then only logs is read from the console and fails the run: a fork's
  timeout, more flaky tests than the project's `failOnFlakeCount`.
- Gradle: the executions of one test in different executors are its attempts; a test that passed on a retry is a pass,
  `flaky`, with its attempts; one that failed and was not passed after (failed again, or skipped on its retry) is
  one failure with its attempts (test-retry reruns a
  whole parameterized method or factory: each of its tests has its attempts). A report the project merged itself
  (its own `reports.junitXml.mergeReruns`) is read as it is when each merged case is the attempts of one test; Gradle
  merges by display name, so cases of two tests of one name are a failed stage (the run is no verdict of them), and
  so are merged cases whose attempts progon cannot match to the listener's executions one by one (retries of several
  tests interleaved; a failure whose last attempt was skipped, which Gradle merges into a skip): the run is not
  green, though the test's own failure is not shown. Maven: Surefire's and
  Failsafe's own retries (`flakyFailure`, `rerunFailure`); every other case is a result of its own, a Spock data-driven
  feature that Surefire writes as a passed case on each run of it (its first run, the rerun of a failed iteration)
  among them.
- The reports must answer for what ran: a test the Gradle listener saw with no case of its own in the reports (a report
  disabled or written outside the project; a skipped case the listener saw nothing of, a container Gradle skipped as a
  whole such as a skipped JUnit Pioneer `@CartesianTest`, is a skipped test and answers for no execution), a class Surefire or Failsafe summed up with no report, fewer cases or
  failures in the reports than the plugins' totals (a report disabled, or overwritten by another execution), a Maven
  class with no report in its own module (the module's directory from the poms' artifactIds; a report outside every
  module's `target/` may be any module's) or a module whose reports hold fewer cases than its executions ran, and a
  narrowed Gradle run whose narrowed tasks ran no test while a task the build ran for them did: each is a failed stage,
  so such a run is never green. A Gradle report's task is the one whose JUnit XML directory
  (`reports.junitXml.outputLocation`, which the task reports when it starts) holds it; a directory several tasks share
  is no one task's: its reports' failures keep their stack's place (no module's file is taken for them), and the tasks'
  tests are missing from their reports, a failed stage. A Maven run answers for its executions only when its console
  shows the end of the build (`[INFO] Total time:`) or the error that stopped it: a log quieted or sent elsewhere (a log
  level or `org.slf4j.simpleLogger.logFile` in `.mvn/jvm.config`, `MAVEN_OPTS` or the profile) is a failed stage. A test task Gradle finds
  UP-TO-DATE or FROM-CACHE does not run and writes no new report: progon removes the default report directories so
  that their tasks run; a task that writes into a directory of its own with its outputs committed to the repository
  may stay UP-TO-DATE, its report then not this run's.
- A test source the compiler rejects is a `(build)` failure at the place it names (javac, kotlinc, groovyc), the
  module's suite; the modules that built keep their results. A build that fails before its tests (a task or module
  that does not exist) is an infrastructure failure with the log's tail.
- A step that failed for another reason than its own tests (a test task's failing tests that the listener saw fail; a
  Maven module whose classes had failures) or its own module's compilation (the module's exact directory: a Gradle
  project's own `projectDir`, as the init script records it while Gradle configures the build, else its path's
  default layout when the configuration came from the configuration cache; a Maven artifactId's from the poms; two
  compilations of one module, or two executions of one Maven module, are told apart by their module only) (a dependency that cannot be
  resolved, a module that failed to compile without a compiler's line, a test JVM that crashed or timed out, a filter of
  the project's own that matches nothing) is a failed stage, named by its step (`task :libs:deep:test: ...`, `Maven goal
  test on project twin: ...`, `Surefire on core: ...`) with the build's own words, next to the other modules' test
  results: the run is not green, and its verdict says why.
- A failure's place is the frame of the test's class in its stack (its last `(File.ext:line)`, whatever the method's
  name holds), as the path from the repository root of the source file in the module that wrote the report (a Gradle
  report: its task's project; a Maven one: the module whose `target/` holds it): the file of that package path, else
  the one file of that name in the module (Kotlin may leave out the package's common directories). A report in a
  directory of the project's own choosing that names no module, and a source the snapshot does not hold (one a prepare
  step writes), keep the frame's package path as it is: never another module's file.

Live progress: Gradle per test, by Gradle's own name of it (one line per finished execution, the last one of a retried
test is its outcome: a retry that passed takes it out of the failures); Maven per test class, the class with its module
(Surefire prints a line when a class is done; a nested class counts in its outer one; each execution counts apart, the
rerun of a class's failed tests moving the ones it passed to passed) and per failed test. With many suites or failures
the files are written every few events. A reader of the live failure list sees a complete update, including an
empty list when all failures have passed on retry. With a parallel Maven reactor (`-T`) the lines of two modules interleave and a
class may be counted under the other; two modules of one artifactId in different groups are one suite. Neither build
tells the number of tests ahead.

## Shell adapter

Shell scripts as tests (`adapter = "shell"`): each script runs in `workdir`, one after another, with `sh <script>`;
exit 0 passes it, another exit fails it (its last 30 lines are the message), 124 is a timeout. A script that
prints TAP (`ok 1 - name`, `not ok 2 - name`, `# SKIP`, `# TODO`, `#` diagnostics after a failed point) is
reported as its points; any other script is one test named after it, in the suite of its directory. What a
script needs (an image built through the broker, a container started from it), it does itself, or the kind's
`prepare` does (`broker = true`, `broker_cpu`, `broker_memory_mib`).

`[kind.X.options]`: `shell` (default `["sh"]`; `["bash"]`, `["sh", "-e"]`), `script_timeout_seconds`
(default `test_timeout_seconds`; applied with the image's `timeout` command; without it only
`timeout_seconds` bounds a script), `junit` (below). `[kind.X.selection]`: `default` (required: script paths or shell
globs relative to `workdir`, no spaces or quotes, e.g. `["tests/unit/*.sh"]`). Narrowing: `progon <project> <kind>
tests/unit/a.sh` or a glob. Live progress counts finished scripts.

`junit = ["artifacts/test-results/*.xml"]` (file paths or globs relative to `workdir`, no `..`): for a script that
is a harness around a test runner writing JUnit (`dotnet test --logger junit`, `go-junit-report`, pytest
`--junitxml`). The run's tests are then the test cases of the JUnit files the scripts wrote, not the scripts, and
TAP is not read. Files that match before the first script runs (left in the snapshot) are removed; after the last
script, every matching regular file goes to the run's results through the report directory (`shell/junit/<n>.xml`,
`shell/junit.tsv` maps n to the path). Counting follows the JUnit file: a `<testcase>` with `<failure>` or `<error>`
failed, with `<skipped>` or a CTest `status="disabled"`/`"notrun"` was skipped, a Node `<skipped type="todo">` passed;
retries recorded inside a case (`<flakyFailure>`, `<rerunFailure>`: Surefire, nextest) count once, as the final
outcome, with `extra.attempts` (the dialects: [adapters.md](adapters.md#the-shared-junit-layer-progonadaptersjunitpy)).
every `<testcase>` is a result of its own, so the reruns Surefire writes as separate cases (with `@Nested` classes)
count separately and a test that passed only on its rerun is a failure. A matching file the runner cannot copy fails
the collection (exit 2). Not green:
- no file matches: one failed test `(junit)`;
- files without a test case (or only skipped ones): no test executed;
- a script's non-zero exit when the files hold no failed test: a failed test `<script> (exit N)` with the script's
  last 30 lines; when they do hold one, the exit is taken as the report of those failures. A timeout (`(timeout)`,
  exit 124) and exit 127 (the script or a command in it not found) are always failed tests.

```toml
[kind.unit]
adapter = "shell"
image = "docker:27-cli"        # the broker's docker CLI is used when the image has none of its own
broker = true
broker_cpu = 1
broker_memory_mib = 1024
prepare = ["docker build -t site-under-test ."]
[kind.unit.selection]
default = ["tests/unit/*.sh"]
```

## Mutation adapters

A mutation kind runs one mutation tool and reads its report into the model
(mutation-testing-elements statuses). The verdict follows the usual rules (no
failed stage, no timeout, no failed test) and needs at least one measured mutant
(`Killed`, `Survived` or `Timeout`), else it is `NOT GREEN (no mutant measured)`,
exit 1. Survivors do not change the exit code: they are listed (`progon show <run>
--survived`; of a finished run each with its handle, the accepted ones hidden, `--all` lists them too), and no score
threshold is applied. Live progress is
`mutation: <done>/<total> mutants, <n> survived, ~<time> left`.

An accepted survivor's entry (`progon accept`, "Accepting survivors" in `project-setup.md`) that matches no mutant
of a run is stale only in a full run (`--full` without targets; for a split run, every part) with complete data
whose report (each part's) carries fingerprints, of the entry's working directory and source, whose snapshot lacks
the entry's file while that source's `exclude` does not name it (by its name inside the source, without `dest`), and
with no mutant of that file (an Ignored one counts). Anything else (a diff, targets, incomplete data, a report
without fingerprints, a changed place in a file that is still there, a file the tool gave no mutant of) is "not in
the run": it hides nothing and needs nothing. Stale is not kept: an entry whose file comes back with the same place
hides its mutant again.

`$PROGON_NARROWING` (see "Narrowing in prepare steps") holds the targets the caller named, as named (before progon
makes them relative to `workdir` or turns them into changed ranges); each part of a split run has all of them, not
its share. A diff run without named targets (the default, or `--since`) has an empty file, though the diff narrows
it.

Common `[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `workers` | from the grant | tool parallelism; by default `min(max(1, floor(cpu)), max(1, floor(memory_mib / worker_memory_mib)))` of the runner |
| `worker_memory_mib` | per adapter (512–1024) | memory one worker needs, for the default above |
| `install` | per adapter | shell command in preparation that installs the tool; `""` when the image has it |
| `args` | `[]` | extra tool arguments |
| `since_paths` | `[]` | in a diff run (the default, or `--since`): only the changes under these directories or globs (`["src/"]`, `["packages/*/src/**"]`, relative to the repository or `workdir`) are mutated, so docs, tests, configs and tooling of the repository are not targets, and `--split` divides only the product's own files. A change set with nothing under them is "nothing to mutate" (below) |
| `since` | unset | the base of the diff a run without targets mutates (a branch, tag or commit, e.g. `"origin/develop"`); unset: the first of `origin/HEAD` (as the branch it points to), `main`, `master` that exists. One that is not a commit is a usage error, never replaced by another |
| `baseline` | `false` | `true`: every `--full` run reuses and keeps the tool's results, as `--baseline` does (see "Incremental state"); no effect on other runs |

A mutation kind takes the run keys of any kind: `[[kind.X.fixture]]`, `prepare` and `env` work as in a test
kind, so the tests the tool runs reach a database the same way the integration kind's do (a fixture, migrations
in `prepare`, `TEST_DATABASE_URL` in `env`). The fixtures are started before the tool's install and the
profile's `prepare`, and live until the run ends; every mutant's tests use the same fixtures, so tests that share
a database need `workers = 1` (and for Go, `-p=1` in `GOFLAGS`).

What a mutation run mutates:

| Command | Mutates |
|---|---|
| `progon <p> <kind>` (no targets, no `--since`, no `--full`) | the diff to the main branch: the lines changed since the fork point of `options.since`, else of `origin/HEAD`, `main` or `master`, working tree included, as `--since` does |
| `progon <p> <kind> --since REF` | the lines changed since the fork point of REF |
| `progon <p> <kind> <targets...>` | exactly the targets, the whole of them (no diff); `--since REF` with targets: per adapter (gomutants the targets' changed lines, Stryker.NET the changed lines within the targets, StrykerJS the changed ranges instead of the targets, mutmut refuses targets) |
| `progon <p> <kind> --full` | everything: the profile's `selection.default`, or what the tool mutates by its own configuration |

Before a diff run starts it says so: `mutation: the diff since the fork point <commit> of <ref> (the default;
--full mutates everything)`. A tool without a line diff keeps its granularity (mutmut: changed functions or
files). A diff with nothing the tool mutates (no changed line; only docs, tests or other files the tool does not
mutate; nothing under `since_paths`) is not run: `progon <p> <kind>: NOT GREEN (nothing to mutate)`, the reason, and
`hint: progon <p> <kind> --full mutates everything`, exit 1, no VM contacted and no run made; `progon check` prints
the same reason and exits 0. The implicit diff needs one `[[source]]` at the root of the snapshot
(`dest = "."` or an equivalent spelling such as `"./"`) and a fork point in the local
history (a shallow clone without it is a usage error: `git fetch --unshallow`, `--since REF` or `--full`).
`--full` with `--since` is a usage error; `--full`, `--since` and `--baseline` on a test kind too.

Narrowing arguments are the tool's targets (below). `--since REF` limits the
run to lines changed since the fork point of REF (`git merge-base REF HEAD`,
working tree included; the profile must have one `[[source]]` at `dest = "."`).
A moved file (`git mv`, found by git's rename detection) counts only the lines
`git diff --find-renames` reports changed in it; one moved without an edit has none.
The rebuilt base below keeps the file at its old path, so a tool that asks git for the
diff sees the move as it is in the repository, not as a new file.

For a tool that reads the change from git (`gomutants`), the runner
builds a throwaway git repository around the snapshot (git is needed in the image).
Stage `since`, before fixtures and `preparation`, reverts the change on the snapshot
as uploaded; a change that does not revert fails the run there as an infrastructure
failure, with git's error in `progon/since.log`. Stage `since-repo`, after
`preparation`, commits the base (tag `progon-since-base`) and the change on top of it,
both with what `prepare` did to the tree: a file `prepare` rewrites (a package
reference, generated code, build output) is not part of the change unless the change
touched it too, and then the change is its base version against its prepared one.

Where progon installs the tool itself (gomutants, mutmut, Cosmic Ray) it installs the latest release by default;
`options.version` pins one (`options.install` replaces the command). A newer release than the ones whose files
progon reads on the way (the partial results of a run that dies, gomutants' run cache) runs as usual, without them,
and the summary says why. The version the run used is in the summary, `tool: mutmut 3.10.0`, and in `report.json`
`meta.tool` (also for StrykerJS, which the project installs).

| Adapter | Install default | Targets | `--since` | Own keys |
|---|---|---|---|---|
| `gomutants` | `go install github.com/gomutants/gomutants@<version>` | package patterns, default `./...`; `file.go:first-last` lines (below) | `--changed-since` on a git repository rebuilt in the runner (needs git in the image) | `version` (default `latest`, the latest release; `"v0.7.4"` pins one; needs Go 1.26+) |
| `stryker-js` | `npm ci --no-audit --no-fund` | `--mutate` patterns (JS/TS files, and `.html`, `.htm`, `.vue`, `.svelte` for their inline scripts) | changed source lines as `--mutate file:a-b` (test files left out) | `command` (default `["npx", "--no-install", "stryker", "run"]`; a project wrapper, e.g. `["node", "scripts/mutation-diff.mjs"]`, gets the config file, `--concurrency`, `--reporters`, `--incrementalFile` (with `--incremental` only in a `--full --baseline` run) and `--mutate` as Stryker would; `--incremental` and `--incrementalFile` in `args` or `command` are refused, they are progon's), `config` (config file), `report` (default `reports/mutation/mutation.json`, the path the config writes), `force` (`--force`: test every mutant and rewrite the incremental file) |
| `stryker-net` | `dotnet tool restore` (a pinned tool manifest) | `--mutate` globs | a diff run, with or without targets: `--mutate` spans of the changed lines (below; never Stryker.NET's own `--since`); `--full --baseline`: `--with-baseline` (see "Incremental state") | `command` (default `["dotnet", "stryker"]`), `config_since` (a run with `--since` always turns the config's `since` off; `"off"`: a run of named targets without `--since` also uses the project's `stryker-config.json` with `since.enabled` turned off, the rest of the config (unit filter, exclusions) unchanged; a diff run without targets and a `--full` run always do; every run leaves out the config's `baseline` unless it is `--full --baseline`. The config is read as JSON, comments allowed; a YAML config is refused. `--mutate`/`-m` in `args` or `command` is refused in a diff run and a run of named targets, `--since` and `--with-baseline` there always, `--config-file`/`--test-project` in `command` always: they belong in `args`; `--config-file` of `args` is relative to `workdir`. A `command` that is not `dotnet stryker` and may change directory, with no `--config-file` in `args`, is refused while a config in `workdir` competes with another config of the snapshot, or, with none in `workdir`, while one anywhere in the snapshot sets a `since` or `baseline` progon would turn off) |
| `mutmut` | `pip install --user --upgrade mutmut` (the latest release, over an older one in the image; `version` pins one) | mutant name patterns, e.g. `pkg.mod.x_func*` | the mutants of the changed functions and methods as name patterns (below); no targets with it | `version` (e.g. `"3.10.0"`: `mutmut==3.10.0`), `python`, `wrapper` (a command that launches mutmut under the end-of-run fence, see "The mutmut wrapper"), `since_granularity` (`"function"`, default, or `"file"`) |
| `cosmic-ray` | `pip install --user --upgrade cosmic-ray` (the latest release, over an older one in the image; `version` pins one) | module paths relative to `workdir` (a `.py` file or a directory), which replace the config's `module-path` | `cr-filter-git` against the base of the change, on a git repository rebuilt in the runner (needs git in the image): only mutations on changed lines | `version` (e.g. `"8.9.0"`: `cosmic-ray==8.9.0`), `config` (default `cosmic-ray.toml`, the project's Cosmic Ray configuration, relative to `workdir`), `python` (default `"python3"`, the interpreter with Cosmic Ray, for progon's helper); `workers` is refused (below) |

Notes per tool:
- gomutants: progress from `-v`; its report keys files by base name, progon takes the
  path from the mutant id. A mutant's place is the one gomutants reports (its console, cache and own report, the line
  `--lines` and `--since` select by): from v0.8.0 its Stryker report starts a removed select clause at its `case` or
  `default` and RANGE_BREAK one column on, and progon keeps that span only for the fingerprint. Baseline runs and
  interrupted retries use the incremental cache below. With incremental support disabled, the adapter writes a
  run-local `results/gomutants/gomutants-run-cache.json` for recovering partial results. progon
  reads a cache by its format, not by the version that wrote it: the fields it reads (`entries`, each entry's `rel_file`, `line`,
  `col`, `type`, `original`, `replacement` and a `status` it knows, `go_module` and `coverage_profile` text where the
  cache has them) with their JSON types; a
  cache of another format is not read, with one line in the summary that names the version and what does not fit, and
  a kept one is not reused. A `--cache` in `args` is the project's, and progon adds none (one line too). The first error line of the console that ends in `: no space
  left on device` (not a mutant's own lines) is quoted: in the reason when gomutants' reports are missing and it
  measured a mutant (with none measured, the run is the tool's failure, as any other), else as a note. Live progress counts only the mutants
  tested in this run, not the outcomes taken from the cache.
- gomutants, a run that dies: the results come from the Stryker report, else gomutants' own report (`-o`; both are
  written on SIGTERM, the unmeasured mutants `Pending`), else a readable cache, else the live counter (K of M, no
  mutant). gomutants checkpoints every 10 s, so the last batch may be missing. A `[N/M] STATUS file:line:col`
  completion with no checkpointed outcome is `Pending`, `result lost`. This includes an exact retest whose console
  outcome contradicts the unchanged entry in a `--full --baseline` cache.
  For a baseline, unchanged entries left after matching the console are reuse candidates. Their count must agree
  with gomutants' `Cache: N mutant outcomes reused` (R), or the result has no per-mutant data and explains why.
  Edits sharing a console preview can be counted as retested together when distinct console completions account for
  the whole group and agree with the cached outcomes. An exact edit shared by distinct mutators also requires
  evidence for the whole group, since the console omits the mutator. Distinct completions can account for any
  fresh checkpoints of an exact edit and still leave room for an uncheckpointed completion and a reuse.
  Fresh checkpoints of other edits remain reportable even if this edit has only unchanged entries.
  In that fallback, a single exact completion at an edit with one unchanged entry is listed as `Pending`,
  `result lost`, with unknown mutator, when its status differs from the kept outcome. A matching status leaves
  the completion unlisted when reuse is ambiguous.
  A truncated preview can still name a different
  edit even when it matches only one unchanged entry. Unattributable old outcomes remain unlisted, including other
  reuse candidates when their reuse cannot be distinguished from those of a shared edit. The plan's other mutants
  are unlisted and count as not measured. M is the console's `N found`. gomutants stopped by an error of its own
  before its first mutant (no `N found`, no `[N/M]` line, no live counter) has nothing to lose on the way: the run is an
  infrastructure failure with the tail of its console, whatever its version (a kept cache a `--baseline` run was
  given is the earlier run's then, not read as this run's).
- gomutants v0.8.0 and later can use a baseline file of known surviving mutants for direct runs. During a progon run,
  the `baseline:` setting in gomutants' config is disabled. The profile's `args` cannot set gomutants'
  `--baseline`, `--baseline-update` or `--baseline-force`. Record known survivors with `progon accept`.
- gomutants, a failed baseline: before any mutant gomutants runs the tests twice, for coverage and then for its
  baseline (`go test -count=1 [-tags=T] <targets> <test flags>`): the console has `gomutants: baseline test failed:
  <error>`. progon makes it a failed test of the initial run, `gomutants` `baseline test run` (`FAILED`, exit 1,
  `mutation: not run`), and lists the tests that failed in that go test too (`initial-run`, their package,
  `file:line` and message). gomutants v0.8.0 and later print its output after the error line (its first and last
  MiB): progon takes them from there, and its message says when that output names no test progon can name (its last
  lines) or gomutants left out its middle. If the omission hides a failed test's package summary, progon lists
  the test without attributing it to a package. Earlier versions discard the output. The runner records the original
  failure, then runs the same go test again in `baseline-diagnostic` and follows its output in
  `results/gomutants/baseline-rerun.log`. It asks for Go test JSON events to show progress as tests run and also
  accepts plain output. The diagnostic uses the image's `timeout` and `setsid` utilities and only the remaining run
  time, with time reserved for stopping and recording the outcome. It stops remaining processes in the diagnostic's
  Linux session before the comparison can start. If either utility is missing, the report marks the diagnostic
  incomplete. A deadline or stall in this stage keeps `FAILED` (exit 1).
  The report says when the diagnostic is incomplete and lists failures already captured. The message also says
  when the rerun passed (the
  failure did not repeat), failed without a test progon can name (its last lines), or was skipped and why: with
  `--integration` or `--config` in `args`, or a `.gomutants.yml` with a top-level key `tags`, `test-flags` or
  `integration`, plain or quoted, a comment being none (gomutants' baseline scope then is one progon does not
  reproduce). A test that passes once and fails when run again usually depends on what its first run left (a
  database, a file).
- gomutants, its steps before the mutants: it writes `Collecting coverage...`, `Measuring baseline...` and
  `Building per-test coverage map...` and ends each line only when the step is over, with nothing in between (a
  baseline with `-integration` can take most of an hour). The console reaches progon line by line, so its last line
  names the step before; progon names the step instead: `progon status` and the heartbeat say `in gomutants' coverage
  run` (`baseline test run`, `per-test coverage map`) `for 25m, which logs no progress` in place of `no progress`,
  `stall_timeout_seconds` does not stop the run there, and a run its timeout stops there says `stopped during
  gomutants' baseline test run; give the run a larger --timeout or narrow it`.
- gomutants, a test process killed: gomutants reports `INFRA ERROR` (a RuntimeError without a reason) for a mutant
  whose `go test` died of a SIGKILL it did not send; with that console line at the mutant's place progon makes it
  `Pending`, `signal`, and the run `NOT GREEN (incomplete mutants)`. A kill for memory looks the same: no mutant is
  `Pending` for memory. A RuntimeError without its console line keeps its status, with the warning that results may
  be affected by signal kills. A `--full --baseline` run drops the cache entries of its `Pending` mutants.
- gomutants, `file.go:first-last` (lines, 1-based, inclusive; several = several targets): gomutants has
  no filter by line, only `--changed-since`, which keeps a mutant when git reports its start line as added
  or changed. progon runs the file's package with `--changed-since` a synthetic base that differs from the
  snapshot on exactly the selected lines (stages `since` and `since-repo` as above, git needed in the image;
  the base is only diffed, never built). The other targets of the run select every line of their packages'
  non-test `.go` files; with `--since` only the selected lines that changed stay. A mutant that starts
  before the range is not kept even when it reaches into it (a removed `if` block counts on the `if` line).
  Stage `since-repo` runs gomutants' own `git diff` and fails when it reports other lines than the selected
  ones (a selected file that `prepare` rewrites). The summary names the selected lines.
- StrykerJS, results on the way: with the default command, no `--reporters` of the profile's own, a JSON config (or
  none) of the names StrykerJS looks for, whose `eventReporter.baseDir` stays inside workdir (default
  `reports/mutation/events`; never workdir itself, and absent, also after `prepare`: StrykerJS cleans it when the
  recorder starts, so progon makes it itself, fresh, just before the run), that `prepare` does not change, and @stryker-mutator/core 10.1.1, the runner adds the
  `event-recorder` reporter and progon declares its event files for the results archive. A run without its JSON
  report is read from them: the plan's mutants (M: but the Ignored), each tested one's status; a file not whole or a
  gap in their numbering is a loss with its reason, and results of one mutant that disagree are none (`result
  lost`). The recorder writes without waiting (StrykerJS 10.1.1 queues its writes and waits for them only when the
  run ends): a run killed outright may lose its last events with no gap left to show it. This is the one place where
  a result may not be on disk before the next attempts of that runner: such a mutant is `Pending`, `result lost`,
  the data partial and the run NOT GREEN, never a result made up. Events are read only when the runner recorded the
  channel as on. A `--full --baseline` run that died also has the incremental file it wrote (when it is not the one
  it was given): the events' plan is M; a mutant whose event is missing takes its record of that file, else it is
  `result lost`; without the plan's event, the events' results and the file's records of the other mutants are the
  data, M unknown; the file alone is the data, M unknown. A record of the file that disagrees with an event, or with
  another record of its mutant, is none of them. R, the
  results reused, is 0 without `--baseline` and with `force` and no targets (StrykerJS's `--force` tests every
  mutant in scope again; with `--mutate` its report takes the others from the incremental file); with
  `--baseline` otherwise R is unknown (StrykerJS does not say which results its incremental file gave), and one
  line says so, also for an empty result (not for the live counter, whose line has no R). A
  JavaScript config, a command of the project's own or another version run as before, with one line.
- StrykerJS, an error of its own: a run StrykerJS ends with `ERROR Stryker Unexpected error occurred while running
  Stryker <error>` before its report names that error as the reason in the `mutation:` line (`StrykerJS stopped with
  an error: ...`, at most 300 characters). StrykerJS 10.1.1 with TypeScript 7.0.2 in the project is one: its TSConfig
  preprocessor calls `ts.parseConfigFileTextToJson`, which TypeScript 7 no longer has (`TypeError: ... is not a
  function`); TypeScript 5 runs.
- StrykerJS, a test runner that dies: its mutant's RuntimeError names the signal (`Test runner crashed ... exited
  unexpectedly with exit code null (SIGKILL)`), in that mutant's own record also with several runners at once: the
  mutant is `Pending`, `signal`, the run `NOT GREEN (incomplete mutants)`. A kill for memory looks the same: no
  mutant is `Pending` for memory. A `--full --baseline` run keeps of its incremental file only the records of
  mutants it measured, with the status it gives them; a record of no id, or of another status, keeps no state.
- StrykerJS: reporters are set to `json,progress-append-only` for the run. Its Vitest runner runs the tests in
  the pool its own option `vitest.pool` names, `threads` by default, while Vitest itself defaults to `forks`: a
  test that passes under `vitest` and fails in the initial test run may depend on its process (observed: a test
  that sets `process.env.TZ` at run time got UTC offset 0 under `threads`). Set `vitest: { pool: 'forks' }` in
  the Stryker config to run the tests as Vitest does.
- StrykerJS, accepted survivors: a mutant of the JSON report (or of the incremental file a run without its report
  falls back on) gets a fingerprint when the report gives its location's end and the file's `source`, which must
  match the snapshot's file at workdir + the mutant's `file`. Its binding area is the whole file: any edit of the
  file brings its accepted survivors back to the queue. A mutant read from the events alone has no `source`, so no
  fingerprint, and cannot be accepted.
- Stryker.NET, accepted survivors: a mutant of the JSON report gets a fingerprint when the report gives its
  location's end and the file's `source`, which must match the snapshot's file its `/work/repo/...` key names (the
  path from the snapshot's root, whatever the workdir); a mutant over several lines keeps its whole text. Its binding
  area is the whole file: any edit of the file brings its accepted survivors back to the queue. A run without its
  JSON report, read from the first HTML report and the live channel, takes the same material from the first
  report, whose plan carries the files' `source`: a mutant there without the file's `source` or its end gets no
  fingerprint.
- gomutants, accepted survivors: a mutant of its Stryker report (`mutation.json`) gets a fingerprint when the
  report gives its location's end and the file's `source`, which must match the snapshot's file at workdir + the
  module path the mutant's id names; its scope is the function of the id. Its binding area is the whole file: any
  edit of the file brings its accepted survivors back to the queue. A run left with its own report or its cache only
  (no source of the file) fingerprints no mutant.
- Stryker.NET, its JSON report: `results/stryker-net/stryker/reports/<name>.json`, `<name>` the name the config the
  run used gives the reports (`report-file-name`, which Stryker.NET takes from its config only; `mutation-report`
  without it). The runner copies that config as it is after `prepare` (progon's copy, `--config-file` of `args`,
  else the first of `stryker-config.json`/`.yml`/`.yaml` in `workdir`) to `results/stryker-net/stryker-net-config`,
  when it is a file of the project: a regular file of one name (no symbolic or hard link), in a folder of the
  snapshot once links are resolved, up to 1 MiB. The copy stays in the run's results, a file of the project like any
  other; `stryker-net-config.txt` says which file it is, or why none was copied, and progon reads in it only `none`
  (Stryker.NET ran without a config: `mutation-report`). collect reads the name in the copy as Stryker.NET 5.2.0 does:
  UTF-8 JSON (a byte order mark skipped) with comments skipped, the key of the `stryker-config` object only, a `.json`
  or `.html` extension taken out (`custom.json` names `custom.json`, `.json` an empty name: `.json`). A name is read
  only as the name of a file of the reports folder itself: one with `/`, `\` or NUL is none (`.` and `..` are names:
  `..json`, `...json`). No other file is read in that report's place. A name progon cannot read (a config without its
  copy: one not copied, a run of an earlier progon; a YAML config; one Stryker.NET would refuse) leaves the one JSON
  file there of the mutation-testing-elements schema (an object with `files`; another reporter's JSON, such as
  `gitlab_quality.json`, is not one); several such files are not told apart: the run reads as one without its JSON
  report and says how many there are.
- Stryker.NET, results on the way: with `dotnet stryker` of a version progon reads (`dotnet tool list --local` in
  `workdir`: 4.16.0, 5.2.0), `curl` in the image and no reporter of the project's own (`--reporter`/`--open-report` in
  `args` or `command`, `reporters`/`open-report` anywhere in the config Stryker.NET reads, as it is after `prepare`,
  even in a comment; a config that is not JSON turns the channel off too), progon adds
  `--reporter html --open-report:html`,
  puts a do-nothing `xdg-open` first on Stryker.NET's `PATH` and reads the report's server-sent events with
  `curl -sN` in the background: the first HTML report (the one `.html` file of the output's
  `reports`, whatever the config names it, a hidden one too, `.html` of an empty name) holds every mutant, one event per mutant tested follows. A run that dies before the JSON
  report keeps those (`results/stryker-net/stryker-net-start.html`, `stryker-net-events.txt`): each Pending mutant
  of the first report takes its event's status; an event cut off is a result lost; M is every mutant of that report
  but the Ignored. A mutant without its event is `not reached` when the reader held one answered connection from the start, every event read,
  (Stryker.NET keeps the events until it connects), else, the connection broken or never made, `result lost`, the
  data partial with the reason. A run stopped (its timeout, a cancel) sends the reader TERM with Stryker.NET: its end
  by TERM at or after the runner's stop (`results/progon/stop.txt`) is no break; another signal (a KILL for memory)
  stays one. Stryker.NET says when a mutant's test run ends, never when one starts, and the stop reaches curl and
  Stryker.NET together (and Stryker.NET may test several mutants in one test session, and sends results it queued
  while no reader was connected): the data of a stopped run with mutants not reached says that some of them may have
  been under test, or had a result on its way, at the stop; no number of them is known. The response headers kept are the first connection's. R, the results reused, is 0 without `--baseline`; with it R is unknown (Stryker.NET
  does not say which results its baseline gave), and one line says so. Without the channel (no `curl`, another
  version, the project's own reporters) a run
  that dies before its report leaves the live counter, or no data. Otherwise the run is as before, with one line. The
  JSON report, when there is one, is the result.
- Stryker.NET, a test host that dies (out of memory, a signal): Microsoft Testing Platform gives the mutant a
  RuntimeError ("The test host crashed or became unreachable while testing this mutant"), VSTest a Timeout, and its
  trace says `Test host process crashed` (with exit code 0, whatever the cause); VSTest tests mutants in groups, so the
  others of a crashed group may get a Timeout too. No crash is proven a kill for memory of one mutant's attempt: the
  statuses stay as Stryker.NET gives them, and the run is `NOT GREEN (incomplete mutants)` with the warning that
  results may be affected by signal kills. A `--full --baseline` run drops its `Pending` mutants from the kept report.
- Stryker.NET, a managed heap that runs out: the .NET runtime throws `OutOfMemoryException` when the GC heap reaches
  its limit (below the container's memory by default, so no kernel OOM kill follows), the test fails and Stryker.NET
  records the mutant as `Killed`; its report and events are those of any other kill, and code may throw the same
  exception itself, so progon cannot tell such a mutant and it stays `Killed`, the verdict unchanged. Under VSTest,
  whose test host log (`stryker/logs/*.host.*.txt`) records a failed test and the exception it failed with (as
  xUnit's VSTest adapter writes them: the test `[FAIL]`, then `System.OutOfMemoryException : ...`), a run with a
  `Killed` mutant and such a test says its Killed results may come from the managed heap running out; the log does
  not say which test run it was. A mention of the type anywhere else (Stryker.NET's own log) is not one. Under
  Microsoft Testing Platform nothing shows it.
- Stryker.NET, the test runner: Stryker.NET runs all the test projects of a run on one test runner, VSTest unless
  told `--test-runner mtp`. The run's test projects are those Stryker.NET 5.2.0 takes. With its solution (of
  `--solution`/`-s`, else the config's `solution`, else the one `.sln`/`.slnx` in `workdir`) in `workdir` itself, the
  run is in solution mode and mutates the solution's projects that are no test projects, those the `--project`/`-p`
  filter (or the config's `project`: a part of the project file's path in the container, `/work/repo/...`, any case)
  keeps. Else target-project mode: the test projects are `--test-project` of `args`, else the config's
  `test-projects` (a project file, or a directory with one), else the project file in `workdir`; Stryker.NET mutates
  one project they reference, the one the filter keeps (without one, with test projects named, the project file of
  `workdir`), else the only one, else the one every test project references (else it stops, and progon chooses
  nothing). Either way the run's test projects are those that reference a project it mutates; one that references none
  is left out (Stryker.NET may match it by an assembly reference). progon evaluates no MSBuild condition: a
  ProjectReference, a PackageReference, a project SDK, an `IsTestProject` or an Import with a Condition on it or
  around it, or in a branch of a `Choose` (`When`, `Otherwise`), does not count (what an unconditional Import brings
  does, a ProjectReference relative to the project; one whose path has a property in it, a ProjectReference
  Remove or Exclude, a PackageReference Remove or Exclude of a test package, or a project file progon cannot read
  leaves progon choosing no runner), so a project is a test project only when every build of it is one, as Stryker.NET tells one:
  `IsTestingPlatformApplication` true, else `IsTestProject` when set to a value, else a package that makes one
  (Microsoft.NET.Test.Sdk, MSTest.Sdk, also as the project's SDK, MSTest.TestFramework, xunit, xunit.v3 or its core,
  NUnit, TUnit; a library on xUnit v3 takes xunit.v3.extensibility.core). A test project
  on xUnit v3 (a PackageReference to `xunit.v3`, `xunit.v3.core` or `xunit.v3.mtp-v<N>`, in the project, the
  Directory.Build files MSBuild reads with it, or what they import) is a program xunit.runner.visualstudio starts
  outside VSTest's test host, where Stryker.NET reaches neither its coverage nor the active mutant: every mutant would
  survive. When all the run's test projects are on xUnit v3, progon passes `--test-runner mtp`, and the summary has one
  line saying so; when they mix xUnit v3 with others, the run is refused before it starts, naming both: if all of them
  run on MTP (TUnit, the MTP runners of MSTest and NUnit), set `--test-runner mtp` in `args`; else test them in separate
  kinds or profiles (`workdir` the test project, or `--test-project` from a `workdir` without the solution:
  Stryker.NET refuses it in solution mode). A `--test-runner`/`-t` in `args` or `command`, or a `test-runner` string
  in the config of the sources (`null` chooses none) keeps its own choice, without the refusal; a config a `prepare`
  step writes is read only on the VM, after the refusal, and keeps its choice there: a string `test-runner` of the
  `stryker-config` object of a JSON config, read as Stryker.NET reads it (a byte order mark and comments skipped,
  names case-sensitive and with their escapes decoded, the last of a repeated one; the JSON is not validated:
  Stryker.NET refuses a file that is not JSON itself), or a `test-runner:` line of a value in a YAML one. A
  dotnet-stryker older than 4.13.0 (no `--test-runner`; `dotnet tool list --local`, with the command `dotnet stryker`
  only) stops the run before Stryker.NET starts, naming the version to install: the summary's failure line says so
  (`results/stryker-net/stryker-net-runner.txt`, `mtp` or `config`, is written only when Stryker.NET starts).
- Stryker.NET, per-test coverage capture: with the MTP runner, Stryker.NET runs each test alone once to record
  what it covers (spread over its concurrency), and logs nothing per test at its log level: from its line
  `Capturing per-test coverage for N tests` (or `per-test-in-isolation`) to its line `Per-test coverage capture
  complete` or the mutants' plan (a test's warning between them keeps it), `progon status` and the heartbeat say `in Stryker.NET's per-test coverage
  capture of N tests for 49m, which logs no progress` instead of `no progress`, `stall_timeout_seconds` does not stop
  the run, and a run its timeout stops there says `stopped during Stryker.NET's per-test coverage capture of N tests;
  give the run a larger --timeout or narrow it`. A large suite needs a timeout that covers this capture once, then the
  mutants.
- Stryker.NET, coverage capture failed: when no test of a mutated project's coverage run covers any mutant,
  Stryker.NET logs `It looks like the test coverage capture failed` and tests that project's mutants against all its
  tests, many times slower. The summary then has one line saying so, also when the run was stopped (its timeout)
  before any report (so does the line of the MTP runner progon chose; a run that ended by itself before its report
  has the tool's own error line instead); with
  one mutated project and no mutant killed among those measured, it adds that the survivors may be false (the tests
  may not run the mutated code at all, as an xUnit v3 project's on VSTest does not). With several mutated projects the
  line says it failed for at least one (the log does not say which), whose survivors are then false if its tests do
  not run the mutated code.
- Stryker.NET: runs in `workdir` (the test project). It prints no progress to a
  non-terminal; progon reads its `--log-to-file` log, so live progress shows done/total
  without survivors. `--mutate` patterns (targets, and with `--since` and `since_paths` the
  changed files) are handed over as absolute container paths (`/work/repo/src/Auth/X.cs`):
  Stryker.NET matches a pattern against a file's full path or its path relative to the
  directory of the project it mutates, which it resolves itself (test project references,
  `project`, a solution), so a repository- or workdir-relative path matches only when the
  project happens to sit there. A target is anchored where progon found it (the workdir, or
  the directory above it that holds the file). A diff run without named targets (the default, or
  `--since REF`) takes the changed lines of the `.cs`/`.fs` files of the whole snapshot (not
  `obj/`, `bin/`, nor a test project; narrowed by `since_paths`), since the project
  under test is next to the test project, and hands each file over with the `{a..b}` spans of its
  changed lines (as `file.cs:first-last` targets are, below): Stryker.NET keeps only the mutants
  that lie entirely inside a span, so an unchanged function of a changed file, an unchanged file,
  and a changed test `.csproj` add nothing (Stryker.NET's own `--since` mutates every mutant of a
  changed file, and all of them when a non-C# file of the test project changed); a mutant whose
  node reaches past the changed lines (a removed block around them) is not kept, and lines that
  were only removed select nothing. Which project compiles a file is Stryker.NET's to decide (a
  project may compile a file outside its directory with `<Compile Include="../Shared/X.cs">`, two
  projects may share a directory): every changed `.cs`/`.fs` file outside obj/ and bin/ is a candidate,
  except a file that certainly is a test project's (the nearest project file of its directory is the only
  one there, is a test project, and no other project file includes it), and Stryker.NET mutates the
  candidates its project compiles. A file a project includes from elsewhere (`<Compile Include>` in a
  project file) is given in the form Stryker.NET 5.1.0 knows it by in that project,
  `/work/repo/<project dir>/../<path>`, with spans counted for that form (the config's `mutate` matched
  against that form and the path from that project; the profile's exclusions passed in that form too),
  and its mutants are reported under its own path. progon reads the project files as XML and an
  `Include` as MSBuild does (a `;` list, `%xx` escapes, `*`/`?`/`**` wildcards, every other character
  itself); the paths it gives Stryker.NET are matched literally (`[`, `]`, `*`, `?`, `{`, `}` escaped).
  Limits: compile items progon cannot tell (in a `.props`/`.targets` file such as
  `Directory.Build.props`, through an MSBuild property or item, or in a project file that is not
  XML) make every changed file a candidate in the form of every project directory, test projects'
  files too, and the summary says so in a note; a config `mutate` that matches a file only from a
  project that does not compile it may then still admit it. The test projects are
  the args' `--test-project` (which replace the config's list, as in Stryker.NET), else the
  config's `test-projects`, else, in solution mode (a solution in `workdir` itself: "Stryker.NET, the test runner"),
  the solution's test projects (a project file next to the solution is a product), else `workdir` when its project
  file lies directly in it. The profile's
  `selection.default` and the `mutate` of the project config limit the diff: only the files their
  includes take, and the spans cut to where a ranged include allows. The profile's patterns are matched
  against the repository-relative path, as progon anchors targets; the config's as Stryker.NET matches
  them, against the full path (`/work/repo/...`) and the path from the project that compiles the file
  (when that is not certain, from any project of the sources). Exclusions, of the profile and of the
  config, go to Stryker.NET as they are, with the spans (a command-line `--mutate`, which progon
  passes, replaces the config's own list): a mutant that only overlaps an excluded span stays, as in
  Stryker.NET; progon drops a file or a span beforehand only when an exclusion holds it whole. The
  spans are counted on the files as the run was planned and recorded as POSIX `cksum`s of the same
  bytes: the snapshot must hold those very files, and a part's file that `prepare` rewrites stops that
  part before Stryker.NET starts (exit 1, the file named); each part checks only its own files. A
  changed file whose character offsets cannot be read (not valid text) is a usage error.
  With named targets and `--since REF` the same: the changed lines within the targets (a target's own lines
  cut them), the config's `mutate` aside (a command-line `--mutate` replaces it). Stryker.NET's own `--since`
  is never used: it reads a git diff of the tree it builds in, where build output (`bin/`, `obj/`, a
  `BaseIntermediateOutputPath` elsewhere, `TestResults`) is a change, which turns its filter off ("Non-CSharp
  files in test project were changed") and mutates every file of the targets. What decides the run's files is progon's in a diff run and a run of named targets:
  `--mutate`/`-m` in `options.args` or `options.command` is refused there (`--full` takes it), and
  `--since` and `--with-baseline` are refused in them always (`--since REF` on progon's command line,
  `--full --baseline`); `--config-file` and `--test-project` belong in `options.args`, where progon reads
  them, and are refused in `options.command`. The project config is the one Stryker.NET reads:
  `--config-file` (any of its forms) of `args`, else the first of `stryker-config.json`, `.yml`, `.yaml` in `workdir`; JSON with
  comments is read as Stryker.NET reads it. A `--config-file` of `args` is relative to `workdir` (or an absolute
  `/work/repo/...` path), and Stryker.NET always gets it, or progon's copy, by absolute path: a `command` that
  changes directory (`["sh", "-ec", "cd tests/X && exec dotnet stryker \"$@\"", "stryker"]`) reads the same file.
  So does the config in `workdir` with such a command. A command that is not `dotnet stryker` reads
  `stryker-config.json` from the directory it changes into, which progon cannot tell. With no `--config-file` in
  `args` it is refused before the run when a config in `workdir` competes with another config of the snapshot
  (another unit filter, mutate list, since or baseline), and, with no config in `workdir`, while one anywhere in the
  snapshot sets a `since` or `baseline` progon would turn off for that run (or is one it cannot read). A config here
  is the one Stryker.NET reads in its directory, the first of `stryker-config.json`, `.yml`, `.yaml` (a symlink to a
  file the snapshot takes included: it can be named in `args` as a file is). The refusal lists them and gives the
  line for `args`, `["--config-file", "tests/X/stryker-config.json"]` (relative to `workdir`, `../` included), or says to give a
  YAML one as `stryker-config.json`.
  progon runs Stryker.NET with a copy of it: its own `baseline`
  left out unless the run is `--full --baseline` (progon passes `--with-baseline` then), and in a diff
  run without named targets and in a `--full` run also its own `since` turned off, so they neither
  narrow nor widen what progon chose nor reuse results without `--baseline`. A YAML config, or one that
  is not JSON, is refused in every run (its `baseline` could not be turned off): convert it to
  `stryker-config.json`.
  Stryker.NET applies the mutate filter only after
  the build, the initial test run, mutating and compiling the whole project and capturing
  coverage; when the patterns name files but the filter removes every mutant (`0 total
  mutants will be tested`), the summary says so: the patterns matched no source file of
  the mutated project(s), e.g. a test project's file, or, with a span, that no mutant lies entirely inside it.
  Spans: `file.cs{a..b}` (several: `file.cs{a..b}{c..d}`) is Stryker.NET's own form and counts **characters**
  from the start of the file (UTF-16 units as Roslyn reads it, a CRLF is two); it goes to Stryker.NET unchanged.
  `file.cs:first-last` counts **lines** (1-based, inclusive, as the StrykerJS form): progon turns it into the
  `{a..b}` of those lines of the snapshot's file, from the first character of `first` to the end of `last` with
  its line break, and says so in a note. A mutant is kept only when its node lies entirely inside a span, so a
  span cut through a statement keeps none of it. A line range needs one file (no glob), and an exclusion
  `!file.cs:first-last` takes it too; a glob, a line 0, `first` after `last`, or a line past the end of the file
  fails before any grant (also in `progon check`). Several ranges of a file are several targets. The test
  runner is Stryker.NET's: VSTest by default; Microsoft Testing Platform when the profile asks for it (`args = ["--test-runner", "mtp"]`, with a
  test project that runs on MTP, e.g. TUnit; or `"test-runner": "mtp"` in the project's `stryker-config.json`; checked
  with Stryker.NET 5.1.0 and TUnit 1.88.0, no `global.json` needed), and when progon chooses it for a run whose test
  projects are all on xUnit v3 ("Stryker.NET, the test runner" above). TUnit runs only on MTP, so its mutation runs
  need the MTP runner. The MTP runner is a preview of Stryker.NET (4.13 and later): no .NET Framework test
  projects, `disable-mix-mutants` is ignored, and for applications without `--filter` (xUnit v3, TUnit)
  Stryker.NET applies `test-case-filter` itself with only `FullyQualifiedName`, `Name`, `DisplayName` and
  `ClassName` (a trait or category is an error). Stryker.NET 5.x on MTP with per-test coverage marks every later test Dubious once
  one test times out while coverage is captured, or a test starts a child process that loads the mutated assembly
  ([stryker-net issue 3871](https://github.com/stryker-mutator/stryker-net/issues/3871): `Timed
  out waiting for coverage relay ack` in the log); mutants those tests cover then end as Timeout. Without the MTP
  runner the same tests run on VSTest, when the framework has a VSTest adapter (TUnit has none) and Stryker.NET can
  reach them there (xUnit v3's cannot: its mutants all survive, which is why progon chooses MTP for it).
- mutmut: configured by the project (`[mutmut] source_paths`); every measured mutant (killed,
  survived, timeout, no tests, ...) gets its source file and line, computed inside the runner
  with the image's python: the file from mutmut's own per-file data (`mutants/<file>.meta`), the
  line from the same data (mutmut 3.9 and 3.10 keep the span of source each mutant changes) or, without it
  (mutmut 3.8), from the diff `mutmut show` prints, found in the source within the definition the
  mutant's name means (a method in its class, a nested function in the function it is in, the
  comments above a function counted, a name defined more than once tried each). A mutant whose line
  cannot be told keeps its file, has line 0 and is named in a note of the summary with the reason
  (details in `locate-errors.txt`). Mutants a narrowed run did not select (listed by mutmut as
  `not checked`) are left out. The helper takes the diff of every measured mutant, killed ones included (one diff
  per mutant, in the phase `test: locating the mutants`, which grows with the number of mutants). A survived,
  untested or timed-out mutant keeps that whole diff in the report (`diff`, whatever its length), since `mutants/`
  does not outlive the run. A run stopped before `mutmut results` (its timeout, a cancel) keeps the place and the diff
  of the undetected mutants measured until then: while mutmut runs the helper takes them every 60 s, and once more
  at the stop, into `located-live.json` (periodic errors in `progon/loop-mutants.log`, stop errors in
  `locate-live-errors.txt`), from the `.meta` of the files
  mutmut mutates, with its exit code, which keeps a survivor whose `.meta` the stop cut or the export left out; a
  lookup that failed is tried again at the next take (mutmut's own lookup of each first, then `mutmut show`, 30 s
  each); one measured after the last take, or whose lookup failed, has none, said in a note. It needs a server that
  takes declared exports (mutmut's `.meta`). Only for a mutmut version whose `.meta` progon reads, and without `options.wrapper`. `show <run> --survived`
  and `--timeouts` print the lines it removes and adds under a mutant whose `source -> replacement` does not say all
  of it, `--json` the whole diff.
- mutmut, accepted survivors: a measured mutant whose diff is one hunk changing one stretch of its function gets a
  fingerprint from that hunk: the source lines from the first changed one to the last, whole, the unchanged ones
  between them marked, and the new lines (none for a removed line: an empty replacement). The column is not used
  (mutmut 3.8 has none). Its binding area is the function (`def` or `async def` not inside a function, from its
  first decorator to its end) with the path of compound statements it lies in, a class among them for a method: an
  edit of the function brings its accepted survivors back to the queue, an edit elsewhere in the file does not. A
  diff of several hunks, lines added apart from the removed ones, lines that are not the snapshot's, or a function
  that is not the one the mutant's name means (`x_<f>`: `f` in no class; `xǁ<C>ǁ<m>`: `m` right in the class `C`)
  give no fingerprint.
- Cosmic Ray, accepted survivors: a mutant (of the dump or of the session) whose diff is one hunk changing one
  stretch gets a fingerprint from that hunk, as mutmut's: the source lines from the first changed one to the last,
  whole, the unchanged ones between them marked, and the new lines. Its module path, with the workdir prefix, is
  read from the snapshot's root. Its binding area is the function its `start_pos` lies in (`def` or `async def` not
  inside a function, with the path of compound statements, a class among them for a method), or the file for a
  mutation outside every function (module level, a class body). A diff of several hunks, lines added apart from the
  removed ones, lines that are not the snapshot's, or a `start_pos` outside the changed lines give no fingerprint.
- mutmut, `--since`: mutmut has no diff mode, so progon selects by name: the changed lines of each `.py` file are
  mapped (Python's `ast` on the client) to the top-level functions and the methods of top-level classes they fall in,
  from the first decorator to the last line, and each becomes `<module>.x_<function>__mutmut_*` or
  `<module>.xǁ<class>ǁ<method>__mutmut_*`; removed or replaced lines belong to the function they were in in the base
  (its `ast`, from `git show`): a removed first decorator selects its function, a removed function selects nothing,
  not its neighbour; `<module>` is the path relative to `workdir` without `.py`, a leading
  `src.` and `__init__`, as mutmut names it. The granularity is the function: every mutant of a changed function is
  tested, also on its unchanged lines, and a function whose own lines did not change is not, even when the change
  alters what it does. A changed line outside every function (module-level code, a class attribute, a nested class)
  selects nothing; `since_granularity = "file"` selects every function of a changed file instead (`<module>.x_*` and `<module>.xǁ*`: of that module, not of its
  submodules; only a submodule named `x_...` would match too). A file, or its base, that the client's Python cannot
  parse is selected whole, with a note. Targets cannot be named with `--since`
  (narrow the change with `since_paths`). Patterns of files mutmut does not mutate (outside its `source_paths`, a
  test file) match nothing; when none matches, mutmut stops (`Filtered for specific mutants, but nothing matches`)
  and the run is "no mutant measured" with that reason (only that assertion with exit 1: a wrapper's 70/71 or another
  failure stays). With `--split` each pattern is a unit.
- mutmut, the live counter: mutmut's own `done/total` counts every mutant it generated in the package, also those a
  run with name patterns (targets, `--since`, a `--split` part, a pattern in `args`) does not measure. Once mutmut has
  generated its mutants (its first counter line), the runner asks mutmut's own code, on the interpreter of the
  `mutmut` launcher the run starts (as the version check finds it, below), what `mutmut run` measures: the patterns
  its `run` command parses from the run's arguments, and the mutants its selection takes from its per-file data (the
  files it mutates, in its mutants directory), taken only once that data holds as many mutants as the counter's total
  (a file read while mutmut rewrites it is read again). From then on `progon status` and the live lines count done,
  survived and the total over those mutants (what mutmut counts outside them is left out), and the estimate follows.
  The counter stays mutmut's own when the run has no pattern, with a `wrapper` (it may start mutmut in another
  directory, whose data the runner would not see), when the count cannot be made (the launcher's interpreter is not
  known, mutmut's code cannot be imported there, its data stays unreadable or short of the total, the patterns select
  nothing), or from the first line where the counts do not fit mutmut's (a count below zero, done above the
  selection).
- mutmut, a run that dies before `mutmut results`: progon declares mutmut's per-file data
  (`repo/<workdir>/mutants/**/*.meta`) for the results archive and reads each mutant's exit code there, as mutmut
  3.8.1, 3.9.0 and 3.10.0 map them; a mutant not checked is `Pending`, `result lost` (nothing shows its attempt did not
  start); M is the selected mutants of the files that arrived whole (a file skipped, changed while read, or cut, as
  mutmut writes it in place, leaves M unknown); a mutant without a line (3.8.1 keeps no span) is noted. The runner
  records the version of the `mutmut` it runs (`importlib.metadata`, by the interpreter its launcher names: `#!<python>`, or
  distlib's `/bin/sh` trampoline for a path with spaces or too long a line): another launcher, another
  version, or a server without declared exports, leaves the
  live counter, with one line. Only the `.meta` of the files mutmut mutates are its data: before the run the runner
  records them (`mutmut-sources.json`, mutmut's own `walk_mutatable_files()` by the same interpreter, run as a file
  outside the project so that a module of it named `mutmut` is not imported) and where they are
  (`mutmut-meta-dir.txt`, `<workdir>/mutants/`; without it, the declared export's), and a `.meta` of any other file under `mutants/` (one a project's
  tests keep, which mutmut copies there with `tests/`) is not read; nor does such a file skipped or changed while
  exported make M unknown (a directory not read that holds one of mutmut's does). Without that list (a `wrapper`,
  which may run mutmut elsewhere, or a walk that failed, its errors in `mutmut-sources-errors.txt`) every `.meta`
  under `mutants/` is read, with one line; a mutant name two of them give (or one of them and a take while mutmut ran
  of a file whose `.meta` was not read whole) is `Pending` (`result lost`) in the file its name makes, with no place,
  whatever their codes (which file's mutant it is cannot be told), and the run partial (a name outside the run's targets
  counts for nothing); a name `mutmut results` lists for two files (`src/calc/core.py` and `calc/core.py` make one
  name) is one such `Pending` mutant, its rows' statuses, place and change not given; the final lookup reads the same `.meta`
  as the stop's take, and a place, replacement or diff is a mutant's only from an entry of its own file.
- mutmut, a test process ended by a signal (`segfault`): by its exit code in the `.meta` of its own file, as the
  final lookup read it with the file at the end of the test stage (`located.json`, `code`; only from a mutmut
  version whose `.meta` progon reads, its channel enabled, neither record changed while read); without that code, as
  exported at the run's end, of the file the lookup found (without it, the `.meta` of the recorded list of mutmut's
  files; without that list, none. After a `--baseline-without` stage, whose mutmut rewrites the same `.meta`, the
  exported ones are never read for the test stage: only the lookup's code binds; without it, none;
  a name does not tell `src/calc/core.py` from `calc/core.py` or a copy; a copy's code alone binds nothing, one that
  disagrees makes the code unknown), SIGSEGV (`-11`), which mutmut
  never sends, makes the mutant `Pending`, `signal`; SIGKILL (`-9`) mutmut sends itself past its CPU limit, which
  the project's `timeout_multiplier` and `timeout_constant` set, so that mutant stays `RuntimeError` and the run warns
  that results may be affected by signal kills (as without the `.meta`). mutmut's own timeouts (`-24`, `36`) stay
  `Timeout`. No mutant is `Pending` for memory: an OOM kill of a test process is a SIGKILL like any other.
- mutmut, memory: when the kernel killed processes of the runner for memory, the summary's line
  `runner memory: peak X of Y, N process(es) killed for memory` ends with this advice (forkserver, memory, split;
  without forkserver when the run's mutmut already used `forkserver` or `spawn`). The process isolation is mutmut's
  own: the runner asks mutmut's config for it after the preparation (`prepare` may write it) and before `mutmut run`
  (not under a `wrapper`); when it is not known (a wrapper, the launcher's interpreter not found, a mutmut that could
  not read its config) the advice is conditional: if mutmut ran with its default `fork`, set `forkserver`.
  With `--baseline-without`, the advice uses the isolation of the stage where the memory journal places all the kills.
  When the journal cannot identify one stage, the advice is conditional. The runner gives mutmut's
  processes the highest `oom_score_adj`, so the kernel kills a mutant's process, not the runner: such a mutant is
  `RuntimeError` ("Mutation: a process killed for memory"). With mutmut 3.8.1's default `process_isolation = "fork"` the stats, clean-test and forced-fail
  pytest sessions run inside the `mutmut` process itself, and every mutant is an `os.fork()` of that grown process
  running a new pytest session. For a run killed for memory (OOM), set in the project's mutmut config
  (`[tool.mutmut]` in `pyproject.toml`, or `[mutmut]` in `setup.cfg`):

  ```toml
  [tool.mutmut]
  process_isolation = "forkserver"
  forkserver_warmup = "none"
  only_mutate = ["src/pkg/module.py"]
  pytest_add_cli_args_test_selection = ["tests/unit"]
  ```

  `forkserver` runs those sessions in forks that exit and forks the mutants from a small server; `"none"` keeps the
  server from importing the tests beforehand (the default, `"collect"`, runs `pytest --collect-only` in it).
  `only_mutate` (patterns ending in `*` or `.py`) limits which files are mutated; the other files are copied
  unchanged. `pytest_add_cli_args_test_selection` limits the tests of the stats run, the forced-fail run (the whole
  selection with `-x`, until a test calls mutated code) and the test listing. Mutant names (targets, `--since`) do not
  narrow generation or the stats run; they select the mutants and the clean-test run. A mutant whose process is
  killed by SIGKILL (the OOM killer among others) or SIGSEGV gets mutmut's status `segfault`. SIGKILL, which mutmut
  sends itself past its CPU limit, progon reports as `RuntimeError`; a SIGSEGV bound to the mutant by its exit code is
  `Pending`, `signal`, with the reason (the signal rule above). A `RuntimeError` is in the summary part of `N not measured (the tool's errors: progon show <run> --errors)`,
  `--errors` lists it with `(the tool gave no reason)`, and a run where no mutant was measured names it as
  `N RuntimeError (they crashed the tool's run)`.
- Cosmic Ray, in this order: `cosmic-ray baseline` (and its dump); only when it passed `cosmic-ray init`,
  `cr-filter-git` with `--since`, progon's copy of the kept results, `cosmic-ray exec`, `cosmic-ray dump`; with a
  configuration made from the project's own (read with Cosmic Ray's loader in the
  runner): `module-path` replaced by the targets, the distributor set to `local` (the run has no HTTP workers; a
  config that names another distributor gets a line in the stream), and with `--since`
  `filters.git-filter.branch` set to the tag `progon-since-base`. `cr-filter-git` keeps a mutation only on an added
  or changed line, so lines that were only removed select nothing (unlike mutmut's rule); it reads `git diff`
  headers as they are, so progon sets `core.quotePath = false` (non-ASCII names work) and refuses `--since` over a
  changed module whose path has a space, a tab, a quote, a backslash or a line break. The local distributor tests one mutant at a
  time, so `workers` is refused: divide a long run with `--split`. Cosmic Ray writes each mutation into the source file itself
  while that mutant's tests run; in progon that file is the run's own copy in the container, never the user's working
  tree. Cosmic Ray counts any failing test run as a
  killed mutant, so the baseline (the tests without a mutation) runs first; only a baseline that passed lets the run
  go on (Cosmic Ray's own exit is 0 also when the test command cannot start); when it fails the run stops there and
  its pytest `FAILED` lines are the failed tests (`initial-run`; Cosmic Ray keeps only stdout, so a runner that
  reports on stderr, such as unittest, gives one failure without names). The per-mutant `timeout` is the config's
  own; a mutant that ran past it is `Timeout`. Live progress reads the session every 2 s (Cosmic Ray prints
  nothing per mutant): done and total without the mutants `cr-filter-git` skipped, survivors as they come (`progon
  show <run> --survived` while it runs). Mutants outside the change are left out of the report, and the summary
  says how many. The session (Cosmic Ray writes each work item's result into it as it goes) is in the run's results
  (`results/cosmic-ray/cosmic-ray-session.sqlite`; with `--full --baseline`, the kept one): a run that died before
  the dump keeps the results the session holds, read from a copy of it (`data partial`; M is the session's work items
  without those `cr-filter-git` or another filter skipped), only from Cosmic Ray 8.9.0, the version whose session
  progon reads; a session of another schema or one that cannot be read gives no mutant, only why (`data none`),
  except the work items whose test runs the attempts name: those are `Pending`, `result lost`, M unknown. The runner checks the Cosmic Ray version before the run
  (`importlib.metadata`): with 8.9.0 and a `test-command` that is a string, progon follows each test run of a work
  item (`results/cosmic-ray/attempts.jsonl`, its start and end with the work item's job id, which progon's copy of the
  local distributor hands to the test command): a test process killed by a signal is `Pending`, `signal`, not
  `Killed` (Cosmic Ray counts any failing run as killed), and the run is `NOT GREEN (incomplete mutants)`; a run
  Cosmic Ray stopped for its own timeout stays `Timeout`; a run whose wrapper was killed with it and whose output is
  not `timeout` keeps its status, with the warning that results may be affected by signal kills. No status is set
  for memory: an OOM kill of a test process shows as its signal, the kill as an observation. Another version, or a
  `test-command` of another type, runs as before, with one line. A `--full --baseline` run keeps no result of a
  `Pending` mutant in the session: the next run tests it again.

### Mutation: a process killed for memory

The runner gives the mutation tool's process, and every process it starts, the highest `oom_score_adj` (1000), so
when the run's memory runs out the kernel kills a process of the tool's, usually the largest (a mutant's test process
that grew), not the runner. This is a preference of the kernel's choice, not a memory limit per mutant: the tool's own
coordinator is one of those processes too. When the tool's process ends by itself, the runner lives to its end and
the results are whole and complete but for the mutants whose tests died, the run is not an infrastructure failure for
the runner container's OOM mark (`docs/model.md`, "Stages"); otherwise it is, as before. The tool's process ending by
itself is an exit code of 128 or less: a wrapper (`options.wrapper`) or a shell that passes on its child's SIGKILL
exits 137, which counts as the tool killed. A wrapper that hides its child's end (always exits 0) hides it from
progon too. What a killed test process gives, per tool:

| Tool | A mutant's test process killed, the tool going on | The tool's coordinator killed |
|---|---|---|
| mutmut | the mutant gets mutmut's own status for the kill (`segfault`; for SIGKILL `RuntimeError`, a bound SIGSEGV `Pending`, `signal`), the others are measured; the kill is unbound to a mutant in the memory line | infrastructure failure; the results mutmut wrote until then are kept (`.meta`, the live take) |
| gomutants | `Pending`, `signal`, when the console's `INFRA ERROR` line binds the kill to one mutant; otherwise the tool's `RuntimeError` | infrastructure failure; results from the cache and the console where they were kept |
| Cosmic Ray | `Pending`, `signal`, from the attempt journal (the test command's negative return code) | infrastructure failure; the session holds the jobs done, the rest `Pending` |
| Stryker.NET | the tool's own status for a crashed test host (`RuntimeError` with Microsoft Testing Platform; with VSTest, the mutants of the group may be `Timeout`), with a warning; no kill is bound to a mutant | infrastructure failure; the first HTML report and the live channel's events recover what they hold |
| StrykerJS | `Pending`, `signal`, when the mutant's own `RuntimeError` names the signal; otherwise the tool's status | infrastructure failure; the plan and the events recover what they hold |

A `Pending` mutant whose tests died is not measured: the run is `NOT GREEN (incomplete mutants)`, or
`NOT GREEN (no mutant measured)` when no other mutant was measured (exit 1), and the
mutant is listed with `--errors`. Raise `memory_mib`, or narrow the run (`--split`, targets), to measure it.

### Incremental state

After a timeout or cancel, repeating the same mutation selection can reuse outcomes from the interrupted run.
This works for gomutants' cache, StrykerJS's partial incremental report and Cosmic Ray's session. The source
snapshot, selection, test settings and resolved runner image must match. An implicit retry of a gomutants or
Cosmic Ray run keeps its previous partition when an interrupted part or one of its completed siblings saved a
checkpoint. Changes to the image build inputs or the included Git history allow the planner to repartition.
Use `--split auto`
to plan the parts again. A StrykerJS group can reuse matching outcomes when the same selection is repartitioned.
An exact retry can carry verified Survived outcomes. The client skips missing, unreadable or oversized checkpoints,
then tries other matching checkpoints. It also skips cache entries whose checkpoint metadata cannot be decoded.
If a read failure or the remaining `snapshot.max_mib` budget prevents
reuse, the client says so and remeasures. The budget also applies to the merged checkpoint of a repartitioned retry.
StrykerJS also remeasures mutants whose results only reached the event stream
before the run stopped. If a group's part timed out, was cancelled or encountered an infrastructure failure, its
completed siblings can also supply checkpoints to retries with matching selections and resolved images. A completed
part's retained checkpoint can still be used when its old results directory is inaccessible.
`--fresh` ignores the checkpoint, and `incremental = false` disables the feature. Checkpoints follow the
retention of raw run results. mutmut and Stryker.NET have no interrupted-run resume support in progon.

To carry results across source changes, use `--full --baseline`, or `--full` with `options.baseline = true`.
`--baseline` with targets, `--since`, without `--full`, for a tool
that keeps no results (mutmut), or in a kind with `incremental = false` is a usage error (exit 64).

Every run starts in a fresh container, so a tool's own incremental file would be
lost with it. For adapters that declare one, progon keeps it in
`<home>/state/<project>/<kind>/` and gives it to the next `--baseline` run of the same project
and kind, so that run re-tests only what changed:

| Adapter | Kept file | Tool option | What the tool reuses |
|---|---|---|---|
| `gomutants` | `gomutants-cache.json` | `--cache <file>` | outcomes of mutants whose package source and covering tests are byte-identical to the cached run (`Cache: N mutant outcomes reused`) |
| `cosmic-ray` | `cosmic-ray-state/` | the session file of `cosmic-ray init` / `exec` and its file fingerprints, published as one entry | Killed results (a timeout is stored as killed and comes back as Timeout) of the same mutation (module, operator and its arguments, occurrence, position), only when no file of the prepared tree, no file mode and no setting changed (below) |
| `stryker-js` | `stryker-incremental.json` | `--incremental --incrementalFile <file>` | results of mutants whose code and covering tests did not change (`N of M mutant result(s) are reused`) |
| `stryker-net` | `stryker-net-baseline.json` | `--with-baseline` (disk provider, `<output>/baseline/progon/stryker-report.json`) | the status of a mutant with the same source text and mutator as one of the kept report, **also when a test that covers it changed** (below) |

**Baseline reuse takes Killed and Timeout results.** Before the baseline file goes into the snapshot, the client
removes other results from the run's copy (Survived, NoCoverage, errors, and gomutants' `LIVED`, `NOT VIABLE`,
`EQUIVALENT`), so the baseline measures those mutants again. Strengthening a test is the usual answer to a survivor,
and a tool may keep a survivor's verdict when only the tests changed (seen with StrykerJS; Stryker.NET does it by
design). The line before the run says how many were dropped (`incremental state: reusing ...; N kept result(s)
other than Killed and Timeout dropped, they are tested again`). A kept file that is not valid JSON is not sent:
the tool starts without it. The honest limit: a reused Killed result is the tool's own match. Stryker.NET matches
by source text and mutator only, so a test that was weakened or removed leaves a mutant `Killed` that it no longer
kills. gomutants matches the mutated file, the rest of its package and the files of its covering tests; a change
in another package that the code calls is outside those hashes, so a Killed outcome is reused across it. StrykerJS
re-tests a mutant whose code or covering tests changed, when its test runner reports which tests cover a mutant
(the Vitest and Jest runners do, the command runner does not: see StrykerJS's incremental limitations).
A `--full` run without `--baseline` can still reuse a compatible interrupted-run checkpoint. Use `--fresh`
when every mutant must be measured again.

- The file goes into the snapshot (`.progon-run/state/`), the runner copies it to
  `/work/results/progon/state/` before the test stage, and the tool reads and
  rewrites it there. An adapter may keep a directory instead of a file (a tool
  whose state is a tree, such as cargo-mutants' `mutants.out/`): it is kept, sent
  and replaced as a whole, and holds only directories and regular files, read
  without following any link. It is kept as generations
  (`<name>.d/g-<id>/` and the pointer `<name>.d/current`): a run publishes a new
  generation and switches the pointer by one rename, so the next run always finds
  a whole tree and a failed save leaves the previous one. A link or another kind
  of file in the kept tree stops the run (stage `snapshot`, exit 2) until it is
  removed, or the run uses `--fresh`. A run that reads a kept directory holds a
  shared lock on it (`<name>.d/lock`); an old generation is removed only under
  the exclusive lock, never while a run reads it.
- After the tool the runner lists every path of a state directory
  (`progon/state-manifest/`, each path followed by a NUL, so a name may hold a
  line break). The tree is kept only when exactly those paths
  arrived with the results: one the export left out (a link, a device, a
  `.netrc`, a file the VM side could not read) or a listing that failed keeps the
  earlier tree, per directory, and the summary says
  `WARNING: incremental state <name>/: not kept, ...`. Updating the baseline requires full collection of a run
  that finished without a timeout or cancellation.
- The kept state is uploaded with the sources and counts toward `snapshot.max_mib`:
  a run whose sources and kept state exceed it stops as soon as the copy goes over
  (stage `snapshot`, exit 2); raise the limit, or run with `--fresh`. Every kept file,
  also inside a directory, is checked like the sources: the configured netrc file
  (`run.netrc_file`) under any name stops the run (exit 64). It is kept again only after a run whose test stage finished
  with a report. A cancelled or timed-out run leaves the earlier baseline state and can
  retain its own checkpoint for an exact retry as described above.
- `--full --baseline --fresh` runs without the kept state; what that run writes is kept for the
  next one. `incremental = false` in the profile turns the mechanism off for the kind.
- A run that reuses state says so before it starts
  (`incremental state: reusing <file> from <dir> (--fresh ignores it)`), and
  `report.json` records it in `meta.state`.
- What counts as unchanged is the tool's own decision. A run that does not use state is kept from the project's
  own: StrykerJS gets `--incrementalFile` of a new file in the run's scratch directory (it has no option that turns
  a config's `incremental: true` off), so a config with `incremental: true` and an `incrementalFile` in the
  repository reuses nothing and its file is not rewritten; Stryker.NET's config has its `baseline` left out (above).
- Runs of one project and kind share the state.
- Each part of a `--full --baseline --split` run keeps its own state, in
  `<home>/state/<project>/<kind>/parts/<key of the part's selection>/`, so the
  parts do not overwrite each other's files. The same split of the same targets
  gives the same parts, so a repeated split reuses each part's state. A part with
  no state of its own yet starts from the project's unsplit state, if there is one, entry by entry: a part that kept one file but not a directory gets the directory from the unsplit state.

Stryker.NET (checked with 5.1.0): `--with-baseline:<ref>` turns on its since filter, which runs before the baseline
filter and ignores every mutant of a file that did not change since `<ref>`. So progon makes the git repository it
asks in the runner (git is needed in the image; without it the run fails, not a silent full run): an empty root
commit tagged `progon-baseline-root` as `<ref>`, and the tree as `prepare` left it on the branch `progon`, which
names the stored report, with `--version progon` (Stryker.NET 5.1.0 refuses a baseline without a project version).
Every file then differs from `<ref>`, every mutant is pending, and the baseline filter gives a mutant the kept
report's status for the same source text and mutator. Stryker.NET 5.1.0 saves the report keyed by each file's full
path but looks a file up by its path relative to the project under test (the report's `projectRoot`), so a report
it saved itself never matches; the client re-keys the kept report relative to `projectRoot` when it drops the
non-Killed results. A file outside `projectRoot` (another project of a solution) matches nothing and is tested
again. `git_history` is not needed. The project config's own `since` and `baseline` are turned off for the run
(it conflicts with `--with-baseline` otherwise).

Cosmic Ray's `init` always starts a session over (new job ids, every result cleared) and `exec` performs only the
work items without a result. So each `--baseline` run initializes a new session and progon copies into it, before the run, the
Killed results of the kept one for the same mutation, only when the run that measured them had the same
fingerprint: the sha256 and mode of every file of the tree as `prepare` left it (in the runner, before the
baseline), the text of every link (a link that leads out of the tree reuses nothing: it cannot be compared), the
run's settings (`image`, `install`, `prepare`, `env`, `workdir`, `config`, `args`, `python`, the fixtures), what
`prepare` exported through `$PROGON_ENV`, the Cosmic Ray and Python versions; `cosmic-ray-files.json` holds it, as
digests only (no setting or environment value is written into it). The session and fingerprints are saved together.
The first run after upgrading from a client that kept the two files separately measures the mutants again, since
those files may have come from different runs. Any change at all, also of a
module other than the mutated one (it may be what kills a mutant), a test or data, reuses nothing: the reuse is for
repeating a full run over the same tree. Baseline reuse measures survivors and all other outcomes again.
An exact retry after a timeout or cancel can also carry measured Survived outcomes. The baseline stream says
what was reused (`progon: N killed mutant result(s) of the kept state reused`) or what changed, and the summary
reports how many. Saving baseline state requires a successful baseline and a mutation test command that starts.
Cosmic Ray's own `cosmic-ray baseline` (the tests without a mutation) runs in every run, with or without `--baseline`.

mutmut keeps no state between runs. Its state (the `mutants/` directory with a
`.meta` file per source file and `mutmut-stats.json`) is not safe to reuse:
mutmut 3.8.1 drops a cached verdict when the mutated function's source or its test
configuration changes, not when a test changes, so a strengthened test would still
see the old survivors, which hides the very fix being checked.

### Splitting a mutation run

`--split N|auto` divides the run's units into N parts and starts one background run per
part, each its own grant with the kind's full budget (`cpu`, `memory_mib`,
`workers`) and its own fixtures (containers of that part's request, not shared between parts), as one group
(see [Split mutation runs](../README.md#output-contract) in the client README). The units are:

1. the targets the caller names, when there are any (StrykerJS with `--since`: the changed ranges replace
   named targets; Stryker.NET with `--since`: the spans of the changed lines within them);
2. otherwise, in a diff run (the default, or `--since`), what the change selects;
3. otherwise (`--full`), units the adapter lists from the snapshot, when it can do so without
   running the tool.

Parts are balanced by a weight per unit (source lines, or changed lines with
`--since`; a named target the lines of what it takes, as the table says): the heaviest
unit goes to the lightest part.
The same selection always gives the same parts. Fewer units than N is a usage error.

| Adapter | Named targets | A diff run (default, `--since`) | `--full` |
|---|---|---|---|
| `gomutants` | the package patterns, each weighed by the lines of the non-test `.go` files of the packages it matches (with `--since`, their changed lines); an import path, which only the go tool resolves, is not known (counted as 1, the run kept out of the estimate's history); ranged targets of one package are one unit, weighed by their selected lines, and each part keeps its own lines | packages with changed lines in non-test `.go` files; every part keeps `--changed-since` | packages under `workdir` that the selection's patterns (`./...`, `./dir/...`, `./dir`) match: directories with non-test `.go` files, without `testdata`, `vendor`, directories starting with `.` or `_`, and nested modules |
| `stryker-js` | the `--mutate` patterns, each weighed by the lines of the source files under `workdir` it takes less those a `!` pattern excludes (`file:first-last`: its lines); one that takes no such file (read from a directory above `workdir`) is not known; `!` exclusions go to every part | the `file:first-last` ranges | refused: the config's `mutate` set is not known without StrykerJS |
| `stryker-net` | the `--mutate` globs, each weighed by the lines of the `.cs`/`.fs` files it takes that may be the product's (not `obj`, `bin`, the test projects) less those a `!` glob without spans excludes; one that takes no such file is not known (a `file.cs:3-9` or `{a..b}` target is one unit, weighed by the lines its spans overlap); `!` exclusions go to every part | without named targets: each changed source file of the product with the spans of its changed lines that the profile's targets and the config's `mutate` take (not `obj`, `bin`, the test projects; narrowed by `since_paths`), weighted by changed lines; exclusions go to every part | refused: the mutated files follow from the project analysis |
| `mutmut` | the mutant name patterns, each weighed by the source lines of the functions and methods whose mutants it takes in the files mutmut mutates (its source paths, `source_paths`, else `paths_to_mutate`, else its guess, less what `only_mutate` and `do_not_mutate` keep out, read from the snapshot's `[tool.mutmut]` or `[mutmut]` as mutmut reads them; none known when they cannot be told), for any mutant number it matches (a pattern of one mutant, its function's; `x_f__mutmut_[2-9]`, those of `x_f`); not known (counted as 1, the run kept out of the estimate's history) for a pattern that takes no function read, may reach a file the client's Python cannot parse, neither has `__mutmut_` nor ends in `*`, ends in `*` with a `?`, a `[` or, after its first `*`, a digit (`x_*2*`: whether it takes a function may depend on the mutant's number), and a run (or a part) weighs each function its patterns take once, as mutmut selects each mutant once; each pattern keeps its whole weight for the split | the name patterns of the changed functions | refused: what is mutated follows from mutmut's configuration |
| `cosmic-ray` | the modules of the named paths, each once (a directory is its modules), weighted by non-blank lines | the changed `.py` files of the modules, weighted by changed lines; every part keeps `cr-filter-git` | the `.py` files of the config's `module-path` (`**/*.py`, names starting with `.` left out) less `excluded-modules`, weighted by their non-blank lines; empty files are no unit |

`--split auto` takes N from an estimate: the slowest seconds-per-unit of the last 5 usable runs
of the same project, kind and basis of weight (`since`, `lines`, the basis of named targets — `function-lines` for
mutmut, `package-lines` for gomutants, `file-lines` for Stryker.NET and StrykerJS, `explicit` for Cosmic Ray — or
`default`; they are not comparable: an earlier run of named targets recorded as `explicit` with 1 per target is not
used for mutmut, gomutants, Stryker.NET or StrykerJS; named gomutants packages with `--since` use `since-package-lines`,
and named mutmut patterns with configured source paths or file filters use `filtered-function-lines`).
The rate is multiplied by the selection's weight. A timeout, cancel or partial report with measured progress
and a known plan contributes the elapsed time divided by the fraction of weight actually measured.
Infrastructure failures and outcomes that cannot be attributed to tests do not contribute.
The weight of one run counts each function its mutmut patterns take once, each package its gomutants targets take once,
and each covered line of a Stryker.NET or StrykerJS file once, including overlaps between ranges and whole-file targets.
StrykerJS applies patterns in order. A later include can select a file again after a `!` exclusion, and each
split part preserves that order. A Stryker.NET glob with a character span weighs the span in every matching
product file.
`--split auto` counts the parts by each
pattern's own weight, the work the parts run apart, and says the estimate of the parts it plans. A mutmut pattern of some of a function's mutant numbers
(`x_f__mutmut_3`, `x_f__mutmut_[2-9]`) weighs the whole function but keeps its run out of the history.
Each part is aimed at 60% of `timeout_seconds`. Most selections use at most four parts. With located StrykerJS
mutants on unchanged files, progon counts mutants within each selected range and may use more parts.
It can divide a single file into contiguous line ranges while keeping a recorded mutant's entire span in
one range. A region whose mutant spans overlap across every possible cut stays together.
When a part relies on saved mutant spans, its selected sources must still match at snapshot time and after preparation.
If a selected source changes or disappears, the part stops before running StrykerJS.
One part left means one
plain run. Without such a run, at most 2 parts, said so.
Each run keeps the weight of its units in its `plan.json` (`work`) for the next estimate; a run with a unit whose weight was not known (`comparable: false`) is not used for it. A run (or
a part) estimated beyond `timeout_seconds` is warned about before it starts, with the limit
`limits.max_timeout_seconds`; nothing is invented when there is no earlier run.
An estimate beyond the representable range still takes the maximum useful split and warns about the timeout.
For named mutmut patterns, the runner must confirm the same source file set that the estimate weighed.
A different or missing set excludes the run from future estimates.

With the built-in StrykerJS command, a supported tool version and a configuration the client can inspect,
progon also checks the test plan immediately after the initial test run. If the planned tests exceed
the remaining run time at the observed duration and concurrency, it stops before testing mutants and reports
the projected time and number of parts, or asks for more time if a single mutant already exceeds the budget.
The projection assumes the selected tests run for their full observed durations. For matching literal file
and line selections, `--split auto` uses the saved mutant counts and setup time from the budget reporter.
The reporter measures mutation execution separately when it has a completion or an observed stop time.
The planner uses up to five comparable separate timings or budget projections. It keeps up to five legacy
timings that include setup as a fallback. A legacy run that measured both a larger share of its plan and more
mutants than the separate reference can estimate the unmeasured share. A larger complete legacy measurement
can also serve as the reference when the complete phase timing measured fewer mutants than the current
selection. A complete phase measurement covering every selected range makes a legacy reference unnecessary.
If that phase's saved coverage is stale, its timing represents only the share it tested, so a legacy
reference can estimate the rest.
With a qualifying legacy reference, each phase sample's share is capped by the size of its saved
plan relative to the current selection, whether the sample completed or stopped partway through.
Among qualifying legacy runs, the planner prefers the one that measured the most mutants, then the larger
share of its plan. The planner
subtracts the latest measured setup from the legacy run's whole duration, which includes preparation, and caps
the result at the test-stage duration when available. With only legacy timings, the planner also prefers
the sample that measured the most mutants, then the larger share of its plan.
A budget refusal without remaining time supplies a projection for legacy-only estimates. These projections
cannot displace the five most recent legacy measurements available to supplement separate timings. With no
separate timings, the planner uses the five newest legacy samples, including projections.
The planner looks for both types of timing in up to 50 recent entries for the same project, kind and runner options.
It can keep looking for legacy timings when all separate measurements are partial or cover smaller selections.
Once the separate timing window is full and includes a complete phase for the whole selection, it stops reading older reports.
It reads further back when it
still needs a complete plan for a selected range or has fewer than five comparable timing samples.
When the observed setup leaves too little time for one estimated mutant, automatic splitting keeps one run
and warns to raise the timeout. The check uses the per-tested-mutant rate of a complete phase even when the
planner blends that rate with a wider sample for the overall estimate. For the one-mutant check, partial
measurements and their reference are blended in seconds per tested mutant. When setup takes more time than it leaves for
mutations, automatic splitting uses the default cap of four parts. An explicit part count is still used as given.
When the planner has a more representative timing sample, a partial run's rate applies to the share it measured.
Among separate timings, the planner estimates the remaining share from the sample covering the most mutants,
then the largest fraction of its plan. A budget projection is ranked by the number of mutants whose
tests informed it. For older reports that omit this number, the planner uses the pending mutant count.
Saved rates without measured outcomes or a budget refusal that identifies scheduled work do not affect timing.
The planner spreads the projected execution time over the full historical census when sizing parts, including
locations with no test coverage. The per-scheduled-mutant estimate still informs the check that one mutant fits.
For a separate execution timing, the planner spreads the estimate over the full census, treating explicit
`NoCoverage` outcomes as having no execution cost and pending outcomes as potential work.
The complete plan supplies mutant locations for splitting, including for literal source names that begin with two dots.
When matching saved locations distinguish potential tests from `NoCoverage`, and the saved test input fingerprint
matches the current snapshot and runner settings, the planner can balance ranges by potential tests. Older reports
without the fingerprint and changed inputs use the full census to balance parts. Every selected location remains in a part.
A known mismatch uses the per-tested rate from separate timings and the per-scheduled rate from budget
projections to estimate execution time for the full census.
A group balanced by coverage checks the fingerprint again when taking each part's snapshot. If the test inputs
change during preparation of those snapshots, run the command again with the updated inputs.
The early check applies to the command runner, runs without test bail, and plans with one test per mutant
when no mutation checker can discard work. Use `--no-split` to run a selection as given with a warning
from available history.

Without `--split`, a run that has such an estimate beyond `timeout_seconds` and at least two units is divided
as `--split auto` would divide it, and says so in one line before it starts: `split into N parts: the estimate
exceeds the timeout (estimated ... in total, the largest part about ...); --no-split runs it as one`, with the parts'
warnings when even the most parts do not fit.
Its parts are a group like any other, and wait for capacity as the parts of `--split` do. Run in the foreground, it
stops as the one run it was asked as: Ctrl-C or SIGTERM, from before its first part starts to the end of its wait,
cancels every part started, releases their grants and waits for them to end; a part not started yet ends
cancelled without starting (a wait of `--split` leaves its parts running). `--split N` decides the
parts itself, and `--no-split` keeps the run whole (it is then only warned about); `--no-split` with `--split` is a
usage error. A run without an estimate, of one unit, or with `--baseline-without` (which `--split` refuses) stays
one run.

### Targets are checked first

Before any grant (and in `progon check`) the targets are matched against the snapshot's files. A target is read relative to `workdir` or to the repository.

| Adapter | A target is | Fails when |
|---|---|---|
| `gomutants` | `./dir`, `./dir/...`, `./...`, with or without `./`; a `.go` file stands for its package; `file.go:3-9` (lines) | no Go package of the snapshot matches (a directory with only tests is none). An import path (`example.com/m/p`) cannot be checked and goes through, except next to a ranged target. `file.go:3-9`: a glob or a package, line 0, first after last, a line past the end of the file, no such file, a `_test.go` file, a file the tool does not mutate (`testdata`, `vendor`, `_x.go`) |
| `stryker-js`, `stryker-net` | a path or glob (`**`, `*`, `?`, `{a,b}`), `!` exclusions; `file.ts:3-9` and `file.cs:3-9` (lines); `file.cs{1..5}` (stryker-net only: character offsets, not lines) | no file matches; all matches are excluded by the `!` patterns; only files the tool does not mutate match; the file exists but the profile's `exclude` keeps it out of the snapshot. stryker-net, `file.cs:3-9`: a glob, line 0, first after last, a line past the end of the file |
| `mutmut` | a mutant name pattern `pkg.module.x_func*` | the module is no Python module of the snapshot. A path is refused with the module name it stands for (mutmut names are not paths) |
| `cosmic-ray` | a module path: a `.py` file or a directory, relative to `workdir` or to the repository | no `.py` file of the snapshot under it; a line range or a glob (`module-path` takes neither) |

A failing check lists every bad target with files or modules that look like it. A mutation run that
measures no mutant anyway says why in the summary: no mutant generated, or how many were not
covered, ignored, did not compile, crashed, or were not run.

gomutants does not evaluate build constraints: a package whose files are all
excluded by constraints makes its part fail; name packages explicitly then. A part
whose targets yield no mutant is not green (no mutant measured), like a single run.

Splitting only helps when the quota grants the N requests at the same time. A part
the quota refuses fails at stage `quota`; with `quota_wait_seconds` (or `--quota-wait S`)
it waits for capacity instead, so the parts do not run at the same time. Without
either, the parts of `--split` wait up to 900 s, so a moment when every VM is busy
does not end half of the group. In both cases one run with
more workers in one grant is better. Every part also repeats the preparation (tool
install, build, and the tool's own initial test run where it has one), which one bigger
run does once.

### The mutmut wrapper (end-of-run fence)

`options.wrapper = ["sh", "scripts/guard.sh"]` for `mutmut` (needs `broker = true`; a fixture alone is not
enough): progon runs `<wrapper> -- mutmut run ...` with the original, unchanged tool argv after `--`. The wrapper
launches the tool, owns its PID and signals, keeps stdout/stderr flowing, and exits with the tool's code. A killed
worker of a mutant can leave work in flight in the request, so the wrapper ends the run like this:

1. the tool stops (or the guard stops it);
2. `progon-quiesce close`: atomic and final, after its ACK the broker refuses requests that create effects;
3. the project's own drain/reclaim of what it started;
4. `progon-quiesce wait [--timeout S]`: until no admitted request or preparation job is in flight;
5. the project's final verification, then `progon-quiesce verified` (refused unless nothing but the run container
   is left of the request's containers);
6. exit with the tool's code (`70` = the guard stopped the tool, `71` = the final verification failed).

After the test stage, progon reads the broker's record (`progon-quiesce status`): a missing `closed_at`,
`waited_ok_at` or `verified_at`, an uncertain fence (`uncertain` not null), or the wrapper's `70`/`71` fail the
stage `finalize`: verdict INFRASTRUCTURE FAILURE even when mutmut's exit code was 0, with the mutation statuses
still read from the run. A run timeout or cancel stops the container (SIGTERM, then SIGKILL after ~10 s): no step
can be relied on after it. `progon-quiesce` needs `python3` in the image; its calls and codes are in
[the end-of-run fence](../../server/README.md#the-end-of-run-fence-progon-quiesce) of the progon-server README. `verified` proves the order close, wait, verified and that the
wrapper reached it, not that the project's own verification was right.
