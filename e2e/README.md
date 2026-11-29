# The acceptance set

Real projects for every adapter and mutation tool, run through progon on the VMs with one command and compared
with what their tests are designed to give. Fixtures in `client/tests/fixtures/` prove that an adapter reads a
recorded report; this set proves that it still works with the tools as they are today: it uses the **latest**
versions of the test libraries and mutation tools, never pinned ones, and every run prints the versions it used.
A break on a new version is a finding: the adapter is fixed, not the version pinned.

```sh
e2e/run.sh                         # the whole set
e2e/run.sh go shell                # some projects (the names of e2e/expect/*.toml)
e2e/run.sh --each-vm               # the whole set on each configured VM alone, one VM after the other
PROGON_VM_ROOT=/srv/progon-staging e2e/run.sh   # another root of the same VMs, e.g. a staging server
```

It runs the checkout's client (`client/bin/progon`) with the usual configuration (`client/docs/configuration.md`):
the VMs, the root (`vm.root`, or `PROGON_VM_ROOT`), the owner. Each row starts in the background with its own
profile file (`--profile e2e/.progon/<name>.toml`, never a search) and `--keep`, all rows are waited for with one
`progon wait`, and the set prints a table `project · kind · expected · got · versions`, each row's mismatches and
its run id. Exit 0: every row matches (or only known mismatches remain, below) and every configured VM ran a row of
the whole set; 1: another mismatch; 2: the set cannot run (below). `--each-vm` runs the whole set once per VM with
only that VM in `PROGON_VM_HOSTS` and exits with the worst result. The summaries of all runs are in `e2e/.work/wait.log`.

## When it runs

Before every release (RELEASING.md, step 2: a client release runs the set once over the pool, a server release
runs it with `--each-vm` on a staging root of every VM) and when an adapter, the runner script or the protocol
client changes; not per commit: a whole run takes as long as its slowest mutation row and the VMs' capacity allows.

## Layout

| Path | What |
|---|---|
| `e2e/.progon/<name>.toml` | the profile of a project: one `[[source]]` at `dest = "."` (so `--since` works); its `prepare` raises the test libraries to their latest versions where the project pins them and prints `e2e-version: <tool> <version>` lines |
| `e2e/expect/<name>.toml` | its expectations, one `[[row]]` per kind and arguments |
| `e2e/projects/` | projects of its own: `shell` (exit codes, TAP, JUnit), `python-unittest` |
| `client/tests/samples/` | the other projects: the samples the unit tests' fixtures came from, reused as they are |
| `e2e/.work/` | not in git: external repositories, the copies `--since` rows run on, `wait.log` |
| `e2e/run.sh`, `client/scripts/e2e_check.py` | the entry point and the checker (its comparison is tested by `progon client unit`, `tests.test_e2e_check`) |

The set refuses to run (exit 2) when an expectation has no profile or the reverse, when an adapter of progon
(`progon.adapters`) has no project in it, or when an expectation is not understood: a new adapter is not done
until it has its project here (client/docs/adapters.md).

## Expectations

Written from the tests' design, before the project's first run, never copied from progon's output. A row:

| Key | Meaning |
|---|---|
| `kind`, `args` | what is run: `progon <name> <kind> <args>` |
| `verdict`, `exit` | the label on the first line of the run's summary, and progon's exit code |
| `passed`, `failed`, `skipped` | the counted tests (client/docs/model.md, "Counting"); `min_passed` a lower bound (external projects) |
| `[[row.failure]]` | `name` (a `*` at its end: a prefix, for parameterized tests the frameworks name each their way), `suite` (a part of it), `file` (the end of the path), `line`, `message`: a marker the test itself puts on the first line of its failure message. With any failure listed, a failed test not listed is a mismatch |
| `[[row.skip]]` | `name`, `reason` (a part of the skip reason, where the tool records one) |
| `failed_stage` | the stage that must fail (an infrastructure row); without it any failed stage is a mismatch |
| `versions` | the tools whose `e2e-version:` line the run must print, each with a version |
| `statuses` | bounds per mutant status: `Killed = { min = 1 }`, `CompileError = { max = 0 }` |
| `killed_lines`, `survived_lines` | `file:line` where at least one mutant must be killed (or time out) / survive |
| `survived_allowed` | the only lines where an undetected mutant (Survived or NoCoverage) may be: those the tests leave untested by design |
| `absent_lines` | lines with no mutant that was run (a mutant the tool left out, `Ignored`, is not one): outside the targets or the `--since` change |
| `known` | `{ reason, mismatch }`: a defect of progon already filed that this row shows; a mismatch that starts with one of `mismatch` is printed apart (`KNOWN`) and fails nothing, any other mismatch of the row does. The expectation itself stays what the design says; `known` goes when the defect is fixed (the set says when it is not seen any more) |

`[workspace]` (`copy`, `file`, `line`, `text`): the row runs on a copy of `copy` committed as a git base, with one
line replaced after it, so `--since HEAD` selects exactly that change. `[source]` (`url`, `commit`): an external
repository, cloned into `e2e/.work/<name>` at that commit: its code is pinned, the toolchain image and tools are
the latest.

Where a mode records no line, no skip reason or no message of its own (a shell script judged by its exit code,
TAP's skip, Jest's skip), the expectation does not ask for it.

Rows for `--full` and the default diff have a marked place at the end of each mutation expectation, to be filled
when those options land.
