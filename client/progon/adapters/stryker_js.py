"""JS/TS mutation adapter: StrykerJS.

`npx stryker run [config] --concurrency <workers> --reporters json,progress-append-only`.
The JSON report is read from the path the project's config writes
(`report`, default `reports/mutation/mutation.json`). Targets are `--mutate`
patterns; `--since REF` turns the changed line ranges of source files into
`--mutate file:first-last` entries (test files excluded).

`command` replaces `npx --no-install stryker run` with a wrapper of the project's (e.g. one that adjusts
`--mutate` before it starts Stryker): it gets the config file, `--concurrency`, `--reporters`, `--incremental`
and `--mutate` as StrykerJS would, and must run Stryker with them and write the report where `report` says.

A full run with `--baseline` keeps the incremental file between runs as state: with it, StrykerJS
(`--incremental --incrementalFile <file>`) re-tests only mutants whose code or
covering tests changed. StrykerJS keeps a survivor's verdict when only the tests
changed, so the client drops every kept result other than Killed and Timeout before the run
(`prune_state`) and those mutants are tested again. `force` passes `--force`,
which runs every mutant and rewrites the file. An exact retry can use the interrupted run's incremental
report. The event recorder can report a result that did not reach that native file during shutdown.
The retry measures that mutant again. A run with incremental support disabled uses an isolated scratch file.

Results on the way: with the default command, no `--reporters` of the profile's own, a JSON config (or none) whose
`eventReporter.baseDir` stays inside workdir, and @stryker-mutator/core of a version progon reads, the runner adds
the `event-recorder` reporter; its events (`NNNNN-<event>.json` in that directory, under repo/) come back through the
declared exports. A run without its JSON report is read from them: the plan (`onMutationTestingPlanReady`, M its
mutants but the Ignored), each mutant tested (`onMutantTested`). Anything else, or a config `prepare` changed,
leaves the run as before, with one line. StrykerJS 10.1.1's recorder writes its events without waiting for them
(only its wrap-up does): a run killed outright may lose the last of them without a gap in their numbering; their
mutants are then without an event, `Pending`, `result lost`, like any untested one.

`--split` divides the `--mutate` patterns the caller names, or the
`file:first-last` entries of `--since`, weighted by their line count. The
config's own `mutate` set is not listed (a config can be JavaScript), so a
split without targets or `--since` is refused. Exclusion patterns (`!...`)
go to every part in their original positions relative to the includes.
"""

import fnmatch
import json
import math
import posixpath
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

from .. import death, model, state
from .. import targets as targets_module
from ..errors import NothingToMutate, ProgonError, UsageError
from .base import (CHANNEL_FILE, DISABLED, ENABLED, MUTANTS_FILE, STATE_FAILED, STATE_OK, changed_inputs, channel_decision,
                   quote, resource_text)
from .mutation import (REPO_PREFIX, UTF16, MutationAdapter, initial_failure, mte_fingerprint, mte_mutants, prune_json,
                       prune_mte_report, read_report_or_none, read_stream, recorded_version, string_option,
                       tool_pipeline, unreadable_reason)

REPORT = "mutation.json"
STREAM = "stream.log"
INCREMENTAL = "stryker-incremental.json"
INCREMENTAL_OPTIONS = ("--incremental", "--incrementalFile")
ISOLATED_INCREMENTAL = "stryker-incremental-unused.json"  # under the scratch directory, outside the snapshot
# StrykerJS also mutates the scripts inside HTML, Vue and Svelte files (its instrumenter parses them).
SOURCE_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".html", ".htm", ".vue", ".svelte")
TEST_PATTERNS = ("*.test.*", "*.spec.*", "*/__tests__/*", "*/test/*", "*.d.ts")
DEFAULT_COMMAND = ["npx", "--no-install", "stryker", "run"]
REPORTERS = "json,progress-append-only"
REPORTERS_MARK = REPORTERS + "@PROGON_SJS_EVENTS@"
SUPPORTED_VERSIONS = ("10.1.1",)  # @stryker-mutator/core versions whose events progon reads
VERSION_FILE = "stryker-js-version.txt"
# The config files StrykerJS looks for in its working directory, in no order progon relies on: one of them, at most.
CONFIG_NAMES = tuple("%s.%s" % (stem, ext) for stem in ("stryker.conf", ".stryker.conf", "stryker.config",
                                                         ".stryker.config") for ext in ("json", "js", "mjs", "cjs"))
DEFAULT_EVENTS = "reports/mutation/events"  # eventReporter.baseDir's default, relative to the working directory
EVENT_RE = re.compile(r"^(\d+)-(\w+)\.json$")
SOURCE_MISMATCH = "split-source-mismatch.txt"
BUDGET_REPORT = "mutation-budget.json"
TIMING_REPORT = "mutation-timing.json"
BUDGET_PLUGIN = "stryker_js_budget.mjs"
BUDGET_ARGS_MARK = "@PROGON_SJS_BUDGET_ARGS@"
TIMING_LOOKBACK = 50  # cap the extra search beyond the census and the usual timing window


def _bool_option(value, fail, key):
    if not isinstance(value, bool):
        fail(key, "must be true or false")
    return value


def _command_option(value, fail, key):
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        fail(key, "must be a non-empty command, e.g. [\"node\", \"scripts/mutation-diff.mjs\"]")
    return list(value)


def _range_lines(entry):
    """`file:first-last` → the number of lines of the range."""
    first, _, last = entry.rpartition(":")[2].partition("-")
    return int(last) - int(first) + 1


def _target_weights(targets, profile, files):
    """The `--split` units of named targets (workdir-relative, as check_targets gives them): a pattern weighs the lines
    of the source files under workdir it takes less those a later `!` pattern excludes; `file:first-last`, its lines.
    None (not known) for a pattern that takes no source file under workdir (one read from a directory above it).
    Patterns that take only files a later exclusion clears do not become units."""
    local = targets_module.under_workdir(files, profile)
    names = sorted(n for n in local if n.endswith(SOURCE_EXTENSIONS))
    units, excluded, seen = [], set(), set()
    for target in reversed(targets):
        negative = target.startswith("!")
        core, span = targets_module.split_span(target[1:] if negative else target)
        matched = [name for name in names if targets_module.glob_match(core, name)]
        if negative:
            excluded.update(matched)
            continue
        if target in seen:
            continue
        seen.add(target)
        active = [name for name in matched if name not in excluded]
        if matched and not active:
            continue
        line_range = targets_module.LINE_RANGE_RE.fullmatch(span)
        if line_range:
            first, last = map(int, line_range.groups())
            units.append((target, last - first + 1, {core: [(first, last)]}))
            continue
        covers = {}
        for name in active:
            try:
                covers[name] = len(targets_module.text_lines(Path(local[name]).read_bytes()))
            except OSError:
                covers = None
                break
        units.append((target, sum(covers.values()), covers) if covers else (target, None))
    return units[::-1]


def _literal_ranges(patterns, local):
    """Canonical ranges for literal, workdir-relative targets. Leave ordered glob selections to Stryker."""
    ranges = {}
    for pattern in patterns:
        path, suffix = targets_module.split_span(pattern)
        if path not in local or pattern.startswith("!") or any(c in path for c in "*?[]{}!,"):
            return None
        span = targets_module.LINE_RANGE_RE.fullmatch(suffix)
        count = len(targets_module.text_lines(local[path].read_bytes()))
        first, last = map(int, span.groups()) if span else (1, count)
        if not 1 <= first <= last <= count:
            if count or span:
                return None
        else:
            ranges.setdefault(path, []).append((first, last))
    normalized = {path: sorted(set(spans)) for path, spans in ranges.items()}
    if any(first <= previous for spans in normalized.values()
           for (_, previous), (first, _) in zip(spans, spans[1:])):
        return None  # combining overlapping targets could add mutants the tool excluded
    return normalized


def _coverage_key(profile, files):
    from ..resume import snapshot_inputs_key
    keys = ("workdir", "image", "image_build", "image_setup", "prepare", "env", "network")
    settings = {key: getattr(profile, key, None) for key in keys}
    settings["fixtures"] = [vars(fixture) for fixture in getattr(profile, "fixture", ())]
    description = getattr(profile, "image_description", None)
    if description is not None:
        build = description.document()
        settings["image_folders"] = [build["final"], sorted((folder["name"], folder["tree"]) for folder in build["folders"])]
    return snapshot_inputs_key(files, settings)


def _observed_lines(history, local, checksums, requested, coverage_key):
    """Use one plan per requested span, so a mutant crossing a historical join cannot be missed."""
    from ..estimate import HISTORY
    weights, testable, crossing, timings, inclusive_timings = {}, {}, {}, [], []
    legacy_counts = Counter()
    overhead, census_size = 0, 0
    current_coverage = None
    requested_spans = {(path, first, last) for path, spans in requested.items() for first, last in spans}
    missing = requested_spans.copy()
    full_phase = False
    for checked, sample in enumerate(history, 1):
        if sample is not None:
            patterns, counts, uncovered, previous, timing, setup, saved_coverage = sample
            selected = _literal_ranges(patterns, local)
            matching = {path: spans for path, spans in (selected or {}).items()
                        if path in checksums and checksums[path] == previous.get(path)}
            has_coverage_key = matching and uncovered and isinstance(saved_coverage, str)
            if has_coverage_key and current_coverage is None:
                current_coverage = coverage_key() or ""
            if not current_coverage or current_coverage != saved_coverage:
                uncovered = {}
                if has_coverage_key and timing is not None:
                    # The execution rate is still evidence. The old share of
                    # mutants with tests no longer limits the work that can run.
                    if timing.projected_rate is not None:
                        timing = replace(timing, rate=timing.projected_rate)
                    elif timing.density < 1:
                        timing = replace(timing, rate=timing.rate / timing.density,
                                         fraction=timing.size / timing.census, density=1)
            if matching and timing is not None:
                # Legacy projections cannot displace legacy measurements that can anchor a phase timing.
                if setup is None:
                    projection = timing.projected_rate is not None
                    if legacy_counts[projection] < HISTORY:
                        legacy_counts[projection] += 1
                        inclusive_timings.append(timing)
                elif len(timings) < HISTORY:
                    if not timings:
                        overhead = setup
                    timings.append(timing)
                    if not full_phase and timing.complete_rate is not None and timing.fraction == 1:
                        full_phase = all(any(a <= first <= last <= b for a, b in matching.get(path, ()))
                                         for path, first, last in requested_spans)
            covered = {(path, first, last) for path, first, last in missing
                       if any(a <= first <= last <= b for a, b in matching.get(path, ()))}
            for path, first, last in covered:
                lines = weights.setdefault(path, {})
                measured = Counter()
                without_tests = Counter()
                for (file, start, end), count in counts.items():
                    if file == path and first <= start <= end <= last:
                        measured[start] += count
                        without_tests[start] += uncovered.get((file, start, end), 0)
                        census_size += count
                        crossing.setdefault(path, set()).update(range(start + 1, end + 1))
                lines.update((line, measured[line]) for line in range(first, last + 1))
                testable.setdefault(path, {}).update((line, measured[line] - without_tests[line])
                                                     for line in range(first, last + 1))
            missing -= covered
        if not missing:
            if checked >= TIMING_LOOKBACK and len(timings) + len(inclusive_timings) >= HISTORY:
                break
            if len(timings) == HISTORY and (legacy_counts[False] == HISTORY or full_phase):
                break
    if missing:
        return {}, {}, {}, [], [], 0, 0, None
    if full_phase:
        inclusive_timings = []
    return weights, testable, crossing, timings, inclusive_timings, overhead, census_size, current_coverage


def _timing_rank(timing):
    return round(timing.size), timing.fraction, timing.rate


def _representative_rate(timings, inclusive_timings, overhead, census_size):
    """Return the census rate, number of supporting samples and estimate for one scheduled mutant."""
    from ..estimate import HISTORY
    if not timings:
        timings, inclusive_timings = inclusive_timings[:HISTORY], []
    if not timings:
        return None, 0, None
    reference_timing = max(timings, key=_timing_rank)
    reference_size, reference_fraction, reference = _timing_rank(reference_timing)
    narrow_reference = (reference_fraction == 1 and reference_timing.census < census_size
                        and reference_timing.projected_rate is None)
    tested_reference = reference_timing.projected_rate or reference / reference_timing.density
    legacy_references = []
    for timing in inclusive_timings:
        size = round(timing.size)
        broader_complete = timing.fraction == 1 and narrow_reference
        if (size > reference_size and (timing.fraction > reference_fraction or broader_complete)
                and timing.elapsed is not None):
            # Setup includes preparation before the test stage. Deduct it from
            # whole-run time, then cap the estimate at the original rate so time
            # spent outside the runner cannot inflate the legacy reference.
            execution_rate = min(timing.rate, (timing.elapsed - overhead) / timing.size * timing.density)
            if execution_rate > 0:
                legacy_references.append((size, timing.fraction, execution_rate, execution_rate / timing.density))
    if legacy_references:
        _, _, reference, tested_reference = max(legacy_references)
    # Apply a partial report's observed rate to the share it measured. Estimate the
    # rest from a more representative sample if there is one.
    candidates, tested_candidates = [], []
    for timing in timings:
        fraction = timing.fraction
        if legacy_references:
            # Even a complete sample of a smaller range leaves the rest of the selection unmeasured.
            fraction *= min(1, timing.census / census_size)
        candidates.append(reference + (timing.rate - reference) * fraction)
        tested_rate = timing.projected_rate or timing.rate / timing.density
        tested_candidates.append(tested_reference + (tested_rate - tested_reference) * fraction)
    rate = max(candidates)
    scheduled_rate = max(timing.projected_rate or timing.complete_rate or 0 for timing in timings)
    return rate, len(timings) + len(legacy_references), max(max(tested_candidates), scheduled_rate)


def _line_parts(ranges, weights, cut_weights, capacity, crossing):
    """Cut contiguous spans near capacity while keeping every selected line in exactly one range."""
    units = []
    for path, spans in ranges.items():
        for first, last in spans:
            start, total, tests = first, 0, 0
            for line in range(first, last + 1):
                amount = cut_weights[path][line]
                if tests and amount and tests + amount > capacity and line not in crossing.get(path, ()):
                    units.append(("%s:%d-%d" % (path, start, line - 1), total, tests))
                    start, total, tests = line, 0, 0
                total += weights[path][line]
                tests += amount
            units.append(("%s:%d-%d" % (path, start, last), total, tests))
    return units


class StrykerJsAdapter(MutationAdapter):
    resume_across_parts = True

    def early_oom_phase(self, phase, activity, quiet):
        if "DryRunExecutor Starting initial test run" in (activity or ""):
            return "initial test run"
        return None

    name = "stryker-js"
    default_install = "npm ci --no-audit --no-fund"
    extra_options = {"command": (_command_option, list(DEFAULT_COMMAND)),
                     "config": (string_option, None), "report": (string_option, "reports/mutation/mutation.json"),
                     "force": (_bool_option, False)}

    def validate_options(self, options, fail):
        result = super().validate_options(options, fail)
        # progon passes the one incremental file of the run (the kept state, or a new one outside --baseline); a
        # second one in the profile would win on StrykerJS's command line (the last value counts) and bring back
        # results of an earlier run.
        for key in ("args", "command"):
            for argument in result[key]:
                if argument.split("=", 1)[0] in INCREMENTAL_OPTIONS:
                    fail(key, "%s is progon's to set: a --full --baseline run reuses the kept results, every other "
                              "run none" % argument.split("=", 1)[0])
        return result

    def check_targets(self, selection, profile, files, hidden):
        targets, notes = targets_module.check_file_globs(selection["targets"], profile, files, hidden,
                                                         SOURCE_EXTENSIONS, self.name, ordered_exclusions=True)
        return dict(selection, targets=targets), notes

    def apply_since(self, selection, since, profile):
        entries = []
        for path, ranges in sorted(since["changes"].items()):
            if not path.endswith(SOURCE_EXTENSIONS) or any(fnmatch.fnmatch("/" + path, "*" + p) for p in TEST_PATTERNS):
                continue
            prefix = "" if profile.workdir == "." else profile.workdir.rstrip("/") + "/"
            if prefix and not path.startswith(prefix):
                continue
            entries += ["%s:%d-%d" % (path[len(prefix):], first, last) for first, last in ranges]
        if not entries:
            raise NothingToMutate("stryker-js: no changed source lines since %s (test files left out)" % since["ref"])
        selection["targets"] = entries
        selection["since"] = {"ref": since["ref"], "base": since["base"]}
        return selection

    # A named --mutate pattern weighs the source lines of the files it takes; `file:first-last`, its lines.
    explicit_basis = "file-lines"

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("since"):
            return [(entry, _range_lines(entry)) for entry in selection["targets"]]
        if explicit:
            return _target_weights(selection["targets"], profile, files)
        return super().split_units(selection, profile, explicit, since, files)

    def shared_target(self, target):
        return target.startswith("!")

    def refine_split(self, profile, selection, files, runs_dir, wanted, rate, runs):
        """Return smaller units for a concrete file or range whose weight would make a part too large."""
        from .. import estimate, snapshot
        from .stryker_net import posix_cksum

        local = {name: Path(path) for name, path in targets_module.under_workdir(files, profile).items()}

        def coverage_key():
            try:
                return _coverage_key(profile, {**files, **snapshot.snapshot_links(profile.sources)})
            except (OSError, ProgonError):
                return None  # the census is still usable when the test inputs cannot be compared

        try:
            ranges = _literal_ranges(selection["targets"], local)
            if not ranges:
                return None
            checksums = {name: "%d %d" % posix_cksum(local[name].read_bytes()) for name in ranges}
            history = estimate.line_history(runs_dir, profile, self.name)
            observed, testable, crossing, timings, inclusive_timings, overhead, count, saved_coverage = _observed_lines(
                history, local, checksums, ranges, coverage_key)
        except OSError:
            return None
        selected = [(name, first, last) for name, spans in ranges.items() for first, last in spans]
        lines = sum(last - first + 1 for _, first, last in selected)
        if not count:
            return None
        rate, runs, single_mutant_rate = _representative_rate(timings, inclusive_timings, overhead, count)
        if wanted is None and rate is None:
            return None
        if isinstance(wanted, int):
            parts = wanted
        elif rate is None:
            parts = estimate.AUTO_PARTS_WITHOUT_ESTIMATE
        elif estimate.setup_leaves_no_room_for_one_mutant(profile.timeout_seconds, overhead, single_mutant_rate):
            parts = 1
        else:
            need = count * rate / (estimate.mutation_budget(profile.timeout_seconds, overhead) * estimate.AUTO_FILL)
            limit = estimate.auto_part_limit(lines, profile.timeout_seconds, overhead)
            parts = max(1, math.ceil(min(limit, need)))
        # A part can contain several smaller ranges. More units than parts let the partition balance dense
        # intervals against other files with a few mutants each.
        scheduled = sum(sum(line_weights.values()) for line_weights in testable.values())
        balance_tests = rate is not None and 0 < scheduled < count
        cut_weights = testable if balance_tests else observed
        capacity = max(1, (scheduled if balance_tests else count) // parts)
        spans = _line_parts(ranges, observed, cut_weights, capacity, crossing)
        if balance_tests and isinstance(wanted, int) and len(spans) < wanted:
            spans = _line_parts(ranges, observed, observed, max(1, count // parts), crossing)
            balance_tests = False
        units = [(target, total) for target, total, _ in spans]
        # Keep the actual census in each run's work record. Redistribute only
        # the estimated cost, whose rate is expressed per census entry.
        planning_units = [(target, count * tests / scheduled) for target, _, tests in spans] if balance_tests else units
        selection["split_sources_expected"] = {"files": checksums, "coverage": saved_coverage if balance_tests else None}
        return units, rate, runs, "mutants", overhead, single_mutant_rate, planning_units

    def part_selection(self, selection, targets):
        if any(t not in selection["targets"] for t in targets):
            return dict(selection, targets=targets)  # refine_split already resolved literal ranges in order
        return dict(selection, targets=[t for t in selection["targets"] if t in targets or self.shared_target(t)])

    def environment(self, profile, ctx):
        return {"npm_config_cache": ctx.scratch_dir + "/npm", "CI": "true", "NO_COLOR": "1", "FORCE_COLOR": "0"}

    def snapshot_extras(self, profile, selection, src):
        """Notes in `selection` for the run: `workdir_prefix`, and `events`, the channel of results on the way as the
        snapshot allows it: its directory (workdir-relative) and the config files as they were (their POSIX cksum, or
        absent), which the runner checks again after `prepare`; or why there is none."""
        from .stryker_net import posix_cksum
        prefix = targets_module.workdir_prefix(profile)
        selection["workdir_prefix"] = prefix
        given = profile.options["command"] + profile.options["args"]
        names = [profile.options["config"]] if profile.options["config"] else list(CONFIG_NAMES)
        found = {name: Path(src) / prefix / name for name in names if (Path(src) / prefix / name).is_file()}
        refused, directory = None, DEFAULT_EVENTS
        plugins = ["@stryker-mutator/*"]
        if any(a == "--reporters" or a.startswith("--reporters=") for a in given):
            refused = "the profile's command line sets --reporters"
        elif profile.options["command"] != DEFAULT_COMMAND:
            refused = "the command is the project's own, which progon does not see into"
        elif len(found) > 1:
            refused = "workdir has several Stryker configs (%s)" % ", ".join(sorted(found))
        elif found:
            name, path = next(iter(found.items()))
            if not name.endswith(".json"):
                refused = "the config %s is JavaScript, which progon does not run to read" % name
            else:
                try:
                    config = json.loads(path.read_text(encoding="utf-8"))
                    plugins = config.get("plugins", plugins)
                    base = (config.get("eventReporter") or {}).get("baseDir", DEFAULT_EVENTS)
                    if not isinstance(base, str) or not base:
                        raise ValueError("eventReporter.baseDir is not a path")
                except (OSError, ValueError, AttributeError) as exc:
                    refused = "the config %s cannot be read (%s)" % (name, exc)
                else:
                    directory = posixpath.normpath(base)
                    if base.startswith("/") or directory == ".." or directory.startswith("../"):
                        refused = "the config's eventReporter.baseDir %s is outside workdir" % base
        if not refused and directory in (".", ""):
            refused = "eventReporter.baseDir is workdir itself, which StrykerJS would clean"
        events_dir = Path(src) / prefix / directory
        if not refused and (events_dir.exists() or events_dir.is_symlink()):
            # StrykerJS 10.1.1 cleans the directory when its event-recorder starts: progon makes it itself, fresh;
            # one the project has (of any kind) is never given to it
            refused = "eventReporter.baseDir %s is in the project, which StrykerJS would clean" % directory
        expected = {name: ("%d %d" % posix_cksum(path.read_bytes())) if path.is_file() else "absent"
                    for name, path in ((n, Path(src) / prefix / n) for n in names)}
        selection["events"] = {"refused": refused, "dir": None if refused else directory, "configs": expected}
        if (not refused and not selection.get("budget_disabled")
                and not any(a.split("=", 1)[0] == "--plugins" for a in given)
                and isinstance(plugins, list) and all(isinstance(p, str) and p and "," not in p for p in plugins)):
            selection["budget_plugins"] = plugins
        targets = selection.get("targets") or []
        paths = {targets_module.split_span(target)[0] for target in targets}
        files = {path: Path(src) / prefix / path for path in sorted(paths)
                 if path and path != ".." and not path.startswith(("/", "../", "!"))
                 and (Path(src) / prefix / path).is_file()}
        if files and _literal_ranges(targets, files):
            selection["split_sources"] = {name: "%d %d" % posix_cksum(p.read_bytes()) for name, p in files.items()}
            directory = Path(src)
            snapshot_files = {path.relative_to(directory).as_posix(): path for path in directory.rglob("*")
                              if path.relative_to(directory).parts[0] != ".progon-run"
                              and (path.is_symlink() or path.is_file())}
            selection["split_coverage"] = _coverage_key(profile, snapshot_files)
        planned = selection.pop("split_sources_expected", None)
        current = selection.get("split_sources") or {}
        if planned and any(path not in current or current[path] != planned["files"].get(path) for path in paths):
            raise UsageError("stryker-js: a source changed after split planning, run again")
        if planned:
            if planned["coverage"] and planned["coverage"] != selection.get("split_coverage"):
                raise UsageError("stryker-js: test inputs changed after split planning, run again")
            selection["split_sources_required"] = True
        return {}

    def export_paths(self, profile, selection, ctx):
        events = (selection or {}).get("events") or {}
        if not events.get("dir"):
            return []
        return ["repo/%s%s/*.json" % ((selection or {}).get("workdir_prefix", ""), events["dir"])]

    def state_files(self, profile):
        return [INCREMENTAL]

    def resume_files(self, profile):
        return [] if profile.options["force"] else self.state_files(profile)

    def fingerprint(self, mutation, snapshot):
        """The shared hook of mutation-testing-elements reports: the area is the whole file. A mutant read from the
        events has no `_place` (the events carry no source) and gets none, unless the incremental file holds a record
        of it that starts where its event does: it takes that record's `_place`."""
        mte_fingerprint(mutation, snapshot)

    def drop_unmeasured_state(self, name, path, mutants):
        """The kept incremental file keeps only the results this run established: a record whose file and id are a
        mutant the run measured, with the same status (a Pending one, of any reason, is tested again by the next
        run). A record without an id, one that disagrees with the run, or a file that cannot be rewritten: not kept."""
        if name != INCREMENTAL:
            return STATE_OK
        # the results this run established, by file and id: only those are kept, each as the run measured it
        measured = {(m.get("file"), str(m.get("id"))): m.get("status") for m in mutants
                    if m.get("status") != "Pending" and m.get("id") not in (None, "None")}
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            files = document.get("files") if isinstance(document, dict) else None
            if not isinstance(files, dict) or not all(isinstance(f, dict) and isinstance(f.get("mutants"), list)
                                                      for f in files.values()):
                return STATE_FAILED
            dropped = 0
            for key, entry in files.items():
                name = key[len(REPO_PREFIX):] if key.startswith(REPO_PREFIX) else key
                kept = []
                for record in entry["mutants"]:
                    if not isinstance(record, dict) or record.get("id") in (None, ""):
                        return STATE_FAILED  # a record of no known mutant
                    status = measured.get((name, str(record["id"])))
                    if status is None:
                        continue  # not a result this run established
                    if record.get("status") != status:
                        return STATE_FAILED  # the file and the run disagree
                    kept.append(record)
                dropped += len(entry["mutants"]) - len(kept)
                entry["mutants"] = kept
            if dropped:  # nothing dropped: the file stays as StrykerJS wrote it
                Path(path).write_text(json.dumps(document), encoding="utf-8")
        except (OSError, ValueError):
            return STATE_FAILED
        return STATE_OK

    def filter_resume(self, name, path, mutants):
        if self.drop_unmeasured_state(name, path, mutants) != STATE_OK:
            return STATE_FAILED
        data = json.loads(path.read_text(encoding="utf-8"))
        return STATE_OK if any(file["mutants"] for file in data["files"].values()) else STATE_FAILED

    def combine_resume(self, directories, target, selection, max_bytes):
        """Seed a repartitioned run with checkpoint records fully within its own selection."""
        selected = [(target.startswith("!"), *targets_module.split_span(target.lstrip("!")))
                    for target in selection["targets"]]
        document, files, conflicting, mixed_sources = None, {}, set(), set()
        for directory in directories:
            try:
                data = json.loads((directory / INCREMENTAL).read_text(encoding="utf-8"))
                if not isinstance(data["files"], dict):
                    continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if document is None:
                document = dict(data, files={})
            if (document.get("schemaVersion") != data.get("schemaVersion")
                    or document.get("testFiles") != data.get("testFiles")):
                continue
            for path, file in data["files"].items():
                if not isinstance(file, dict) or not isinstance(file.get("mutants"), list):
                    continue
                name = path.removeprefix(REPO_PREFIX)
                previous, entries = files.setdefault(name, (file, {}))
                if previous.get("source") != file.get("source"):
                    mixed_sources.add(name)
                    continue
                for mutant in file["mutants"]:
                    if not isinstance(mutant, dict) or _shape_problem(mutant):
                        continue
                    location = mutant.get("location") or {}
                    start, end = location.get("start") or {}, location.get("end") or {}
                    first, last = start.get("line"), end.get("line")
                    if not (type(first) is int and type(last) is int and 0 < first <= last):
                        continue
                    if type(start.get("column")) is not int or type(end.get("column")) is not int:
                        continue
                    allowed = not selected
                    for exclude, pattern, suffix in selected:
                        span = targets_module.LINE_RANGE_RE.fullmatch(suffix)
                        if (targets_module.glob_match(pattern, name) and
                                (not span or int(span[1]) <= first <= last <= int(span[2]))):
                            allowed = not exclude
                    if not allowed:
                        continue
                    key = (first, start.get("column"), last, end.get("column"),
                           mutant.get("mutatorName"), mutant.get("replacement"))
                    if key in entries and entries[key]["status"] != mutant["status"]:
                        conflicting.add((name, key))
                    entries.setdefault(key, mutant)
        if document is None:
            return []
        for name, (entry, mutants) in files.items():
            picked = [value for key, value in mutants.items() if (name, key) not in conflicting]
            if picked and name not in mixed_sources:
                document["files"][name] = dict(entry, mutants=picked)
        if not document["files"]:
            return []
        content = json.dumps(document).encode()
        if max_bytes is not None and len(content) > max_bytes:
            raise state.TooLarge(len(content))
        target.mkdir(parents=True, exist_ok=True)
        (target / INCREMENTAL).write_bytes(content)
        return [INCREMENTAL]

    def prune_state(self, name, path):
        return prune_json(path, prune_mte_report) if name == INCREMENTAL else 0

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        argv = list(profile.options["command"])
        if profile.options["config"]:
            argv.append(profile.options["config"])
        argv += ["--concurrency", workers(profile), "--reporters", REPORTERS_MARK]
        plugins = selection.get("budget_plugins")
        if plugins is not None:
            argv.append(BUDGET_ARGS_MARK)
        isolated = None
        if ctx.state_dir:
            argv += ["--incremental", "--incrementalFile", ctx.state_dir + "/" + INCREMENTAL]
        else:
            # Not a --full --baseline run: no earlier result may be reused, also when the project's own config sets
            # `incremental: true` (StrykerJS has no option that turns it off, and its config beats its defaults).
            # The incremental file is then one this run starts without and leaves behind, never the project's.
            isolated = ctx.scratch_dir + "/" + ISOLATED_INCREMENTAL
            argv += ["--incrementalFile", isolated]
        if profile.options["force"]:
            argv.append("--force")
        if selection["targets"]:
            argv += ["--mutate", ",".join(selection["targets"])]
        argv += profile.options["args"]
        lines = ['mkdir -p "%s"' % ctx.report_dir] + events_lines(selection, ctx)
        for path, expected in (selection.get("split_sources") or {}).items():
            lines.append("if [ \"$(cksum < %s | awk '{ print $1, $2 }')\" != %s ]; then printf '%%s\\n' %s >> %s; fi"
                         % (quote([path]), quote([expected]), quote([path]),
                            quote([ctx.report_dir + "/" + SOURCE_MISMATCH])))
        if selection.get("split_sources_required"):
            lines.append("if [ -s %s ]; then printf '1\\n' > %s; exit 0; fi"
                         % (quote([ctx.report_dir + "/" + SOURCE_MISMATCH]), quote([ctx.exit_file])))
        dynamic_reporters = '"%s$progon_sjs_events"' % REPORTERS
        if plugins is not None:
            from ..estimate import AUTO_FILL
            plugin = ctx.scratch_dir + "/" + BUDGET_PLUGIN
            dynamic_reporters = '"%s$progon_sjs_events$progon_sjs_budget"' % REPORTERS
            lines += [
                "progon_sjs_budget=",
                "set --",
                'if [ -n "$progon_sjs_events" ]; then',
                "  cat > %s <<'PROGON_STRYKER_BUDGET_EOF'" % quote([plugin]),
                resource_text(BUDGET_PLUGIN).rstrip("\n"),
                "PROGON_STRYKER_BUDGET_EOF",
                "  export PROGON_STRYKER_TIMEOUT=%d" % profile.timeout_seconds,
                '  export PROGON_STRYKER_RUN_STARTED="${progon_run_started:-}"',
                "  export PROGON_STRYKER_TARGET_FILL=%s" % AUTO_FILL,
                "  export PROGON_STRYKER_BUDGET=%s" % quote([ctx.report_dir + "/" + BUDGET_REPORT]),
                "  export PROGON_STRYKER_TIMING=%s" % quote([ctx.report_dir + "/" + TIMING_REPORT]),
                "  set -- --plugins %s" % quote([",".join([*plugins, plugin])]),
                "  progon_sjs_budget=,progon-budget",
                "fi",
            ]
        if isolated:
            lines.append("rm -f %s" % quote([isolated]))
        return "\n".join(lines + [
            tool_pipeline(argv, ctx, ctx.report_dir + "/" + STREAM).replace(
                REPORTERS_MARK, dynamic_reporters, 1).replace(
                    BUDGET_ARGS_MARK, '"$@"', 1),
            "if [ -f %s ]; then cp %s \"%s/%s\"; fi" % (quote([profile.options["report"]]),
                                                         quote([profile.options["report"]]), ctx.report_dir, REPORT),
        ])

    def progress_awk(self):
        return resource_text("stryker_js_progress.awk")

    def tool_version(self, report_dir):
        return recorded_version(Path(report_dir) / VERSION_FILE)

    def collect(self, report_dir, options, selection, export=None):
        report_dir = Path(report_dir)
        mismatch = (report_dir / SOURCE_MISMATCH).is_file()
        if mismatch and (selection or {}).get("split_sources_required"):
            stage = model.new_stage("test", "fail", "prepare changed a source whose mutant spans were used to split",
                                    report_dir / SOURCE_MISMATCH)
            stage["cause"] = "mutation_split_source_changed"
            return [], [stage], None
        stream = read_stream(report_dir / STREAM)
        tests = initial_failures(stream)
        budget = read_budget(report_dir, selection, export)
        if budget is not None:
            if mismatch:
                budget[1]["work_comparable"] = False
            return tests, *budget
        problems = []
        try:
            read = read_report_or_none(report_dir / REPORT, columns=UTF16)  # JavaScript's string offsets
        except (OSError, ValueError) as exc:
            read = None
            problems.append("the JSON report cannot be read (%s)" % exc)
        mutants, unreadable, nameless = read or (None, 0, 0)
        decision, reason = channel_decision(report_dir)
        if mutants is not None:
            # a record of no id is a mutant of the plan not listed (unlisted: not measured), one of an id but not
            # readable its result lost
            result = {"tool": "stryker-js", "mutants": mutants}
            if mismatch:
                result["work_comparable"] = False
            if unreadable:
                result.update(unreadable=unreadable, unlisted=nameless, completeness=model.PARTIAL,
                              incomplete_reason=unreadable_reason(unreadable))
            if decision == DISABLED:
                result["notes"] = ["stryker-js: no result of a mutant is kept on the way (%s): a run that dies before "
                                   "its report leaves only the counter" % (reason or "no reason given")]
            changed = changed_inputs(export, report_dir, [REPORT])
            if changed:
                result.update(completeness=model.PARTIAL, incomplete_reason="; ".join(filter(None, [
                    result.get("incomplete_reason"), "changed while it was read: %s" % ", ".join(changed)])))
            timing = read_timing(report_dir, selection, export)
            if timing is not None:
                result["mutation_setup_seconds"], result["mutation_execution_seconds"] = timing
            return tests, [], with_reuse(bind_signals(result), selection, options, stream)
        # this run's incremental records (a --baseline run) complete the events' results; never the plan: the file
        # holds what StrykerJS had written, not every mutant of the run
        incremental = read_incremental(report_dir, selection, export)
        result = read_events(report_dir, selection, export, incremental)
        if result is not None:
            timing = read_timing(report_dir, selection, export, allow_stop=True)
            if timing is not None:
                result["mutation_setup_seconds"], result["mutation_execution_seconds"] = timing
        if result is None and incremental is not None:
            mutants, changed, unreadable, _ = incremental
            result = model.new_mutation(
                "stryker-js", mutants, model.PARTIAL, "per-mutant", plan_size=None, unreadable=unreadable,
                incomplete_reason="; ".join(["the run ended before StrykerJS's report: only its incremental file is "
                                             "left, the plan of the run is not known"] + changed))
        if result is not None:
            bind_signals(result)
        if result is None:
            why = tool_error(stream) + problems + (["its results were not kept on the way (%s)" % (reason or "no reason given")]
                              if decision == DISABLED else [])
            result = read_counter(report_dir.parent / MUTANTS_FILE, "; ".join(
                ["the run ended before StrykerJS's report"] + why)) if (why or (report_dir.parent / MUTANTS_FILE)
                                                                       .is_file()) else None
        elif problems or tool_error(stream):
            # what was measured stays; the error StrykerJS stopped with is part of why it is not whole
            result["incomplete_reason"] = "; ".join(tool_error(stream) + problems
                                                    + [result.get("incomplete_reason") or ""]).strip("; ")
        if result is not None:
            if mismatch:
                result["work_comparable"] = False
            with_reuse(result, selection, options, stream)
        return tests, [], result


def events_lines(selection, ctx):
    """Shell lines before StrykerJS: the channel decision (progon-channel.txt), the version (stryker-js-version.txt)
    and $progon_sjs_events, the reporter added when the channel is on. The snapshot's verdict first; then the config
    files as `prepare` left them (any change turns the channel off); then the version of @stryker-mutator/core."""
    channel, version = ctx.report_dir + "/" + CHANNEL_FILE, ctx.report_dir + "/" + VERSION_FILE
    events = selection.get("events") or {}
    # the version is recorded whatever the channel (Adapter.tool_version)
    lines = ["progon_sjs_events=",
             "progon_sjs_version=$(node -p 'require(\"./node_modules/@stryker-mutator/core/package.json\").version' "
             "2>/dev/null)",
             "printf '%%s\\n' \"$progon_sjs_version\" > %s" % quote([version])]
    if events.get("refused") or not events.get("dir"):
        reason = events.get("refused") or "no channel was planned for the run"
        return lines + ["printf '%%s\\n' %s > %s" % (quote(["disabled: " + reason]), quote([channel]))]
    lines.append("progon_sjs_own=")
    for name, expected in sorted((events.get("configs") or {}).items()):
        lines.append(
            "if [ -f %s ]; then progon_sjs_sum=$(cksum < %s | awk '{ print $1, $2 }'); else progon_sjs_sum=absent; "
            "fi; [ \"$progon_sjs_sum\" = %s ] || progon_sjs_own=%s"
            % (quote([name]), quote([name]), quote([expected]), quote(["the config %s changed in prepare" % name])))
    # ... and the events' directory: nothing may be there after prepare (a file, a link, a directory of any kind):
    # StrykerJS cleans it when its recorder starts, so progon makes it itself, fresh, just before the run
    lines.append("if [ -e %s ] || [ -L %s ]; then progon_sjs_own=%s; fi"
                 % (quote([events["dir"]]), quote([events["dir"]]),
                    quote(["eventReporter.baseDir %s exists after prepare; progon makes it itself, fresh"
                           % events["dir"]])))
    lines += [
        'if [ -n "$progon_sjs_own" ]; then printf \'disabled: %%s\\n\' "$progon_sjs_own" > %s' % quote([channel]),
        'else case "$progon_sjs_version" in %s)' % "|".join(SUPPORTED_VERSIONS),
        '    if mkdir -p %s 2>/dev/null; then progon_sjs_events=,event-recorder; printf \'enabled\\n\' > %s;'
        % (quote([events["dir"]]), quote([channel])),
        "    else printf 'disabled: the events directory %%s cannot be made\\n' %s > %s; fi ;;"
        % (quote([events["dir"]]), quote([channel])),
        "  *) printf 'disabled: @stryker-mutator/core %%s is not a version whose events progon reads (%s)\\n' "
        '"${progon_sjs_version:-of an unknown version}" > %s ;; esac; fi' % (", ".join(SUPPORTED_VERSIONS),
                                                                             quote([channel])),
    ]
    return lines


# StrykerJS's reason for a mutant whose test runner crashed: the signal its child process died of, in the mutant's own
# record (one per mutant, also with several runners at once).
CRASH_SIGNAL_RE = re.compile(r"Child process \[pid \d+\] exited unexpectedly with exit code null \((SIG[A-Z0-9]+)\)")


def with_reuse(result, selection, options=None, stream=""):
    """R: 0 for a run that restores no state (its incremental file is a new one) or tests every mutant again (`force`
    without targets: StrykerJS's --force reruns every mutant in scope, and with --mutate its report still takes the
    others from the incremental file); with --baseline otherwise StrykerJS does not say which results its incremental
    file gave, so R is unknown, and one note says so where R is shown (not for the counter alone or no data, whose line
    has no R)."""
    every = (options or {}).get("force") and not (selection or {}).get("targets")
    if (selection or {}).get("resume_restored") and not every:
        matched = re.search(r"\b(\d+) of \d+ mutant result\(s\) are reused\b", stream)
        if matched:
            result["reused"] = int(matched.group(1))
            return result
    if ((selection or {}).get("baseline") or (selection or {}).get("resume_restored")) and not every:
        result["reused"] = None
        if result.get("completeness") not in (model.COUNTER, model.NONE):
            notes = result.setdefault("notes", [])
            note = "stryker-js: R unknown: StrykerJS does not say which results its incremental file gave"
            if note not in notes:
                notes.append(note)
    else:
        result["reused"] = 0
    return result


def _primary_reason(reason):
    """StrykerJS's own words of a crash, without the test runner's output it appends (which may name anything)."""
    return (reason or "").split(". Last part of stdout and stderr was:", 1)[0]


def bind_signals(result):
    """A RuntimeError whose own reason names the signal its test runner died of is Pending, `signal`: only that mutant
    (its record). A kill for memory looks the same (no kill is proven the kernel's for memory, so none is `memory`).
    Other RuntimeErrors stay."""
    for mutant in result["mutants"]:
        if mutant["status"] != "RuntimeError":
            continue
        found = CRASH_SIGNAL_RE.search(_primary_reason(mutant.get("statusReason")))
        if found:
            mutant["status"] = "Pending"
            mutant["pendingReason"] = "signal"
            mutant["statusReason"] = "its test runner died of %s (StrykerJS: %s)" % (
                found.group(1), (mutant.get("statusReason") or "").split(". Last part", 1)[0])
    if any(m["status"] == "Pending" for m in result["mutants"]) and result.get("completeness") == model.COMPLETE:
        result["completeness"] = model.PARTIAL
    result["bound_kernel_oom"] = 0
    return result


def _version(report_dir):
    try:
        return (Path(report_dir) / VERSION_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def read_timing(report_dir, selection, export, *, allow_stop=False):
    if ("budget_plugins" not in (selection or {}) or _version(report_dir) not in SUPPORTED_VERSIONS
            or changed_inputs(export, report_dir, [TIMING_REPORT])):
        return None
    try:
        value = json.loads((report_dir / TIMING_REPORT).read_text(encoding="utf-8"))
        setup = value["setup"]
        execution = value.get("execution")
        if allow_stop and "execution" not in value:
            started = value["started"]
            if not (type(started) in (float, int) and math.isfinite(started) and started > 0):
                return None
            if changed_inputs(export, report_dir, ["../progon/" + death.STOP_FILE]):
                return None
            stop = death.read_stop(report_dir.parent / "progon")
            if stop is None or stop[1] != death.RUNNING:
                return None
            # Use the runner's clock before termination, not the client's elapsed time or the end of collection.
            execution = int(stop[0]) - started
        if (all(type(n) in (float, int) and math.isfinite(n) for n in (setup, execution))
                and setup >= 0 and execution > 0):
            return setup, execution
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError, RecursionError):
        pass
    return None


def read_budget(report_dir, selection, export):
    """The budget reporter's pre-test refusal and the mutant plan that led to it."""
    path = report_dir / BUDGET_REPORT
    if "budget_plugins" not in (selection or {}):
        return None
    if _version(report_dir) not in SUPPORTED_VERSIONS or changed_inputs(export, report_dir, [BUDGET_REPORT]):
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        seconds, projected, rate = (value[key] for key in ("seconds", "projected", "rate"))
        count, parts = value["count"], value["parts"]
        remaining = value.get("remaining")
        if not (type(count) is int and count > 0 and type(parts) is int and parts >= 0
                and (remaining is None or type(remaining) in (int, float) and math.isfinite(remaining)
                     and 0 <= remaining < projected)
                and all(math.isfinite(n) and n > 0 for n in (seconds, projected, rate))):
            return None
        strip = REPO_PREFIX + selection.get("workdir_prefix", "")
        mutants = [_event_mutant(item, strip, 1, item["status"],
                                 "not reached" if item["status"] == "Pending" else None)
                   for item in value["mutants"]]
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return None
    reason = "will not finish (%d mutants x %.2f s = %.0f s with current workers" % (count, seconds, projected)
    if remaining is not None:
        reason += ", %.0f s left" % remaining
    recommended_parts = parts if parts >= 2 else 0
    advice = "split into %d" % recommended_parts if recommended_parts else "increase timeout_seconds"
    reason += "), " + advice
    stage = model.new_stage("test", "fail", reason)
    stage["cause"] = "mutation_budget_exceeded"
    result = model.new_mutation("stryker-js", mutants, model.PARTIAL, "per-mutant",
                                plan_size=sum(m["status"] != "Ignored" for m in mutants), incomplete_reason=reason)
    result["seconds_per_mutant_estimate"] = rate
    result["budget_mutants"] = count
    result["budget_recommended_parts"] = recommended_parts
    if remaining is not None:
        result["budget_remaining_seconds"] = remaining
    return [stage], result


def read_incremental(report_dir, selection, export):
    """A --baseline run that died: the records of the incremental file StrykerJS wrote, when it is not the one the run
    was given (sent with the snapshot): (mutants, [why they may not be whole], records that cannot be read, the
    mutants of those records). Not the run's plan: StrykerJS writes what it has; a record that cannot be read is its
    mutant Pending, result lost (Ignored when its status reads so), and no result: it never disputes an event's. None
    otherwise."""
    if not ((selection or {}).get("baseline") or (selection or {}).get("resume")):
        return None
    written = report_dir.parent / "progon" / "state" / INCREMENTAL
    given = state.given(report_dir.parent.parent / "src" / ".progon-run", INCREMENTAL)
    try:
        data = written.read_bytes()
    except OSError:
        return None
    try:
        if given.is_file() and given.read_bytes() == data:
            return None  # what the run was given: nothing of this run
        broken = []
        mutants, unreadable, _ = mte_mutants(json.loads(data.decode("utf-8")), INCREMENTAL, columns=UTF16,
                                             broken=broken)
    except (OSError, ValueError):
        return None
    # a record that cannot be read gives no result: its mutant stays Pending, result lost, unless an event has it
    changed = changed_inputs(export, report_dir, ["../progon/state/" + INCREMENTAL])
    if changed and (selection or {}).get("resume"):
        return None  # a checkpoint read while it changed cannot prove outcomes
    problems = ["changed while it was read: %s" % changed[0]] if changed else []
    if unreadable:
        problems.append(unreadable_reason(unreadable, "the incremental file"))
    return mutants, problems, unreadable, broken


ID_RE = re.compile(r'"id"\s*:\s*"([^"]+)"')
TEXT_FIELDS = ("fileName", "status", "statusReason", "mutatorName", "replacement")


def _shape_problem(record):
    """Why an event's mutant record is not of the shape StrykerJS writes (its fields read here), or None: a record
    that is not is counted, never read, and its neighbours stay."""
    if not isinstance(record.get("id"), (str, int)) or isinstance(record.get("id"), bool):
        return "its id is not a string"
    for name in TEXT_FIELDS:
        if record.get(name) is not None and not isinstance(record[name], str):
            return "its %s is not a string" % name
    location = record.get("location")
    if location is not None and not (isinstance(location, dict) and all(
            isinstance(location.get(end), (dict, type(None))) for end in ("start", "end"))):
        return "its location is not an object of start and end"
    return None


def read_events(report_dir, selection, export, incremental=None):
    """A run without its JSON report: the event-recorder's files of it (declared exports), only from a version progon
    knows. The plan's mutants (M: but the Ignored), each with its tested status; one without its event is Pending,
    `result lost` (StrykerJS tests several at once: nothing shows its attempt did not start). A file that cannot be
    read, skipped or changed while read, or a gap in the numbering, loses what it held. None without the events."""
    events = (selection or {}).get("events") or {}
    decision, _ = channel_decision(report_dir)
    if not events.get("dir") or decision != ENABLED or _version(report_dir) not in SUPPORTED_VERSIONS:
        return None  # only a channel the runner recorded as on
    if export is None or not export.sent or export.root is None or export.marker is None:
        return None
    prefix = (selection or {}).get("workdir_prefix", "")
    directory = "%s%s" % (prefix, events["dir"])
    files = [p for p in export.listed(directory, "*.json") if p.parent == Path(export.root) / directory]
    if not files:
        return None
    problems, cut, unreadable, plan, tested, numbers, plan_seen = [], set(), 0, None, {}, [], False
    why = export.incomplete_reason()
    if why:
        problems.append(why)
    if changed_inputs(export, report_dir, [VERSION_FILE, CHANNEL_FILE]):
        return None
    for path in files:
        match = EVENT_RE.match(path.name)
        if not match:
            continue
        numbers.append(int(match.group(1)))
        local = export.file("%s/%s" % (directory, path.name))
        try:
            if local is None:
                raise ValueError("not whole")
            document = json.loads(Path(local).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            found = ID_RE.search(path.read_text(encoding="utf-8", errors="replace")) \
                if match.group(2) == "onMutantTested" else None
            if found:
                cut.add(found.group(1))
            else:
                unreadable += 1
            plan_seen = plan_seen or match.group(2) == "onMutationTestingPlanReady"
            problems.append("%s: %s" % (path.name, exc))
            continue
        if match.group(2) == "onMutationTestingPlanReady":
            plan_seen = True
            plan = document.get("mutantPlans") if isinstance(document, dict) else None
            if not isinstance(plan, list):
                plan = None
                unreadable += 1  # a plan event without the plan
                problems.append("%s holds no plan" % path.name)
        elif match.group(2) == "onMutantTested":
            if not isinstance(document, dict) or document.get("id") in (None, ""):
                unreadable += 1  # a result of no mutant: counted, never made up
                problems.append("%s names no mutant" % path.name)
                continue
            shape = _shape_problem(document)
            if shape:
                # a result that cannot be read: its mutant's result is lost when its id is a name, else only counted
                if isinstance(document["id"], str):
                    cut.add(document["id"])
                unreadable += 1
                problems.append("%s: %s" % (path.name, shape))
                continue
            tested.setdefault(str(document["id"]), []).append(document)
    if sorted(numbers) != list(range(len(numbers))):
        problems.append("the events are not numbered without a gap: one or more are missing")
        unreadable += 1
    strip = REPO_PREFIX + prefix
    mutants = []
    known = set()
    nameless = 0
    unbound = False
    # this run's incremental records, by their file and id: a result whose event is missing
    written, clashing = {}, set()
    broken = {id(m) for m in incremental[3]} if incremental else set()
    for m in (incremental[0] if incremental else []):
        if id(m) in broken:
            continue  # a record that cannot be read (counted by read_incremental): no result to take or dispute
        key = (m["file"], m["id"])
        if key in written and written[key]["status"] != m["status"]:
            clashing.add(key)  # two records of one mutant that disagree: neither is taken
        written.setdefault(key, m)
    for key in clashing:
        written.pop(key, None)
    written = {k: m for k, m in written.items() if m["status"] != "Pending"}
    if clashing:
        unreadable += len(clashing)
        problems.append("%d mutant(s) whose incremental records disagree" % len(clashing))
    if incremental:
        problems += incremental[1]
        unreadable += incremental[2]
    for entry in plan or []:
        mutant = (entry or {}).get("mutant") if isinstance(entry, dict) else None
        if not isinstance(mutant, dict) or mutant.get("id") in (None, "") or _shape_problem(mutant):
            # a planned mutant of no identity, or of a shape its fields cannot be read from: counted (unlisted, unless
            # its status reads Ignored: out of the plan), never made up
            unreadable += 1
            if not (isinstance(mutant, dict) and mutant.get("status") == "Ignored"):
                nameless += 1
            if isinstance(mutant, dict) and mutant.get("id") not in (None, ""):
                problems.append("a planned mutant: %s" % _shape_problem(mutant))
            continue
        key = str(mutant.get("id"))
        known.add(key)
        # its results: of this file and id; equal records are one, records that disagree are none
        results = tested.get(key, [])
        own = [r for r in results if _event_file(r, strip) == _event_file(mutant, strip)]
        if len(own) != len(results):
            unreadable += len(results) - len(own)  # a result of another file under this id
            problems.append("%d result(s) under the id %s name another file" % (len(results) - len(own), key))
        outcomes = {(r.get("status"), _primary_reason(r.get("statusReason"))) for r in own}
        result = own[-1] if len(outcomes) == 1 else None
        disputed = len(outcomes) > 1
        if disputed:
            cut.add(key)
            unreadable += 1
            problems.append("the results of mutant %s disagree" % key)
            if any(CRASH_SIGNAL_RE.search(reason or "") for _, reason in outcomes):
                unbound = True  # a signal kill no single record binds
        # a disputed result is lost: the incremental file does not settle what the events dispute
        record = None if disputed else written.get((_event_file(mutant, strip), key))
        if result is not None and result.get("status") in model.MUTANT_STATUSES and result["status"] != "Pending":
            mutants.append(_placed(_event_mutant(result, strip, 0, result["status"]), record))
        elif record is not None:
            mutants.append(record)  # its event is not here; the incremental file StrykerJS wrote has its result
        elif entry.get("plan") != "Run" and mutant.get("status") in model.MUTANT_STATUSES:
            mutants.append(_placed(_event_mutant(mutant, strip, 1, mutant["status"]), record))  # known before tests
        else:
            item = _event_mutant(mutant, strip, 1, "Pending", "result lost")
            item["statusReason"] = ("the record of its test run is incomplete" if key in cut else
                                    "StrykerJS wrote no result of it before the run ended")
            mutants.append(item)
    unknown = [k for k in tested if k not in known]
    if plan is None:
        problems.append("the plan of the run is not among its events")
        if not plan_seen:
            unreadable += 1  # its event is missing (with or without a gap in the numbering): nothing of the run is kept
        # taken: mutants whose events settle what the incremental file's readable records hold of them; measured:
        # those an event gave a result, the only ones a record that cannot be read gives way to
        taken, measured = set(), set()
        for key, results in tested.items():
            if key in cut:
                continue  # a record of it could not be read: what is left of it is not its result
            outcomes = {(r.get("status"), _event_file(r, strip), _primary_reason(r.get("statusReason")))
                        for r in results}
            if len(outcomes) != 1:
                unreadable += 1  # records of one id that disagree: none of them is taken
                problems.append("the results of mutant %s disagree" % key)
                if any(CRASH_SIGNAL_RE.search(reason) for _, _, reason in outcomes):
                    unbound = True
                taken.add((_event_file(results[-1], strip), key))
                continue
            last = results[-1]
            record = written.get((_event_file(last, strip), key))
            taken.add((_event_file(last, strip), key))
            if record is not None and record["status"] != last.get("status"):
                unreadable += 1  # its event and its incremental record disagree: neither is taken
                problems.append("the event and the incremental record of mutant %s disagree" % key)
                continue
            if last.get("status") in model.MUTANT_STATUSES and last["status"] != "Pending":
                measured.add((_event_file(last, strip), key))
                mutants.append(_placed(_event_mutant(last, strip, 0, last["status"]), record))
        # what the incremental file holds of mutants whose event is not here: their results, the plan unknown; a
        # record of it that cannot be read leaves its mutant Pending, result lost (Ignored when its status reads so),
        # unless an event gave the mutant's result
        mutants += [m for key, m in written.items() if key not in taken]
        lost = {(m["file"], m["id"]): m for m in (incremental[3] if incremental else [])}
        mutants += [m for key, m in lost.items() if key not in measured and key not in written]
    elif unknown:
        problems.append("%d tested mutant(s) not in the plan" % len(unknown))
        unreadable += len(unknown)
    pending = any(m["status"] == "Pending" for m in mutants)
    return model.new_mutation(
        "stryker-js", mutants, model.PARTIAL if pending or problems or plan is None else model.COMPLETE, "per-mutant",
        plan_size=sum(1 for m in mutants if m["status"] != "Ignored") + nameless if plan is not None else None,
        unlisted=nameless, unreadable=unreadable,
        unbound_signal=unbound,
        incomplete_reason="; ".join(["the run ended before StrykerJS's report: read from its events"] + problems))


def _event_file(mutant, strip):
    """An event's file as StrykerJS's report keys it: relative to its working directory (workdir)."""
    name = str(mutant.get("fileName") or "?")
    return name[len(strip):] if name.startswith(strip) else name


def _placed(item, record):
    """`item` (a mutant of an event) with the `_place` of `record`, the incremental file's record of the same mutant
    (its id and file), when the record starts where the event does: the events carry no source, the record does, so
    the mutant keeps its fingerprint whichever of the two gives its result."""
    if record is not None and "_place" in record and record["location"]["start"] == item["location"]["start"]:
        item["_place"] = record["_place"]
    return item


def _event_mutant(mutant, strip, shift, status, pending_reason=None):
    """A mutant of an event: its file relative to workdir; a plan's place is 0-based (`shift` 1), a result's 1-based."""
    name = _event_file(mutant, strip)
    start = (mutant.get("location") or {}).get("start") or {}
    line = start.get("line") if isinstance(start.get("line"), int) else -shift
    column = start.get("column") if isinstance(start.get("column"), int) else None
    item = model.new_mutant(mutant.get("id"), name, mutant.get("mutatorName") or "?", status, line + shift,
                            None if column is None else column + shift, mutant.get("replacement"),
                            mutant.get("statusReason"), pending_reason=pending_reason)
    end = (mutant.get("location") or {}).get("end") or {}
    if type(end.get("line")) is int and end["line"] >= line:
        item["location"]["end"] = {"line": end["line"] + shift}
    return item


def read_counter(path, reason):
    """The live counter when nothing per mutant is left: K of M; no data, why, without one."""
    try:
        fields = Path(path).read_text(encoding="utf-8").strip().split("\t")
        done, total = int(fields[0]), int(fields[1]) if len(fields) > 1 and fields[1] else None
    except (OSError, ValueError, IndexError):
        return model.new_mutation("stryker-js", [], model.NONE, "per-mutant", incomplete_reason=reason)
    return model.new_mutation("stryker-js", [], model.COUNTER, "counter", plan_size=total, done=done,
                              incomplete_reason=reason)


INITIAL_HEADER = "One or more tests failed in the initial test run:"


# StrykerJS's own end on an error it did not expect (a tool or plugin failure, e.g. a TypeScript whose API it cannot use)
TOOL_ERROR_RE = re.compile(r"\bERROR Stryker Unexpected error occurred while running Stryker (\S.*)$", re.M)
TOOL_ERROR_LENGTH = 300  # characters of StrykerJS's error message kept for the summary


def tool_error(text):
    """`[the error StrykerJS stopped with]` from its console (its first such line, shortened), or []."""
    match = TOOL_ERROR_RE.search(text)
    if not match:
        return []
    message = match.group(1).strip()
    if len(message) > TOOL_ERROR_LENGTH:
        message = message[:TOOL_ERROR_LENGTH - 3] + "..."
    return ["StrykerJS stopped with an error: %s" % message]


def initial_failures(text):
    """`ERROR DryRunExecutor One or more tests failed in the initial test run:`, then per test
    a tab-indented name and its message lines indented by two tabs."""
    tests = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.rstrip().endswith(INITIAL_HEADER):
            continue
        name, message = None, []
        for item in lines[index + 1:]:
            if item.startswith("\t\t"):
                message.append(item.strip())
            elif item.startswith("\t"):
                if name is not None:
                    tests.append(initial_failure(name, "initial test run", "\n".join(message) or None))
                name, message = item.strip(), []
            else:
                break
        if name is not None:
            tests.append(initial_failure(name, "initial test run", "\n".join(message) or None))
        break
    return tests
