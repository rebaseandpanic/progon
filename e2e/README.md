# The acceptance set

Real projects for every adapter and mutation tool, run through progon on the VMs with one command and compared
with what their tests are designed to give. Fixtures in `client/tests/fixtures/` prove that an adapter reads a
recorded report; this set proves that it still works with the tools as they are today: it uses the **latest**
versions of the test libraries and mutation tools, never pinned ones (an external project pinned by commit keeps the versions its sources
resolve, checked exactly), and the table records the versions each run used.
A break on a new version is a finding: the adapter is fixed, not the version pinned. One exception: the Stryker.NET
rows on the .NET 8 and 9 SDKs (`stryker-net` `mutation8`, `mutation9`) install dotnet-stryker 4.16.0, the newest
release whose tool runs on net8.0 (5.x ships for net10.0 only). The `mutmut-generation-oom` reproducer uses mutmut
3.8.1, the release in which the generation worker was killed while its parent kept waiting.

```sh
PROGON_SOURCE_ROOT=/srv/progon-source e2e/run.sh   # the whole set, once over the pool, the source store rows on
                                   # the root that enables the store ("The source store rows")
e2e/run.sh go shell                # some projects (the names of e2e/expect/*.toml)
e2e/run.sh --each-vm               # the whole set on each configured VM alone, one VM after the other
e2e/run.sh --group                 # three rows with one progon --group invocation
PROGON_VM_ROOT=/srv/progon-staging PROGON_SOURCE_ROOT=/srv/progon-source e2e/run.sh   # another root of the
                                   # same VMs, e.g. a staging server, once over the pool
e2e/run.sh --parallel 6 go shell   # at most 6 runs at once (12 by default)
e2e/run.sh --also-root /srv/progon-staging 'image-build-roots roots'   # one row from two roots of one VM (below)
e2e/run.sh --top-root /srv/progon-staging 'shell exit'   # one run waiting on a drained root, seen by progon top
```

It runs the checkout's client (`client/bin/progon`) with the usual configuration (`client/docs/configuration.md`):
the VMs, the root (`vm.root`, or `PROGON_VM_ROOT`), the owner; the configuration is read from the repository root,
as the runs read it, and handed to every progon of the set as absolute settings. Each row starts in the background
with its own profile file and `--keep`. The set allows at most `--parallel` runs (12 by default) at once, with at
least a second between starts. Every run that waits for a grant asks each VM's status over ssh every few seconds,
and starting the runs together can exceed sshd's limit of connections being set up (`MaxStartups`). A pair
reserves two slots when its builder starts, so a set with a pair requires `--parallel 2` or higher.
A row is compared with its expectation as soon as its run has finished and its step's
`progon wait` runs (none is compared while rows start or a pair's builder is watched, so the progress count moves
on after that); a pair row (below) once its step has ended, and the row of `--also-root` once both its runs have, so its progress line says `0 of 1`
until then. One `progon wait` for a step's runs (the rows that follow another are later steps) starts once they have
started, as for any run (it also releases a grant a run left unreleased,
which another run's quota wait may need), and writes their summaries; a pair that runs again has one more.

What it prints is short, so an agent reads the outcome and not the set:

```
e2e: 213 row(s), VM root /srv/progon, VMs u@vm1 u@vm2, at most 12 going at once; runs in e2e/.work/runs.txt
e2e: 64 of 213 row(s) done, 0 mismatch so far (10 min)
...
FAIL go · unit · expected FAILED, failed 1 · got FAILED, passed 3, failed 2, skipped 0 · versions go 1.27.4
       failed: expected 1, got 2
       run go-unit-20261211-120000-1234 on vm2 (u@vm2)
e2e: 212 of 213 row(s) match, 1 mismatch; table in e2e/.work/table.txt, runs in e2e/.work/runs.txt, JUnit XML in e2e/.work/junit.xml, summaries in e2e/.work/wait.log
```

a line as it starts; every 10 minutes the rows done of the set and the mismatches among them (as above); a line for a
pair that runs again (`e2e: demo · unit rearranged: pair not arranged (runs ...), runs again on a new key`); then
only the rows that do not
match, each as the table has it (`project · kind · expected · got · versions`, its mismatches, its run id, its VM as
its report or state labels it with the host that label names among those it was started on, and the images it ran),
a VM no row ran on, and the count, in rows, with the VMs no row ran on: a pair's two runs and `--also-root`'s two
roots are one row, which matches when both do. Every line is written at once, so a pipe or a file gets the progress while
the set goes. The rest goes to `e2e/.work/`, in UTF-8; a file that cannot be written (a full disk), `wait.log`
included, stops nothing (`progon wait` still waits; its summaries are kept until it returns), a line before the
count says so, and the table names every run its verdicts come from (a pair that ran again: the runs of its first try
are in `runs.txt` and in the line that says it runs again):

| File | What |
|---|---|
| `table.txt` | the whole table: every row as above, `ok`, `KNOWN` (with its known mismatches) or `FAIL` |
| `runs.txt` | each run as it starts, `<run id> <project kind args>` (`(waiter)`, `(root ROOT2)` after a pair's or a second root's), for `progon status <run>` while the set goes |
| `junit.xml` | the results as JUnit XML: a testcase per run (class the project, name `kind args` and the run's label, and `[<run id>]` when two are named alike), a failure with its mismatches; a VM no row ran on is one failed testcase more; a character XML cannot hold (a terminal's escape in a tool's output) is written as `\xNN` |
| `wait.log` | the summaries of all runs, as `progon wait` prints them |

A set starts by taking these files over: it empties the run list and removes the previous set's table, XML and
summaries, so a set that stops early (exit 2) leaves none of an earlier set beside its run list.

With `--each-vm` each VM's set has its own, `-vm<N>` in the name (`table-vm1.txt`, `wait-vm1.log`); with
`--also-root`, `-also-root` (`table-also-root.txt`); `--top-root` keeps its own in a folder of its run
(below).

Exit 0: every row matches (known mismatches aside, below) and, for the whole set, the runner of at least one row
whose VM the pool chose started on every configured VM (a row started alone on a VM does not count: a linked row, a
waiter, a builder started on the VM that had room for its pair); 1: any other mismatch; 2: the set cannot run: not
whole, an expectation not understood, an image whose current digest the registry does not tell, a row progon refused
to start, no VM; with `--top-root`, also a drain the mode cannot confirm it lifted.

## When it runs

By hand, not per commit (a whole run takes as long as its slowest mutation row and the VMs' capacity allows):
before a client release over the pool; before a server release once over the pool on the staging root of every VM,
its table showing that every VM ran image build and mutation rows and naming the VM of the source store rows, and
with `--each-vm` only when the release changes what depends on the machine (RELEASING.md, step 2); and when an
adapter, the runner script or the protocol client changes. `--top-root` (below) runs when the client's wait for quota
or `progon top` changes.

## Independent runs in one group

`e2e/run.sh --group` runs `python-unittest unit`, `python-files calc` and `shell exit scripts/pass.sh` through the
checkout client in one foreground command. It expects two failing parts and one green part, the group exit code 1,
and counters and distinct run ids for all three. The shell row checks that its filter leaves the failing script
out. The harness compares each run with its row and writes the evidence with the `-group` suffix under `e2e/.work/`.
Run this scenario when changing `progon --group` or the collection of its results.

## Two roots of one VM

`e2e/run.sh --also-root ROOT2 'project kind [args]'` runs one row, named as in `e2e/matrix.toml`, from two roots
of the same VM, two progon-servers that share its Docker daemon: it checks that runs asking for one image key from
both build it once. Its row is `image-build-roots roots`: a chain of one folder (`e2e/.progon/images/roots`) whose
long last step makes the build last long enough for a second run to arrive, and that is the only folder, so the run
that builds it is the only builder and the other can only wait (in a chain of several folders the two runs may share
the folders out between them, each building one and waiting for the other, which the comparison below does not
take). Any row it runs must have a workspace `nonce` (its key is one no VM has, so the first run builds it), no
`same_vm_as` and no `pair`. ROOT2 is an absolute path, another root than the configured
one, with progon-server installed on the VM by its release process (`RELEASING.md`, `server/docs/install.md`).

1. The row starts from the configured root as in the set (`--fresh`, `--keep`, its profile in its scenario tree).
2. Its live state (`live-state.json` of the run directory) is read every second until it shows the image stage
   building a folder (`building image <folder> (...)`, what `progon status` shows). Then the same row starts again
   from ROOT2 (`PROGON_VM_ROOT=ROOT2`) alone on the VM the first run's state names (`PROGON_VM_HOSTS`).
3. Both are waited for, with the set's progress line every 10 minutes meanwhile; their summaries go to
   `e2e/.work/wait-also-root.log`. The first is compared with its row as in the set. The
   second is compared by its identity, the row's verdict and exit, and with the first: in `meta.image_build.images`
   of the two `report.json`, the folder seen building is `built` in the first and `waited` in the second, and every
   folder of the chain has an image id, the same in both. A second run that built the folder itself, found it
   `present`, or ended on another image id is a mismatch.

The first run shows no build within 1800 s, or ends before it does: its row is a mismatch with that reason and the
second root never starts. The harness does not remove images. The server may evict unprotected images under disk
pressure. Exit codes are the set's (0, 1, 2); the VMs' coverage is not asked for.

## A root held in drain (`--top-root`)

`e2e/run.sh --top-root ROOT 'project kind [args]'` runs one row, named as in `e2e/matrix.toml`, while the mode holds
ROOT in drain on every VM: it checks on real servers that a run waiting for quota announces its wait, that
`progon top` shows it, and that the run withdraws it once granted. Its row is `shell exit`. ROOT is required, an
absolute path given only as the argument (no root is taken by default): a **dedicated** root, a staging one, with
progon-server of this version on every VM. The configuration needs at least 2 VMs (the withdrawal is checked on
the VMs that did not grant). The mode runs alone: not with `--each-vm`, `--also-root` or other rows. Its row has no
`pair`, `same_vm_as`, `root = "source"` or row environment overrides (`env`). The mode sets `--cpu` and
`--quota-wait`, so the row cannot set them.

Every command of the mode (the row, `progon top`, `progon status`, `progon cancel`) runs with a new, empty
`PROGON_HOME` of its own, `e2e/.work/<time>-top-root/home/`: the user's memory of the VMs neither steers the run nor
changes.

1. Before anything is touched, on every VM: the real path of `ROOT/bin/progon-server.pyz` is compared with those of
   the TOML `vm.root`, the effective root after any `PROGON_VM_ROOT` override, and `PROGON_SOURCE_ROOT` when set.
   An alias or a path whose identity cannot be resolved stops the mode.
   ROOT's `status` must answer `ok` with `pool_status`, `wait_announce` and `draining: null`. Any failure: exit
   2, nothing changed.
2. `drain.json` is written in the mode's folder: the drain's owner (`e2e-top-<nonce>`), ROOT, and each VM with its
   real root. It cannot be written: exit 2, no drain begins.
3. `drain --owner <owner> --reason "e2e top"` on every VM, with `--no-wait` where `status` advertises
   `drain_no_wait`. If a drain times out, the mode reports the unknown drain state and prints a `status`
   command to check that root. The row starts after every drain replies, in the background with
   `PROGON_VM_ROOT=ROOT`, `--quota-wait 900` and `--cpu 1.5`, and waits for quota.
4. Every 5 s, for at most 180 s: the raw `status` of ROOT on every VM must carry the run's announcement (its owner,
   the hash of its request key, which is the run id, and the request the client sends: CPU, memory and disk as the profile
   and `--cpu 1.5` make them, project, kind); then `progon top --json` must show exactly one item of it in
   `waiting.items`, seen on every VM, its `cpu` 1.5 as it is (not rounded), its wait growing between two frames,
   and every VM's `parts.load` `ok` with numbers; `progon top --plain` must show its WAITING line with
   `needs 1.5 CPU`, a LOAD line with numbers for every VM, and no escape sequence.
5. The drain is lifted on every VM (below). The run has 300 s for `progon status` to name its VM. Within 30 s of
   seeing the grant, the raw `status` of every VM must answer with `wait_announce`, a usable `now` and a waiting list
   without the announcement. The last copy seen there must still be valid at that answer's `now` for the withdrawal
   to count. The first `progon top --json` frame after withdrawal must also omit the announcement.
6. The run is waited for and compared with its row as in the set.

Any of steps 4 to 6 failing is a mismatch of the row with its reason (exit 1); the mode then cancels its own run
(`progon cancel`, at most 300 s for it to end, else its run id on stderr). The mode's files in
`e2e/.work/<time>-top-root/`: `drain.json`, `runs-top-root.txt`, `wait-top-root.log`, `table-top-root.txt`,
`junit-top-root.xml`, the raw `status` answers (`status-<n>.json`, `status-gone.json`) and the `progon top`
frames (`top-<n>.json`, `top-<n>.txt`, `top-gone.json`).

**Lifting the drain.** Once the first `drain` is sent, the drain is lifted whatever happens (a match, a mismatch, an
error, Ctrl-C; a second Ctrl-C does not cut it short): `undrain --owner <owner>` on every VM of `drain.json`, each on
its own, then ROOT's `status` there: `draining: null` confirms it lifted; any other result is
unknown. The mode lifts its own drain only, never with `--force`. A VM whose outcome is unknown makes the exit 2
whatever the row gave, and stderr names, for each, the command to check it (ROOT's `status` on that VM) and the one
to lift it (`undrain --owner <owner>` with that ROOT on that host), with the path of `drain.json`. When every VM is
lifted, `drain.json` is marked `"lifted": true`.

**When the mode was killed** (SIGKILL, a lost session: it could neither lift the drain nor print the procedure),
lift it by hand from the newest `e2e/.work/<time>-top-root/drain.json` whose `lifted` is false. It holds `owner`,
`root` and `vms` (each `host` and its real `root`). For each VM:

```sh
ssh <host> python3 <root>/bin/progon-server.pyz undrain --protocol 1 --owner <owner>
ssh <host> python3 <root>/bin/progon-server.pyz status --protocol 1 --owner <owner>   # "draining": null
```

`undrain` with its own owner does not lift another owner's drain (`drain_owned`); do not use `--force`. If the
mode's own run is still there, cancel it with `PROGON_HOME=e2e/.work/<time>-top-root/home progon cancel <run id>`
(the run id is in `runs-top-root.txt` of that folder).

## Steps on one VM and pairs

Rows of one project can run in a sequence on one VM, each step on what the steps before it left there (an image
present, a key to build again). A row with `same_vm_as` is a step after the row it names; that row may itself follow
another, so a sequence has any number of steps (a loop, or a link to another project's row, is refused before
anything runs). The set runs step by step: the rows that follow none, all waited for; then every row of step 1, each
alone (`PROGON_VM_HOSTS`) on its predecessor's VM, all waited for; then step 2, and so on. A linked row and its
successors are reported as mismatches when the predecessor reached no VM or its grant cleanup was unconfirmed.
For a predecessor pair, both the builder and the waiter must report confirmed cleanup.

- `[[row.edit]]` (`file` and one of `text`, `remove`, `to`, `executable`, `target`; a row with `same_vm_as` in a
  project with a `[workspace]`): before its step starts, in order, each `file` of the project's tree (`e2e/.work/<name>`,
  a path in it, `.progon/images/<folder>/...` for an image folder) is written whole with `text`, removed
  (`remove = true`), renamed to the path `to`, made executable or not (`executable = true | false`, the execute bits)
  or made a symbolic link whose text is `target`, and the tree is committed: the step builds the key those edits make.
  `{nonce}` in a `text` is the nonce of this run of the set (32 hex digits): contents no earlier set sent, of a known
  length.
  An edit that changes nothing, or names a path the tree lacks (or, for `to`, has), stops the set (exit 2), and so
  does an edit at a step where another row of its project runs (that row would run on the tree the edit changes).
- `images` (`{ <folder> = "built" | "present" | "waited" | "absent" }`): each named folder's result in
  `meta.image_build.images` of the run's `report.json`, once; `absent`, no result of it (a failed image stage
  reports none).
- `same_image_ids = true` (a row with `same_vm_as`): the final image key and the ordered folder image IDs match
  the predecessor's. A cache hit reported with just the final folder checks only that folder's key and image ID.

`pair = true` runs the row twice at once from the configured root, for one key on one VM, in a project whose
`[workspace]` has a `nonce` the image of the row's kind sends (the folder is its `image_build` or a folder of its
chain, and `e2e-nonce.txt` is a file git collects there: tracked, or untracked and not ignored; else the set stops,
exit 2) and whose other rows all follow the pair. The row (the builder) waits for a VM whose `status` shows room for
both runs' grants (the grant the row asks for, its profile's with the row's `--cpu` and `--memory-mib`, twice) and
says it can build images now (as acquire asks), a round of `status` calls every 15 s within what is left of the
3600 s quota wait. A VM with room is taken at once and the builder starts alone on it; one whose reply came more
than 15 s before the round ended is asked again and taken only if it still has room, else the next VM with room is
taken the same way. When no VM had room before the quota wait passed, the builder starts as any other row, on the
pool it was given. A VM whose ssh fails in a way that lasts (the key, the host
key), or whose reply names no room that can be read, is not asked again, and when every VM has, or one refuses
`status` for good (e.g. `client_outdated`), the set stops (exit 2). Once its live state shows it building a folder
(as `--also-root` reads it), the same row starts alone on its VM (the waiter, `(waiter)` in the table), so it waits
for that build. The waiter can still reach the image only after the build ended (its grant came late, the VM filled
meanwhile, or its stage began late): it waited when its report has a folder `waited` or its build log the line
`waiting for the build of this image by another run`. A pair whose waiter did not wait (its build log all there,
without the line) and that otherwise matches its row runs once more on a new key (the nonce file gets a new value,
that file alone committed), waiting for room again, and its two rows say `rearranged` in the table; a waiter that
again did not wait, or one whose pair also has a mismatch of its own (kept, with its runs), is the mismatch `pair
not arranged: ...`, and nothing else is compared between the two runs. A waiter whose report has no image stage, or
whose build log cannot be read or did not arrive whole (a file of the run shorter than its record), is the mismatch
`pair: whether the waiter waited ... cannot be told`. Both are compared with the row; `images` and `same_image_ids`
are the builder's. Unless the row expects the image stage to fail (`failed_stages` names `image`), the pair is also
compared as two roots are: the folder seen building is `built` by the builder and `waited` by the waiter, and every
folder of the chain has one image id in both; a failed build gives neither a result nor an id, and each run is
compared with the row alone. As with `--also-root`, the build must last long enough for the waiter to arrive (a long
step in a Dockerfile of the chain, before a failing one); a builder never seen building within 1800 s, or that ends
first, is a mismatch and its waiter does not start. A row that follows a pair follows its builder (the one that ran
again, when the pair did). A waiter, and a builder started on the VM that had room for its pair, do not cover that
VM; a builder started on the whole pool after the wait does.

`build_log` (texts): `progon show <run> --build-log` of each run of the row (both runs of a pair) must succeed and
hold each text as a part of one of its lines. `build_log_lines` (texts) wants each text as a whole line of it, so
`e2e-failing-step line 1` is not `e2e-failing-step line 15`: a line is compared without the whitespace around it, and
also without the step number `#<n> ` it starts with, as buildkit numbers a step's output in the log (protocol §5;
the number depends on the build's steps, so a row names the line without it). `build_log_sequence` (texts) wants
each text as a whole line of it, compared the same way, in the order the row gives them: a text must be a line after
the line of the text before it, and any other lines may stand between them (a build's progress, its diagnostics, a
value of the attempt). A step that prints known lines is named line by line, so a log that loses a line of the
middle, or has two of them the other way round, is a mismatch even with its first and last lines there; a line whose
value differs on each attempt is left out of the sequence and checked by its own key (`attempt_token`).

`attempt_token` (a text; a row whose `failed_stages` names `image`) tells one attempt at building a key from another
where the key and the failure are the same: the failing step prints a value of its own on every attempt after that
text, e.g. `attempt-token <uuid>`. The token is the word right after the text on a line (letters and digits first,
then also `.`, `_`, `:`, `-`); the step's command, where the text is followed by the shell that makes the token
(`echo attempt-token $(cat /proc/sys/kernel/random/uuid)`), gives none, so the text must not stand before a word of
that shape anywhere else. Each run of the row must show exactly one token in its build log (`progon show <run>
--build-log`) and the same one in its summary (the line must be among the last lines of the build the summary
shows). Both runs of a pair must show one token: the waiter joined the builder's attempt, it did not build the key
itself to the same failure. `new_attempt = true` (with `attempt_token` and `same_vm_as`; the row it follows has the same
`attempt_token`): the run's token is not that of the run it follows, so the key was built again and the failure that
run left was not replayed.

## The source store rows

The project `source-store` checks the ways a run's sources reach a VM (`client/docs/configuration.md`, "The source
store"): each of its rows expects the `upload` of the run's `state.json`. Its rows on `root = "source"` run on the
root `PROGON_SOURCE_ROOT` names, another root of the same VMs whose `server.toml` enables the store with its own path
and `source_fallback_bytes = 262144` (`server/docs/install.md`), installed like a staging root:

```toml
source_store_enabled = true
source_store = "/srv/progon-source-store"   # beside the root, never inside it; no other root uses it with other settings
source_fallback_bytes = 262144
```

```sh
PROGON_SOURCE_ROOT=/srv/progon-source e2e/run.sh source-store
```

Without `PROGON_SOURCE_ROOT` those rows are mismatches that never start (`refused: ...`), and so are the rows after
them; a run there that finds no store (`no_feature`) names the root to enable. The steps, on one VM: `#cold` (a 1 MiB
`unique` file the store lacks: over the line, `archive`/`miss`; that `upload` fills the store), `#warm` (the same tree:
only `.progon-run/run.sh`, whose text names the run, is sent), `#edit` (a changed, a new and a copied file, a removal, a
rename, an execute bit and a link: only the two new contents and `run.sh` are sent), `#off` (`PROGON_NO_SOURCE_STORE=1`:
`archive`/`client_off` on the edited tree). `#plain` uses that switch on the original tree on the source root.
It follows `#cold` on the same VM because an archive upload can populate the store even when the client forces the
archive path.
The project `source-store-many` sends a tree of many small contents through `source-put` on the same root: its
workspace makes 600 files of 256 bytes from a new nonce each set (`unique_files`), below the line, so `#cold` sends them
all, each its own file, and must end `source_store` with a tree of exactly those files. `#warm` then sends only
`.progon-run/run.sh`. The rows check the way and the counts of such a put, not its time: a put of thousands of files
timed against the archive is a check by hand (`client/docs/verification.md`, "Source store").

```sh
PROGON_SOURCE_ROOT=/srv/progon-source e2e/run.sh source-store-many
```

What these rows cannot see (lost answers, a store's refusals, the activation deadline, the tree a VM builds against
the one `upload` builds) is checked by hand: `client/docs/verification.md`, "Source store".

## Layout

| Path | What |
|---|---|
| `e2e/matrix.toml` | the rows of the set, `project kind [args]`: the set refuses to run while a row here has no expectation, or an expectation is not listed, or a row is listed twice |
| `e2e/.progon/<name>.toml` | the profile of a project: one `[[source]]` at `dest = "."` (so `--since` works); its `prepare` raises the test libraries to their latest versions where the project pins them and prints `e2e-version: <tool> <version>` lines, each from a command that must succeed |
| `e2e/expect/<name>.toml` | its expectations, one `[[row]]` per kind and arguments |
| `e2e/projects/` | projects of its own: `shell` (exit codes, TAP, JUnit, a failed preparation, a failed collection, links read through, a run a broker refusal stops after its script wrote a report, `docker rmi <id>` of the run's own images through the broker, a container's image as its create named it, lists filtered by the names the run gave, 320 simultaneous TCP connects to one mapped port, with reply counts, connect timings, and first echo timings from each TCP connect completion in the run log. The burst exceeds the requested backlog, while actual kernel queue occupancy depends on how quickly the listener accepts connections), `python-unittest`, `python-baseline` (a fix whose tests fail without it, for `--baseline-without`), `source-store` (a small tree for the ways the sources go up, with a `unique` file and the edits of its steps), `source-store-many` (600 small files new each set, `unique_files`, sent through `source-put`), `stryker-net` (two production files, for `--since`; a config that names its reports), `stryker-net-xunit3` (the `stryker-net` project with its tests on xUnit v3, which progon gives Stryker.NET's MTP test runner), `stryker-net-oom` (a test host out of memory, a slow mutant for `--timeout`), `image-build` (the tests of the kinds with `image_build`, their images built from the folders of `e2e/.progon/images/`, shared by the projects `image-build`, `image-build-run`, `image-build-mode`, `image-build-chain`, `image-build-fail`, `image-build-roots` and `image-build-tools`: each its own profile, its own scenario tree and its own `nonce` folder. `image-build`: the chain `base` -> `app`, whose Dockerfiles use an ARG in an external reference, a cache mount, heredocs, `COPY --chmod`, `COPY --from` by index, by a stage named like an external image and by external image, a mount of an external image and an ONBUILD trigger, the same key again on its VM, and a kind in the `image` of `[defaults]`; `-roots`: one folder with a long step, for `--also-root`; `-run`: an image's ENTRYPOINT, HEALTHCHECK and VOLUMEs, PATH with the broker, the broker in glibc and musl images, BuildKit, a fixture, `network = "none"`; `-mode`: a file of mode 0600; `-chain`: edits of a child and a parent folder and a broken parent; `-fail`: a failed build seen by its builder and its waiter, then built again; `-tools`: a minimal image and images without sh, a runner utility, git (`--since`), git and patch (a baseline)) |
| `client/tests/samples/` | the other projects: the samples the unit tests' fixtures came from, reused (Rust: `rust-workspace`, a workspace of two crates, and `rust-broken`, a workspace of two crates that do not compile; PHP: `php-phpunit`, `php-pest`, `php-broken`, a test file that does not parse, `php-fatal`, a test that stops PHP; Go: `go-mutation-baseline`, a test that fails when run again, so gomutants' baseline fails, and `go-mutation-idiomatic`, the constructs gomutants' Go-specific mutators change: a go statement, a defer, select clauses, a context argument, error checks) |
| `e2e/.work/` | not in git: external repositories, the copies `--since` rows run on, the profiles with their images pinned, the table, the runs, the JUnit XML and the summaries of the last set |
| `e2e/run.sh`, `client/scripts/e2e_check.py` | the entry point and the checker, the two-roots mode included (its comparison is tested by `progon client unit`, `tests.test_e2e_check`) |

The `gomutants-baseline` rows check the latest release's own baseline output and the legacy diagnostic on v0.7.5.
The deadline and stall rows hold the diagnostic open after Go reports the failed test. Both expect `FAILED`,
the named test, and the reason the diagnostic was incomplete.
The deadline row with `--baseline-without` also expects the comparison to be skipped when only the shutdown reserve remains.
The BusyBox row uses an Alpine Go image and a short BusyBox timeout. It runs the comparison with time still available
and verifies that the timed-out diagnostic's child has stopped before Go starts the comparison tests.

Before anything runs, the set must be whole: the matrix and the expectations agree, every adapter of progon
(`progon.adapters`) is the adapter of at least one row (a new adapter is not done until it has its project here,
client/docs/adapters.md), and every image with a tag is resolved to the digest its registry serves now; the rows
run on copies of their profiles with that digest (`e2e/.work/profiles/`), so a VM's cached `:latest` is never what
a run uses after a newer one is out.

## What is compared

Every row starts with `--fresh`: no row reuses a tool's incremental state of an earlier run, of the set or of a row
started with it, so what a row shows does not depend on what ran before it.

For each row: the run is the row's (its run id, project, kind, adapter, its selection: the row's `selection` word for
word, or else one that names each of the row's arguments, the whole pinned commit of an external project, a VM of
the pool that the run's state names too) and finished; its runner started on a VM (a grant and a stage of the
runner); the verdict on the first line of its summary and progon's exit; the summary against the report: its
`total:` line where the report has tests, each failed test's `FAIL` line (suite, name, special status, its place,
the first line of its message; the failed subtests of one test in one line) one for one and in order, as many as the
summary shows, its one `mutation:` line in the form
the report calls for ("not run" when the tool's initial test run failed and nothing was measured, else the counts and
score as client/docs/model.md defines them, computed here, not by the renderer); and the expectation's fields below.
A run file that cannot be read, or whose fields the comparison reads are of another shape, is a mismatch of its row. A mutation
run's mutants are compared, one by one, with the tool's own report of the same run (StrykerJS and Stryker.NET's
mutation-testing-elements JSON, gomutants' JSON, mutmut's results, Cosmic Ray's session dump): each mutant's id,
place (line and column) and status, or its name and status for mutmut, so a mutant lost, doubled, moved, given
another status or replaced by a twin of its place is a mismatch whatever the tool's version and operators.

A mutation run whose data is not complete shows, in place of the score line, `mutation: measured N of M ...; data
<completeness> (<why>); survivors: progon show <run> --survived` (or `done K of M` for a counter), its counts as
client/docs/model.md defines them, computed here; a run with a cause of death has the line `cause of death:
<cause>` too, and only such a run. A mutant the report has `Pending` for memory or a signal, with the adapter's
evidence, matches the tool's own `Killed`, `Timeout` or `RuntimeError` of the same mutant when the row names it in
`reclassified` (the reclassified, SC-004 of progon's design; any other difference is a mismatch). On a row with
`cause` the tool may have died before its own report: without one nothing is compared with it, and with one only the
mutants it measured are (those it left `Pending` the run may have measured on the way), also when the report has no
mutant at all.

Rows on runs that die use samples of their own, never the existing ones (their results are the control the whole set
is compared with): `client/tests/samples/<tool sample>-death/` (or `e2e/projects/<name>-oom/` for a project), each
with one injected fault and nothing else changed: a mutant whose test process kills itself with a signal, a mutant
that runs the test process out of memory under a small `memory_mib` in the row's profile, or a slow mutant held up
past `--timeout` (a `timeout` row on the same sample). The `mutmut-generation-oom` row generates a small source file
with many mutation sites. The real generation worker runs out of memory within its container and the client stops
the run with an infrastructure failure naming the phase and the cgroup limit.

The set's limits: every row is `--fresh` (no state of an earlier run is used: a row on a kept state, as the second of
two runs, is a manual check); the rows are independent of each other but for the steps of a sequence on one VM; one
client build runs the whole set; `--each-vm` runs the set on each VM alone, never on a pool of VMs of different server
versions (a mixed pool is a manual check).

Latest versions: an npm, pip or Go tool is installed at its latest release (Playwright's sample names its latest
@playwright/test and the Playwright image of that version together, raised together on a release: the image's `latest`
tag does not follow the releases; an external project keeps the version its lock file names, in the image of it, and a
dependency of its own code its profile holds at the release its pinned source works with: `ext-php-pest-type-coverage`'s
PHPStan, at 2.3, whose internal API its source calls as 2.3 has it); a NuGet package the profile adds is the
latest the project's target framework takes (`dotnet add package`), and the Stryker.NET project's floating versions
have their versions resolved from the feed on every run: those rows run without the packages cache
(`nuget_cache = false`, whose packages NuGet would take for a floating version they satisfy) and restore with
`--no-http-cache --force-evaluate`.
A test process run out of memory is covered for Cosmic Ray and Stryker.NET only: mutmut and StrykerJS show it as
the same SIGKILL as any other (no victim of a kernel OOM kill is told), so their rows test a signal, not memory.
The rows on runs that die pin the tool to the version progon reads on the way (Cosmic Ray 8.9.0, dotnet-stryker
5.2.0, mutmut 3.10.0 with pytest 8.3.5, StrykerJS 10.1.1 with Vitest 5.1.2): a later release runs without that
channel, which those rows do not test. gomutants' rows run its latest release: progon reads its cache by its format,
not by its version.

## Expectations

Written from the tests' design, before the project's first run, never copied from progon's output. A row:

| Key | Meaning |
|---|---|
| `kind`, `args` | what is run: `progon <name> <kind> <args>` |
| `verdict`, `exit` | the label on the first line of the run's summary, and progon's exit code |
| `passed`, `failed`, `skipped` | the counted tests (client/docs/model.md, "Counting"); `min_passed` a lower bound (external projects); `suite_min_passed` a lower bound per suite (`{"uuid (doctests)" = 40}`: each step's tests) |
| `[[row.test]]` | one counted test by `name` (and `suite`): its `status`, and as the report gives them `attempts` and `flaky` |
| `[[row.failure]]` | `name` (a `*` stands for any text: `DivideTheory*4*2*3*` is the case with those values, however a framework writes it; a number is whole, not the 4 of 14, 40, -4 or 4.5), `suite` (a part of it), `file` (the path from the repository root, exactly), `line`, `message`: a marker the test itself puts on the first line of its failure message. Each entry takes a failed test of its own; a failed test no entry takes is a mismatch; `detail`: a marker the test puts in its message where the framework puts its own text first |
| `[[row.skip]]` | `name`, `reason` (a part of the skip reason, where the tool records one) |
| `failed_stages`, `stage_reason` | exactly the stages that must fail (none when not given), and a part of the reason or log tail one of them must show |
| `stage_reason_patterns` | regular expressions (Python `re`, searched) that the reason or log tail of one and the same failed stage must each match: the parts a contract names (a code, a name, a hint), each checked apart, so other words between them do not fail the row; `'\bimage_unusable \([^)]*\bsh\b'` wants `sh` named in the server's message after the code, not only in the hint after it. Write them as TOML literal strings (`'...'`) |
| `versions` | the tools whose `e2e-version:` line the run must print, each with a version number; `tool VERSION` wants that version exactly (a pinned project's own: its wrapper, its dependency) |
| `stable` | `true`: no version the run printed is a pre-release (a milestone, a release candidate, an early access build, a snapshot): the row raises its tools to their latest stable releases |
| `console` | lines the test step's console (`results/<adapter>/stream.log`) must hold, each whole: what the test step itself did (the build tool it ran), not what the preparation printed |
| `statuses` | bounds per mutant status: `Killed = { min = 1 }`, `CompileError = { max = 0 }` |
| `killed_lines`, `timeout_lines`, `survived_lines` | `file:line` where at least one mutant must be Killed, time out, survive |
| `survived_allowed` | the only lines where an undetected mutant (Survived or NoCoverage) may be: those the tests leave untested by design |
| `fingerprinted` | `{survived = <n or {min, max}>, killed_lines = ["file:line", ...]}`: how many Survived mutants carry a whole fingerprint (`fingerprint` with its binding area; at least one when `survived` is not given), and the places where a Killed mutant must carry one |
| `absent_lines`, `absent_files` | lines, files with no mutant that was run (one the tool left out, `Ignored`, or never ran, `Pending`, is not one): outside the targets or the `--since` change |
| `scope`, `scope_names` | what the row selects, from its design: every mutant that ran is in a `file`, `file:line` or `file:first-last` (its start line) of `scope`, or, for mutmut, has a name `scope_names` matches |
| `functions`, `killed_names` | mutmut: `{ "<function>" = "file:first-last" }`, the lines of each function from the source, where each of its mutants (`<function>__mutmut_<n>`) must be (one at line 0 of the file its name makes is the known defect of killed mutants without a place, told by the places check below); name patterns of which the tool itself must report a Killed mutant. Each mutmut mutant's place is compared with the place the tool gives it (`mutmut show`, kept as `located.json`, or, where that final lookup failed, the same mutant's place in the same file taken while the tool ran, `located-live.json`); one it gives no place is told by its function, status and where the report puts it, whatever its number |
| `baseline` | with `--baseline-without`: `holds`, the exact `fail_to_pass` set (`suite name` each), `failed_without` (the failed tests without the patch) |
| `selection` | the run's selection as progon shows it, word for word (a line range as Stryker.NET's characters, `--since` with its paths) |
| `stages` | `{ <stage> = "ok", "fail" or "absent" }`: how a stage must have ended, or that it never started |
| `cause` | a row on a run that dies: its cause of death (`meta.death.cause`, client/docs/model.md, "Cause of death"), word for word: `timeout`, `cancelled`, `tool killed by signal 9`, `undetermined (exit 137)` |
| `completeness` | the completeness of the run's mutation data: `complete`, `partial`, `counter` or `none` (a report without the field: `partial` with a Pending mutant, else `complete`) |
| `measured`, `plan_size` | N, the mutants of the plan measured (Killed, Survived, Timeout, NoCoverage, one result per mutant), and M, the plan's size: a number or `{ min, max }` |
| `pending_reasons` | bounds of the Pending mutants per reason: `{ signal = 1, "not reached" = { min = 1 } }`; with a counter or no data the numbers are not known, a mismatch |
| `summary_lines` | texts the summary must hold, each a part of one of its lines: what a person sees (the runner's memory reading, a warning) |
| `summary_absent_lines` | whole lines the summary must not have: a line is compared without the whitespace around it, without the `\| ` before a line of a failed build's tail, and also without the step number `#<n> ` it then starts with; `e2e-failing-step line 1` is absent where the tail ends before it, even with `e2e-failing-step line 15` there |
| `summary_tail_max` | a row whose `failed_stages` names `image`: the summary shows the last lines of the failed build, the `\| ` lines right under `image <folder>: <code> ..., the last lines of its build:`, and no more of them than this number (`20`); lines a row expects absent do not bound the tail, as the build writes lines of its own after the step's output |
| `plan_native` | `true`: M of the report equals the plan the tool itself wrote during the run, read from its raw files (Cosmic Ray's session, gomutants' `N found`, Stryker.NET's first HTML report, mutmut's .meta, StrykerJS's plan event); a mutmut .meta the run's end cut while mutmut rewrote it (empty or not whole JSON) leaves the tool's plan unknown, and M of the report must be unknown too |
| `unbound` | the kills during the mutations no evidence binds to a mutant's attempt that the run must report: `oom` (`unbound_oom`, a kernel OOM kill), `signal` (`unbound_signal`), as the summary warns of them |
| `reclassified` | the mutants the sample's fault hits (an id pattern, or `file:line`): only they may be `Pending` for memory or a signal where the tool says `Killed`, `Timeout` or `RuntimeError` |
| `image_reference`, `no_image_build` | the image the run used, `reference` of `meta.image` in `report.json` (the profile's as written, e.g. `debian:bookworm-slim`), exactly; `true`: the report has no `meta.image_build`, the run built no image (a kind without `image_build`; a key that expects an image stage on the same row is refused, and so are `stages.image` other than `"absent"` and `failed_stages` naming `image`) |
| `images`, `same_image_ids` | each image folder's result (`built`, `present`, `waited`, `absent`); the image ids of the run the row follows ("Steps on one VM and pairs") |
| `[[row.edit]]` | `file`, `text`: a file of the project's tree written whole and committed before the row's step starts ("Steps on one VM and pairs") |
| `pair` | `true`: the row runs twice at once from one root, the builder and the waiter of one build, on a VM with room for both, once more on a new key when the waiter did not wait ("Steps on one VM and pairs") |
| `build_log` | texts each a part of a line of `progon show <run> --build-log` of every run of the row |
| `build_log_lines` | texts each a whole line of that build log, compared without the whitespace around it and also without its step number `#<n> ` ("Steps on one VM and pairs") |
| `build_log_sequence` | texts each a whole line of that build log, compared as `build_log_lines`, in the order given, with any other lines between them: every line of a step's known output, so none of its middle is lost ("Steps on one VM and pairs") |
| `attempt_token`, `new_attempt` | the text before the token a failing build step prints on each attempt: one token in each run's build log and summary, the same in both runs of a pair; `new_attempt = true`, another token than the run the row follows ("Steps on one VM and pairs") |
| `step` | a word that tells rows of one `project kind [args]` apart: the row's key is `project kind [args] #<step>` (in `matrix.toml` and `same_vm_as` too) |
| `root` | `"source"`: the row runs on the root `PROGON_SOURCE_ROOT` names (`PROGON_VM_ROOT` of its run); unset, the row is refused ("The source store rows") |
| `env` | `{ NAME = "value" }`: the environment of this row's run alone, e.g. `PROGON_NO_SOURCE_STORE = "1"` |
| `upload` | `{ via, reason, code, manifest_files, sent_files, sent_bytes }`: the `upload` of the run's `state.json`; `via`, `reason`, `code` and `manifest_files` exactly, `sent_files` and `sent_bytes` a count or `{ min, max }` |
| `known` | `{ reason, mismatches, evidence }`: a defect of progon already filed that this row shows. Each mismatch it names, word for word, is printed apart (`KNOWN`) and fails nothing; any other mismatch fails, and so does a named one that is not seen any more (the defect is gone or changed: the expectation must say so). `evidence`: a part of a failed stage's reason or log tail that must be there, so another failure with the same consequences is not taken for the known one |

`[workspace]` (`copy`, `file`, `line`, `text`): the row runs on a copy of `copy` committed as a git base on `main`,
with one line replaced after it, so `--since HEAD` and the default diff select exactly that change. With `nonce`
(an image folder) instead of the line, the copy is the row's scenario tree: the profile goes to
`.progon/<project>.toml` in it with the image folders beside it, the folder `nonce` names gets a new file, and all
is committed; the row runs that profile in place, never a pinned copy, so its image's key is one no VM has.
`[[row.edit]]` (`file` and one of `text`, `remove`, `to`, `executable`, `target`): the step's changes of the tree
("Steps on one VM and pairs" has the five kinds). `unique` (a path in the tree, with or without the line) gives the tree a file of 1 MiB made from a new nonce each time
the set runs: contents no VM's source store holds, so a run starts cold there whatever earlier sets left.
`unique_files` (`{ dir = "<folder of the tree>", count = 1..10000 }`) gives the tree `count` files of 256 bytes in that
folder (`f00000.bin`, ...), each its own content made from a new nonce the same way: many contents no store holds.
`modes` (`{ "<path in the tree>" = "0600" }`, octal) gives those files of the tree their access mode before the
commit: git keeps only whether a file is executable, and the client takes an image folder's modes from the working
tree (`".progon/images/app/key.txt" = "0600"` is sent with that mode). A path that is not a file of the tree stops
the set (exit 2).
`same_vm_as` (a row's `project kind [args]`): the row starts on its predecessor's VM (`PROGON_VM_HOSTS`) once the
predecessor ends and reports its grant as released or expired. Both grants must report cleanup for a pair.
It counts for no VM's coverage and may be followed
itself ("Steps on one VM and pairs"). A row whose `failed_stages` names `image` may end without the runner: a failed stage `image` and no
stage of the runner is its run, and covers no VM. `[source]` (`url`, `commit`): an external
repository, cloned into `e2e/.work/<name>` at that commit: its code is pinned, its test tools and the toolchain image
are the latest.

Where a mode records no line, no skip reason or no message of its own (a shell script judged by its exit code, TAP's
skip, Jest's and xUnit's assertions, which take no message, Jest's skip), the expectation does not ask for it.

Every mutation tool has a `--full` row on its project (the whole of what the tool mutates there) and a row without
arguments, the default diff, on its `-since` workspace: the base is committed on `main`, so the fork point of main is
the base and the diff is the changed line, as with `--since HEAD`. Each `--full` row also expects `fingerprinted`: at least one
survivor with a whole fingerprint, the one a survivor is accepted by; mutmut's also a fingerprint on its killed mutant
of `calc/core.py:11`, which a later run's kill of an accepted survivor is told by.
