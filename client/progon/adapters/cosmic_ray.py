"""Python mutation adapter: Cosmic Ray (https://github.com/sixty-north/cosmic-ray).

The run, in the workdir, with the project's configuration (option `config`, default `cosmic-ray.toml`):

    cosmic-ray baseline <config of the run> --session-file <baseline session>  # the tests without a mutation
    cosmic-ray dump <baseline session>   # the run goes on only when this holds one passed result
    cosmic-ray init <config of the run> <session>        # every mutation of the modules, as work items
    cr-filter-git --config <config of the run> <session> # --since: skip mutations outside the changed lines
    (progon carries results of the kept session, below)
    cosmic-ray exec <config of the run> <session>        # performs the pending work items
    cosmic-ray dump <session>                            # JSON lines [WorkItem, WorkResult or null]

The configuration of the run is the project's, read with Cosmic Ray's own loader in the runner
(cosmic_ray_run.py): `module-path` becomes the targets when there are any, the distributor is `local` (the
run has no HTTP workers, so one mutant is tested at a time; `--split` divides a run between grants), and with
`--since` `filters.git-filter.branch` is the base of the change, the tag `progon-since-base` of the git
repository the runner rebuilds (`needs_patch`). `cr-filter-git` runs `git diff --relative -U0 <branch> .` and
marks every mutation whose lines do not meet an added or changed line as skipped (`Filtered git`); those
are not selected and are left out of the report. It takes the `+++ b/` headers as they are: progon sets
`core.quotePath = false` and refuses a changed module whose path git would end with a tab or quote.

`cosmic-ray baseline` runs the tests once without a mutation: Cosmic Ray counts any failing test run as a
killed mutant, so a red suite would kill everything. When the baseline fails the run stops there and its
failures are the run's failed tests (rawStatus `initial-run`), from the test command's output.

Live progress: Cosmic Ray prints nothing per mutant at its default verbosity, so a monitor reads the session
(SQLite) every few seconds: done and total without the skipped work items, survivors as they come.

Incremental state: the session file is kept between runs. `cosmic-ray init` always starts a session over
(new job ids, every result cleared), and `exec` performs only the work items without a result; so progon
initializes a new session and copies into it the Killed results (timeouts included) of the kept one, for the
same mutation (module, operator and its arguments, occurrence, position), only when the run that measured
them had the same fingerprint (`cosmic-ray-files.json`, digests made in the runner after `prepare`): every
file of the tree with its mode, every link's text, the run's settings, what `prepare` exported through
$PROGON_ENV, the Cosmic Ray and Python versions. A change anywhere, also in
another module, can change what kills a mutant, so then nothing is reused. Survivors and every other outcome
are tested again: a strengthened test must be able to kill a survivor.

Fingerprints: a mutant's work result carries Cosmic Ray's diff of the mutated file (dump and session alike).
When that diff is one hunk that changes one stretch of lines, `collect` leaves the hunk as `_place` (the
original lines from the first changed one to the last, which of them change, the new lines), and
`fingerprint` builds the fingerprint from the snapshot with the area of the Python function the mutation's
`start_pos` lies in (a module-level mutation: the file), the module path read from the snapshot's root as
the report's `workdir_prefix` makes it, and Cosmic Ray's own scope of the mutation (`definition_name`, of the dump
and of the session alike) when it names one.
"""

import fnmatch
import json
import posixpath
import re
import tomllib
from pathlib import Path

from .. import model
from .. import since as since_module
from . import place
from .. import targets as targets_module
from ..errors import NothingToMutate, UsageError
from . import cosmic_ray_run
from .base import (CHANNEL_FILE, DISABLED, STATE_FAILED, STATE_OK, changed_inputs, channel_decision, quote,
                   resource_text)
from .mutation import (MutationAdapter, initial_failure, pip_install, recorded_version, status_file, string_option,
                       version_option)

STREAM = "stream.log"
DUMP = "dump.jsonl"
BASELINE = "baseline.jsonl"
REUSED = "reused.txt"
ATTEMPTS = "attempts.jsonl"  # the test runs of the work items, as the helper's `attempt` wrote them
SESSION = "cosmic-ray-session.sqlite"
FILES = "cosmic-ray-files.json"
STATE_TREE = "cosmic-ray-state"
SETTINGS = "cosmic-ray-settings.json"
HELPER = "cosmic_ray_run.py"
FILTERED_GIT = "Filtered git"
TOOLING = ".progon-run/"
HUNK_HEAD = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
STATE_RESULTS = "progon/state"  # under results/: the state entries a --baseline run exports (state.RESULTS_DIR)
UNFILTERABLE = (" ", "\t", "\n", '"', "\\")  # in a path, git's diff header no longer is `+++ b/<path>`


def _workers_option(value, fail, key):
    fail(key, "Cosmic Ray tests one mutant at a time here (its local distributor); divide a run with --split")


class CosmicRayAdapter(MutationAdapter):
    name = "cosmic-ray"
    default_install = None  # set from `version`, see validate_options
    extra_options = {"config": (string_option, "cosmic-ray.toml"), "python": (string_option, "python3"),
                     "version": (version_option, None)}

    def validate_options(self, options, fail):
        if "workers" in options:
            _workers_option(options["workers"], fail, "workers")
        if "worker_memory_mib" in options:
            _workers_option(options["worker_memory_mib"], fail, "worker_memory_mib")
        result = super().validate_options(options, fail)
        if "install" not in options:
            # the latest Cosmic Ray unless `version` pins one
            result["install"] = pip_install("cosmic-ray", result["version"])
        config = result["config"]
        if config.startswith("/") or ".." in config.split("/"):
            fail("config", "must be a path relative to workdir")
        return result

    # Targets: module paths (files or directories) relative to workdir, as `module-path` takes them.

    def check_targets(self, selection, profile, files, hidden):
        local = targets_module.under_workdir(files, profile)
        result = []
        problems = []
        notes = []
        for target in selection["targets"]:
            if targets_module.split_span(target)[1] or any(c in target for c in targets_module.GLOB_CHARS):
                problems.append("%s: Cosmic Ray takes module paths (a .py file or a directory), not line ranges "
                                "or globs" % target)
                continue
            reading = next((r for r in targets_module.forms(target, profile) if _python_files(r, local)), None)
            if reading is None:
                close = targets_module.close_files(target, sorted(local))
                problems.append("%s: no Python file of the snapshot under workdir %s%s" % (
                    target, profile.workdir, "; did you mean: %s" % ", ".join(close) if close else ""))
                continue
            if reading != posixpath.normpath(target):
                notes.append("target %s is read as %s (relative to workdir %s)" % (target, reading, profile.workdir))
            result.append(reading)
        if problems:
            raise UsageError("cosmic-ray: %d target(s) match no Python module, the run would measure no mutant\n  %s"
                             "\n  (`progon check` repeats this check without a VM)"
                             % (len(problems), "\n  ".join(problems)))
        return dict(selection, targets=result), notes

    def apply_since(self, selection, since, profile):
        from ..snapshot import snapshot_files
        local = targets_module.under_workdir(snapshot_files(profile.sources), profile)
        modules = self._modules(selection, profile, local)
        prefix = targets_module.workdir_prefix(profile)
        changed = sorted(name[len(prefix):] for name in since["changes"]
                         if name.startswith(prefix) and name[len(prefix):] in modules)
        if not changed:
            raise NothingToMutate("cosmic-ray: no changed or added lines since %s in the modules Cosmic Ray mutates "
                                  "(%s); cr-filter-git keeps only mutations on such lines, so lines that were only "
                                  "removed select nothing" % (since["ref"], self._module_text(selection, profile)))
        unreadable = [name for name in changed if any(c in name for c in UNFILTERABLE)]
        if unreadable:
            raise UsageError("cosmic-ray: cr-filter-git cannot read the changed module path(s) %s: it takes `git diff` "
                             "headers as they are, and git ends a path with a space with a tab and quotes one with a "
                             "tab, a quote, a backslash or a line break; rename the module or run without --since"
                             % ", ".join(unreadable))
        selection["targets"] = changed
        selection["since"] = {"ref": since["ref"], "base": since["base"], "needs_patch": True,
                              "lines": {name: since["changes"][prefix + name] for name in changed}}
        return selection

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("since"):
            return [(name, max(1, sum(last - first + 1 for first, last in selection["since"]["lines"][name])))
                    for name in selection["targets"]]
        return self.enumerate_units(selection, profile, files)

    def enumerate_units(self, selection, profile, files):
        """The modules the run mutates, each once: of the named paths (a directory is its modules, a file inside a
        named directory is no second unit) or of the config's `module-path`, less `excluded-modules`."""
        local = targets_module.under_workdir(files, profile)
        # An empty module (a bare __init__.py) has no mutation: as a part of its own it would measure nothing.
        modules = {name: _line_count(local[name]) for name in self._modules(selection, profile, local)}
        units = [(name, lines) for name, lines in sorted(modules.items()) if lines]
        if not units:
            raise UsageError("cosmic-ray: no Python module with code under %s" % self._module_text(selection, profile))
        return units

    def part_selection(self, selection, targets):
        result = super().part_selection(selection, targets)
        if selection.get("since"):
            result["since"] = dict(selection["since"],
                                   lines={n: r for n, r in selection["since"]["lines"].items() if n in targets})
        return result

    def describe_selection(self, selection):
        targets = " ".join(selection["targets"])
        if selection.get("since"):
            return ("%s --since %s" % (targets, selection["since"]["ref"])).strip()
        return targets

    def _config(self, profile, local):
        name = posixpath.normpath(profile.options["config"])
        if name not in local:
            raise UsageError("cosmic-ray: the config %s (option config) is not in the snapshot under workdir %s"
                             % (name, profile.workdir))
        try:
            with open(local[name], "rb") as handle:
                config = tomllib.load(handle).get("cosmic-ray")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise UsageError("cosmic-ray: cannot read %s: %s" % (name, exc)) from None
        if not isinstance(config, dict):
            raise UsageError("cosmic-ray: %s has no [cosmic-ray] table" % name)
        return config

    def _module_text(self, selection, profile):
        return " ".join(selection["targets"]) or "module-path of %s" % profile.options["config"]

    def _modules(self, selection, profile, local):
        """The workdir-relative .py files `cosmic-ray init` takes: the targets or the config's `module-path`,
        found as its `find_modules` does (glob `**/*.py`, which skips names starting with `.`), less
        `excluded-modules` (globs)."""
        config = self._config(profile, local)
        paths = selection["targets"]
        if not paths:
            value = config.get("module-path")
            paths = [value] if isinstance(value, str) else list(value or [])
        found = set()
        for path in paths:
            found |= _python_files(posixpath.normpath(path), local)
        excluded = config.get("excluded-modules") or []
        return {name for name in found if not any(python_glob_match(p, name) for p in excluded)}

    def environment(self, profile, ctx):
        return {"PYTHONDONTWRITEBYTECODE": "1"}

    def preparation(self, profile, ctx):
        return ['export PATH="$HOME/.local/bin:$PATH"; ' + c for c in super().preparation(profile, ctx)]

    def state_files(self, profile):
        return [STATE_TREE + "/"]

    def resume_files(self, profile):
        return self.state_files(profile)

    def snapshot_extras(self, profile, selection, src):
        """`cosmic-ray-settings.json`: the run's settings, part of the fingerprint the kept session is reused against
        (see the module docstring). Notes in `selection`: `workdir_prefix`, which makes the module paths of the report
        repository-relative."""
        selection["workdir_prefix"] = targets_module.workdir_prefix(profile)
        if not (selection.get("baseline") or selection.get("resume")):
            return {}
        fixtures = [{k: v for k, v in sorted(vars(f).items())} for f in profile.fixture]
        settings = {"image": profile.image, "install": profile.options["install"], "prepare": profile.prepare,
                    "env": profile.env, "workdir": profile.workdir, "config": profile.options["config"],
                    "args": profile.options["args"], "python": profile.options["python"], "fixtures": fixtures}
        return {SETTINGS: json.dumps(settings, sort_keys=True, default=str).encode()}

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        helper = '%s "$W/%s"' % (quote([profile.options["python"]]), HELPER)
        config = '"$W/cosmic-ray.toml"'
        prefix = targets_module.workdir_prefix(profile)
        # The session: the kept one with --baseline, else in the report directory, so the results of a run that died
        # before its dump come back with the results (collect reads a copy of it)
        bundle = ctx.state_dir + "/" + STATE_TREE if ctx.state_dir else None
        session = (bundle or report) + "/" + SESSION
        tool = quote(["cosmic-ray"] + profile.options["args"])
        overrides = []
        for target in selection["targets"]:
            overrides += ["--module-path", target]
        if selection.get("since"):
            overrides += ["--git-branch", since_module.BASE_TAG]
        overrides += ["--channel", report + "/" + CHANNEL_FILE, "--attempts", report + "/" + ATTEMPTS]
        steps = ["%s config %s %s %s || return 1" % (helper, quote([profile.options["config"]]), config,
                                                     quote(overrides)),
                 # with the channel enabled `exec` runs through the helper, which gives each test run its job id
                 'progon_cr_follow=',
                 'if { read -r progon_cr_channel < "%s/%s"; } 2>/dev/null && [ "$progon_cr_channel" = enabled ]; then'
                 ' progon_cr_follow=1; fi' % (report, CHANNEL_FILE)]
        if bundle:
            # Move the restored pair out of the results before the baseline can fail. The runner must never
            # publish its starting state as an update, or pair a new session with the previous fingerprint.
            steps.append('if [ -d "%s" ]; then mv "%s" "$W/kept-state" || return 1; fi' % (bundle, bundle))
            # Before the baseline, which may write into the tree (a test cache).
            steps.append('%s fingerprint %s "%s%s%s" "$P/prepare.env" "$W/%s" || return 1'
                         % (helper, quote([ctx.repo_dir]), ctx.repo_dir.rstrip("/") + "/", TOOLING, SETTINGS, FILES))
        # The baseline gates everything after it: Cosmic Ray counts a failing test run as a killed mutant, and its
        # `baseline` exits 0 also when the test command cannot start. A red or broken baseline leaves the kept state.
        steps += [
            'printf \'test: baseline test run\\n\' > "$P/phase.txt"',
            # the raw status of each cosmic-ray process, per phase, before its dump (tool_pipeline, adapters.md)
            'progon_tool "%s" baseline %s baseline %s --session-file "$W/baseline.sqlite"; progon_rc=$?'
            % (status_file(ctx), tool, config),
            'cosmic-ray dump "$W/baseline.sqlite" > "%s/%s" || { echo "progon: the baseline session cannot be dumped";'
            ' return 1; }' % (report, BASELINE),
            '[ "$progon_rc" -eq 0 ] || return "$progon_rc"',
            '%s baseline-check "%s/%s" || return 1' % (helper, report, BASELINE),
        ]
        if bundle:
            steps.append('mkdir "%s" || return 1' % bundle)
        steps.append('printf \'test: generating mutants\\n\' > "$P/phase.txt"')
        steps.append('%s init %s "%s" || return 1' % (tool, config, session))
        if selection.get("since"):
            # cr-filter-git reads the `+++ b/` headers of `git diff` as they are: non-ASCII names unquoted.
            steps.append('git config core.quotePath false || return 1')
            steps.append('cr-filter-git --config %s "%s" || return 1' % (config, session))
        if bundle:
            retry = "%s/%s/resume/%s" % (ctx.repo_dir.rstrip("/"), TOOLING, STATE_TREE)
            steps.append('progon_cr_resume=; if [ -d %s ]; then progon_cr_resume=exact; fi' % quote([retry]))
            steps.append('%s carry "$W/kept-state/%s" "%s" "$W/kept-state/%s" "$W/%s" "%s/%s" '
                         '"$progon_cr_resume" || return 1' % (helper, SESSION, session, FILES, FILES, report, REUSED))
            steps.append('cp "$W/%s" "%s/%s" || return 1' % (FILES, bundle, FILES))
        steps += [
            'printf \'test: mutants\\n\' > "$P/phase.txt"',
            '%s progress "%s" "$P" %s &' % (helper, session, quote([prefix])),
            "progon_monitor=$!",
            # each word as it is (an interpreter path may hold a space): one call per way of running exec
            'if [ -n "$progon_cr_follow" ]; then progon_tool "%s" main %s cosmic-ray %s exec %s "%s"; '
            'else progon_tool "%s" main %s exec %s "%s"; fi; progon_rc=$?' % (
                status_file(ctx), helper, quote(profile.options["args"]), config, session,
                status_file(ctx), tool, config, session),
            'kill "$progon_monitor" 2>/dev/null',
            'cosmic-ray dump "%s" > "%s/%s" || return 1' % (session, report, DUMP),
            'return "$progon_rc"',
        ]
        lines = [
            'mkdir -p "%s"' % report,
            'export PATH="$HOME/.local/bin:$PATH"',
            "cat > \"$W/%s\" <<'PROGON_PY_EOF'" % HELPER,
            resource_text(HELPER).rstrip("\n"),
            "PROGON_PY_EOF",
            "progon_cosmic_ray() {",
        ] + ["  " + step for step in steps] + [
            "}",
            "{ progon_cosmic_ray 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } > \"%s/%s\"" % (ctx.exit_file, report, STREAM),
        ]
        return "\n".join(lines)

    def drop_unmeasured_state(self, name, path, mutants):
        """The kept session loses the results of the mutants this run did not measure (Pending, of any reason: a
        reclassified one still has Cosmic Ray's KILLED there), so the next run tests them again."""
        if name == STATE_TREE + "/":
            path = Path(path)
            if not (path / SESSION).is_file() or cosmic_ray_run.read_fingerprints(path / FILES) is None:
                return STATE_FAILED  # never publish a session without the fingerprint of the same run
            path /= SESSION
        elif name != SESSION:
            return STATE_OK  # the fingerprint holds no result
        jobs = sorted({m["id"] for m in mutants if m["status"] == "Pending"})
        if not jobs:
            return STATE_OK
        import sqlite3
        try:
            connection = sqlite3.connect(path)
            try:
                with connection:
                    connection.executemany("DELETE FROM work_results WHERE job_id = ?", [(job,) for job in jobs])
            finally:
                connection.close()
        except sqlite3.Error:
            return STATE_FAILED
        return STATE_OK

    def filter_resume(self, name, path, mutants):
        import sqlite3
        if not (path / SESSION).is_file() or cosmic_ray_run.read_fingerprints(path / FILES) is None:
            return STATE_FAILED
        if (path / (SESSION + "-journal")).exists() or (path / (SESSION + "-wal")).exists():
            return STATE_FAILED
        measured = {(m["id"], "SURVIVED" if m["status"] == "Survived" else "KILLED", m["status"] == "Timeout")
                    for m in mutants if m["status"] in ("Survived", "Killed", "Timeout")}
        try:
            connection = sqlite3.connect(path / SESSION)
            try:
                with connection:
                    rows = connection.execute("SELECT job_id, worker_outcome, test_outcome, output FROM work_results")
                    drop = [(job,) for job, worker, test, output in rows
                            if str(worker).upper() != "NORMAL"
                            or (job, str(test).upper(), output == "timeout") not in measured]
                    connection.executemany("DELETE FROM work_results WHERE job_id = ?", drop)
                    kept = connection.execute("SELECT 1 FROM work_results LIMIT 1").fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return STATE_FAILED
        return STATE_OK if kept else STATE_FAILED

    def fingerprint(self, mutation, snapshot):
        """A mutant with the hunk of its diff (`_place`) gets `place.fingerprint` of the lines it changes, with the
        area of the Python function they lie in. Its `file` is the module path with the workdir prefix: a path from
        the snapshot's root. None when the hunk's lines are not the snapshot's file there, or the mutation's start
        (`start_pos`) is not one of the lines it changes."""
        root = place.Snapshot(snapshot.root)
        for mutant in mutation.get("mutants") or []:
            hunk = (mutant.get("_place") or {}).get("hunk")
            if hunk is None:
                continue
            tree = root.tree_path(mutant["file"])
            source = root.source(tree) if tree is not None else None
            first = hunk["first"]
            if source is None or source.lines[first - 1:first - 1 + len(hunk["lines"])] != hunk["lines"]:
                continue
            changed = [first + i for i, change in enumerate(hunk["changed"]) if change]
            if mutant["location"]["start"]["line"] not in changed:
                continue
            if hunk["new"] == [""]:
                continue  # one empty line in their place: as a replacement "" it would read as their removal
            made = place.fingerprint(root, mutant["file"], place.Hunk(changed), "\n".join(hunk["new"]),
                                     mutant["mutatorName"], scope=mutant["_place"].get("scope"), python=True)
            if made is not None:
                mutant["fingerprint"] = made

    def tool_version(self, report_dir):
        return recorded_version(Path(report_dir) / cosmic_ray_run.VERSION_FILE)

    def early_oom_phase(self, phase, activity, quiet):
        if phase in ("test: baseline test run", "test: generating mutants"):
            return phase.partition(": ")[2]
        return None

    def collect(self, report_dir, options, selection, export=None):
        """The tool's dump, else (the run died before it) a copy of its session, which Cosmic Ray writes after each
        work item; a session of another schema or one that cannot be read gives no mutant, completeness none."""
        report_dir = Path(report_dir)
        prefix = (selection or {}).get("workdir_prefix", "")
        tests = initial_failures(report_dir / BASELINE)
        if tests:
            return tests, [], None
        mutants = None
        problems = []
        source_used = None
        dump = report_dir / DUMP
        if dump.is_file():
            try:
                mutants, filtered = parse_dump(dump, prefix)
                source, source_used = "final", "dump"
            except ValueError as exc:
                problems.append(str(exc))
        decision, reason = channel_decision(report_dir)
        # the session's schema and statuses are read as Cosmic Ray 8.9.0 writes them: only from that version, as the
        # helper recorded it apart from any reason, and only when that record was read whole
        checked = (installed_version(report_dir) in cosmic_ray_run.SUPPORTED_VERSIONS
                   and not changed_inputs(export, report_dir, [cosmic_ray_run.VERSION_FILE, CHANNEL_FILE]))
        if mutants is None:
            state_dir = report_dir.parent / STATE_RESULTS
            session = next((p for p in (report_dir / SESSION, state_dir / STATE_TREE / SESSION, state_dir / SESSION)
                            if p.is_file()), None)
            if session is not None and not checked:
                problems.append("the session of a Cosmic Ray version progon did not check is not read (%s)"
                                % (installed_version(report_dir) or "no version was recorded"))
                session = None
            if session is not None:
                try:
                    mutants, filtered = read_session(session, prefix)
                    source, source_used = "per-mutant", "session"
                except SessionError as exc:
                    problems.append(str(exc))
        # every input the server read while the runner still wrote it: what it holds is not known to be whole
        # the inputs the result was read from: only their change while read makes it incomplete (the attempts and
        # the reused count are evidence of any result)
        used = [DUMP] if source_used == "dump" else []
        if source_used == "session":
            name = posixpath.relpath(session, report_dir)
            used += [name, name + "-journal"]
        changed = changed_inputs(export, report_dir, used + [ATTEMPTS, REUSED])
        if changed:
            problems.append("changed while it was read: %s" % ", ".join(changed))
        attempts = read_attempts(report_dir / ATTEMPTS)
        plan_known = True
        if mutants is None:
            if not attempts.jobs:
                if decision == DISABLED:
                    problems.append("its results were not kept on the way (%s)" % (reason or "no reason given"))
                if not problems:
                    return tests, [], None  # the run never got to its session nor to a test run
                # no identity is known: no mutant is made up, only why
                return tests, [], model.new_mutation("cosmic-ray", [], model.NONE, "per-mutant",
                                                     incomplete_reason="; ".join(problems),
                                                     unreadable=attempts.unreadable)
            # the work items the attempts name (the session missing or unreadable): their results are lost with it;
            # the attempts name the runs that started, not the plan, so M is not known
            mutants = [model.new_mutant(job, "?", "?", "Pending", 0, pending_reason="result lost")
                       for job in attempts.jobs]
            filtered, source, plan_known = 0, "per-mutant", False
            problems.append("the work items are known only by the test runs that started")
        # `not reached` needs a journal of every run: written (the channel not off) and read whole
        journal = (decision != DISABLED and (report_dir / ATTEMPTS).is_file()
                   and not any(c.endswith("/" + ATTEMPTS) for c in changed) and not attempts.unreadable)
        unbound = apply_attempts(mutants, attempts, journal)
        if attempts.unreadable:
            # a record of a test run whose job is not known: it may have been any mutant's, its end a signal
            problems.append("%d record(s) of the test runs cannot be read" % attempts.unreadable)
            unbound = True
        reused_path = report_dir / REUSED
        reused = None
        if any(c.endswith("/" + REUSED) for c in changed):
            reused = None  # cut while it was read
        elif reused_path.is_file():
            try:
                # empty: the run died before carry wrote it, after it may have carried results: not known
                reused = int(reused_path.read_text().strip())
            except ValueError:
                reused = None
        elif not ((selection or {}).get("baseline") or (selection or {}).get("resume_restored")):
            reused = 0  # only a --full --baseline run reuses results
        why = "; ".join(problems) or (None if source == "final" else
                                      "the run ended before cosmic-ray's dump: read from its session")
        whole = not problems and not any(m["status"] == "Pending" for m in mutants)
        result = model.new_mutation(
            "cosmic-ray", mutants, model.COMPLETE if whole else model.PARTIAL,
            source, plan_size=sum(1 for m in mutants if m["status"] != "Ignored") if plan_known else None,
            reused=reused,
            incomplete_reason=why, unbound_signal=unbound, unreadable=attempts.unreadable)
        notes = []
        if decision == DISABLED:
            notes.append("cosmic-ray: the test runs are not followed one by one (%s): a test process killed by a "
                         "signal stays as Cosmic Ray counts it" % (reason or "no reason given"))
        if selection and selection.get("since"):
            notes.append("cosmic-ray: --since %s: %d mutant(s) meet the changed lines; %d outside them left out "
                         "(cr-filter-git)" % (selection["since"]["ref"], len(mutants), filtered))
        if reused:  # the count read and not changed while read (R), never the file again
            if (selection or {}).get("resume_restored"):
                notes.append("cosmic-ray: %d measured result(s) reused from the interrupted run" % reused)
            else:
                notes.append("cosmic-ray: %d killed result(s) reused from the kept session; survivors were tested "
                             "again" % reused)
        if notes:
            result["notes"] = notes
        return tests, [], result


def _python_files(path, local):
    """The .py files `find_modules` takes for one module path: the file, or `<dir>/**/*.py` without names that
    start with `.` below it."""
    if path in local:
        return {path} if path.endswith(".py") else set()
    base = "" if path == "." else path.rstrip("/") + "/"
    return {name for name in local if name.startswith(base) and name.endswith(".py")
            and not any(part.startswith(".") for part in name[len(base):].split("/"))}


def python_glob_match(pattern, path):
    """Whether `glob.glob(pattern, recursive=True)` (Cosmic Ray's `excluded-modules`) lists the relative file `path`.

    Python's rules: segments are matched with fnmatch (`*`, `?`, `[...]`; braces are literal), a `**` segment is zero
    or more directories, and a wildcard does not match a name that starts with `.` unless the pattern's segment does.
    """
    if pattern.endswith("/"):
        return False  # glob lists only directories then, and a module is a file
    parts = path.split("/")
    segments = [p for p in pattern.split("/") if p not in ("", ".")]

    def magic(segment):
        return any(c in segment for c in "*?[")

    def match(i, j):
        if i == len(segments):
            return j == len(parts)
        segment = segments[i]
        if segment == "**":
            if match(i + 1, j):
                return True
            return j < len(parts) and not parts[j].startswith(".") and match(i, j + 1)
        if j == len(parts):
            return False
        name = parts[j]
        if magic(segment):
            if name.startswith(".") and not segment.startswith("."):
                return False
            if not fnmatch.fnmatchcase(name, segment):
                return False
        elif name != segment:
            return False
        return match(i + 1, j + 1)

    return match(0, 0)


def _line_count(path):
    """The weight of a module: its lines that are not blank."""
    with open(path, "rb") as handle:
        return sum(1 for line in handle.read().splitlines() if line.strip())


def _diff_lines(diff):
    """(original line, replacement) of a mutation diff: its first removed and first added line."""
    original = replacement = None
    for line in (diff or "").splitlines():
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("-") and original is None:
            original = line[1:].strip()
        elif line.startswith("+") and replacement is None:
            replacement = line[1:].strip()
    return original, replacement


def diff_hunk(diff):
    """The hunk of a mutation's diff, as `_place` keeps it: {"first": the file line of the first original line it
    changes, "lines": the original lines from there to the last one it changes, unchanged ones between them
    included, "changed": for each of those lines whether it changes, "new": the lines that stand in their place}.
    None when the diff is not one hunk, its lines are not as many as its header says on either side (a diff cut
    short), it changes no original line, or it adds lines apart from the ones it removes (its two sides are not one
    stretch)."""
    lines = (diff or "").splitlines()
    heads = [i for i, line in enumerate(lines) if line.startswith("@@")]
    if len(heads) != 1:
        return None
    match = HUNK_HEAD.match(lines[heads[0]])
    if not match:
        return None
    body = [line or " " for line in lines[heads[0] + 1:] if not line.startswith("\\")]  # "\ No newline ..."
    if any(line[0] not in " -+" for line in body):
        return None
    old_count, new_count = (1 if count is None else int(count) for count in match.group(2, 3))
    if (sum(1 for line in body if line[0] != "+") != old_count
            or sum(1 for line in body if line[0] != "-") != new_count):
        return None
    marks = [i for i, line in enumerate(body) if line[0] in "-+"]
    if not marks:
        return None
    stretch = body[marks[0]:marks[-1] + 1]
    original = [line for line in stretch if line[0] != "+"]
    if not original or original[0][0] != "-" or original[-1][0] != "-":
        return None
    first = int(match.group(1)) + sum(1 for line in body[:marks[0]] if line[0] != "+")
    return {"first": first, "lines": [line[1:] for line in original], "changed": [line[0] == "-" for line in original],
            "new": [line[1:] for line in stretch if line[0] != "-"]}


def _reason(output):
    lines = [line for line in (output or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else None


def installed_version(report_dir):
    """The Cosmic Ray version the helper recorded before the run, None when there is none."""
    try:
        return (Path(report_dir) / cosmic_ray_run.VERSION_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


class Attempts:
    """The test runs `attempt` recorded (cosmic_ray_run.py): per job id, whether one started, the return codes of
    those that ended; the job ids of lines cut off in the middle; how many lines could not be read at all. Runs
    without a job id (the baseline's) are none of these."""

    def __init__(self):
        self.started = set()
        self.ends = {}
        self.cut = set()
        self.unreadable = 0

    @property
    def jobs(self):
        return sorted(self.started | set(self.ends) | self.cut)


JOB_RE = re.compile(r'"job":\s*"([^"]+)"')


def read_attempts(path):
    attempts = Attempts()
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return attempts
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
            job, event = entry.get("job"), entry.get("event")
        except (ValueError, AttributeError):
            match = JOB_RE.search(line)
            if match:
                attempts.cut.add(match.group(1))  # a line cut off: that run's result is not known
            else:
                attempts.unreadable += 1
            continue
        if not job or job == "baseline":
            continue
        if event == "start":
            attempts.started.add(job)
        elif event == "end":
            if isinstance(entry.get("returncode"), int):
                attempts.ends.setdefault(job, []).append(entry["returncode"])
            else:
                attempts.cut.add(job)  # an end that says nothing of how the run ended: its result is not known
        # another event of a whole line (a wrapper may record more) proves nothing either way
    return attempts


def apply_attempts(mutants, attempts, journal=True):
    """What the test runs prove of each mutant (only evidence bound to its own run changes a status): a run that
    ended by a signal → Pending, `signal` (Cosmic Ray counts any failed run as killed), also when the run died before
    Cosmic Ray wrote that result; records of one run that disagree, or a line cut off → `result lost`; a Pending
    mutant whose run started → `result lost`, one without a run → `not reached`, but only from a `journal` that
    followed every run (else `result lost`: nothing shows its run did not start). A run that started and has no end
    was killed with its wrapper: Cosmic Ray's own timeout when its output says so (Timeout stays), else nothing binds
    it (the status stays; returns True: an unbound signal)."""
    unbound = False
    for mutant in mutants:
        job = mutant["id"]
        ends = attempts.ends.get(job, [])
        started = job in attempts.started or job in attempts.cut or bool(ends)
        if mutant["status"] == "Pending":
            if job in attempts.cut or len(set(ends)) > 1:
                _pending(mutant, "result lost", "the record of its test run is incomplete or contradictory")
            elif ends and ends[-1] < 0:
                _pending(mutant, "signal", "its test process was killed by signal %d" % -ends[-1])
            else:
                mutant["pendingReason"] = "result lost" if started or not journal else "not reached"
            continue
        if not started:
            continue  # carried over from the kept session, or no run of this one: as the tool gives it
        if job in attempts.cut or len(set(ends)) > 1:
            _pending(mutant, "result lost", "the record of its test run is incomplete or contradictory")
        elif ends and ends[-1] < 0:
            _pending(mutant, "signal", "its test process was killed by signal %d" % -ends[-1])
        elif not ends and mutant["status"] != "Timeout":
            unbound = True
    return unbound


def _pending(mutant, reason, why):
    mutant["status"] = "Pending"
    mutant["pendingReason"] = reason
    mutant["statusReason"] = why


class SessionError(Exception):
    """A session progon cannot read: its schema is not the one it knows, or the file is not whole."""


# The schema of a Cosmic Ray 8.9.0 session (the tables and columns progon reads).
SESSION_SCHEMA = {
    "work_items": {"job_id"},
    "mutation_specs": {"job_id", "module_path", "operator_name", "operator_args", "occurrence", "start_pos_row",
                       "start_pos_col"},
    "work_results": {"job_id", "worker_outcome", "test_outcome", "output", "diff"},
}


def read_session(path, prefix=""):
    """A Cosmic Ray session (SQLite) → (mutants, how many cr-filter-git left out), as parse_dump reads a dump. It is
    read from a copy, with its rollback journal if the tool left one (a transaction it did not finish is rolled back
    there, never in the results). Enums are stored by name (NORMAL, KILLED) where the dump has their values."""
    import shutil
    import sqlite3
    import tempfile
    path = Path(path)
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / path.name
        shutil.copyfile(path, copy)
        journal = path.with_name(path.name + "-journal")
        if journal.is_file():
            shutil.copyfile(journal, copy.with_name(copy.name + "-journal"))
        try:
            connection = sqlite3.connect(copy)
            try:
                columns_of = {}
                for table, columns in SESSION_SCHEMA.items():
                    found = {row[1] for row in connection.execute("PRAGMA table_info(%s)" % table)}
                    if not columns <= found:
                        raise SessionError("the session is not of a schema progon reads (%s: %s)" % (
                            table, ", ".join(sorted(columns - found)) if found else "no such table"))
                    columns_of[table] = found
                # the mutation's scope, as the dump has it, when the session keeps it
                scope = "s.definition_name" if "definition_name" in columns_of["mutation_specs"] else "NULL"
                rows = connection.execute(
                    "SELECT w.job_id, s.module_path, s.operator_name, s.operator_args, s.start_pos_row, "
                    "s.start_pos_col, r.worker_outcome, r.test_outcome, r.output, r.diff, " + scope + " "
                    "FROM work_items w "
                    "LEFT JOIN mutation_specs s ON s.job_id = w.job_id "
                    "LEFT JOIN work_results r ON r.job_id = w.job_id ORDER BY w.rowid").fetchall()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise SessionError("the session cannot be read: %s" % exc) from None
    mutants = []
    filtered = 0
    for job_id, module, operator, args, row, column, worker, test, output, diff, definition in rows:
        try:
            # Cosmic Ray 8.9.0 keeps the arguments as a JSON string of their JSON text ('"{}"'): read down to the
            # value, as the dump gives it, so the operator (and the fingerprint) is the dump's
            while isinstance(args, str):
                args = json.loads(args)
        except ValueError:
            args = None
        result = None if worker is None else {
            "worker_outcome": worker.lower().replace("_", "-"), "test_outcome": (test or "").lower() or None,
            "output": output, "diff": diff}
        item = {"job_id": job_id, "mutations": [] if module is None else [
            {"module_path": module, "operator_name": operator, "operator_args": args, "start_pos": [row, column],
             "definition_name": definition}]}
        found, skipped = _item_mutants(item, result, prefix)
        mutants += found
        filtered += skipped
    return mutants, filtered


def _item_mutants(item, result, prefix):
    """The mutants of one work item and its result (a dump line, or a session's rows): (mutants, 1 when cr-filter-git
    left it out else 0)."""
    result = result or {}
    worker, test, output = result.get("worker_outcome"), result.get("test_outcome"), result.get("output")
    if worker == "skipped" and (output or "").startswith(FILTERED_GIT):
        return [], 1
    reason = None
    if worker is None:
        status = "Pending"
    elif worker == "normal" and test == "survived":
        status = "Survived"
    elif worker == "normal" and test == "killed":
        status = "Timeout" if output == "timeout" else "Killed"
    elif worker == "normal":
        status, reason = "RuntimeError", "test outcome %s: %s" % (test, _reason(output))
    elif worker in ("skipped", "no-test"):
        status, reason = "Ignored", "worker outcome %s%s" % (worker, ": " + output if output else "")
    else:
        status, reason = "RuntimeError", "worker outcome %s: %s" % (worker, _reason(output))
    original, replacement = _diff_lines(result.get("diff"))
    hunk = diff_hunk(result.get("diff"))
    mutants = []
    for mutation in item.get("mutations") or []:
        operator = mutation.get("operator_name") or "?"
        if mutation.get("operator_args"):
            operator += " " + json.dumps(mutation["operator_args"], sort_keys=True)
        row, column = (mutation.get("start_pos") or [0, 0])[:2]
        mutant = model.new_mutant(
            item.get("job_id"), prefix + mutation.get("module_path", "?"), operator, status, row or 0,
            column + 1 if column is not None else None, replacement, reason,
            source_line=original)  # of every mutant: a survivor is matched by it across runs
        if hunk is not None:
            scope = mutation.get("definition_name")
            mutant["_place"] = {"hunk": hunk, "scope": scope if isinstance(scope, str) and scope else None}
        mutants.append(mutant)
    return mutants, 0


def parse_dump(path, prefix=""):
    """`cosmic-ray dump` JSON lines → (mutants, how many cr-filter-git left out).

    WorkerOutcome normal: test outcome survived → Survived, killed → Killed, or Timeout when the output is
    `timeout` (testing.run_tests reports a timed-out test run that way), incompetent → RuntimeError.
    skipped: `Filtered git` is outside --since and left out; any other filter → Ignored. no-test (no mutation
    possible at that occurrence) → Ignored; exception and abnormal → RuntimeError; no result → Pending.
    """
    mutants = []
    filtered = 0
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                item, result = json.loads(line)
            except ValueError:
                raise ValueError("%s:%d: not a cosmic-ray dump line" % (path, number)) from None
            found, skipped = _item_mutants(item, result, prefix)
            mutants += found
            filtered += skipped
    return mutants, filtered


def initial_failures(path):
    """The baseline run (`cosmic-ray baseline`, dumped): a killed baseline is a failing test suite.

    Cosmic Ray keeps the test command's stdout; pytest's short summary there has `FAILED <file>::<test> - <message>`
    lines, one failed test each. Any other output (unittest writes to stderr, which Cosmic Ray drops) is one failure.
    """
    from .mutmut import PYTEST_FAILED_RE
    path = Path(path)
    if not path.is_file():
        return []
    tests = []
    for line in path.read_text(errors="replace").splitlines():
        if not line.strip():
            continue
        _, result = json.loads(line)
        result = result or {}
        if result.get("worker_outcome") == "normal" and result.get("test_outcome") == "survived":
            return []  # "survived" without a mutation: the tests pass
        output = result.get("output") or ""
        if output == "timeout":
            tests.append(initial_failure("(baseline)", "cosmic-ray", "the test command ran past Cosmic Ray's "
                                         "timeout without a mutation"))
            continue
        for text in output.splitlines():
            match = PYTEST_FAILED_RE.match(text.strip())
            if match:
                suite, name, message = match.groups()
                tests.append(initial_failure(name or "(file)", suite, message))
        if not tests:
            tests.append(initial_failure("(baseline)", "cosmic-ray", "the tests failed without a mutation (%s): %s"
                                         % (result.get("worker_outcome"), _reason(output) or "no output")))
    return tests
