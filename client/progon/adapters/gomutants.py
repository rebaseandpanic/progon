"""Go mutation adapter: gomutants (https://github.com/gomutants/gomutants).

`gomutants -w <workers> -v --stryker-output <report>` over the targets
(default `./...`). progon installs the latest release unless `options.version` pins one; the version the run used
(`gomutants --version`) is recorded in `gomutants-version.txt` and reported (`tool_version`). The tool needs Go 1.26
or newer in the project. `--since REF` maps to
`--changed-since`, on a throwaway git repository rebuilt in the runner.

A full run with `--baseline` keeps the incremental cache (`--cache <file>`) between runs as state:
gomutants skips mutants whose source package and covering tests are byte-identical to the cached run.
Before a run the client drops every cached outcome other than KILLED and TIMED OUT (`prune_state`), so
survivors are tested again. An exact retry can reuse outcomes from its own prior checkpoint. With incremental
support disabled, the run writes only `results/gomutants/gomutants-run-cache.json`. progon reads a cache by its
format, whatever gomutants' version (cache_format_problem): a cache of
another format is not read, the reason with the version that wrote it; the runner's decision is `progon-channel.txt`.
A `--cache` of the profile's `args` is the project's own: progon adds none.

The results, in order: the tool's Stryker report (`mutation.json`), its own report (`gomutants.json`, both written on
SIGTERM, with PENDING mutants), the run's cache (what a SIGKILL left: gomutants writes it every
`--checkpoint-interval`, 10 s by default, so the last batch may be lost), the live counter (`progon/mutants.tsv`).
From the cache a `[N/M] STATUS file:line:col` line of the console with no cache entry is a result lost; the plan's
other mutants, whose identity is not known, are `unlisted`.

Before any mutant gomutants runs the tests twice: for coverage (a failure prints go test's output) and for its
baseline, whose output it prints from v0.8.0 on and discards before. A failed baseline is a failed test of the initial
run, `baseline test run`, and the tests that failed in that output are listed too. Before v0.8.0 a separate,
bounded diagnostic runs go test again into `baseline-rerun.log` (skipped where progon cannot reproduce its scope).

gomutants keys report files by base name (`calc.go`); the mutant id starts
with the module-relative path (`calc/calc.go:Clamp:...`), which is used instead.

`--split` units are Go packages, as the go tool's `./...` sees them under
`workdir`: directories with non-test `.go` files, without `testdata`,
`vendor`, directories starting with `.` or `_`, and nested modules. Build
constraints are not evaluated. With `--since` the units are the packages with
changed lines, and every part keeps `--changed-since`.

A target `file.go:first-last` names lines. gomutants has no filter by line, only
`--changed-since`, which keeps a mutant whose start line git reports as added or
changed. progon makes the selection a line selection (`selection["lines"]`, see
progon.since): the run's git repository gets a base that differs from the snapshot
on exactly the selected lines, and gomutants runs `--changed-since` that base over
the packages of the targets. The other targets of such a run select all lines of
their packages' non-test files; with `--since` the selection keeps only the changed
lines. Each `--split` part keeps the lines of its own packages.
"""

import json
import posixpath
import re
from collections import Counter, defaultdict
from pathlib import Path

from .. import since as since_module
from .. import targets as targets_module
from .. import model, state
from ..errors import NothingToMutate, UsageError
from .base import (CHANNEL_FILE, DISABLED, ENABLED, MUTANTS_FILE, STATE_FAILED, STATE_OK, changed_inputs,
                   channel_decision, quote,
                   resource_text)
from .go import GoAdapter, parse_events, read_events
from .mutation import (INITIAL_RUN, UTF8, MutationAdapter, initial_failure, mte_fingerprint, prune_json,
                       read_report_or_none, read_stream, recorded_version, tool_pipeline, unreadable_reason,
                       version_option)

BINARY = "/work/.progon/go/bin/gomutants"
REPORT = "mutation.json"
STREAM = "stream.log"
CACHE = "gomutants-cache.json"
RUN_CACHE = "gomutants-run-cache.json"  # the cache of a run without --baseline: read when the run died, never reused
OWN_REPORT = "gomutants.json"
STATE_RESULTS = "progon/state"  # the state directory under the results (progon.state.RESULTS_DIR)
SNAPSHOT_STATE = ".progon-run/state"  # the state the run was given, in the local snapshot
VERSION_FILE = "gomutants-version.txt"  # the first line of `gomutants --version`, written by the runner before the run
RERUN_LOG = "baseline-rerun.log"  # the diagnostic go test's output


class GomutantsAdapter(MutationAdapter):
    name = "gomutants"
    go_modules = True
    baseline_diagnostic_log = RERUN_LOG
    default_install = None  # set from `version`, see validate_options
    default_worker_memory_mib = 768
    extra_options = {"version": (version_option, "latest")}

    def validate_options(self, options, fail):
        result = super().validate_options(options, fail)
        for arg in result["args"]:
            if arg == "--":
                break
            name = arg.partition("=")[0]
            if name in ("-baseline", "--baseline", "-baseline-update", "--baseline-update",
                        "-baseline-force", "--baseline-force"):
                fail("args", "%s is a gomutants ratchet flag; use progon accept for known survivors" % name)
        if "install" not in options:
            result["install"] = install_of(result["version"])
        return result

    def validate_selection(self, selection, fail):
        result = super().validate_selection(selection, fail)
        result["default"] = result["default"] or ["./..."]
        return result

    def check_targets(self, selection, profile, files, hidden):
        targets, notes, lines = targets_module.check_go_packages(selection["targets"], profile, files,
                                                                 lambda local: go_packages(local, lambda _: 1))
        result = dict(selection, targets=targets)
        if lines:
            result.update(lines=lines["lines"], line_targets=lines["written"], line_units=lines["units"],
                          lines_workdir=targets_module.workdir_prefix(profile))
        return result, notes

    def apply_since(self, selection, since, profile):
        prefix = targets_module.workdir_prefix(profile)
        changed = {name[len(prefix):]: 1 for name in since["changes"] if name.startswith(prefix)}
        packages = go_packages(changed, lambda _: 1)
        if not packages:
            raise NothingToMutate("gomutants: no changed Go source lines since %s under workdir %s (test files, "
                                  "testdata, vendor and other files are not mutated)" % (since["ref"], profile.workdir))
        if not selection.get("lines"):
            # One intersection of the run's package patterns and the changed packages, for the check, the targets
            # and --split alike. A pattern of another form (an import path) only the go tool resolves: it is kept,
            # and never counted as a match.
            unknown = [t for t in selection["targets"] if _pattern_matches(t, "") is None]
            matched = sorted(d for d in packages if any(_pattern_matches(t, d) for t in selection["targets"]))
            if not matched and not unknown:
                raise NothingToMutate("gomutants: no changed Go package since %s in %s (changed: %s)"
                                      % (since["ref"], " ".join(selection["targets"]),
                                         ", ".join(_pattern(d) for d in sorted(packages))))
            if profile.options["since_paths"] and selection.get("mode") != "targets":
                # since_paths: only the changed packages the profile's patterns take, not every changed package.
                selection["targets"] = [_pattern(d) for d in matched] + unknown
        selection["since"] = {"ref": since["ref"], "base": since["base"], "needs_patch": True,
                              "files": sorted(name for name in changed if _is_source(name))}
        if selection.get("lines"):
            selection = _changed_lines_only(selection, since)
        return selection

    # Named package patterns weigh the source lines of the packages they take (`since`: their changed lines).
    explicit_basis = "package-lines"

    def work_basis(self, selection, profile, explicit, since, files):
        if explicit and since is not None and not selection.get("lines"):
            return "since-package-lines"
        return super().work_basis(selection, profile, explicit, since, files)

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("lines"):
            # Units stay packages; the ranges of one package are in one unit, weighed by their selected lines.
            return [(target, max(1, sum(last - first + 1 for name in selection["line_units"].get(target, [])
                                        for first, last in selection["lines"].get(name, []))))
                    for target in selection["targets"]]
        prefix = "" if profile.workdir == "." else profile.workdir.rstrip("/") + "/"
        if since is None:
            local = {name[len(prefix):]: path for name, path in files.items() if name.startswith(prefix)}
            packages = go_packages(local, _line_count)
        else:
            changed = {name[len(prefix):]: ranges for name, ranges in since["changes"].items()
                       if name.startswith(prefix)}
            packages = go_packages(changed, lambda ranges: sum(last - first + 1 for first, last in ranges))
        if explicit:
            # A pattern weighs the lines of the packages it takes, each package once in a run (two patterns may take
            # one); an import path only the go tool resolves: not known (None, estimate.known).
            units = []
            for target in dict.fromkeys(selection["targets"]):
                if _pattern_matches(target, "") is None:
                    units.append((target, None))
                    continue
                covers = {_pattern(d): packages[d] for d in sorted(packages) if _pattern_matches(target, d)}
                units.append((target, sum(covers.values()), covers))
            return units
        units = []
        for target in selection["targets"]:
            if target == "./..." or (target.startswith("./") and target.endswith("/...")):
                root = "" if target == "./..." else target[2:-4].strip("/")
                found = [d for d in sorted(packages) if not root or d == root or d.startswith(root + "/")]
            elif target == "." or (target.startswith("./") and "..." not in target):
                directory = posixpath.normpath(target)
                directory = "" if directory == "." else directory
                found = [directory] if directory in packages else []
            else:
                raise UsageError("gomutants: cannot list the packages of target %r for --split; name packages as "
                                 "./dir or ./dir/..." % target)
            if not found and since is None:
                raise UsageError("gomutants: no Go package matches %s under %s" % (target, profile.workdir))
            units += [(_pattern(d), packages[d]) for d in found if _pattern(d) not in (u[0] for u in units)]
        if not units:
            raise UsageError("gomutants: no changed Go source lines since %s in %s"
                             % (since["ref"], " ".join(selection["targets"])))
        return units

    def part_selection(self, selection, targets):
        result = super().part_selection(selection, targets)
        if selection.get("lines"):
            names = {name for target in targets for name in selection["line_units"].get(target, [])}
            result.update(lines={n: r for n, r in selection["lines"].items() if n in names},
                          line_targets=[w for w in selection["line_targets"] if w[1] in targets],
                          line_units={t: f for t, f in selection["line_units"].items() if t in targets})
            if result.get("since"):
                prefix = selection["lines_workdir"]
                result["since"] = dict(result["since"], files=sorted(n[len(prefix):] for n in result["lines"]))
        return result

    def describe_selection(self, selection):
        if not selection.get("lines"):
            return super().describe_selection(selection)
        text = " ".join(given for given, _ in selection["line_targets"])
        return text + (" --since %s" % selection["since"]["ref"] if selection.get("since") else "")

    def environment(self, profile, ctx):
        return GoAdapter().environment(_GoView(), ctx)

    def state_files(self, profile):
        return [CACHE]

    def resume_files(self, profile):
        return [] if _own_cache(profile.options["args"]) else self.state_files(profile)

    def filter_resume(self, name, path, mutants):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if cache_format_problem(data):
                return STATE_FAILED
            paths = _module_paths(data)
            measured = {(m["file"], m["location"]["start"]["line"], m["location"]["start"]["column"],
                         m["mutatorName"], m.get("replacement"), m["status"]) for m in mutants if m.get("location")}
            data["entries"] = [entry for entry in data["entries"] if
                               (_full_path(entry["rel_file"], paths), entry["line"], entry["col"], entry["type"],
                                entry.get("replacement"), STATUSES.get(entry["status"])) in measured]
            if not data["entries"]:
                return STATE_FAILED
            path.write_text(json.dumps(data), encoding="utf-8")
        except (OSError, ValueError, KeyError, TypeError):
            return STATE_FAILED
        return STATE_OK

    def prune_state(self, name, path):
        return prune_json(path, _prune_cache) if name == CACHE else 0

    def drop_unmeasured_state(self, name, path, mutants):
        """The kept cache loses the entries of the mutants this run did not measure (Pending: its place, replacement
        and type), so the next run tests them again; a cache that cannot be rewritten, or a Pending mutant that cannot be
        told from another entry, is not kept."""
        if name != CACHE:
            return STATE_OK
        pending = [m for m in mutants if m.get("status") == "Pending"]
        if not pending:
            return STATE_OK
        if any(not (m.get("location") or {}).get("start", {}).get("line") for m in pending):
            return STATE_FAILED  # a mutant without its place: its entry cannot be found to be dropped
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            if cache_format_problem(document):
                return STATE_FAILED  # its entries cannot be told apart by what progon reads
            entries = document["entries"]
            dropped = []
            for mutant in pending:
                # the entry of this mutant: its place, its replacement and, where the mutant names it, its type; a
                # mutant that cannot be told from another entry would leave a result of an unmeasured mutant kept
                fits = [e for e in entries if isinstance(e, dict) and e not in dropped
                        and _same_place(mutant, str(e.get("rel_file") or ""), e.get("line"), e.get("col"))
                        and mutant.get("replacement") is not None and e.get("replacement") == mutant["replacement"]
                        and mutant.get("mutatorName") in ("?", None, e.get("type"))]
                if mutant.get("replacement") is None and any(
                        isinstance(e, dict) and _same_place(mutant, str(e.get("rel_file") or ""), e.get("line"),
                                                            e.get("col")) for e in entries):
                    return STATE_FAILED
                if len({(e.get("type"), e.get("original")) for e in fits}) > 1:
                    return STATE_FAILED
                dropped += fits
            document["entries"] = [e for e in entries if e not in dropped]
            Path(path).write_text(json.dumps(document), encoding="utf-8")
        except (OSError, ValueError):
            return STATE_FAILED
        return STATE_OK

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        channel = ctx.report_dir + "/" + CHANNEL_FILE
        lines = ['mkdir -p "%s"' % ctx.report_dir,
                 'progon_gm_version=$(%s --version 2>/dev/null | head -n 1)' % BINARY,
                 "printf '%%s\\n' \"$progon_gm_version\" > \"%s/%s\"" % (ctx.report_dir, VERSION_FILE),
                 "progon_gm_v08=$(printf '%%s\\n' \"$progon_gm_version\" | awk %s)" % quote([V08_AWK])]
        own = _own_cache(profile.options["args"])
        if own:
            cache = []
            lines.append("printf '%%s\\n' %s > \"%s\"" % (
                quote(["disabled: the profile's args set %s: the project's cache, not one progon reads" % own]),
                channel))
        else:
            # the run's results on the way, whatever the version: a run's own cache, or with --baseline the kept one
            # (always given: it is the run's state); whether progon reads it is decided by its format when it is read
            kept = ctx.state_dir + "/" + CACHE if ctx.state_dir else None
            cache = ["--cache=" + (kept or ctx.report_dir + "/" + RUN_CACHE)]
            lines.append('echo enabled > "%s"' % channel)
        argv = [BINARY, "-w", workers(profile), "-v"] + cache + ["-o", ctx.report_dir + "/" + OWN_REPORT,
                                                                 "--stryker-output", ctx.report_dir + "/" + REPORT]
        if selection.get("since") or selection.get("lines"):
            argv += ["--changed-since", since_module.BASE_TAG]
        argv += profile.options["args"] + selection["targets"]
        stream = ctx.report_dir + "/" + STREAM
        # An empty command-line value overrides baseline: from either gomutants config file.
        lines += ['if [ "$progon_gm_v08" = yes ]; then',
                  "  " + tool_pipeline(argv[:1] + ["--baseline="] + argv[1:], ctx, stream),
                  "else", "  " + tool_pipeline(argv, ctx, stream), "fi"]
        return "\n".join(lines)

    def baseline_diagnostic_fragment(self, profile, selection, ctx):
        return _baseline_rerun(profile.options["args"], selection["targets"], ctx)

    def progress_awk(self):
        return resource_text("gomutants_progress.awk")

    def quiet_phase(self, activity, current=None):
        """The steps gomutants announces with a line it ends only when the step is over (`Measuring baseline...`,
        then ` done (2.6s, ...)`): the console passes through the progress filter line by line, so the activity line
        is still the one before, which names a step that is over. From it: the coverage run after `Resolving
        packages... done`, kept by go test's lines it prints; the baseline after the coverage's ` done (...)` (on a
        line of its own after go test's output, or after `Collecting coverage...` when go test printed nothing); the
        per-test coverage map after `Discovering mutants... N found`, or after the cache's `Cache: N mutant outcomes
        reused` that a run with cached outcomes prints between them. Any other line ends it, and so does another stage
        than those that run gomutants. The live reads see the last line every few seconds, not each: a coverage run is
        also known by go test's lines it prints (a package's result, or the coverage of a package without tests), when the
        line before it was not seen."""
        if activity is None:
            return current
        stage, _, line = activity.partition(": ")
        if stage not in TOOL_STAGES or BASELINE_FAILED in line:
            return None
        if QUIET_BASELINE_RE.search(line):
            return QUIET_BASELINE
        if QUIET_COVERAGE_RE.search(line):
            return QUIET_COVERAGE
        if QUIET_MAP_RE.search(line):
            return QUIET_MAP
        if current == QUIET_COVERAGE and not QUIET_STEP_RE.search(line):
            return QUIET_COVERAGE
        return None

    def early_oom_phase(self, phase, activity, quiet):
        line = (activity or "").partition(": ")[2].strip()
        if line == "Measuring baseline...":
            return QUIET_BASELINE
        if line == "Discovering mutants...":
            return "discovering mutants"
        return quiet

    def tool_version(self, report_dir):
        # `gomutants v0.7.4 (commit: none, built: unknown)`: the version is the word after the name
        line = recorded_version(Path(report_dir) / VERSION_FILE, prefix="gomutants ")
        return line.split()[0] if line else None

    def fingerprint(self, mutation, snapshot):
        """The shared hook of mutation-testing-elements reports, the area the whole file; the scope is the function
        the mutant's id names. Only the Stryker report carries the file's source: a mutant of the own report, the
        cache or the console has no `_place` and gets none."""
        mte_fingerprint(mutation, snapshot, scope_of=lambda mutant: scope_of_id(mutant["id"]))

    def collect(self, report_dir, options, selection, export=None):
        def file_of(key, mutant):
            path = str(mutant.get("id") or "").split(":", 1)[0]
            # gomutants cuts the prefix the files of a run share from the key ("internal/auth" -> "z/authz.go"),
            # so the key is a tail of the full path the id names, not always from a directory boundary.
            return path if path.endswith(".go") and path.endswith(key) else key
        report_dir = Path(report_dir)
        stream = read_stream(report_dir / STREAM)
        version = self.tool_version(report_dir)
        tests = initial_failures(stream) or baseline_failures(stream, report_dir, version)
        notes = [lines_note(selection)] if selection.get("lines") else []
        decision, reason = channel_decision(report_dir)
        baseline = bool((selection or {}).get("baseline") or (selection or {}).get("resume"))
        cache_file = "../" + STATE_RESULTS + "/" + CACHE if baseline else RUN_CACHE
        if decision != DISABLED:
            # the decision to read the cache stands by its format, whatever gomutants' version (a run without the
            # runner's decision included)
            reason = cache_not_read(report_dir / cache_file, version)
            decision = DISABLED if reason else decision
        if decision == DISABLED:
            notes.append("gomutants: no result of a mutant is kept on the way (%s): a run that dies before its "
                         "reports leaves only the counter" % reason)
        problems = []
        result = None
        try:
            read = read_report_or_none(report_dir / REPORT, file_of, UTF8)  # its columns count bytes
        except (OSError, ValueError) as exc:
            read = None
            problems.append("its Stryker report cannot be read: %s" % exc)
        mutants, unreadable, nameless = read or (None, 0, 0)
        used = []  # the inputs the result was read from: only their change while read makes it incomplete
        if mutants is not None:
            used.append(REPORT)
            empty_replacements(mutants)
            if own_located(mutants, own_places(report_dir / OWN_REPORT)):
                used.append(OWN_REPORT)  # its places are read: its change while read makes the result incomplete too
            # the whole plan, M what it lists, checked against the console's `N found`
            # a record that cannot be read: its mutant's result lost, or, of no id, a mutant of the plan not listed
            pending_lost(mutants)
            plan, unlisted = plan_of(mutants, nameless, plan_size(stream) if FOUND_RE.search(stream) else None)
            result = _whole(mutants, "final", plan, unlisted=unlisted)
            if unlisted:
                result["completeness"] = model.PARTIAL
            if unreadable:
                result.update(unreadable=unreadable, completeness=model.PARTIAL)
                problems.append(unreadable_reason(unreadable, "its Stryker report"))
        else:
            try:
                result = read_own_report(report_dir / OWN_REPORT)
                used.append(OWN_REPORT)
            except (OSError, ValueError) as exc:
                problems.append("its own report cannot be read: %s" % exc)
        # a cache is this run's results only when gomutants got to its mutants: before them the kept cache is the
        # one the run was given, and a fatal error is the tool's failure, whatever its version and the run's state
        reached = reached_mutants(stream, report_dir.parent / MUTANTS_FILE)
        if result is None and reached and decision != DISABLED:
            try:
                if baseline:
                    # The kept cache is read against the one sent with the snapshot, even without a channel marker.
                    restored = state.given(report_dir.parent.parent / "src" / Path(SNAPSHOT_STATE).parent, CACHE)
                    count = REUSED_RE.search(stream)
                    result = read_cache(report_dir / cache_file, stream, restored_entries(restored),
                                        int(count.group(1)) if count else None,
                                        exact_resume=bool((selection or {}).get("resume_restored")))
                else:
                    result = read_cache(report_dir / cache_file, stream)
                used.append(cache_file)
            except (OSError, ValueError) as exc:
                problems.append("the %s cache cannot be read: %s" % ("kept" if baseline else "run's", exc))
        # every input the server read while the runner still wrote it: what it holds is not known to be whole
        # (the console is always used: the plan, R, the evidence of killed test runs)
        changed = changed_inputs(export, report_dir, used + [STREAM])
        if changed and result is not None:
            problems.append("changed while it was read: %s" % ", ".join(changed))
        if result is not None:
            reused = REUSED_RE.search(stream)
            # R: what gomutants says it took from the cache; a run's own cache is new, so none is taken from it
            restored_state = (selection or {}).get("baseline") or (selection or {}).get("resume_restored")
            result["reused"] = int(reused.group(1)) if reused else (0 if decision == ENABLED and not restored_state
                                                                    else None)
            result["unbound_signal"] = bind_kills(result["mutants"], stream)
            if any(m["status"] == "Pending" for m in result["mutants"]):
                result["completeness"] = model.PARTIAL
        full = no_space_line(stream)
        if full:
            # what ran out, in the words of what hit it: a reason when the tool's reports are missing, else a note;
            # before the first mutant it is the tool's failure, as any other (the stage quotes its error line)
            said = "the disk under the run filled up (%s)" % full
            if result is not None and result["source"] == "final":
                notes.append("gomutants: " + said)
            elif not measured_any(stream, report_dir.parent / MUTANTS_FILE, result):
                # found its mutants (or not even that) and measured none, nor took one from its cache (a cache kept
                # from an earlier run holds no result of this one): no result lost, the tool's failure
                return tests, [], None
            else:
                problems.append(said)
        if result is None:
            if decision == DISABLED and reached:
                # nothing was kept on the way: the line that says why stays with whatever is left (a fatal error
                # before the first mutant loses nothing to it, and is the tool's failure, as with any version)
                problems.append("the run ended before gomutants' reports and its results were not kept on the way "
                                "(%s)" % reason)
                notes = [n for n in notes if not n.startswith("gomutants: no result of a mutant is kept")]
            result = read_counter(report_dir.parent / MUTANTS_FILE, problems)
        elif problems and result["completeness"] == model.COMPLETE:
            result["completeness"] = model.PARTIAL
        if problems and result is not None and "; ".join(problems) not in (result.get("incomplete_reason") or ""):
            why = "; ".join(problems)
            result["incomplete_reason"] = "; ".join(filter(None, [result.get("incomplete_reason"), why]))
        if result is None:
            return tests, [], None
        if notes:
            result["notes"] = notes
        return tests, [], result


# gomutants' statuses (gomutants.json, the cache, the console) as the report model's
STATUSES = {"KILLED": "Killed", "LIVED": "Survived", "NOT COVERED": "NoCoverage", "TIMED OUT": "Timeout",
            "NOT VIABLE": "CompileError", "INFRA ERROR": "RuntimeError", "EQUIVALENT": "Ignored", "PENDING": "Pending"}
def scope_of_id(mutant_id):
    """The function a gomutants id names (`calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1` -> `Clamp`), or None for an
    id of another form."""
    parts = str(mutant_id).split(":")
    return parts[1] if len(parts) == 3 and parts[0].endswith(".go") and parts[1] else None


REUSED_RE = re.compile(r"Cache: (\d+) mutant outcomes reused")
FOUND_RE = re.compile(r"Discovering mutants\.\.\. (\d+) found")
PROGRESS_RE = re.compile(r"^\s*\[(\d+)/(\d+)\] ([A-Z][A-Z ]*?) (\S+?):(\d+):(\d+)(?: (.*?))?(?: \([^()]*\))?$")


def _whole(mutants, source, plan, **extra):
    pending = any(m["status"] == "Pending" for m in mutants)
    return model.new_mutation("gomutants", mutants, model.PARTIAL if pending else model.COMPLETE, source,
                              plan_size=plan, **extra)


def empty_replacements(mutants):
    """gomutants writes its Stryker report from Go, which leaves an empty `replacement` out (`omitempty`): a mutant
    without one deletes its span (v0.8.0's removed `go`, `defer` or select clause), its replacement "", as its cache
    and console have it, also for its fingerprint (`_place`)."""
    for mutant in mutants:
        if mutant.get("replacement") is None:
            mutant["replacement"] = ""
            if isinstance(mutant.get("_place"), dict) and mutant["_place"].get("replacement") is None:
                mutant["_place"]["replacement"] = ""


def pending_lost(mutants):
    """A final report's Pending mutant (gomutants stopped by SIGTERM) has no reason of its own: nothing shows its
    attempt did not start (gomutants runs several at once), so its result is lost, not `not reached`."""
    for mutant in mutants:
        if mutant["status"] == "Pending" and not mutant.get("pendingReason"):
            mutant["pendingReason"] = "result lost"
            mutant.setdefault("statusReason", "the run stopped before its result was written")


def plan_of(mutants, unlisted, total):
    """(M, unlisted): the plan's mutants a report lists (not Ignored) and those it names without an identity,
    checked against a count of the plan (`total`, the tool's own) where there is one; a count below what the
    report lists is not taken."""
    listed = sum(1 for m in mutants if m["status"] != "Ignored") + unlisted
    if isinstance(total, int) and not isinstance(total, bool) and total >= listed:
        return total, unlisted + total - listed
    return listed, unlisted


def plan_size(stream):
    """M: the mutants gomutants found (`Discovering mutants... N found`, the not covered with them), else the M of its
    `[N/M]` lines (those it tests), else None."""
    found = FOUND_RE.search(stream)
    if found:
        return int(found.group(1))
    totals = [int(m.group(2)) for m in map(PROGRESS_RE.match, stream.splitlines()) if m]
    return totals[-1] if totals else None


def measured_any(stream, counter, result=None):
    """Whether gomutants measured a mutant or took one's outcome from its cache: a measured outcome of this run that
    `result` recovered (its own cache, which holds only this run's), a `[N/M]` line of a measured one (not an INFRA
    ERROR), `N mutant outcomes reused`, or the live counter (`counter`, a file: on a full disk often all that is
    left of the console); finding them (`N found`) is not."""
    if result is not None and any(m.get("status") in model.MEASURED_STATUSES for m in result.get("mutants") or ()):
        return True
    lines = (PROGRESS_RE.match(line) for line in stream.splitlines())
    return (bool(REUSED_RE.search(stream)) or any(m and m.group(3) != INFRA_ERROR for m in lines)
            or Path(counter).is_file())


def reached_mutants(stream, counter):
    """Whether gomutants got to its mutants: it found them (`N found`), reused results of them from its cache, tested
    one (a `[N/M]` line) or the live counter (`counter`, a file) has counted them."""
    return (bool(FOUND_RE.search(stream)) or bool(REUSED_RE.search(stream))
            or any(map(PROGRESS_RE.match, stream.splitlines())) or Path(counter).is_file())


def read_own_report(path):
    """gomutants' own report (`-o`): None when there is none; ValueError when it is not one."""
    path = Path(path)
    if not path.is_file():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    files = document.get("files") if isinstance(document, dict) else None
    if not isinstance(files, list):
        raise ValueError("%s: not a gomutants report (no files)" % path)
    mutants, unreadable, unlisted = [], 0, 0
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError("%s: a file record is not an object" % path)
        mutations = entry.get("mutations")
        if mutations is not None and not isinstance(mutations, list):
            raise ValueError("%s: a file record has no list of mutations" % path)
        for item in mutations or []:
            item = item if isinstance(item, dict) else {}
            raw_status = item.get("status")
            status = STATUSES.get(raw_status) if isinstance(raw_status, str) else None
            if not item.get("id"):
                # a mutant of the plan whose identity is not known: counted, not measured
                unreadable, unlisted = unreadable + 1, unlisted + 1
                continue
            name = str(item["id"]).split(":", 1)[0]
            line = item["line"] if isinstance(item.get("line"), int) else 0
            column = item["column"] if isinstance(item.get("column"), int) else None
            if status is None or line == 0:
                # its record cannot be read: the mutant is known, its result is not
                unreadable += 1
                mutant = model.new_mutant(item["id"], name, item.get("type") or "?", "Pending", line, column,
                                          item.get("replacement"), pending_reason="result lost")
                mutant["statusReason"] = "its record in gomutants' report cannot be read"
                mutants.append(mutant)
                continue
            mutants.append(model.new_mutant(item["id"], name, item.get("type") or "?", status, line, column,
                                            item.get("replacement")))
    pending_lost(mutants)
    plan, unlisted = plan_of(mutants, unlisted, document.get("mutants_total"))
    result = _whole(mutants, "final", plan, unreadable=unreadable, unlisted=unlisted)
    if unlisted:
        result["completeness"] = model.PARTIAL
    if unreadable:
        result["completeness"] = model.PARTIAL
        result["incomplete_reason"] = "%d record(s) of gomutants' report cannot be read" % unreadable
    return result


def _module_paths(cache):
    """The module-relative paths of the files the cache's coverage profile names (`<module>/<path>:...`)."""
    module = str(cache.get("go_module") or "")
    paths = set()
    for line in str(cache.get("coverage_profile") or "").splitlines()[1:]:
        name = line.split(":", 1)[0]
        if module and name.startswith(module + "/"):
            paths.add(name[len(module) + 1:])
    return paths


def _full_path(rel, paths):
    """gomutants cuts the prefix the run's files share: the one module path that ends with `rel`, else `rel`."""
    found = [p for p in paths if p == rel or p.endswith("/" + rel)]
    return found[0] if len(found) == 1 else rel


UNREADABLE = "unreadable"


def restored_entries(path):
    """The entries of the cache the run was given (its copy in the snapshot): None when it was given none (no copy),
    UNREADABLE when the copy cannot be read."""
    path = Path(path)
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UNREADABLE
    entries = document.get("entries") if isinstance(document, dict) else None
    return entries if isinstance(entries, list) else UNREADABLE


def read_cache(path, stream, restored=None, reused=None, *, exact_resume=False):
    """What a run that died left in its cache: a mutant per entry; a mutant of a `[N/M]` console line with no entry
    (gomutants writes the cache in batches) is Pending, result lost, identified by that line; the plan's other mutants
    are unlisted. None when there is no cache; ValueError when it is not one.

    `restored`: the entries supplied by a baseline or exact retry, UNREADABLE when unknown. The console can identify
    an exact retest even when its entry equals a given one, but a conflicting outcome has not been checkpointed.
    Truncated previews and identical edits by different mutators can leave individual outcomes unattributable.
    Given entries not matched by the console are reused only when their number matches `reused` and the outcomes
    can be attributed."""
    path = Path(path)
    if not path.is_file():
        return None
    cache = json.loads(path.read_text(encoding="utf-8"))
    entries = cache.get("entries") if isinstance(cache, dict) else None
    if not isinstance(entries, list):
        raise ValueError("%s: not a gomutants cache (no entries)" % path)
    if restored == UNREADABLE:
        return model.new_mutation("gomutants", [], model.NONE, "per-mutant", incomplete_reason=(
            "the cache the run was given cannot be read: which results of the kept cache are this run's is not known"))
    given = {json.dumps(e, sort_keys=True) for e in restored or ()}
    matches = [match for line in stream.splitlines() if (match := PROGRESS_RE.match(line))]
    unchanged = {i for i, entry in enumerate(entries) if json.dumps(entry, sort_keys=True) in given} if given else set()
    # On a retry of the same selection, if the tool reused every given entry and those entries are all intact,
    # a console completion belongs to fresh work, even if its edit looks the same as a reused one.
    reused_indexes = unchanged if exact_resume and reused == len(given) == len(unchanged) else set()
    tested, complete_groups, uncertain_edits, lost, possible_reuses, surplus = _console_entries(
        entries, matches, unchanged, reused_indexes, reused)
    candidates = unchanged - tested
    found = FOUND_RE.search(stream)
    if (reused and reused > len(candidates) + possible_reuses
            and (not found or reused + len(matches) <= int(found.group(1)))):
        # A completion that never made the cache can occupy a slot otherwise matched to an unchanged entry.
        tested, complete_groups, uncertain_edits, lost, possible_reuses, surplus = _console_entries(
            entries, matches, unchanged, reused_indexes, reused, allow_uncheckpointed=True)
        candidates = unchanged - tested
    if not len(candidates) <= (reused or 0) <= len(candidates) + possible_reuses:
        error = "count_missing" if reused is None else "count_mismatch"
        result = model.new_mutation("gomutants", [], model.NONE, "per-mutant", incomplete_reason=(
            "the kept cache holds %d result(s) the run was given and gomutants says it reused %s: which are this "
            "run's is not known" % (len(candidates), "an unknown number" if error == "count_missing" else reused)))
        result["cache_reuse_error"] = error
        return result
    uncertain = {i for indexes in complete_groups.values() for i in indexes if i in unchanged}
    for indexes in uncertain_edits.values():
        uncertain.update(indexes)
    if uncertain:
        # A given entry matched only by an ambiguous console edit may instead have been reused. The count cannot
        # identify which given entries were reused in that case.
        uncertain.update(candidates)
    paths = _module_paths(cache)
    mutants, unreadable, unmatched = [], 0, []
    for index, entry in enumerate(entries):
        if index in uncertain:
            continue
        status = STATUSES.get((entry or {}).get("status"))
        rel, line, column = (entry or {}).get("rel_file"), (entry or {}).get("line"), (entry or {}).get("col")
        if status is None or not rel or not isinstance(line, int) or not isinstance(column, int):
            unreadable += 1
            continue
        name = _full_path(rel, paths)
        mutant = model.new_mutant("%s:%d:%d:%s:%s" % (name, line, column, entry.get("type"), entry.get("replacement")),
                                  name, entry.get("type") or "?", status, line, column, entry.get("replacement"))
        if index in lost:
            _mark_uncheckpointed(mutant, lost[index])
        mutants.append(mutant)
        if index not in reused_indexes:
            unmatched.append((rel, line, column, entry.get("original"), entry.get("replacement")))
    seen = {}
    ambiguous = 0
    for match in matches:
        rel, line, column = _console_place(match)
        change = console_change(match)
        infra = match.group(3) == INFRA_ERROR
        if not infra and ((rel, line, column), change) in uncertain_edits and match not in surplus:
            ambiguous += 1
            continue
        if not infra and ((rel, line, column), change) in complete_groups and match not in surplus:
            continue
        # the cache entry of this console line: same place, same edit (several mutants share a place); an INFRA ERROR
        # is never cached, so no entry is its
        fits = [] if infra or match in surplus else [
            e for e in unmatched if e[:3] == (rel, line, column) and _change_fits(change, e[3], e[4])]
        if len({e[3:] for e in fits}) > 1:
            # two edits the line could be (an edit of several lines shows its first line alone): which one this is
            # and whether the other's result is lost is not known; no entry is taken for it
            ambiguous += 1
            continue
        if fits:
            unmatched.remove(fits[0])  # equal edits at one place are one mutant's
            continue
        # measured on the console, gone with the batch the cache had not written yet (an INFRA ERROR is never
        # cached: bind_kills makes it a signal)
        key = (rel, line, column, change)
        seen[key] = seen.get(key, 0) + 1
        name = _full_path(rel, paths)
        replacement = change.split(ARROW, 1)[1] if ARROW in change else None
        mutant = model.new_mutant("%s:%d:%d:%s#%d" % (name, line, column, change, seen[key]), name, "?",
                                  "RuntimeError" if infra else "Pending", line, column, replacement)
        if infra:
            mutant["consoleChange"] = change
        else:
            _mark_uncheckpointed(mutant, match.group(3))
        mutants.append(mutant)
    plan = plan_size(stream)
    unlisted = max(0, plan - len(mutants)) if plan is not None else 0
    why = "the run ended before gomutants' reports: read from its cache"
    if ambiguous:
        why += "; %d console result(s) could not be told from another edit of their place" % ambiguous
    if uncertain:
        why += "; %d kept outcome(s) could not be attributed from the console" % len(uncertain)
    result = model.new_mutation("gomutants", mutants, model.PARTIAL, "per-mutant", plan_size=plan, unlisted=unlisted,
                                unreadable=unreadable, incomplete_reason=why)
    result["ambiguous_console_results"] = ambiguous
    return result


def _mark_uncheckpointed(mutant, outcome):
    mutant.update(status="Pending", pendingReason="result lost",
                  statusReason="gomutants reported %s, which its cache had not written yet" % outcome)


INFRA_ERROR = "INFRA ERROR"
ARROW = " \u2192 "  # gomutants' console: `<original> → <replacement>`, a multi-line original's first line alone


def _same_place(mutant, rel, line, column):
    name = mutant.get("file") or ""
    start = mutant.get("location", {}).get("start", {})
    return (name == rel or name.endswith("/" + rel)) and start.get("line") == line and start.get("column") == column


def _console_place(match):
    return match.group(4), int(match.group(5)), int(match.group(6))


def _console_entries(entries, matches, unchanged, reused_indexes, reused, *, allow_uncheckpointed=False):
    """Matched cache indexes, resolved groups, ambiguous old edits, contradicted outcomes, optional reuses and
    uncheckpointed observations of resolved groups."""
    at_place = defaultdict(list)
    for index, entry in enumerate(entries):
        if index not in reused_indexes and isinstance(entry, dict):
            rel, line, col = entry.get("rel_file"), entry.get("line"), entry.get("col")
            if isinstance(rel, str) and isinstance(line, int) and isinstance(col, int):
                at_place[(rel, line, col)].append(index)

    observations = defaultdict(list)
    for match in matches:
        if match.group(3) != INFRA_ERROR:
            observations[(_console_place(match), console_change(match))].append(match)
    fits = {(place, change): [i for i in at_place.get(place, ())
                             if _change_fits(change, entries[i].get("original"), entries[i].get("replacement"))]
            for place, change in observations}
    competing_previews = Counter(i for indexes in fits.values() for i in indexes)
    ordinals = Counter(int(match.group(1)) for match in matches)

    taken, complete, exact, surplus = set(), {}, set(), set()
    mixed, possible_reuses = {}, 0
    for key, group in observations.items():
        indexes = fits[key]
        if not indexes:
            continue
        # To account for a group, each result must be a separate completion, each cache entry must match
        # only this preview, and the outcomes must agree.
        if any(competing_previews[i] != 1 for i in indexes):
            continue
        original, arrow, replacement = key[1].partition(ARROW)
        if arrow and all(entries[i].get("original") == original and entries[i].get("replacement") == replacement
                         for i in indexes):
            exact.add(key)
        if allow_uncheckpointed and key in exact:
            old = [i for i in indexes if i in unchanged]
            fresh = [i for i in indexes if i not in unchanged]
            spare = len(group) - len(fresh)
            if old and spare > 0 and _completions_agree(entries, fresh, group, ordinals):
                # Completions left after accounting for any fresh checkpoints could come from old entries
                # or from uncheckpointed mutants sharing the edit. The count cannot bind their identities.
                most_retested = min(spare, len(old))
                taken.update(old[:most_retested])
                possible_reuses += most_retested
                mixed[key] = set(old)
                if len(indexes) == len(group) == 1 and entries[old[0]].get("status") != group[0].group(3):
                    # The cache holds no matching outcome, whether this completion belongs to the old mutator
                    # or to an identical edit. Report the completion without assigning it the old identity.
                    surplus.add(group[0])
                continue
        if reused and key in exact and len(indexes) > len(group):
            # Fresh checkpoints prove work on this exact edit. If they account for every completion, leave the
            # unchanged entries as reuse candidates. read_cache still checks the total against the reported reuse.
            indexes = [i for i in indexes if i not in unchanged]
        extra_fresh = (key in exact and len(fits[key]) < len(group)
                       and not unchanged.intersection(fits[key]))
        if (len(fits[key]) < 2 or len(indexes) != len(group)) and not extra_fresh:
            continue
        if not _completions_agree(entries, indexes, group, ordinals):
            continue
        if extra_fresh:
            # Each cached status accounts for one completion of this edit, whichever order the console used.
            checkpointed = Counter(entries[i].get("status") for i in indexes)
            for match in group:
                status = match.group(3)
                if checkpointed[status]:
                    checkpointed[status] -= 1
                else:
                    surplus.add(match)
        complete[key] = indexes
        taken.update(indexes)

    for key in exact - complete.keys() - mixed.keys():
        indexes = fits[key]
        old = [i for i in indexes if i in unchanged]
        fresh_count = len(indexes) - len(old)
        if not old or not fresh_count:
            continue
        # A partial exact group can take its console slots from either set of entries. Account for the range of
        # old entries it could have retested without choosing an old outcome to report. These groups are disjoint:
        # an entry matching any competing preview was excluded above.
        slots = min(len(observations[key]), len(indexes))
        most_retested = min(slots, len(old))
        least_retested = max(0, slots - fresh_count)
        taken.update(old[:most_retested])
        possible_reuses += most_retested - least_retested
        mixed[key] = set(old)

    uncertain, lost = {}, {}
    for match in matches:
        key = _console_place(match), console_change(match)
        if match.group(3) == INFRA_ERROR or key in complete or key in mixed:
            continue
        indexes = [i for i in fits[key] if i not in taken]
        edits = {(entries[i].get("original"), entries[i].get("replacement")) for i in indexes}
        if len(edits) != 1:
            continue
        index = indexes[0]
        taken.add(index)
        original, replacement = next(iter(edits))
        possible = fits[key]
        if (len(possible) > 1 or len(observations[key]) > len(possible)
                or not isinstance(original, str) or "\n" in original
                or not isinstance(replacement, str)):
            old = unchanged.intersection(possible)
            if old:
                # The ordinal can account for a completion, but its edit cannot identify any one of these old
                # outcomes. Include earlier slots too: another line can describe the same set of mutators.
                uncertain[key] = old
        elif index in unchanged and entries[index].get("status") != match.group(3):
            lost[index] = match.group(3)
    return taken, complete, uncertain | mixed, lost, possible_reuses, surplus


def _completions_agree(entries, indexes, group, ordinals):
    """Whether distinct console completions account for the supplied checkpointed outcomes."""
    if any(not (0 < int(m.group(1)) <= int(m.group(2))) or ordinals[int(m.group(1))] != 1 for m in group):
        return False
    checkpointed = Counter(entries[i].get("status") for i in indexes)
    return not checkpointed - Counter(m.group(3) for m in group)


def _change_fits(change, original, replacement):
    """Whether a console line's change can be the edit `original` → `replacement` (either may be unknown: None).
    gomutants prints `<original> → <replacement>`; of an original of several lines only its first line, alone."""
    if isinstance(original, str) and "\n" in original:
        return original.splitlines()[0].strip() == change.strip()
    if ARROW not in change:
        return original is None
    before, after = change.split(ARROW, 1)
    return (replacement is None or after == replacement) and (original is None or before == original)


def console_change(match):
    """The change of a console `[N/M]` line (PROGRESS_RE): `<original> → <replacement>` as gomutants printed it, an
    empty original or replacement included (` → break;`, `go → `), or a multi-line original's first line alone."""
    return match.group(7) or ""


def _mutant_fits(mutant, rel, line, column, change):
    if "consoleChange" in mutant:  # a mutant made from a console line: that line's change, exactly
        return _same_place(mutant, rel, line, column) and mutant["consoleChange"] == change
    return _same_place(mutant, rel, line, column) and _change_fits(change, None, mutant.get("replacement"))


def own_places(path):
    """{mutant id: (line, column)} of gomutants' own report (`-o`) at `path`: the place its console and cache name;
    {} when there is none or it cannot be read."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    places = {}
    files = document.get("files") if isinstance(document, dict) else None
    for entry in files if isinstance(files, list) else []:
        mutations = entry.get("mutations") if isinstance(entry, dict) else None
        for item in mutations if isinstance(mutations, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and all(
                    isinstance(item.get(k), int) and not isinstance(item.get(k), bool) for k in ("line", "column")):
                places[item["id"]] = (item["line"], item["column"])
    return places


def own_located(mutants, places):
    """Each mutant of the Stryker report at the place gomutants' own report gives it (`places`, own_places), which its
    console and cache name too: from v0.8.0 the Stryker report starts a mutant where its replaced span starts, which
    for a removed select clause is its `case` or `default`, not its first statement, and for RANGE_BREAK one column
    on. The span itself, the mutant's fingerprint (`_place`), stays the Stryker report's; its source line is the one
    of its new place (from the file the report carries). A mutant the own report does not name keeps its place. True
    when a place was taken from the own report."""
    taken = False
    for mutant in mutants:
        place = places.get(mutant.get("id"))
        location = mutant.get("location")
        if not place or not isinstance(location, dict):
            continue
        taken = True
        if (location.get("start") or {}).get("line") != place[0]:
            source = (mutant.get("_place") or {}).get("source")
            lines = source.splitlines() if isinstance(source, str) else []
            if 0 < place[0] <= len(lines):
                mutant["sourceLine"] = lines[place[0] - 1].strip()
            else:
                mutant.pop("sourceLine", None)  # the line of another place is not this one's
        mutant["location"] = dict(location, start={"line": place[0], "column": place[1]})
    return taken


def bind_kills(mutants, stream):
    """gomutants reports `INFRA ERROR` (a RuntimeError, with no reason) for a mutant whose `go test` was killed by a
    SIGKILL it did not send (its own memory limit and deadline give TIMED OUT): the console line names the mutant's
    place, which binds the kill to that mutant's own test run. Such a mutant is Pending, `signal`; a kill for memory
    looks the same (no kill is proven the kernel's for memory, so none is `memory`). A RuntimeError without its console
    line keeps its status, and the run says signal kills may have affected it: returns True then."""
    lines = [(m.group(4), int(m.group(5)), int(m.group(6)), console_change(m))
             for m in map(PROGRESS_RE.match, stream.splitlines()) if m and m.group(3) == INFRA_ERROR]
    errors = [m for m in mutants if m["status"] == "RuntimeError"]
    bound = []
    unbound = False
    for line in lines:
        # the line binds the one RuntimeError of its place and edit; two that fit it (an edit of several lines, whose
        # replacement the console does not show) or none leave the kill unbound
        fits = [m for m in errors if m not in bound and _mutant_fits(m, *line)]
        if len(fits) == 1:
            bound.append(fits[0])
        else:
            unbound = True
    for mutant in bound:
        start = mutant.get("location", {}).get("start", {})
        mutant["status"] = "Pending"
        mutant["pendingReason"] = "signal"
        mutant["statusReason"] = "its go test was killed by a signal gomutants did not send (INFRA ERROR at %s:%s)" % (
            start.get("line"), start.get("column"))
    for mutant in mutants:
        mutant.pop("consoleChange", None)
    return unbound or any(m not in bound for m in errors)


def install_of(version):
    """The install progon runs for `options.version` (`latest`, or a pinned release) when the profile has none."""
    return "GOBIN=%s go install github.com/gomutants/gomutants@%s" % (str(Path(BINARY).parent), version)


# The fields of a gomutants cache progon reads (`entries`, each entry's fields with their JSON types, and the texts
# that give the files' module paths): a cache of another format is not read, whatever gomutants' version
CACHE_ENTRY_FIELDS = {"rel_file": str, "line": int, "col": int, "type": str, "original": str, "replacement": str,
                      "status": str}
CACHE_TEXTS = ("go_module", "coverage_profile")  # read for the files' module paths, where the cache has them


def cache_format_problem(document):
    """Why progon does not read a gomutants cache (`document`, its parsed JSON) by its format, or None when it does:
    the fields it reads, with their types (`entries` a list, each entry's CACHE_ENTRY_FIELDS, CACHE_TEXTS text where
    the cache has them), and every entry's status one it knows (STATUSES). A cache without entries has nothing read
    wrongly."""
    if not isinstance(document, dict):
        return "it is not a JSON object"
    if not isinstance(document.get("entries"), list):
        return "it has no list of entries"
    for field in CACHE_TEXTS:
        if field in document and not isinstance(document[field], str):
            return "its %s is not text" % field
    for entry in document["entries"]:
        if not isinstance(entry, dict):
            return "an entry is not a JSON object"
        for field, kind in CACHE_ENTRY_FIELDS.items():
            value = entry.get(field)
            if not isinstance(value, kind) or isinstance(value, bool):
                return "an entry has no %s of the type progon reads" % field
        if entry["status"] not in STATUSES:
            return "an entry has the status %r, which progon does not know" % entry["status"][:40]
    return None


def cache_not_read(path, version):
    """The reason a decision to read gomutants' cache at `path` turns into one not to, by the cache's format
    (cache_format_problem); None when it is read or could not be opened (the reader handles that)."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError:
        return None
    except ValueError as exc:
        problem = "it cannot be decoded as JSON (%s)" % exc
    else:
        problem = cache_format_problem(document)
    if problem is None:
        return None
    return "the cache %s wrote is not in a format progon reads: %s" % (
        "gomutants " + version if version else "gomutants of an unknown version", problem)


# ENOSPC as Go, the C library and Python end their error lines with it (`write /x: no space left on device`,
# `[Errno 28] No space left on device`); a line that only holds the words (source text of a mutant's change) is none
NO_SPACE_RE = re.compile(r"[:\]]\s*no space left on device$", re.IGNORECASE)
# the end of a mutant's record, its duration (`(276ms)`, `(1.003s)`, `(1m2.5s)`), on a line after the arrow between
# the original and the replacement: a change of several lines puts the lines before it, the project's text
RECORD_END_RE = re.compile(r" \((?:[0-9.]+(?:ns|us|\u00b5s|\u03bcs|ms|s|m|h))+\)$")
NO_SPACE_SHOWN = 300  # characters of that line in the report


def no_space_line(stream):
    """The first line of the console that says a write found no space left on device (it names the file it wrote,
    hence the disk), cut to NO_SPACE_SHOWN characters; None without one. A mutant's own lines are not one (its change
    is the project's text): its `[N/M]` line and, of a change of several lines, those up to the arrow between the
    original and the replacement, then up to the one its duration ends (a line of the original that ends in one is
    its text). A record that never ends leaves the rest unquoted. The console is on that disk too, so the line may
    never have been written."""
    record = None  # inside a mutant's record of several lines: "original", then "replacement"
    for line in stream.splitlines():
        line = line.strip()
        if PROGRESS_RE.match(line) or record is not None:
            if record != "replacement" and ARROW.strip() not in line:
                record = "original"
            else:
                record = None if RECORD_END_RE.search(line) else "replacement"
        elif NO_SPACE_RE.search(line):
            return line if len(line) <= NO_SPACE_SHOWN else line[:NO_SPACE_SHOWN - 3] + "..."
    return None


def read_counter(path, problems):
    """The live counter (`done<TAB>total<TAB>survived`) when nothing else is left: K of M, no mutant."""
    try:
        fields = Path(path).read_text(encoding="utf-8").strip().split("\t")
        done, total = int(fields[0]), int(fields[1]) if fields[1] else None
    except (OSError, ValueError, IndexError):
        if not problems:
            return None
        return model.new_mutation("gomutants", [], model.NONE, "per-mutant", incomplete_reason="; ".join(problems))
    return model.new_mutation("gomutants", [], model.COUNTER, "counter", plan_size=total, done=done,
                              incomplete_reason="; ".join(problems) or "the run ended before gomutants' reports: only "
                                                                       "its counter is left")


# quiet_phase: the step running after the activity's line, and that line
TOOL_STAGES = ("test", "baseline")  # the runner's stages that run gomutants
QUIET_COVERAGE, QUIET_COVERAGE_RE = "gomutants' coverage run", re.compile(
    r"^(?:Resolving packages\.\.\. done \(|Collecting coverage\.\.\.(?!.*done \()|(?:ok|FAIL|\?)\s+\S+\t"
    r"|\s*\S+\t+coverage: [\d.]+% of statements)")
QUIET_BASELINE, QUIET_BASELINE_RE = "gomutants' baseline test run", re.compile(
    r"^(?:\s*|Collecting coverage\.\.\..*)done \([^()]*\)\s*$")
QUIET_MAP, QUIET_MAP_RE = "gomutants' per-test coverage map", re.compile(
    r"^(?:Discovering mutants\.\.\. \d+ found|Cache: \d+ mutant outcomes reused)")
# a later step, gomutants' error or a mutant: the coverage run is over (its own `Collecting coverage...` is not)
QUIET_STEP_RE = re.compile(r"^(?:(?!Collecting coverage)[A-Z][a-z]+ [a-z -]+\.\.\.|gomutants: |\s*\[\d+/\d+\] )")

BASELINE_FAILED = "gomutants: baseline test failed"
RERUN_STATUS = "baseline-rerun.status"  # `exit <code>`, `incomplete: <why>`, `skipped: <why>`, or `shown`
CONFIG_FILE = ".gomutants.yml"  # gomutants' config file, read from its working directory unless --config names one
# the keys of gomutants' config that change its baseline's go test (its packages, -tags, the test flags)
# (top-level keys of a YAML mapping, plain or quoted; a comment is none)
CONFIG_SCOPE_RE = r"""^["']?(tags|test-flags|integration)["']?[[:space:]]*:"""


SHOWN_STATUS = "shown"  # RERUN_STATUS of a gomutants that prints its failed baseline's output: no rerun
# v0.8.0 introduced both ratchet flags and the output of a failed baseline.
V08_AWK = ('{ v = $2; if (v !~ /^v[0-9]+[.][0-9]+[.][0-9]+/) exit; sub(/^v/, "", v); split(v, p, "."); '
           'if (p[1] + 0 > 0 || p[2] + 0 >= 8) print "yes" }')
VERSION_RE = re.compile(r"^v([0-9]+)\.([0-9]+)\.[0-9]+")


def _baseline_rerun(args, targets, ctx):
    """The runner's lines that run the go test of a failed gomutants baseline again, as gomutants ran it (`go test
    -count=1 [-tags=T] <targets> <test flags>` in its working directory), into RERUN_LOG: gomutants before
    v0.8.0 discards its output. The diagnostic asks for JSON to get output as individual tests run. A later
    gomutants prints the baseline's output after its error line: RERUN_STATUS is SHOWN_STATUS. Skipped, the reason in
    RERUN_STATUS, where the scope of gomutants' baseline is one progon does not reproduce: --integration (the packages
    that import the targets) or a config file that may set it."""
    report_dir = ctx.report_dir
    status = quote([report_dir + "/" + RERUN_STATUS])
    tags, flags, skip = baseline_scope(args)
    if skip:
        rerun = ["    printf '%%s\\n' %s > %s" % (quote(["skipped: " + skip]), status)]
    else:
        command = ["go", "test", "-json", "-count=1"] + (["-tags=" + tags] if tags else []) + list(targets) + flags
        config = quote(["skipped: its %s may set tags, test flags or --integration, which progon does not read"
                        % CONFIG_FILE])
        rerun = ["    if [ -f %s ] && grep -Eq %s %s; then" % (CONFIG_FILE, quote([CONFIG_SCOPE_RE]), CONFIG_FILE),
                 "      printf '%%s\\n' %s > %s" % (config, status),
                 "    else",
                 "      progon_baseline_diagnostic %s %s %s" % (quote([report_dir + "/" + RERUN_LOG]), status,
                                                                 quote(command)),
                 "    fi"]
    version_check = quote([V08_AWK, report_dir + "/" + VERSION_FILE])
    failure_line = quote(["^(Measuring baseline[.][.][.])?" + BASELINE_FAILED + "(:|$)", report_dir + "/" + STREAM])
    return (["progon_diag_tool_exit=$(cat %s 2>/dev/null || printf unknown)" % quote([ctx.exit_file]),
             'if [ "$progon_diag_tool_exit" -gt 0 ] 2>/dev/null && [ "$progon_diag_tool_exit" -le 128 ] &&',
             "    grep -Eq %s 2>/dev/null; then" % failure_line,
             '  if [ "$(awk %s 2>/dev/null)" = yes ]; then' % version_check,
             "    printf '%%s\\n' %s > %s" % (SHOWN_STATUS, status),
             "  else"]
            + rerun + ["  fi", "fi"])


TRUE_WORDS = ("1", "t", "T", "TRUE", "true", "True")  # Go's strconv.ParseBool


def baseline_scope(args):
    """(tags, test flags, why not) of gomutants' baseline from the profile's `args`, read as Go's flag package does
    (`-name` or `--name`, the value after `=` or as the next word, up to `--`; the last --tags wins, --test-flags add
    up and are split at whitespace): `why not` names what progon does not reproduce (--integration, --config), else
    None. The profile's args hold flags: the targets are the selection's."""
    tags, flags, integration, config = "", [], False, None
    words = list(args)
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == "--":
            break  # the flags end there, as in Go's flag package
        if not word.startswith("-") or word == "-":
            continue  # the value of another flag (`-w 2`): which flags take one only gomutants knows
        name, has_value, value = word.lstrip("-").partition("=")
        if name == "integration":
            integration = value in TRUE_WORDS if has_value else True
        elif name in ("tags", "test-flags", "config"):
            if not has_value and index < len(words):
                value, index = words[index], index + 1
            if name == "tags":
                tags = value
            elif name == "test-flags":
                flags += value.split()
            else:
                config = value
    if integration:
        return tags, flags, ("the profile's args set --integration: gomutants runs its baseline over the packages "
                             "that import the targets, which progon does not reproduce")
    if config is not None:
        return tags, flags, ("the profile's args name gomutants' config file (--config %s), which may set tags, test "
                             "flags or --integration; progon does not read it" % config)
    return tags, flags, None


def _own_cache(args):
    """The `--cache` the profile's args set, if any."""
    for arg in args:
        if arg == "--cache" or arg.startswith("--cache="):
            return arg
    return None


# Cache entries (`entries[].status`) a later run may reuse: the mutant was detected. gomutants also reuses LIVED,
# NOT VIABLE and EQUIVALENT (its cache.canReuse); those are tested again.
REUSED_CACHE_STATUSES = ("KILLED", "TIMED OUT")


def _prune_cache(document):
    """Drop the gomutants cache entries whose status is not in REUSED_CACHE_STATUSES; the rest of the file (its
    schema and tool version, the memoized coverage) is kept as it is. ValueError for a cache whose format progon does
    not read (cache_format_problem): its statuses are not known to mean what progon keeps."""
    problem = cache_format_problem(document)
    if problem:
        raise ValueError("not a gomutants cache progon reads: %s" % problem)
    entries = document["entries"]
    kept = [e for e in entries if isinstance(e, dict) and e.get("status") in REUSED_CACHE_STATUSES]
    document["entries"] = kept
    return len(entries) - len(kept)


GO_FAIL_RE = re.compile(r"--- FAIL: (\S+)")
GO_PACKAGE_FAIL_RE = re.compile(r"^FAIL\t(\S+)")
GO_LOCATION_RE = re.compile(r"^\s+([^\s:]+\.go):(\d+): (.*)$")


def initial_failures(text):
    """gomutants runs `go test` for coverage first; when that fails it prints the go test output,
    then `gomutants: coverage run failed`: its failed tests (go_failures)."""
    if "gomutants: coverage run failed" not in text:
        return []
    return go_failures(text)


SHOWN_RERUN_LINES = 10


def baseline_failures(text, report_dir, version):
    """gomutants runs `go test` a second time before any mutant, its baseline: when it fails, the console has
    `gomutants: baseline test failed: <error>`, then what gomutants shows of its output (from v0.8.0 on, go
    test's output, its first and last MiB; before, nothing or its standard error). That is a failed test of the initial
    run, `baseline test run`; the tests that failed in that output follow as failed tests of their packages. Before
    v0.8.0 the message says what progon's rerun of the same go test showed (RERUN_LOG, RERUN_STATUS)."""
    if BASELINE_FAILED not in text:
        return []
    report_dir = Path(report_dir)
    error = [l for l in text[text.index(BASELINE_FAILED) + len(BASELINE_FAILED):].lstrip(": ").splitlines()
             if l.strip()]
    try:
        status = (report_dir / RERUN_STATUS).read_text(errors="replace").strip()
    except OSError:
        status = ""
    if status == SHOWN_STATUS:
        return _shown_baseline(error)
    if not status and len(error) > 1:
        # A full disk can leave the status absent or empty after the log was written.
        match = VERSION_RE.match(version or "")
        if match and (int(match[1]), int(match[2])) >= (0, 8):
            return _shown_baseline(error)
    message = ["gomutants' baseline, its second run of the tests after the coverage run, failed, and gomutants does "
               "not show its output: %s" % (error[0] if error else "no error given")]
    message += error[1:]
    try:
        log = (report_dir / RERUN_LOG).read_text(errors="replace")
    except OSError:
        log = None
    incomplete = status.startswith("incomplete: ")
    named = _rerun_failures(log) if (incomplete or status.startswith("exit ")) and log is not None else []
    where = "progon ran the same go test again (results/gomutants/%s)" % RERUN_LOG
    if status.startswith("skipped: "):
        message.append("progon did not run it again: %s." % status[len("skipped: "):])
    elif incomplete:
        message[0] += "; baseline diagnostic incomplete: %s" % status[len("incomplete: "):]
        if log is not None:
            message.append("Partial diagnostic output: results/gomutants/%s" % RERUN_LOG)
    elif not status.startswith("exit ") or log is None:
        message.append("progon's run of the same go test again left no result.")
    elif named:
        message.append("%s: %d test(s) failed in it, listed with this one. A test that passes once and fails when run "
                       "again depends on what an earlier run left (a database, a file)." % (where, len(named)))
    elif status == "exit 0":
        message.append("%s: it passed. The failure does not repeat: a flaky test, or one that depends on what ran "
                       "before it." % where)
    else:
        message.append("%s: it failed too (%s) without a failed test progon can name; its last lines:" % (where,
                                                                                                      status))
        message += [l for l in log.splitlines() if l.strip()][-SHOWN_RERUN_LINES:]
    return [initial_failure("baseline test run", "gomutants", "\n".join(message))] + named


def _rerun_failures(log):
    """The forwarded test flags can make the rerun emit Go test JSON events."""
    events = read_events(log.splitlines())
    if any(event.get("Action") and ("Package" in event or "ImportPath" in event) for event in events):
        return [dict(test, rawStatus=INITIAL_RUN) for test in parse_events(events) if test["status"] == model.FAILED]
    return go_failures(log)


def _shown_baseline(error):
    """The failed baseline of a gomutants that shows its output (`error`: the error line, then that output's non-empty
    lines): `baseline test run` and the tests that failed in that output."""
    output = error[1:]
    sections = OMITTED_RE.split("\n".join(output))
    named = [test for section in sections for test in go_failures(section)]
    message = ["gomutants' baseline, its second run of the tests after the coverage run, failed: %s"
               % (error[0] if error else "no error given")]
    where = "gomutants showed its output (results/gomutants/%s)" % STREAM
    if named:
        message.append("%s: %d test(s) failed in it, listed with this one. A test that passes once and fails when run "
                       "again depends on what an earlier run left (a database, a file)." % (where, len(named)))
    elif output:
        message.append("%s without a failed test progon can name; its last lines:" % where)
        message += output[-SHOWN_RERUN_LINES:]
    else:
        message.append("gomutants showed no output of it.")
    if len(sections) > 1:
        message.append("gomutants left out the middle of a long output: a failed test there is not named.")
    return [initial_failure("baseline test run", "gomutants", "\n".join(message))] + named


# gomutants' mark where it left out the middle of a long go test output (its first and last MiB kept)
OMITTED_RE = re.compile(r"^\[\.\.\. \d+ bytes of output omitted \.\.\.\]$", re.MULTILINE)


def go_failures(text):
    """Each `--- FAIL: <test>` of go test's output with its `file.go:N: ...` lines becomes a failed test of the
    package named by the next `FAIL<TAB><package>` line."""
    tests = []
    pending = []
    current = None
    for line in text.splitlines():
        match = GO_FAIL_RE.search(line)
        if match:
            current = {"name": match.group(1), "message": [], "file": None, "line": None}
            pending.append(current)
            continue
        location = GO_LOCATION_RE.match(line)
        if location and current is not None:
            if current["file"] is None:
                current["file"], current["line"] = location.group(1), int(location.group(2))
            current["message"].append("%s:%s: %s" % location.groups())
            continue
        package = GO_PACKAGE_FAIL_RE.match(line)
        if package:
            for test in pending:
                tests.append(initial_failure(test["name"], package.group(1), "\n".join(test["message"]) or None,
                                             test["file"], test["line"]))
            pending, current = [], None
    for test in pending:
        tests.append(initial_failure(test["name"], "initial test run", "\n".join(test["message"]) or None,
                                     test["file"], test["line"]))
    return tests


def _changed_lines_only(selection, since):
    """The line selection cut down to the lines changed since the fork point; packages left without a line go."""
    lines = {}
    for name, ranges in selection["lines"].items():
        changed = since["changes"].get(name, [])
        kept = [[max(a, c), min(b, d)] for a, b in ranges for c, d in changed if max(a, c) <= min(b, d)]
        if kept:
            lines[name] = targets_module.merge_ranges(kept)
    if not lines:
        raise NothingToMutate("gomutants: none of the selected lines changed since the fork point %s of %s"
                              % (since["base"][:12], since["ref"]))
    units = {t: [n for n in names if n in lines] for t, names in selection["line_units"].items()}
    targets = [t for t in selection["targets"] if units.get(t)]
    return dict(selection, lines=lines, targets=targets, line_units={t: units[t] for t in targets},
                line_targets=[w for w in selection["line_targets"] if w[1] in targets],
                since=dict(selection["since"], files=sorted(n[len(selection["lines_workdir"]):] for n in lines)))


SHOWN_LINES = 6


def lines_note(selection):
    """One line: which lines the run was aimed at, the way the caller named them, shortened."""
    ranged = {}
    whole = []
    for given, pattern in selection["line_targets"]:
        core, span = targets_module.split_span(given)
        if span:
            ranged.setdefault(core, []).append(span[1:])
        else:
            whole.append(given)
    parts = ["%s:%s" % (core, ",".join(spans)) for core, spans in ranged.items()] + \
        ["%s (all lines)" % given for given in whole]
    shown = ", ".join(parts[:SHOWN_LINES]) + (" (+%d more)" % (len(parts) - SHOWN_LINES)
                                              if len(parts) > SHOWN_LINES else "")
    text = "gomutants: only mutants that start on the selected lines: " + shown
    if selection.get("since"):
        count = sum(last - first + 1 for ranges in selection["lines"].values() for first, last in ranges)
        text += "; of them changed since %s: %d line(s) in %d file(s)" % (selection["since"]["ref"], count,
                                                                          len(selection["lines"]))
    return text


class _GoView:
    """The Go environment without Go adapter options: gomutants runs `go test` itself."""
    options = {"goflags": None}


def _is_source(name):
    """A changed file the tool can mutate: a non-test .go file outside testdata and vendor."""
    directory, base = posixpath.split(name)
    parts = directory.split("/") if directory else []
    return (base.endswith(".go") and not base.endswith("_test.go") and not base.startswith((".", "_"))
            and not any(p in ("testdata", "vendor") or p.startswith((".", "_")) for p in parts))


def go_packages(files, weigh):
    """{package directory: weight} for workdir-relative `files` ({path: value}); weight sums weigh(value).

    A package is a directory with a non-test `.go` file; the go tool's `./...` skips
    directories named `testdata` or `vendor` or starting with `.` or `_`, files starting
    with `.` or `_`, and directories of other modules (with their own go.mod).
    """
    modules = {posixpath.dirname(name) for name in files if posixpath.basename(name) == "go.mod"} - {""}
    packages = {}
    for name, value in files.items():
        directory, base = posixpath.split(name)
        if not base.endswith(".go") or base.endswith("_test.go") or base.startswith((".", "_")):
            continue
        parts = directory.split("/") if directory else []
        if any(p in ("testdata", "vendor") or p.startswith((".", "_")) for p in parts):
            continue
        if any("/".join(parts[:depth]) in modules for depth in range(1, len(parts) + 1)):
            continue
        packages[directory] = packages.get(directory, 0) + max(1, weigh(value))
    return packages


def _pattern_matches(target, directory):
    """Whether the package pattern `target` (as `./...`, `./dir/...`, `./dir` or `.`, relative to workdir) takes the
    package in `directory`; None for a pattern of another form (an import path), which only the go tool resolves."""
    if target == "./...":
        return True
    if target.startswith("./") and target.endswith("/..."):
        root = posixpath.normpath(target[2:-4])
        return directory == root or directory.startswith(root + "/")
    if target == "." or (target.startswith("./") and "..." not in target):
        clean = posixpath.normpath(target)
        return directory == ("" if clean == "." else clean)
    return None


def _pattern(directory):
    return "./" + directory if directory else "."


def _line_count(path):
    with open(path, "rb") as handle:
        return handle.read().count(b"\n")
