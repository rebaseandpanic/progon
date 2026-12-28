# Contributing

## Unit tests without VMs

Both halves use the standard library's `unittest` and need no third-party
package. The tests import their package from the directory above `tests/`, so
run them from `client/` and `server/`:

```sh
(cd client && python3 -m unittest discover -s tests -t . -p 'test_*.py')
(cd server && python3 -m unittest discover -s tests -t . -p 'test_*.py')
```

A single module, class or test: `python3 -m unittest tests.test_summary` (from
the same directory). Client tests that need tools such as `sh`, `awk`, `git`, `timeout` or `setsid` are skipped
with the reason when the tool is missing. Server tests need no Docker: Docker,
the broker and image preparation are replaced by doubles
(`server/tests/support.py`, `server/tests/broker_fakes.py`).

The wait announcement timeline lives in `tests/fixtures/wait-timeline.json` in both halves. Update both copies
together. Each half uses its own copy when run from a separate snapshot, and a full checkout checks that they match.

With progon set up on your own VMs, the same suites run there from the
repository root: `progon client unit`, `progon server unit`
([AGENTS.md](AGENTS.md#testing)).

## Build and static checks

```sh
python3 -m compileall -q client server
client/scripts/build-pyz.sh     # client/dist/progon.pyz, then prints `progon version`
server/scripts/build-pyz.sh     # server/dist/progon-server.pyz
```

Both builds take the tracked files of a git checkout.

## Verifying on real VMs

A change to the runner script, the protocol client or an adapter's commands is
checked with a real run of a sample project:
[client/docs/verification.md](client/docs/verification.md). The acceptance set, `e2e/run.sh`
([e2e/README.md](e2e/README.md)), runs a real project for every adapter and mutation tool with their latest
versions: run it when an adapter, the runner script or the protocol client changes; a new adapter adds its project
there.

## Rules in brief

The full rules are in [AGENTS.md](AGENTS.md#rules).

- Python 3.11+, standard library only, in both halves.
- Shell scripts and generated runner scripts are POSIX sh.
- A new test stack or mutation tool is a new adapter
  ([client/docs/adapters.md](client/docs/adapters.md)); it does not change the
  core or the server.
- Documentation changes in the same commit as the code it describes.
- Everything is in English.

## Bug reports

Include:

- `progon version` (and the server's version, if you run the VMs);
- the exact command;
- the summary progon printed;
- for an infrastructure failure, the output of `progon show <run> --infra`.

Report a security problem privately instead, see [SECURITY.md](SECURITY.md).

## Pull requests

One logical change per pull request, with tests for the behaviour it changes
and the documents it makes wrong updated.
