# Releases and versioning

This repository holds two halves that are released separately: the client
(`client/`, the `progon` CLI) and the server (`server/`, progon-server). Each
has its own version, its own tags, its own section in
[CHANGELOG.md](CHANGELOG.md) and its own GitHub Releases.

## Versions and tags

Both halves follow [Semantic Versioning](https://semver.org): `MAJOR.MINOR.PATCH`.

| | Client | Server |
|---|---|---|
| Version in code | `VERSION` in `client/progon/__init__.py` | `SERVER_VERSION` in `server/progon_server/__init__.py` |
| Protocol it speaks | `PROTOCOL` in `client/progon/server.py` | `PROTOCOL` in `server/progon_server/__init__.py` |
| Tag | `client-vX.Y.Z` | `server-vX.Y.Z` |
| Section in `CHANGELOG.md` | `## Client`, entry `### X.Y.Z - YYYY-MM-DD` | `## Server`, entry `### X.Y.Z - YYYY-MM-DD` |

The version in code is a plain `X.Y.Z`, the same as in the tag. A build names
its commit as well: `progon version` prints `X.Y.Z+<commit> built <date>`, the
server's `hello` prints `server_version` `X.Y.Z+<commit>`.

## When to bump what

A half gets a new version when its own code changes. A half that did not change
is not released.

| Bump | When |
|---|---|
| `MAJOR` | an external contract breaks: the protocol version; a CLI command or option, or a profile key, removed or changed in meaning; the exit codes; the schema of `report.json` ([client/docs/model.md](client/docs/model.md)); the format of `server.toml`; the install layout on a VM (`<root>/bin/progon-server.pyz`, `<root>/dist/progon.pyz`, `<root>/server.toml`, [server/docs/install.md](server/docs/install.md)) |
| `MINOR` | something new and compatible: a command, an option, a profile key, an adapter, a field added to `report.json`; everything that worked keeps working |
| `PATCH` | a fix; external behaviour does not change |

While a half's version is `0.x`, a change that the table calls `MAJOR` bumps `MINOR` (`0.7.1` → `0.8.0`) and its
entry has `#### Upgrade notes`; `1.0.0` is a release of its own, not the side effect of a breaking change.

## The rule that holds it together

**The latest released client and the latest released server always work
together.**

- A change to the protocol ([server/docs/protocol.md](server/docs/protocol.md))
  is released in both halves at once: a client release and a server release
  from the same commit, each with its own tag.
- A server release is installed with the latest released client
  (`install.sh` puts both on the VM, and the VMs serve that client to
  `progon update` and auto-update), so a VM never serves a client older than
  the latest release.
- On GitHub the client release is always marked "Latest" (what users
  download); a server release never takes that mark.

## How a release is made

1. **Release commit on `main`.** One commit bumps the version in code (table
   above) and adds the entry to the half's section of `CHANGELOG.md`, newest
   first: `### X.Y.Z - YYYY-MM-DD`, then what changed. When users or operators
   must do something to upgrade (a `MAJOR` bump always, a `MINOR` one when
   needed), the entry has a subsection `#### Upgrade notes` (one level below
   the version heading, because versions are `###` here). A protocol change
   bumps both halves and adds both entries in the same commit.
2. **Verify the release commit on real VMs** before it is tagged, with the acceptance set
   ([e2e/README.md](e2e/README.md)) run from that commit; it must end with exit 0 (known mismatches of filed
   defects aside; any other mismatch is fixed in the adapter, or in the expectation when the expectation was wrong,
   with the reason).
   - A client release: `PROGON_SOURCE_ROOT=<root with the source store> e2e/run.sh`, once over the pool (the source
     store rows run on that root, [e2e/README.md](e2e/README.md) "The source store rows").
   - A server release: build the server from that commit (`server/scripts/build-pyz.sh`), install it with
     `server/scripts/install.sh` on the staging root of every VM ([server/docs/install.md](server/docs/install.md)
     §4, §5), then `PROGON_VM_ROOT=<staging root> PROGON_SOURCE_ROOT=<root with the source store> e2e/run.sh`:
     the whole set once over the pool. Its table (`e2e/.work/table.txt`) names the VM of every row; it must show that
     every VM ran rows of the image build (`image-build*`) and of mutation, and name the VM the source store rows
     (`source-store`, one sequence on one VM) ran on.
   - `--each-vm` (the whole set on each VM alone) is required only for a server release that changes what depends on
     the machine: the image builder, the runner's rights and uid, networking, disk accounting. It takes the set's
     time once per VM, on the VMs every project uses.

   Then what the change needs beyond it, as [client/docs/verification.md](client/docs/verification.md) describes.
   A problem found here is fixed by a new release commit, verified again.
3. **Tag the verified commit** and push the tag:

   ```sh
   git tag -a client-vX.Y.Z -m "progon client X.Y.Z" <release commit>
   git push origin client-vX.Y.Z
   ```

   The release workflow checks, tests, builds and publishes the GitHub Release.
4. **Follow the run.** The run waits for a maintainer to approve the `release`
   environment:

   ```sh
   gh run list --repo rebaseandpanic/progon --workflow release.yml --limit 1
   gh run watch --repo rebaseandpanic/progon --exit-status <run-id>
   gh release view client-vX.Y.Z --repo rebaseandpanic/progon
   ```

5. **After the rollout** of a server release ([Release artifacts](#release-artifacts)): on each VM, `hello` names
   the released versions (`install.sh` prints it, [server/docs/install.md](server/docs/install.md) §5) and one
   probe run, a project's kind run on that VM alone (`PROGON_VM_HOSTS`), ends with its usual verdict.

Tags are never moved, deleted or reused. A mistake in a release is fixed by
the next release.

## Release artifacts

| Release | Files |
|---|---|
| client (`client-v*`) | `progon.pyz`, `SHA256SUMS.client`; the same client as the `progon` package on PyPI (published by the same run) |
| server (`server-v*`) | `progon-server.pyz`, `install.sh`, `rollout.sh`, `SHA256SUMS.server` |

The checksum files have different names, so both releases can be downloaded
into one folder; check with `sha256sum -c SHA256SUMS.client` and
`sha256sum -c SHA256SUMS.server` there.

Where to find them: the newest client release is the repository's "Latest"
(`https://github.com/rebaseandpanic/progon/releases/latest/download/progon.pyz`);
the newest server release is the newest `server-v*` tag on the Releases page
(`gh release list --repo rebaseandpanic/progon`). Links to a specific version
use its tag: `.../releases/download/<tag>/<file>`.

- **Client:** a user's agent installs `progon.pyz` from a VM, which serves the
  client it was installed with ([client/docs/agent-runbook.md](client/docs/agent-runbook.md));
  `progon.pyz` from a client release can also be saved as `~/.local/bin/progon`
  directly (mode 755).
- **Server:** download the server release's files into one folder and run
  `sh ./install.sh HOST ROOT SERVER_TOML <progon.pyz of the latest client release>`
  there; it takes `progon-server.pyz` from its own folder
  ([server/docs/install.md](server/docs/install.md) §4). `rollout.sh` from the
  same folder updates a pool of VMs one at a time with it (install.md §7).

## What the workflow refuses

The release workflow (`.github/workflows/release.yml`) runs on the push of a
`client-v*` or `server-v*` tag. Everything is checked before anything is
published; a refused run publishes nothing.

| Situation | Result |
|---|---|
| The tag is not `client-vX.Y.Z` or `server-vX.Y.Z` | stops |
| The tagged commit is not on the history of `main` | stops |
| The tag's `X.Y.Z` differs from the version in code of that half | stops, naming both |
| A GitHub Release of that tag already exists | stops: tags are never moved or reused |
| `CHANGELOG.md` has no entry `### X.Y.Z` in the half's section | stops |
| The static checks, the unit tests of either half or a build fail | stops |
| The built pyz is `-dirty` or does not name the tagged commit and version | stops |

The tests are the CI workflow (`.github/workflows/ci.yml`), called on the
tagged commit: the same checks a pull request gets.

### After a failure

- **Before the GitHub Release step** nothing was published. Fix the cause with
  a new release commit and the next version; re-running the run is enough
  only when the cause was outside the repository (a runner fault).
- **In the GitHub Release step:** if a draft or incomplete Release of that tag
  is left, a maintainer removes that Release (not the tag) in the GitHub UI and
  re-runs the failed job.

## One-time setup for maintainers

- **Environment `release`** (Settings, Environments) with required reviewers.
  The job that publishes runs in it, so every release waits for an approval.
- **Tag rulesets** (Settings, Rules, Rulesets, target "Tag"), one for
  `client-v*` and one for `server-v*`: restrict creation to maintainers (the
  bypass list), block updates, block deletion. Without them "tags are never
  moved or deleted" depends on people being careful.
