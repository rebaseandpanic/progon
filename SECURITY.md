# Security

## Trust model

progon shares test VMs between trusted agents. It is not a sandbox for
untrusted code.

- ssh access to the progon-server user on a VM is the trust boundary. That user
  has access to the host's Docker daemon, and Docker access is root on the
  host.
- Anyone who can start a run can run any code in the run container and, with
  the broker, start containers on the VM within the grant's limits.
- Runs of different agents on one VM are separated by Docker, by labels and
  names per grant and by the broker's policy, not by a stronger isolation
  boundary.
- The VMs are trusted with the client too. A `progon.pyz` client replaces
  itself before a run with `<vm.root>/dist/progon.pyz` of a VM that names a
  newer version in `hello`, and executes it: whoever can write that file on any
  configured VM, or answer `hello` in its place, runs code as the user on every
  such client. Nothing verifies a signature. `PROGON_NO_AUTO_UPDATE=1` turns
  the replacement off; a client installed as a package (`uv tool install
  progon`, `pipx install progon`) never replaces itself from the VMs and only
  names its upgrade command.
- The source store, where a root enables it, is shared by every grant of the
  roots that name it: a grant learns from `source-ask` whether the store holds a
  content of a given sha256, so whoever can acquire a grant can tell whether a
  file with known bytes was sent by another grant, of any project. Every file
  of the snapshot goes there, `.progon-run/history.bundle` included (the
  project's git history, sent when the profile sets `git_history`). The
  contents stay after their grant ends: up to `source_keep_seconds` after their
  last use (a day by default), unless evicted sooner, or until the operator
  removes the store's directory (with no grant of its roots live). The store
  draws no new confidentiality boundary: its files belong to the server's SSH
  user, as the roots of that user and their grants' `repo/` do, and whoever can
  act as that user reads them all. The contents are never mounted into a
  container: a tree is copied out of the store, its bytes checked against their
  sha256, into the grant's own `repo/`; a content that does not match is moved
  to the store's `quarantine/`. A root that must not share sources keeps
  `source_store_enabled` false, its default.

## What a run is hardened against

These are what the code does today; they limit mistakes and accidents of
trusted users, not a determined attacker with a shell on the VM.

- **Run container.** Started with `--cap-drop ALL`, `--security-opt
  no-new-privileges`, the runner uid and gid from `server.toml`, a memory limit
  with no extra swap, a pids limit and no core dumps
  (`server/progon_server/runs.py`).
- **Network only on request.** The run container is on network `none` unless
  the profile asks for the grant's own network (`network = "grant"` or the
  broker).
- **Docker through a per-grant broker.** With `broker = true` the run gets no
  Docker socket of the host, only the grant's broker. Every request goes
  through an allow-list, anything else is refused (`unsupported_endpoint`);
  objects of other grants look absent; containers it creates get at most five
  of Docker's default capabilities (`CHOWN`, `DAC_OVERRIDE`, `FOWNER`,
  `SETGID`, `SETUID`) less what they drop, and only `SYS_CHROOT` and
  `SYS_PTRACE` may be added; a bind may only name a path below the
  workdir's `repo/` or `results/`, and the daemon resolves it again at
  every start inside a volume of that very directory, which the run
  container holds as a mount point of its own and cannot replace (and the
  server no longer replaces it once that container exists), so a path
  swapped after create reaches neither the host nor the rest of the
  workdir (`home/` with the netrc); they get
  `no-new-privileges` unless the caller opts out of it, and stay within the
  grant's CPU and memory; privileged exec is refused
  (`server/progon_server/broker/policy.py`). The broker's socket is mode 0660,
  of the server's uid and primary group, so other users of the VM cannot
  drive a grant's broker (`server/progon_server/broker/serve.py`).
- **Project image builds.** A kind with `image_build` runs the project's
  Dockerfile on the VM: the same trust as `image_setup` and a run's BuildKit
  daemon. Each folder is built by a rootless BuildKit daemon in a container of
  its own, `pg-<12>-imgbuild`, run as the runner's uid and gid from
  `server.toml` (never 0) with the runner user's subordinate ids, so a `RUN`
  step as root is the runner's uid on the host, never the host's root. The
  container has the CPU and memory of the grant that builds, a pids limit, all
  capabilities dropped but `SETUID` and `SETGID`, and the relaxed confinement
  rootless BuildKit needs (seccomp and AppArmor unconfined); buildkitd starts
  without insecure entitlements, and a Dockerfile with `RUN --network=host` or
  `--security=insecure`, in any spelling, is refused before any step. The build
  gets its folder, its rewritten Dockerfile, a source policy and the image
  store's OCI layout, read-only, and nothing else: no credential of the VM, of
  the run (its netrc) or of the project, no other file of the VM. The policy
  denies it every registry: the base images it names are pulled by the server,
  by digest, with the host's registry credentials, and handed to it from the
  layout (`server/progon_server/imagebuilder.py`, `buildkit.py`,
  `imageexternal.py`, `dockerfile.py`).
  The builder's container is on a bridge network of its own
  (`pg-<12>-imgbuild`): its steps reach the outside, but not the host's network
  namespace nor any other grant's network; addresses of the host are reachable
  through that network's gateway, as they are from a grant's network.
  The folder goes to the VM whole, whatever a `.dockerignore` says: keep secrets
  out of it. The image store that the roots on one Docker daemon share must be a
  directory of the server's user that nobody else may write, else the VM builds
  no project images (`image_store_unusable`, `server/docs/install.md`).
- **Project images through the broker.** The images an image stage builds are
  named `progon-image:<key>` on the daemon and shared by every project's runs
  that build the same folder. Through the broker, that repository does not
  exist in any spelling Docker reads as it: inspect, create, save and history
  find nothing (`not_found`), and a pull, build, commit, load, removal, tag or
  push under it is refused (`reserved_name`), so a run can neither see another
  project's image by its name nor replace, rename or remove a key image. A
  grant reaches its own run image by its id only, and no list, inspect or saved
  archive names the repository. The image config carries `progon.image.format=1` and
  `progon.image.root`, a hash of the installation root. The key, folder, project
  and originating grant stay in server state. Limits:
  another project's key image is hidden by name and id, but its content is not
  secret from a run on the same VM: a broker build's `FROM` reads the daemon's
  local images, as it does the VM's cache; a run of an older server on the same
  daemon, or after a rollback, sees these images as ordinary local images
  (`server/progon_server/broker/policy.py`, `server/docs/protocol.md` §6).
- **Run environment.** The run container is created through the Engine API
  on the daemon's socket, not with `docker create --env K=V`, so the run's
  environment, which may hold secrets, is on no command line
  (`server/progon_server/docker.py`).
- **Grant token.** A client sends the grant token on the first line of the
  command's stdin to a server that takes it (`token_stdin`, protocol §3), never
  on the command line, which other users of the VM can read in `/proc`; with an
  older server it is still `--token` (`client/progon/server.py`).
- **Shared NuGet cache.** A run with `nuget_cache` starts from a copy of the
  VM's shared cache, which only the operator fills; nothing a run restores is
  copied back, since the run could plant any package under any version there.
  The cache is read only once the operator marks it (`.progon-cache-version`),
  since servers up to 0.5.7 did copy runs' packages into it
  (`server/progon_server/nuget.py`).
- **Upload extraction.** The source archive is extracted into a staging
  directory: absolute paths, `..`, devices and other special files are
  refused, symlinks must point inside the sources, the number of entries and
  the total size are limited (`server/progon_server/repotree.py`, `Writer`).
  The client sends a source's symlink only when it points inside that source by
  its text and as it resolves on the client's machine through every link on the
  way, and never one that names `run.netrc_file` under any of its names
  (`client/progon/snapshot.py`, `check_link`): a link cannot carry a credential or
  a file outside the tree. A source is read without going through a link (each
  directory opened from the one above without following one), and the archive
  holds each link's checked text and each file's bytes from one descriptor; the
  server checks every link of the whole tree again before it publishes it, so an
  archive not made by this client cannot lead out of `repo/` either.
- **Grant tokens.** The server stores only the SHA-256 of a grant's token and
  compares it in constant time (`server/progon_server/grants.py`). The client
  keeps a grant's token in that grant's release debt, `<home>/grants/<grant_id>.json`
  (mode 0600, in a directory of mode 0700), from the acquire until the grant is
  released or has expired: a later progon command on the same machine releases a
  grant whose release failed with it (`client/progon/debts.py`). The token is the
  credential of that one grant only; the file goes when a VM confirms the grant
  released or ended, and stays while its VM does not answer (the VM takes the token
  for that grant's release and diagnostics as long as it keeps the grant's record,
  `retention_days` after its end); it is never logged and never in a report. The operator releases a grant without its token
  (`release --grant ID --force --reason TEXT`): ssh access to the server's user is
  that boundary, as for `drain` and `gc`.
- **Download credentials.** A netrc file goes to the server on stdin, never on
  a command line; the client neither logs it nor writes it into the run
  directory. The server keeps it in the grant's workdir with mode 0600 (0640
  with the server's primary group, which the run container always has, when
  the runner has another uid), mounts
  it read-only into the run container, records only its size, and leaves it
  out of the results archive. The client refuses a run that would upload the
  configured file with the sources: a file of the snapshot, a kept state file
  or the `--baseline-without` patch with its identity (device and inode,
  checked on the descriptor it is copied from), a changed file of `--since` or
  a base version of one with the file's content in the patch, or the objects
  of the history bundle `git_history` sends (`client/progon/snapshot.py`,
  `client/progon/since.py`). Keep it outside every source tree.

  These checks guard against a netrc left in a source tree by mistake, on the
  machine of the trusted user who runs progon; a netrc already committed to git
  is in that user's repository and every clone of it, whatever progon sends.
  Known gaps, by design of that model:
  - the `--since` patch is made by git from the live working tree; its files are
    compared with the netrc before and after git reads them, so a file swapped
    in and back between those two checks is not seen;
  - the history bundle is checked against the netrc's current content and its
    configured path as `git rev-list --objects` names each blob (one name per
    blob): an older version of the netrc committed under another name than the
    one git lists, or any version once the configured file is gone locally
    (there is nothing to compare), is not seen.
- **Declared exports.** A runner spec's `export_paths` (patterns under `repo/`
  only, no absolute path, no `..`) makes `results` add matching files of the
  run's `repo/` to the archive, under `.progon-export/`. The server walks
  `repo/` itself, one directory descriptor at a time opened with
  `O_NOFOLLOW|O_DIRECTORY` below its parent, and takes a file only when it
  opens with `O_NOFOLLOW` as a regular file with a single link and is not a
  `.netrc` at any depth: a symlink, a hard link, a file or directory the run
  swaps for a symlink during the walk, a file read through a directory the run
  moves meanwhile (checked after each copy), the workdir's `.owner` marker, `home/`
  and every other place outside `repo/` stay out. The copy goes into a
  directory of the server first (`state/uploads/<gid>/`, never mounted),
  bounded in entries scanned, files and bytes; a file that changes while it
  is copied is listed as changed, not padded. What was skipped and why is in
  the archive's `export.json`; an export that fails leaves the rest of the
  archive whole (`server/docs/protocol.md`, `results`).
- **The registry of accepted mutants.** `accepted/<project>.json` next to the
  profile is an ordinary file of the project's repository: fingerprints, short
  source text and reasons, a run id and a date; no secret, no path outside the
  repository and no URL. It is written only inside the git repository of the
  working directory: the profile's real path must lie in it, and `accepted/` is
  reached from the repository's root one directory at a time with
  `O_NOFOLLOW|O_DIRECTORY`; a link anywhere on that way, in `accepted/`'s
  place or in the registry's is refused with the paths, and nothing is created
  outside. The way is walked from a descriptor of the repository's root taken
  once. The write holds an exclusive `flock` of that directory: writers that
  take it (every `accept` and `--drop`) are serialized. Under the lock, before
  a temporary byte is written, the way from the root must still lead to the
  locked directory (`st_dev`, `st_ino`); right before the replace, the way
  again, and the registry's name must still be the file that was read (or
  still nothing). The temporary file (`O_EXCL`) and the replace are made from
  the directory's descriptor. A directory moved out of the repository or
  swapped for a link, or a registry replaced by something that ignores the
  lock (a checkout, an editor), before those checks is refused; a move in the
  instant between the last check and the replace is not seen, and the replace
  then stays inside the directory that was locked. A registry that cannot be
  read, is not one or names another format is never written over.
  The registry and its own files are never in a snapshot nor in a `--since`
  patch (`client/docs/profiles.md`).
- **Run history and `stats`.** `state/history/` (mode 0700, its files 0600, the
  server's user only) holds metadata of grants and runs: owner, project, the
  repository, the kind of run, resources, moments, how a grant ended, counters
  and the client's verdict, never a spec, an environment, a secret, a token, a
  path or any output (`server/docs/protocol.md` §2). The repository is the URL
  of the remote `origin` as the client sends it, with its userinfo (user,
  password, token), query and fragment removed before it leaves the client, or,
  for a local origin (a path, a drive, `file://`), one whose host cannot be told
  for sure, or none, the repository's directory name, never its path. `stats` reads it with the grant records and
  takes no lock. Its short answer names no other owner, project or repository,
  but that filter is about noise, not protection: whoever can reach the server's
  user can ask for `--full`, which names every owner, project and repository of
  the window. `status` is behind the same boundary: whoever can run it on the
  VM sees the owner, project, repository, kind of run and requested resources
  of every live grant of the root, never its task, token, spec, environment or
  paths, and the wait announcements of clients waiting for quota there
  (`state/waits/`, mode 0700, its files 0600): owner, project, kind of run,
  requested resources and how long each has waited, of the request only its
  key's hash, never the key or the task. Any owner can announce a wait through
  `status`; a root holds at most 1024 announcements, each for at most 300 s,
  and they reserve nothing and never change admission.

## Reporting a vulnerability

Report it privately through GitHub Security Advisories: **Report a
vulnerability** on the repository's **Security** tab. Never in a public issue
or pull request.

Include the client and server versions (`progon version`, and the server's
version from `hello` or `status`), what an attacker needs (which access), and
the steps to reproduce. There is no promised response time.

## Supported versions

Only the latest client release and the latest server release get fixes.
