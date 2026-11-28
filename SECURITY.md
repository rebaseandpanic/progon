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
  (`server/progon_server/broker/policy.py`).
- **Upload extraction.** The source archive is extracted into a staging
  directory: absolute paths, `..`, devices and other special files are
  refused, symlinks must point inside the sources, the number of entries and
  the total size are limited (`server/progon_server/runs.py`, `_extract_repo`).
- **Grant tokens.** The server stores only the SHA-256 of a grant's token and
  compares it in constant time (`server/progon_server/grants.py`).
- **Download credentials.** A netrc file goes to the server on stdin, never on
  a command line; the client neither logs it nor writes it into the run
  directory. The server keeps it in the grant's workdir with mode 0600, mounts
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

## Reporting a vulnerability

Report it privately through GitHub Security Advisories: **Report a
vulnerability** on the repository's **Security** tab. Never in a public issue
or pull request.

Include the client and server versions (`progon version`, and the server's
version from `hello` or `status`), what an attacker needs (which access), and
the steps to reproduce. There is no promised response time.

## Supported versions

Only the latest client release and the latest server release get fixes.
