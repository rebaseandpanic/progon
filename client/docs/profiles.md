# Profiles

A profile describes one project: what to snapshot, which image runs the tests,
which fixtures they need, and one table per test kind. It is a TOML file named
`<project>.toml`, found through the profile search path (`progon help
configuration`; `./.progon/` is always searched) or given with `--profile FILE`
(any path, but the file name must be `<project>.toml`: `progon api unit --profile /path/to/api.toml`).
Run kind `unit` of it with `progon <project> unit`. A project cannot be named after a progon command
(`show`, `status`, `wait`, `cancel`, `list`, `check`, `update`, `version`, `help`): the loader refuses it.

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
the image when it does not have it yet (`prepare_image`); anything that downloads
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
| `dest` | `"."` | where it lands under `/work/repo` (unique per source) |
| `exclude` | `[]` | glob patterns; a pattern also excludes everything under a matching directory |

A snapshot holds tracked files plus untracked files that are not ignored
(`git ls-files -co --exclude-standard`). `.git`, `.owner`, `.mcp.json` and
`.netrc` are never included; symlinks are refused because the runner cannot
take them; files deleted in the working tree are left out. A git submodule is
not entered: its files come only from a `[[source]]` of its own (`repo` = the
submodule's directory, `dest` = its path). The run records each repository's
HEAD and whether it was dirty.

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
| `adapter` | string | required | stack adapters `go`, `dotnet`, `python`, `js`, `shell`; mutation adapters `gomutants`, `stryker-js`, `stryker-net`, `mutmut` (below) |
| `image` | string | required | runner image; the VM pulls it when it does not have it yet (`prepare_image`) |
| `prepare_image` | bool | true | progon-server pulls the runner image before start when the VM does not have it (`image`; without `image_setup` a cached image is answered at once, without waiting for another run's image preparation). `false`: no pull, the image must already be on every VM, else `start` is refused with `image_missing`; only for an image built or loaded on the VMs by hand that is in no registry the VMs can pull from |
| `cpu` | number | 2 | runner CPUs |
| `memory_mib` | int | 2048 | runner memory |
| `disk_gib` | int | 4 | disk allowance of the whole request |
| `network` | `"none"` / `"grant"` | `"none"` | `grant` gives the runner outbound network (downloads); fixtures and `broker = true` imply it |
| `netrc` | bool | false | the kind needs credentials for downloads (private Go modules, a private pip index or npm registry): progon sends the netrc file named by `run.netrc_file` / `PROGON_NETRC_FILE` of the machine running progon (`progon help configuration`), and the runner finds it as `$HOME/.netrc`. See "Credentials for downloads" |
| `runner_alias` | string | unset | a stable DNS name of the runner in the request network (`runner_alias = "itest-runner"`): containers the run starts through the broker (a compose stack) reach the runner by it, e.g. a service calling back the tests. Needs `network = "grant"` or the broker. The runner cannot `docker network connect` itself (the broker refuses it, `runner_protected`); put the stack in `$PROGON_NETWORK` instead: in the compose file `networks: { default: { name: "${PROGON_NETWORK}", external: true } }` (or `docker run --network "$PROGON_NETWORK"`) |
| `netrc_env` | table | `{}` | needs `netrc = true`: `NAME = "host"` exports `NAME` in the runner with the password the netrc holds for the machine `host`, for tools that read a token from the environment (npm: a project `.npmrc` with `_authToken=${NAME}`). The value is in the runner's shell and its children only, never in the plan or the logs; a host without a password is logged in `progon/netrc.log` and `NAME` is not exported by progon (a value it already has from `env` or the image stays). Kind entries merge over defaults |
| `port_relay` | bool | `false` | needs `broker = true`: the mapped-port relay. The broker publishes every container port on the VM's `127.0.0.1` only; the relay listens on the gateway IP of the request network at each port the run's own containers publish and forwards to it, so code that uses the Testcontainers address `<gateway>:<mapped port>` (the default `Host`) from inside the runner reaches the container. Only the run's own containers may connect. It runs inside the broker process and reserves no CPU or memory of the run's budget. Without it, reach a service by its network alias instead |
| `host_gateway` | bool | `false` | needs `broker = true`: `ExtraHosts: ["NAME:host-gateway"]` of a container the run creates is rewritten to the request network's gateway IP (with `port_relay`, the published ports of the run's containers are served there), so a sibling container can reach ports published by other containers of the run. Without it such a request is refused (`gateway_not_enabled`) |
| `git_history` | bool | `false` | puts the commit history of HEAD of the first source into the run as a git bundle, `/work/repo/.progon-run/history.bundle` (the snapshot has no `.git`). A script that needs commits (a merge-base or ancestor check) restores it: `git init -q && git fetch -q /work/repo/.progon-run/history.bundle HEAD && git update-ref HEAD FETCH_HEAD` in a scratch directory, or in the workdir. The bundle holds the committed history only; uncommitted changes are in the snapshot files as always |
| `internal_network` | bool | `false` | needs `broker = true` or a fixture: the run creates a network with no route out (`docker network create --internal`) and `$PROGON_NETWORK_INTERNAL` names it. Containers on it have no egress and no external DNS; they resolve each other and the fixtures placed there by name and `aliases`. The runner is never on it (it is on the request network, which has egress for downloads). See "Stubbing an external API" |
| `image_setup` | list of strings | `[]` | not with `prepare_image = false`: shell commands run as root on top of `image` to make the runner image (`["apt-get update && apt-get install -y poppler-utils qpdf"]`). progon-server builds it before the run, as the grant's own image (removed with the grant; the daemon's layer cache makes the next run fast). The build has the network when the kind does (`network = "grant"` or a broker), else none |
| `skipped` | `"warn"` / `"fail"` | `"warn"` | `fail` turns every skipped test into a failure, with its skip reason as the message, so a layer that skips when its environment is missing (an integration layer without its database) fails the run instead of passing quietly. Test kinds only |
| `skipped_allow` | list of strings | `[]` | with `skipped = "fail"`: globs on a test's name or `suite/name` that may skip |
| `ignore_tests` | list of strings | `[]` | globs on a test's name or `suite/name`: matching tests are left out of the results (a precondition marker that always passes would make a run without a real test look green); the summary says how many were not counted. Test kinds only |
| `timeout_seconds` | int | 1800 | how long the runner container may run, 60..86400; waiting for a grant, image preparation, the upload and collecting the results come on top |
| `test_timeout_seconds` | int | 600 | below `timeout_seconds`; each adapter applies it its own way: Go `go test -timeout`; .NET the hang timeout (on MTP only with the HangDump package); Python per file or per discover run (needs `timeout` in the image), pytest only with `timeout_plugin`; shell per script (default of `script_timeout_seconds`, needs `timeout` in the image); JS does not use it |
| `quota_wait_seconds` | int | 0 | wait this long for capacity instead of failing at once (default 0; the parts of `--split` wait 900 s unless this or `--quota-wait` is set). The wait ends at once when every VM refused the budget as beyond its capacity and none was unreachable, unanswered or draining |
| `progress_interval_seconds` | int | 15 | live poll interval, 1..30 |
| `workdir` | string | `"."` | directory under `/work/repo` where commands run |
| `env` | table | `{}` | environment of every stage; kind entries are merged over defaults. Not `R`, `P`, `W`, `HOSTNAME`, a `PROGON_*` or a `progon_*` name: those are the runner script's own (also for `netrc_env`) |
| `prepare` | list of strings | `[]` | commands run in `workdir` after fixtures, before tests (stage `preparation`), after the adapter's own preparation (e.g. Go's `go mod download`). Each runs as `sh -c "set -u; cd <workdir> && <command>"` with the run's environment; the first one that fails stops the stage. Output goes to `progon/preparation.log`. Each command has its own shell, so what it exports is lost; to hand a value to the tests, append `NAME=value` to the file `$PROGON_ENV` (`echo "IMAGE=$ref" >> "$PROGON_ENV"`): when the stage ends, every such line (one per line, no newlines in a value, a valid variable name) is exported for the tests, except the names the profile may not set either (`R`, `P`, `W`, `HOSTNAME`, `PROGON_*`, `progon_*`, and with `buildkit = true` `BUILDX_BUILDER`, `BUILDX_CONFIG`), which are skipped with a line in `progon/preparation.log` |
| `broker` | bool | false | give the runner the request's Docker broker (the `docker` CLI with the compose plugin) without fixtures; fixtures imply it. `docker image save` works for images the request pulled or built (or uses); `docker load -i x.tar` (an OCI image layout, as `docker save` on the VMs writes) loads its images as the request's own |
| `broker_cpu`, `broker_memory_mib` | number, int | 0 | room in the request for the containers and image builds the run starts itself through the broker (`docker run`, `docker compose`, `docker build`), beyond the runner and the fixtures; needs `broker = true` or a fixture |
| `broker_refusal` | `"report"` / `"fail"` | `"report"` | needs `broker = true` or a fixture: what a request the broker refuses does to the run. `report` lists it in the summary; `fail` stops the run at the first one and fails it as an infrastructure failure. See "Broker refusals" below |
| `buildkit` | bool | false | needs `broker = true` (or a fixture): the request's own BuildKit daemon, so `docker buildx build` has BuildKit features (OCI exporter, provenance and SBOM attestations). See "BuildKit" below |
| `buildkit_cpu`, `buildkit_memory_mib` | number, int | 1, 1024 | with `buildkit = true`: the daemon's CPUs and memory (memory ≥ 256), added to the request's budget; every RUN step of a build runs within them |
| `nuget_cache` | bool | false | start from a copy of the progon-server shared NuGet cache (.NET); the VM's operator fills it, a run's restored packages never go back into it |
| `pids_limit` | int | progon-server default (2048) | runner PID limit, 32..2048 (the server default is 2048: 4 mutation workers plus a browser need far more than 512; `spawn ps EAGAIN` in a log means this limit) |
| `incremental` | bool | true | keep the tool's incremental state between runs, for adapters that have one (see "Incremental state"); false runs the tool without it |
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

### Broker refusals

The broker refuses what a run may not do on a shared VM (`--network host`, sysctls, privileged
options, unsupported endpoints) with an error code, an HTTP status and a reason. progon reads the
grant's diagnostics during the run (at most every 30 seconds) and once more after it releases the
grant; routine refusals (the Docker CLI's ping, a client that went away, the `not_found` before a pull
or a network create) are never counted. With `broker_refusal = "report"` (the default) refusals are
listed (`broker refused N request(s) ...`) and the run goes on to its own verdict. `progon show <run> --infra` also prints the
message of the latest refusal of each code, e.g. `image_build_failed 503, latest: POST /build: Image build
failed: <the build's error>` for a `docker build` through the broker that failed. Code under test that
retries a refused request then keeps the run going until `timeout_seconds`. With
`broker_refusal = "fail"` the first refusal stops the run, as `progon cancel` does (the grant is
released), and the verdict is an infrastructure failure, exit 2:
`infrastructure failure: stage=<stage> reason=broker refused unsafe_network 403: POST /containers/create:
Host networking is forbidden log=<stage log>`, the stage being the runner stage (`fixture`,
`preparation`, `test`, ...) the run was in when the broker refused; its log shows what the code did about it. A refusal that comes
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
(`progon <project> image --keep`).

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
`--profile FILE` and `--baseline-without PATCH` are run options; mutation kinds also take `--since REF` and
`--split N|auto` (below). Any other `--...` before `--` is refused, so an argument of
the tool that starts with `--` goes after `--` (`progon api unit -- --filter-class Ns.FooTests`). The rest is
narrowing, interpreted by the adapter and limited by its `selection.allow` where the adapter has one (shell and
mutation adapters take targets only).

`--baseline-without PATCH`: after the test stage the runner reverts PATCH on the snapshot (`git apply -R` from
the snapshot root when the image has git, else `patch -R -p1`, so the patch is relative to the snapshot root
and must revert cleanly) and runs the same selection again; the baseline holds when the run is green with
the patch and red without it (`BASELINE NOT CONFIRMED`, exit 1, otherwise). Not with `--split`.

## Go adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `parallel` | go default | `go test -p` (use 1 for a shared database) |
| `flags` | `[]` | fixed extra `go test` flags, e.g. `["-race"]`; not `-json`, `-timeout`, `-p` |
| `mod_download` | true | run `go mod download` in preparation, before the profile's `prepare`, when there is a `go.mod` and no `vendor/`. For a module without a complete `go.sum`, set it to false and put `go mod tidy` in `prepare` |
| `goflags` | unset | `GOFLAGS` |
| `wrapper` | `[]` | a command that runs `go test` for progon, e.g. `["sh", "scripts/harness.sh"]`: progon runs `<wrapper> go test -json -timeout ... <flags> <packages>` in `workdir`, with its usual narrowing and report. The wrapper prepares what the tests need (a compose deployment through the broker placed in the runner's network `$PROGON_NETWORK`, e.g. compose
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

Packages are read from the project file named by `project`, or from the
project files, `.props` and `.targets` under the solution's or the
directory's folder, with the `Directory.Build.*`/`Directory.Packages.props`
files above it. xUnit v3 and MSTest/NUnit projects in one MTP run are
refused: point `project` at one framework's projects. Needs an image with the
.NET 10 SDK or later. A VSTest project under an MTP `global.json` fails with
the projects named.

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `project` | none | project, solution or directory, relative to `workdir` |
| `configuration` | dotnet default | `--configuration` |
| `restore` | true | `dotnet restore` in preparation, then `--no-restore` |
| `runner` | `"auto"` | `"auto"`: MTP when the `global.json` says so, else VSTest; `"vstest"` or `"mtp"` to force one |
| `args` | `[]` | extra `dotnet test` arguments; not `--logger`, `--results-directory`, `--filter`, `--blame-hang-timeout`, `--report-trx`, `--report-xunit-trx`, `--hangdump*`, `--ignore-exit-code` |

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

## Python adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"unittest-files"` | `unittest-files`: each matching file runs on its own (`python3 <file> -v`, the file calls `unittest.main()`); `unittest-discover`: `python3 -m unittest discover` (narrowed: `python3 -m unittest -v <names>`; a test with a docstring is named by its id, a test that writes to stderr is still read, and a run where unittest's `Ran N` exceeds the tests read fails as `(unparsed tests)` instead of staying green); `pytest`: `python3 -m pytest -v` with a JUnit report |
| `start` | `"."` | directory searched for test files (files and discover modes) |
| `pattern` | `"*_test.py"` (files), `"test*.py"` (discover) | file name pattern |
| `python` | `"python3"` | interpreter |
| `args` | `["-v"]` (files), `[]` otherwise | extra arguments of each test command |
| `timeout_plugin` | false | pytest only: pass `--timeout=<test_timeout_seconds>` (needs pytest-timeout) |

`test_timeout_seconds` bounds each file in `unittest-files` mode and the whole
discover run (with `timeout` from coreutils or busybox when the image has it);
the test running at that moment is reported as `timeout`. A file that fails
before running its tests (e.g. an import error) is a `(file)` failure with the
cause; a file that executed no test that was not skipped adds a skipped
`(file)` record, so it never counts as passed.

`[kind.X.selection]`: `default` (paths), `allow` (`"paths"`, `"-k"`; `-k` needs pytest). What a positional
target is depends on `mode`: pytest takes node ids (`tests/test_a.py::test_x`) and paths; `unittest-discover`
takes test names (`tests.test_a.TestA.test_x`); `unittest-files` takes files or directories. `"paths"` in `allow`
admits all of these.

## JS/TS adapter keys

`[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `runner` | `"vitest"` | `vitest` (verbose + JUnit reporters) or `jest` (`--verbose --json`) |
| `install` | `"npm ci --no-audit --no-fund"` | dependency installation in preparation; `""` skips it. The npm cache lives under `/work/.progon/npm`; installing needs `network = "grant"` |
| `args` | `[]` | extra runner arguments |

`[kind.X.selection]`: `default` (file filters), `allow` (`"files"`, `"-t"`).
Narrowing: `progon <project> <kind> src/lib/ -t 'renders'`.

The runner's own per-test timeout applies (vitest and jest have one in their
configuration); `timeout_seconds` bounds the whole run. vitest's verbose output
does not list skipped tests, so live progress counts them only at the end.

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
failed, with `<skipped>` was skipped. Not green:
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
--survived`), and no score threshold is applied. Live progress is
`mutation: <done>/<total> mutants, <n> survived, ~<time> left`.

Common `[kind.X.options]`:

| Key | Default | Meaning |
|---|---|---|
| `workers` | from the grant | tool parallelism; by default `min(max(1, floor(cpu)), max(1, floor(memory_mib / worker_memory_mib)))` of the runner |
| `worker_memory_mib` | per adapter (512–1024) | memory one worker needs, for the default above |
| `install` | per adapter | shell command in preparation that installs the tool; `""` when the image has it |
| `args` | `[]` | extra tool arguments |
| `since_paths` | `[]` | with `--since`: only the changes under these directories or globs (`["src/"]`, `["packages/*/src/**"]`, relative to the repository or `workdir`) are mutated, so docs, tests, configs and tooling of the repository are not targets, and `--split` divides only the product's own files. A change set with nothing under them fails at once |

A mutation kind takes the run keys of any kind: `[[kind.X.fixture]]`, `prepare` and `env` work as in a test
kind, so the tests the tool runs reach a database the same way the integration kind's do (a fixture, migrations
in `prepare`, `TEST_DATABASE_URL` in `env`). The fixtures are started before the tool's install and the
profile's `prepare`, and live until the run ends; every mutant's tests use the same fixtures, so tests that share
a database need `workers = 1` (and for Go, `-p=1` in `GOFLAGS`).

Narrowing arguments are the tool's targets (below). `--since REF` limits the
run to lines changed since the fork point of REF (`git merge-base REF HEAD`,
working tree included; the profile must have one `[[source]]` at `dest = "."`).
A moved file (`git mv`, found by git's rename detection) counts only the lines
`git diff --find-renames` reports changed in it; one moved without an edit has none.
The rebuilt base below keeps the file at its old path, so a tool that asks git for the
diff sees the move as it is in the repository, not as a new file.

For a tool that reads the change from git (`gomutants`, `stryker-net`), the runner
builds a throwaway git repository around the snapshot (git is needed in the image).
Stage `since`, before fixtures and `preparation`, reverts the change on the snapshot
as uploaded; a change that does not revert fails the run there as an infrastructure
failure, with git's error in `progon/since.log`. Stage `since-repo`, after
`preparation`, commits the base (tag `progon-since-base`) and the change on top of it,
both with what `prepare` did to the tree: a file `prepare` rewrites (a package
reference, generated code, build output) is not part of the change unless the change
touched it too, and then the change is its base version against its prepared one.

| Adapter | Install default | Targets | `--since` | Own keys |
|---|---|---|---|---|
| `gomutants` | `go install github.com/gomutants/gomutants@<version>` | package patterns, default `./...`; `file.go:first-last` lines (below) | `--changed-since` on a git repository rebuilt in the runner (needs git in the image) | `version` (default `v0.7.3`; needs Go 1.26+) |
| `stryker-js` | `npm ci --no-audit --no-fund` | `--mutate` patterns (JS/TS files, and `.html`, `.htm`, `.vue`, `.svelte` for their inline scripts) | changed source lines as `--mutate file:a-b` (test files left out) | `command` (default `["npx", "--no-install", "stryker", "run"]`; a project wrapper, e.g. `["node", "scripts/mutation-diff.mjs"]`, gets the config file, `--concurrency`, `--reporters`, `--incremental` and `--mutate` as Stryker would), `config` (config file), `report` (default `reports/mutation/mutation.json`, the path the config writes), `force` (`--force`: test every mutant and rewrite the incremental file) |
| `stryker-net` | `dotnet tool restore` (a pinned tool manifest) | `--mutate` globs | `--since:` on a rebuilt git repository | `command` (default `["dotnet", "stryker"]`), `config_since` (`"off"`: a run without `--since` uses the project's `stryker-config.json` with `since.enabled` turned off, the rest of the config (unit filter, exclusions) unchanged. Without it a config that has `since.enabled = true` fails the run: no git repository outside `--since`. The config must be plain JSON, no comments) |
| `mutmut` | `pip install --user mutmut==3.8.1` | mutant name patterns, e.g. `pkg.mod.x_func*` | not supported (no diff mode) | `python`, `wrapper` (a command that launches mutmut under the end-of-run fence, see "The mutmut wrapper") |

Notes per tool:
- gomutants: progress from `-v`; its report keys files by base name, progon takes the
  path from the mutant id. Its incremental cache is kept between runs (below); with
  `incremental = false` it is `--cache=off`. Live progress counts only the mutants
  tested in this run, not the outcomes taken from the cache.
- gomutants, `file.go:first-last` (lines, 1-based, inclusive; several = several targets): gomutants has
  no filter by line, only `--changed-since`, which keeps a mutant when git reports its start line as added
  or changed. progon runs the file's package with `--changed-since` a synthetic base that differs from the
  snapshot on exactly the selected lines (stages `since` and `since-repo` as above, git needed in the image;
  the base is only diffed, never built). The other targets of the run select every line of their packages'
  non-test `.go` files; with `--since` only the selected lines that changed stay. A mutant that starts
  before the range is not kept even when it reaches into it (a removed `if` block counts on the `if` line).
  Stage `since-repo` runs gomutants' own `git diff` and fails when it reports other lines than the selected
  ones (a selected file that `prepare` rewrites). The summary names the selected lines.
- StrykerJS: reporters are set to `json,progress-append-only` for the run. Its Vitest runner runs the tests in
  the pool its own option `vitest.pool` names, `threads` by default, while Vitest itself defaults to `forks`: a
  test that passes under `vitest` and fails in the initial test run may depend on its process (observed: a test
  that sets `process.env.TZ` at run time got UTC offset 0 under `threads`). Set `vitest: { pool: 'forks' }` in
  the Stryker config to run the tests as Vitest does.
- Stryker.NET: runs in `workdir` (the test project). It prints no progress to a
  non-terminal; progon reads its `--log-to-file` log, so live progress shows done/total
  without survivors. `--mutate` patterns (targets, and with `--since` and `since_paths` the
  changed files) are handed over as absolute container paths (`/work/repo/src/Auth/X.cs`):
  Stryker.NET matches a pattern against a file's full path or its path relative to the
  directory of the project it mutates, which it resolves itself (test project references,
  `project`, a solution), so a repository- or workdir-relative path matches only when the
  project happens to sit there. A target is anchored where progon found it (the workdir, or
  the directory above it that holds the file). `--since` takes the changed `.cs`/`.fs` files
  of the whole snapshot (not `obj/`, `bin/`; narrowed by `since_paths`), since the project
  under test is next to the test project. Stryker.NET applies the mutate filter only after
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
  runner is Stryker.NET's own choice: VSTest by default; Microsoft Testing Platform only when the profile asks for it (`args = ["--test-runner", "mtp"]`, with a
  test project that runs on MTP). Stryker.NET 5.x on MTP with per-test coverage marks every later test Dubious once
  one test times out while coverage is captured, or a test starts a child process
  ([stryker-net issue 3871](https://github.com/stryker-mutator/stryker-net/issues/3871): `Timed
  out waiting for coverage relay ack` in the log); mutants those tests cover then end as Timeout. Without the MTP
  arguments the same tests run on VSTest.
- mutmut: configured by the project (`[mutmut] source_paths`); survivors get their file
  line from `mutmut show`, computed inside the runner with the image's python. Mutants a
  narrowed run did not select (listed by mutmut as `not checked`) are left out.

### Incremental state

Every run starts in a fresh container, so a tool's own incremental file would be
lost with it. For adapters that declare one, progon keeps it in
`<home>/state/<project>/<kind>/` and gives it to the next run of the same project
and kind, so that run re-tests only what changed:

| Adapter | Kept file | Tool option | What the tool reuses |
|---|---|---|---|
| `gomutants` | `gomutants-cache.json` | `--cache <file>` | outcomes of mutants whose package source and covering tests are byte-identical to the cached run (`Cache: N mutant outcomes reused`) |
| `stryker-js` | `stryker-incremental.json` | `--incremental --incrementalFile <file>` | results of mutants whose code and covering tests did not change (`N of M mutant result(s) are reused`); progon first drops the kept `Survived` and `NoCoverage` results so they are tested again (below) |

- The file goes into the snapshot (`.progon-run/state/`), the runner copies it to
  `/work/results/progon/state/` before the test stage, and the tool reads and
  rewrites it there. It is kept again only after a run whose test stage finished
  with a report; a run without one (the tool failed, the run was cancelled or
  timed out) leaves the earlier state.
- `--fresh` runs without the kept state; what that run writes is kept for the
  next one. `incremental = false` in the profile turns the mechanism off for the kind.
- A run that reuses state says so before it starts
  (`incremental state: reusing <file> from <dir> (--fresh ignores it)`), and
  `report.json` records it in `meta.state`.
- What counts as unchanged is the tool's own decision.
- Runs of one project and kind share the state; a narrowed run records what it ran.
- Each part of a `--split` run keeps its own state, in
  `<home>/state/<project>/<kind>/parts/<key of the part's selection>/`, so the
  parts do not overwrite each other's files. The same split of the same targets
  gives the same parts, so a repeated split reuses each part's state. A part with
  no state of its own yet starts from the project's unsplit state, if there is one.

StrykerJS can keep a survivor's verdict when only the tests changed (seen on a module-level mutant: the new
killing test left it `Survived` in the incremental run, a fresh run reported it `Killed`). Strengthening a test is
the usual answer to a survivor, so before each run that uses the kept file progon removes its `Survived` and
`NoCoverage` mutants (the `node` of the image does this;
the run's log says `progon: N surviving mutant(s) of the kept state are tested again`). Killed results are kept: a
killing test that was removed is still noticed by Stryker. `--fresh` and `force = true` test everything.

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
   named targets; Stryker.NET keeps the named targets and their `--since:`);
2. otherwise, with `--since`, what the change selects;
3. otherwise, units the adapter lists from the snapshot, when it can do so without
   running the tool.

Parts are balanced by a weight per unit (source lines, or changed lines with
`--since`; 1 for each named target): the heaviest unit goes to the lightest part.
The same selection always gives the same parts. Fewer units than N is a usage error.

| Adapter | Named targets | `--since` | No targets |
|---|---|---|---|
| `gomutants` | the package patterns; ranged targets of one package are one unit, weighed by their selected lines, and each part keeps its own lines | packages with changed lines in non-test `.go` files; every part keeps `--changed-since` | packages under `workdir` that the selection's patterns (`./...`, `./dir/...`, `./dir`) match: directories with non-test `.go` files, without `testdata`, `vendor`, directories starting with `.` or `_`, and nested modules |
| `stryker-js` | the `--mutate` patterns; `!` exclusions go to every part | the `file:first-last` ranges | refused: the config's `mutate` set is not known without StrykerJS |
| `stryker-net` | the `--mutate` globs (a `file.cs:3-9` or `{a..b}` target is one unit); `!` exclusions go to every part | the changed `.cs`/`.fs` files of the whole snapshot (not `obj`, `bin`; narrowed by `since_paths`), weighted by changed lines; every part keeps `--since:` | refused: the mutated files follow from the project analysis |
| `mutmut` | the mutant name patterns | not supported | refused: what is mutated follows from mutmut's configuration |

`--split auto` takes N from an estimate: the slowest seconds-per-unit of the last 5 finished runs
of the same project, kind and basis of weight (`since`, `lines`, `explicit` or `default`; they are not
comparable) that had no failed stage and measured at least one mutant, times the weight of the units. Each
part is aimed at 60% of `timeout_seconds`; at most 4 parts, never more than units. One part left means one
plain run. Without such a run, at most 2 parts, said so.
Each run keeps the weight of its units in its `plan.json` (`work`) for the next estimate. A run (or
a part) estimated beyond `timeout_seconds` is warned about before it starts, with the limit
`limits.max_timeout_seconds`; nothing is invented when there is no earlier run.

### Targets are checked first

Before any grant (and in `progon check`) the targets are matched against the snapshot's files. A target is read relative to `workdir` or to the repository.

| Adapter | A target is | Fails when |
|---|---|---|
| `gomutants` | `./dir`, `./dir/...`, `./...`, with or without `./`; a `.go` file stands for its package; `file.go:3-9` (lines) | no Go package of the snapshot matches (a directory with only tests is none). An import path (`example.com/m/p`) cannot be checked and goes through, except next to a ranged target. `file.go:3-9`: a glob or a package, line 0, first after last, a line past the end of the file, no such file, a `_test.go` file, a file the tool does not mutate (`testdata`, `vendor`, `_x.go`) |
| `stryker-js`, `stryker-net` | a path or glob (`**`, `*`, `?`, `{a,b}`), `!` exclusions; `file.ts:3-9` and `file.cs:3-9` (lines); `file.cs{1..5}` (stryker-net only: character offsets, not lines) | no file matches; all matches are excluded by the `!` patterns; only files the tool does not mutate match; the file exists but the profile's `exclude` keeps it out of the snapshot. stryker-net, `file.cs:3-9`: a glob, line 0, first after last, a line past the end of the file |
| `mutmut` | a mutant name pattern `pkg.module.x_func*` | the module is no Python module of the snapshot. A path is refused with the module name it stands for (mutmut names are not paths) |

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
