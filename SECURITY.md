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
  objects of other grants look absent; containers it creates drop all
  capabilities (only `SYS_CHROOT` and `SYS_PTRACE` may be added back), get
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
  out of the results archive. Keep the file outside every source tree of the
  profile: a file inside one can end up in the snapshot like any other file.

## Reporting a vulnerability

Report it privately through GitHub Security Advisories: **Report a
vulnerability** on the repository's **Security** tab. Never in a public issue
or pull request.

Include the client and server versions (`progon version`, and the server's
version from `hello` or `status`), what an attacker needs (which access), and
the steps to reproduce. There is no promised response time.

## Supported versions

Only the latest client release and the latest server release get fixes.
