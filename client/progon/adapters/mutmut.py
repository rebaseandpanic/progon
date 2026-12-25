"""Python mutation adapter: mutmut 3.

`mutmut run --max-children <workers> [names...]`, configured by the project
(`setup.cfg` / `pyproject.toml`, section mutmut). Targets are mutant name
patterns such as `pkg.module.x_function*`.

mutmut has no diff mode. `--since REF` selects, through mutmut's own name
patterns, the mutants of the functions and methods whose lines changed
(`since_granularity = "function"`, the default) or of every function of a
changed file (`"file"`: `<module>.x_*` and `<module>.xǁ*`, so not its
submodules). mutmut mutates only top-level functions and the methods of
top-level classes (a nested function belongs to the function it is in), and
names a mutant after the module path relative to the workdir without `.py`
and a leading `src.` (`__init__` dropped), then `x_<function>` or
`xǁ<class>ǁ<method>`, then `__mutmut_<n>`. Removed or replaced lines belong to
the function they were in in the base (its ast, through `git show`): a removed
first decorator selects its function, a removed function nothing. A changed
line outside every function (module-level code, a class attribute) selects
nothing; a function whose own lines did not change is not selected even when
a change elsewhere alters what it does. A file (or its base) the client's
Python cannot parse falls back to the whole file, with a note. Files mutmut does not mutate (outside its
`source_paths`, `do_not_mutate`) yield patterns that match nothing; when no
pattern matches any mutant, mutmut stops with `Filtered for specific mutants,
but nothing matches`, which progon reports as no mutant measured.

mutmut 3 writes no machine-readable list of results with locations. After the
run the runner collects `mutmut results --all true` (`name: status` lines);
a small helper (mutmut_locate.py, run with the image's python in mutmut's
working directory) gives every measured mutant its source file from mutmut's
own per-file data (`mutants/<file>.meta`) and its line from the same data
(mutmut 3.9 and 3.10 keep the span of source each mutant changes) or, without it
(mutmut 3.8), from the diff `mutmut show` prints, matched at its offset in
the definition the mutant's name means. A mutant without a line, or whose file
only its name tells, is named in a note.

The same helper gives every measured mutant, killed ones included, the hunk of
its diff (the original lines from the first changed one to the last, which of
them change, and the new lines), the material of its fingerprint: `collect`
leaves it as `_place`, with mutmut's own name of the mutated function as the
tool's scope (`calc.core.xǁMeterǁover`), and `fingerprint` builds the
fingerprint from the snapshot with the area of the Python function the hunk
lies in, and its path.
The column is not used (mutmut 3.8 has none).

mutants/ does not outlive the run, so a run stopped before `mutmut results` (its timeout, a cancel) would keep no
diff: while mutmut runs, the runner calls the helper with `--live` every LIVE_SECONDS, and once more when a stop ends
the test stage, and it adds the place and the diff of every survived, untested or timed-out mutant the .meta give a
result of to located-live.json. Without a located.json written whole, collect takes the places from there.

A run that dies before `mutmut results` leaves mutmut's own per-file data, `mutants/<file>.meta`, in the run's
repo/: progon declares them for the results archive (export_paths) and, without results.txt, reads each mutant's
exit code there (`exit_code_by_key`, as mutmut 3.8.1, 3.9.0 and 3.10.0 map them), M being the selected keys. Only for
those versions (SUPPORTED_VERSIONS), recorded by the runner (mutmut-version.txt, with the decision in progon-channel.txt); from a server
without declared exports, or another version, the live counter is what is left. Only the .meta of the files mutmut
mutates are read (mutmut-sources.json, its own walk_mutatable_files() recorded before the run, under the
mutmut-meta-dir.txt the runner records): mutmut copies a project's tests into mutants/, with any .meta fixture they
keep.

A `segfault` mutant's signal is the exit code the final lookup read with its file at the end of the test stage
(located.json, `code`). A --baseline-without stage runs mutmut again in the same mutants/ and rewrites the .meta, so
after it the exported .meta are never read for the test stage.

No incremental state is kept: mutmut 3.8.1 keeps a cached verdict when a test
changes, so reused state would hide a strengthened test (docs/profiles.md,
"Incremental state").

`mutmut results --all true` also lists mutants a narrowed run did not select,
as `not checked`; those are left out, so `--split` parts do not report each
other's mutants as not measured.
"""

import ast
import collections
import fnmatch
import functools
import json
import posixpath
import re
from pathlib import Path, PurePosixPath

from .. import model
from . import place
from .. import targets as targets_module
from ..errors import NothingToMutate, ProgonError, UsageError
from .base import (CHANNEL_FILE, DISABLED, ENABLED, FENCE_FINALIZE, MUTANTS_FILE, changed_inputs, channel_decision,
                   loop_log, loop_output, quote, resource_text, wrapper_option)
from .mutation import (MutationAdapter, initial_failure, pip_install, read_stream, recorded_version, string_option,
                       tool_pipeline, version_option)

GRANULARITIES = ("function", "file")
NOTHING_MATCHES = "Filtered for specific mutants, but nothing matches"


def _granularity_option(value, fail, key):
    if value not in GRANULARITIES:
        fail(key, "must be one of %s" % ", ".join('"%s"' % g for g in GRANULARITIES))
    return value

STREAM = "stream.log"
RESULTS = "results.txt"
LOCATED = "located.json"
# The helper's `--live` file: the places and diffs of the undetected mutants measured while mutmut ran.
# Periodic errors go to the background loop's log; LIVE_ERRORS is for the last call at a stop.
LIVE_LOCATED = "located-live.json"
LIVE_ERRORS = "locate-live-errors.txt"
LIVE_SECONDS = 60  # between two `--live` calls while mutmut runs
UNDETECTED = ("Survived", "NoCoverage", "Timeout")  # the statuses whose mutant carries its diff
SELECTED_COUNT_ENV = "PROGON_MUTMUT_SELECTED"  # mutmut_progress.awk runs the script it names for the counter's total
# `mutmut results` statuses → mutation-testing-elements statuses.
STATUSES = {
    "killed": "Killed",
    "survived": "Survived",
    "timeout": "Timeout",
    "no tests": "NoCoverage",
    "skipped": "Ignored",
    "suspicious": "RuntimeError",
    "segfault": "RuntimeError",
    "caught by type check": "CompileError",
    "not checked": "Pending",
}


# versions whose .meta progon reads: their exit codes are the same, and 3.10.0's .meta (mutmut/mutation/data.py) and
# its map of the codes (mutmut/stats.py) are 3.9.0's unchanged
SUPPORTED_VERSIONS = ("3.8.1", "3.9.0", "3.10.0")
VERSION_FILE = "mutmut-version.txt"  # the installed mutmut version, written by the runner before the run
# The files the run's mutmut mutates, workdir-relative, a JSON list written by the runner before the run (only of a
# version whose .meta progon reads, without a wrapper): mutmut's own `walk_mutatable_files()` (mutmut 3.8.1 to 3.10.0,
# mutmut_sources.py), whose `mutants/<file>.meta` are its per-file data. Every other .meta under mutants/ is a file
# mutmut copied there (`also_copy`, tests/ by default: a project's own .meta fixtures), never its data.
SOURCES_FILE = "mutmut-sources.json"
SOURCES_ERRORS = "mutmut-sources-errors.txt"  # the walk's stderr, whole: a traceback when it failed
# Where mutmut's per-file data is under repo/, `<workdir>/mutants/` as the export declares it (`meta_dir`), one line
# written by the runner before the run: a .meta's file is its path under it.
META_DIR_FILE = "mutmut-meta-dir.txt"
# The process isolation the run's mutmut uses, one line written by the runner after the preparation and before the run
# (mutmut_isolation.py, without a wrapper): mutmut's own config, a `prepare` that writes it included.
ISOLATION_FILE = "mutmut-isolation.txt"
ISOLATION_ERRORS = "mutmut-isolation-errors.txt"  # its stderr: a traceback when mutmut could not read its config
DECLARED_RE = re.compile(r"repo/(.*mutants/)\*\*/\*\.meta")  # export_paths' pattern: its meta_dir
# `exit_code_by_key` of mutants/<file>.meta → mutation-testing-elements statuses, as mutmut 3.8.1 to 3.10.0 map the
# codes (`status_by_exit_code`, mutmut/stats.py): 1, 3 killed; 0 survived; 5, 33 no tests; 34 skipped; 36, -24, 24,
# 152, 255 timeout; 37 caught by type check; -11, -9 segfault; 35 and any other code suspicious. 2 is an interrupted
# test run: no result. None is a mutant mutmut has not checked.
EXIT_STATUSES = {1: "Killed", 3: "Killed", 0: "Survived", 5: "NoCoverage", 33: "NoCoverage", 34: "Ignored",
                 36: "Timeout", -24: "Timeout", 24: "Timeout", 152: "Timeout", 255: "Timeout", 37: "CompileError",
                 -11: "RuntimeError", -9: "RuntimeError", 35: "RuntimeError"}
INTERRUPTED = 2


def _selected(name, targets):
    """Whether `mutmut run <targets>` picks the mutant `name`: as mutmut 3.8 filters, by equality or fnmatch."""
    return name in targets or any(fnmatch.fnmatch(name, pattern) for pattern in targets)


class MutmutAdapter(MutationAdapter):
    name = "mutmut"
    default_install = None  # set from `version`, see validate_options
    extra_options = {"python": (string_option, "python3"), "wrapper": (wrapper_option, []),
                     "since_granularity": (_granularity_option, "function"), "version": (version_option, None)}

    def validate_options(self, options, fail):
        result = super().validate_options(options, fail)
        if "install" not in options:
            # the latest mutmut unless `version` pins one
            result["install"] = pip_install("mutmut", result["version"])
        return result

    def tool_version(self, report_dir):
        return recorded_version(Path(report_dir) / VERSION_FILE)

    def fence_wrapper(self, profile):
        return bool(profile.options["wrapper"])

    def finalize_fragment(self, profile):
        return list(FENCE_FINALIZE) if profile.options["wrapper"] else []

    def check_targets(self, selection, profile, files, hidden):
        targets, notes = targets_module.check_mutant_names(selection["targets"], profile, files)
        return dict(selection, targets=targets), notes

    def apply_since(self, selection, since, profile):
        """The mutant name patterns of the changed functions (or files): see the module docstring."""
        from ..snapshot import snapshot_files
        if selection["targets"] != list(profile.selection["default"]):
            raise UsageError("mutmut: --since selects the mutants of the changed functions itself; give no targets "
                             "with it (narrow the change with since_paths)")
        local = snapshot_files(profile.sources)
        prefix = targets_module.workdir_prefix(profile)
        patterns, notes = [], []
        removed = since.get("removed") or {}
        names = set(since["changes"]) | set(since.get("deletions") or {}) | set(removed)
        for name in sorted(names):
            if not name.endswith(".py") or not name.startswith(prefix) or name not in local:
                continue
            module = mutant_module(name[len(prefix):])
            if profile.options["since_granularity"] == "file":
                patterns += file_patterns(module)
                continue
            try:
                spans = function_spans(Path(local[name]).read_text(encoding="utf-8"))
                # Removed or replaced lines belong to what they were in the base: a removed first decorator to its
                # function, a removed function to nothing; the function is selected when it is still there.
                in_base = set()
                for old_path, old_first, old_last in removed.get(name, []):
                    base_spans = function_spans(since_module_git_show(profile, since["base"], old_path))
                    in_base |= {key for key, (first, last) in base_spans.items()
                                if old_first <= last and first <= old_last}
            except (SyntaxError, UnicodeDecodeError, ValueError, ProgonError) as exc:
                patterns += file_patterns(module)
                notes.append("%s or its base cannot be parsed here (%s): every function of the file is selected"
                             % (name, exc.__class__.__name__))
                continue
            changed = since["changes"].get(name, [])
            for key, (first, last) in sorted(spans.items(), key=lambda item: item[1]):
                if key in in_base or any(a <= last and first <= b for a, b in changed):
                    patterns.append("%s.%s__mutmut_*" % (module, key))
        if not patterns:
            raise NothingToMutate("mutmut: no changed function or method since %s under workdir %s (mutmut mutates "
                                  "only functions and methods of .py files)" % (since["ref"], profile.workdir))
        selection["targets"] = patterns
        selection["since"] = {"ref": since["ref"], "base": since["base"],
                              "granularity": profile.options["since_granularity"], "notes": notes}
        return selection

    explicit_basis = "function-lines"

    def work_basis(self, selection, profile, explicit, since, files):
        if explicit and since is None:
            try:
                setting = _config_setting(targets_module.under_workdir(files, profile))
                if any(_paths_setting(setting, key) for key in
                       ("source_paths", "paths_to_mutate", "only_mutate", "do_not_mutate")):
                    return "filtered-function-lines"
            except _NotKnown:
                pass  # split_units records an unknown weight for an unreadable config
        return super().work_basis(selection, profile, explicit, since, files)

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("since"):
            return [(pattern, 1) for pattern in selection["targets"]]  # each changed function (or file) is a unit
        if explicit:
            # A name pattern weighs the lines of the functions whose mutants it takes: one pattern can name a whole
            # package or one small function, so 1 per pattern would make the speed of one apply to the other.
            # A pattern that takes no function read, may take one of a file that could not be parsed (syntax
            # newer than the client's Python), or whose functions cannot be told, has no weight known: None
            # (estimate.known).
            # mutmut filters its mutants once against all the patterns of a run: each pattern also gives the
            # functions it takes with their lines, and a run (or a part) weighs each of them once
            # (estimate.work_of).
            # Only the files mutmut's own config has it mutate count: a file it leaves out has no mutant.
            local = targets_module.under_workdir(files, profile)
            mutated = mutated_files(local, profile.workdir)
            if mutated is None:
                return [(pattern, None) for pattern in dict.fromkeys(selection["targets"])]
            selection["weight_sources"] = sorted(mutated)
            functions, unread = function_lines({name: path for name, path in local.items() if name in mutated})
            units = []
            for pattern in dict.fromkeys(selection["targets"]):
                taken = {name for name in functions if pattern_takes(pattern, name)} if countable(pattern) else set()
                if taken and not any(pattern_may_reach(pattern, m) for m in unread):
                    covers = {name: functions[name] for name in taken}
                    # some of a function's mutant numbers (`x_f__mutmut_3`, `[2-9]`) weigh the whole function: a
                    # measure for the split, no speed of the basis
                    units.append((pattern, sum(covers.values()), covers, not _numbered(pattern)))
                else:
                    units.append((pattern, None))
            return units
        return super().split_units(selection, profile, explicit, since, files)

    def describe_selection(self, selection):
        if selection.get("since"):
            return "--since %s: %d %s pattern(s)" % (selection["since"]["ref"], len(selection["targets"]),
                                                     selection["since"].get("granularity", "function"))
        return super().describe_selection(selection)

    def environment(self, profile, ctx):
        return {"PYTHONDONTWRITEBYTECODE": "1"}

    def export_paths(self, profile, selection, ctx):
        # mutmut's per-file data, written as it goes in workdir/mutants/: what a run that dies leaves per mutant
        return ["repo/%s**/*.meta" % meta_dir(profile)]

    def preparation(self, profile, ctx):
        commands = super().preparation(profile, ctx)
        return ['export PATH="$HOME/.local/bin:$PATH"; ' + c for c in commands]

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        report = ctx.report_dir
        arguments = ["--max-children", workers(profile)] + profile.options["args"] + selection["targets"]
        argv = ["mutmut", "run"] + arguments
        if profile.options["wrapper"]:
            argv = list(profile.options["wrapper"]) + ["--"] + argv  # the wrapper launches the unchanged tool
        helper = resource_text("mutmut_locate.py")
        channel = report + "/" + CHANNEL_FILE
        python = quote([profile.options["python"]])
        return "\n".join([
            'mkdir -p "%s"' % report,
            'export PATH="$HOME/.local/bin:$PATH"',
            # the version, apart from the decision: collect reads .meta only of a version it knows
            # the version of the mutmut the run starts (the PATH's), read by the interpreter of its launcher
            VERSION_PROBE,
            "printf '%%s\\n' \"$progon_mm_version\" > \"%s/%s\"" % (report, VERSION_FILE),
            'case "$progon_mm_version" in %s) printf \'enabled\\n\' > "%s" ;;' % ("|".join(SUPPORTED_VERSIONS), channel),
            "  *) printf 'disabled: mutmut %%s is not a version whose .meta progon reads (%s)\\n' "
            '"${progon_mm_version:-of an unknown version}" > "%s" ;; esac' % (", ".join(SUPPORTED_VERSIONS), channel),
            "printf '%%s\\n' %s > \"%s/%s\"" % (quote([meta_dir(profile)]), report, META_DIR_FILE),
        ] + self._mutated_sources(profile, report) + self._isolation(profile, report) + self._selected_count(
            profile, arguments) + [
            "cat > \"$W/mutmut_locate.py\" <<'PROGON_PY_EOF'",
            helper.rstrip("\n"),
            "PROGON_PY_EOF",
            "cat > \"$W/mutmut_newlines.py\" <<'PROGON_PY_EOF'",
            resource_text("mutmut_newlines.py").rstrip("\n"),
            "PROGON_PY_EOF",
        ] + self._live_locate(profile, report) + [
            # mutmut redraws its counter with carriage returns; one line per redraw for the filter, passed on at once
            # (tr would hold them in its buffer: mutmut_newlines.py)
            tool_pipeline(argv, ctx, report + "/" + STREAM,
                          filters=["%s \"$W/mutmut_newlines.py\"" % python]),
            'if [ -n "${progon_mm_live:-}" ]; then kill "$progon_mm_live" 2>/dev/null; fi',
        ] + ([
            # --since patterns that match no mutant: mutmut's assertion, exit 1, is "no mutant measured", not a broken
            # command. Any other exit (a wrapper's 70/71, another failure) stays.
            "if [ \"$(cat \"%s\")\" = 1 ] && grep -q %s \"%s/%s\"; then printf '0\\n' > \"%s\"; fi"
            % (ctx.exit_file, quote(["^AssertionError: " + NOTHING_MATCHES]), report, STREAM, ctx.exit_file),
        ] if selection.get("since") else []) + [
            # results.txt only from a `mutmut results` that succeeded: it prints row by row, with no end mark
            "if mutmut results --all true > \"%s/%s.part\" 2>/dev/null; then mv \"%s/%s.part\" \"%s/%s\"; fi"
            % (report, RESULTS, report, RESULTS, report, RESULTS),
            # The place of every measured mutant, from mutmut's own diffs, in one process.
            "printf 'test: locating the mutants\\n' > \"$P/phase.txt\"",
            "%s \"$W/mutmut_locate.py\" \"%s/%s\" \"%s/%s\" > \"%s/%s\" 2>> \"%s/locate-errors.txt\""
            % (python, report, RESULTS, report, SOURCES_FILE, report, LOCATED, report),
        ])

    @staticmethod
    def _live_locate(profile, report):
        """The commands that start the helper's `--live` calls (mutmut_locate.py) every LIVE_SECONDS while mutmut
        runs, in the background, its pid in progon_mm_live: only of a version whose .meta progon reads (the helper
        takes the measured mutants from them), and none with a wrapper (it may start mutmut in another directory,
        whose mutants/ the helper here would not find). Its output is not the runner's (base.loop_output): its `sleep`
        outlives the loop it is stopped with, as the runner's activity watcher's does."""
        if profile.options["wrapper"]:
            return []
        return [
            "progon_mm_live=",
            'if [ "$(cat "%s/%s")" = enabled ]; then' % (report, CHANNEL_FILE),
            "  while sleep %d; do progon_loop_bound %s; %s; done %s &"
            % (LIVE_SECONDS, loop_log("mutants"), _live_call(profile, report), loop_output("mutants")),
            "  progon_mm_live=$!",
            "fi",
        ]

    def stop_fragment(self, profile, selection, ctx):
        """A stop that ends the test stage (the run's timeout, a cancel) before `mutmut results`: the helper's last
        `--live` call, for the undetected mutants measured since the one before. Under the stop's own bound: cut by it,
        the file the call before wrote stays."""
        if profile.options["wrapper"]:
            return []
        report = ctx.report_dir
        return [
            'if [ -f "$W/mutmut_locate.py" ] && [ "$(cat "%s/%s" 2>/dev/null)" = enabled ]; then' % (report,
                                                                                                  CHANNEL_FILE),
            # the PATH of the test fragment, where the configured python or `mutmut show` may be found
            '  (export PATH="$HOME/.local/bin:$PATH"; cd %s && %s 2>> "%s/%s")'
            % (quote([ctx.workdir]), _live_call(profile, report), report, LIVE_ERRORS),
            "fi",
        ]

    def early_oom_phase(self, phase, activity, quiet):
        line = (activity or "").partition(": ")[2]
        match = re.fullmatch(r"(?:[⠁-⣿]\s+)?(Generating mutants|Running (?:stats|clean tests))\s*", line)
        return match.group(1).lower() if match else None

    @staticmethod
    def _mutated_sources(profile, report):
        """The commands that record the files mutmut mutates (SOURCES_FILE), before it runs: mutmut_sources.py, a file
        outside the project, on the interpreter of the `mutmut` launcher as VERSION_PROBE found it; only of a version
        whose .meta progon reads. The list is there only when the walk succeeded (its stderr in SOURCES_ERRORS). None
        with a wrapper: it may start mutmut in another directory, whose files the walk here would not list."""
        if profile.options["wrapper"]:
            return []
        part, target, errors = ("%s/%s%s" % (report, SOURCES_FILE, ".part"), "%s/%s" % (report, SOURCES_FILE),
                                "%s/%s" % (report, SOURCES_ERRORS))
        return [
            "cat > \"$W/mutmut_sources.py\" <<'PROGON_PY_EOF'",
            resource_text("mutmut_sources.py").rstrip("\n"),
            "PROGON_PY_EOF",
            'if [ "$(cat "%s/%s")" = enabled ]; then' % (report, CHANNEL_FILE),
            '  if [ -n "$progon_mm_quoted" ]; then',
            '    $progon_mm_env "$progon_mm_quoted" "$W/mutmut_sources.py" > "%s" 2> "%s"' % (part, errors),
            '  elif [ -n "$progon_mm_python" ]; then',
            '    $progon_mm_python "$W/mutmut_sources.py" > "%s" 2> "%s"' % (part, errors),
            '  else',
            "    printf 'the interpreter of the mutmut launcher is not known\\n' > \"%s\"; false" % errors,
            '  fi',
            '  if [ $? -eq 0 ]; then mv "%s" "%s"; else rm -f "%s"; fi' % (part, target, part),
            'fi',
        ]

    @staticmethod
    def _isolation(profile, report):
        """The commands that record the process isolation the run's mutmut uses (ISOLATION_FILE): mutmut_isolation.py,
        a file outside the project, on the interpreter of the `mutmut` launcher as VERSION_PROBE found it, after the
        preparation. The file is there only when mutmut gave it (its stderr in ISOLATION_ERRORS). None with a wrapper:
        it may start mutmut in another directory, whose config the probe here would not read."""
        if profile.options["wrapper"]:
            return []
        part, target, errors = ("%s/%s%s" % (report, ISOLATION_FILE, ".part"), "%s/%s" % (report, ISOLATION_FILE),
                                "%s/%s" % (report, ISOLATION_ERRORS))
        return [
            "cat > \"$W/mutmut_isolation.py\" <<'PROGON_PY_EOF'",
            resource_text("mutmut_isolation.py").rstrip("\n"),
            "PROGON_PY_EOF",
            'if [ -n "$progon_mm_quoted" ]; then',
            '  $progon_mm_env "$progon_mm_quoted" "$W/mutmut_isolation.py" > "%s" 2> "%s"' % (part, errors),
            'elif [ -n "$progon_mm_python" ]; then',
            '  $progon_mm_python "$W/mutmut_isolation.py" > "%s" 2> "%s"' % (part, errors),
            'else',
            "  printf 'the interpreter of the mutmut launcher is not known\\n' > \"%s\"; false" % errors,
            'fi',
            'if [ $? -eq 0 ]; then mv "%s" "%s"; else rm -f "%s"; fi' % (part, target, part),
        ]

    @staticmethod
    def _selected_count(profile, arguments):
        """The command the progress filter runs once, at mutmut's first counter, with mutmut's total as its argument,
        for what that counter counts outside the mutants `mutmut run <arguments>` measures (mutmut_selected.py),
        exported as SELECTED_COUNT_ENV. It runs on the interpreter of the `mutmut` launcher the run starts, as
        VERSION_PROBE found it (the mutmut the run uses is the one it imports); none found, it exits 1. None with a
        wrapper: it may start mutmut in another directory than the filter's, whose data would not be the run's; the
        counter stays mutmut's."""
        if profile.options["wrapper"]:
            return []
        return [
            "cat > \"$W/mutmut_selected.py\" <<'PROGON_PY_EOF'",
            resource_text("mutmut_selected.py").rstrip("\n"),
            "PROGON_PY_EOF",
            "cat > \"$W/mutmut-run-arguments.json\" <<'PROGON_JSON_EOF'",
            json.dumps(arguments),  # one line, ASCII only
            "PROGON_JSON_EOF",
            "cat > \"$W/mutmut-selected.sh\" <<'PROGON_SH_EOF'",
            'here=$(dirname "$0")',
            'if [ -n "${PROGON_MM_QUOTED:-}" ]; then',
            '  exec ${PROGON_MM_ENV:-} "$PROGON_MM_QUOTED" "$here/mutmut_selected.py" "$here/mutmut-run-arguments.json" "$@"',
            'elif [ -n "${PROGON_MM_PYTHON:-}" ]; then',
            '  exec $PROGON_MM_PYTHON "$here/mutmut_selected.py" "$here/mutmut-run-arguments.json" "$@"',
            'fi',
            "echo 'mutmut_selected: the interpreter of the mutmut launcher is not known' >&2",
            'exit 1',
            "PROGON_SH_EOF",
            # the launcher's interpreter, as the probe read it (the unquoted form is word-split, as the probe runs it)
            'PROGON_MM_PYTHON=$progon_mm_python PROGON_MM_QUOTED=$progon_mm_quoted PROGON_MM_ENV=$progon_mm_env',
            'export PROGON_MM_PYTHON PROGON_MM_QUOTED PROGON_MM_ENV',
            'export %s="$W/mutmut-selected.sh"' % SELECTED_COUNT_ENV,
        ]

    def progress_awk(self):
        return resource_text("mutmut_progress.awk")

    def fingerprint(self, mutation, snapshot):
        """A mutant with the helper's hunk (`_place`) gets `place.fingerprint` of the lines it changes, with the area
        of the Python function they lie in. None when the hunk's lines are not the snapshot's file there, or the area
        is not the function the mutant's name means (`x_f`: the function `f` outside any class; `xǁCǁm`: the method
        `m` right in the class `C`), or is none."""
        for mutant in mutation.get("mutants") or []:
            hunk = _hunk((mutant.get("_place") or {}).get("hunk"))
            if hunk is None:
                continue
            tree = snapshot.tree_path(mutant["file"])
            source = snapshot.source(tree) if tree is not None else None
            first = hunk["first"]
            if source is None or source.lines[first - 1:first - 1 + len(hunk["lines"])] != hunk["lines"]:
                continue
            changed = [first + i for i, change in enumerate(hunk["changed"]) if change]
            area = source.area(changed[0], changed[-1], python=True)
            if area is None or not _names_its_function(mutant["id"], area):
                continue
            if hunk["new"] == [""]:
                continue  # one empty line in their place: as a replacement "" it would read as their removal
            scope = mutant["_place"].get("scope")
            made = place.fingerprint(snapshot, mutant["file"], place.Hunk(changed), "\n".join(hunk["new"]),
                                     mutant["mutatorName"], scope=scope if isinstance(scope, str) else None,
                                     python=True)
            if made is not None:
                mutant["fingerprint"] = made

    def memory_advice(self, options, report_dir=None):
        isolation = run_isolation(report_dir)
        if isolation in ("forkserver", "spawn"):
            return ("mutmut already runs with process_isolation = \"%s\": a mutant that grows is killed alone and gets "
                    "RuntimeError; give the runner more memory_mib, or --split" % isolation)
        if isolation == "fork":
            return ("mutmut forks every mutant from its grown process: set process_isolation = \"forkserver\" and "
                    "forkserver_warmup = \"none\" in the project's mutmut config (docs/profiles.md, \"mutmut, "
                    "memory\"), or give the runner more memory_mib, or --split")
        return ("if mutmut ran with process_isolation = \"fork\" (its default; the run did not say), it forked every "
                "mutant from its grown process: set process_isolation = \"forkserver\" and forkserver_warmup = "
                "\"none\" in the project's mutmut config (docs/profiles.md, \"mutmut, memory\"); or give the runner "
                "more memory_mib, or --split")

    @staticmethod
    def _meta_or_counter(report_dir, meta_export, export, selection):
        """read_meta of this stage's .meta; after a baseline stage, whose mutmut rewrote them, the counter."""
        if meta_export is None and export is not None:
            return read_counter(report_dir.parent / MUTANTS_FILE, "the stage ended before mutmut's results, and the "
                                "--baseline-without stage after it rewrote mutmut's .meta")
        return read_meta(report_dir, meta_export, selection)

    def collect(self, report_dir, options, selection, export=None):
        tests, stages, mutation = self._collect(report_dir, selection, export)
        expected = (selection or {}).get("weight_sources")
        if expected is not None and mutation is not None:
            actual, _ = mutated_sources(report_dir, export)
            if actual != set(expected):
                mutation["work_comparable"] = False
        return tests, stages, mutation

    def _collect(self, report_dir, selection, export):
        report_dir = Path(report_dir)
        results = report_dir / RESULTS
        tests = initial_failures(read_stream(report_dir / STREAM))
        # The .meta exported at the run's end are the last mutmut run's in the workdir: after a --baseline-without
        # stage (its report directory next to this one), the baseline's, not this stage's.
        meta_export = None if baseline_ran(report_dir) else export
        if not results.is_file():
            # the run died before `mutmut results`: what mutmut's .meta files hold, else the counter
            return tests, [], self._meta_or_counter(report_dir, meta_export, export, selection)
        text = results.read_text(errors="replace")
        rows = [line.strip().rpartition(": ") for line in text.splitlines() if line.strip()]
        whole = bool(rows) and text.endswith("\n") and all(sep and name and status in STATUSES
                                                            for name, sep, status in rows)
        changed = changed_inputs(export, report_dir, [RESULTS])
        if not whole:
            # the redirection made the file before mutmut wrote it: empty, or cut, it is not the run's result
            fallback = self._meta_or_counter(report_dir, meta_export, export, selection)
            if fallback is not None:
                fallback["incomplete_reason"] = "; ".join(filter(None, [
                    "mutmut's results.txt is empty or cut", fallback.get("incomplete_reason")]))
                if fallback["completeness"] == model.COMPLETE:
                    fallback["completeness"] = model.PARTIAL
                return tests, [], fallback
        located, located_state, live = read_places(report_dir, export)
        targets = (selection or {}).get("targets") or []
        mutants = []
        codes = None
        unbound = False
        malformed = 0
        named = collections.Counter(name for name, sep, _ in rows if sep and name)
        twice = set()
        for name in [name for name, count in named.items() if count > 1]:
            located.pop(name, None)  # a place by its name alone is one file's, never known to be its own
        for name, sep, status in rows:
            if not sep or not name:
                malformed += 1
                continue
            if status == "not checked" and targets and not _selected(name, targets):
                continue  # outside the run's names: not selected, rather than not measured
            if named[name] > 1:
                # two files make the name (mutmut lists a row of each): which row is which file's, and which place
                # or change is whose, cannot be told; one mutant, no result
                if name not in twice:
                    twice.add(name)
                    mutant = model.new_mutant(name, name_file(name), "mutmut", "Pending", 0,
                                              pending_reason="result lost")
                    mutant["statusReason"] = "mutmut lists it for two files: its file and its result are not known"
                    mutants.append(mutant)
                continue
            mapped = STATUSES.get(status)
            info = located.get(name) or {}
            mutant = model.new_mutant(name, info.get("file") or module_file(name),
                                      "mutmut", mapped or "Pending", info.get("line") or 0,
                                      replacement=info.get("replacement"),
                                      status_reason=None if mapped else "mutmut status %r" % status,
                                      source_line=info.get("source"),
                                      pending_reason="result lost" if (mapped or "Pending") == "Pending" else None)
            if isinstance(info.get("hunk"), dict) and info.get("file"):
                # mutmut's own name of the mutated function (`calc.core.xǁMeterǁover`): the tool's scope
                mutant["_place"] = {"hunk": info["hunk"], "scope": name.rsplit("__mutmut_", 1)[0]}
            if status == "segfault":
                # a test process ended by a signal: which one, only mutmut's .meta says, as this stage's lookup read
                # it with the mutant's file (`code`; only from a mutmut whose .meta progon reads), else as exported
                code = info.get("code")
                if isinstance(code, int) and not isinstance(code, bool) and info.get("file") \
                        and meta_trusted(report_dir, export):
                    unbound = bind_signal(mutant, code) or unbound
                else:
                    codes = meta_codes(report_dir, meta_export) if codes is None else codes
                    unbound = bind_signal(mutant, own_code(info.get("file"), codes[1], codes[0].get(name))) or unbound
            mutants.append(mutant)
        attach_diffs(mutants, located)
        # R 0: mutmut keeps no state, so nothing is reused
        result = {"tool": "mutmut", "mutants": mutants, "bound_kernel_oom": 0, "unbound_signal": unbound, "reused": 0}
        decision, reason = channel_decision(report_dir)
        if decision == DISABLED:
            result["notes"] = ["mutmut: no result of a mutant is kept on the way (%s): a run that dies before its "
                               "results leaves only the counter" % (reason or "no reason given")]
        problems = (["changed while it was read: %s" % ", ".join(changed)] if changed else []) + (
            ["mutmut's results.txt is empty or cut, and no .meta is left to read instead"] if not whole else []) + (
            ["%d mutant(s) mutmut lists for two files" % len(twice)] if twice else [])
        if problems:
            result.update(completeness=model.PARTIAL, incomplete_reason="; ".join(problems),
                          unreadable=malformed + (0 if whole else 1))
        since = (selection or {}).get("since")
        if since:
            result.setdefault("notes", [])
            result["notes"] += ["mutmut: --since %s: the mutants of the %s(s) with changed lines (%d name pattern(s))"
                               % (since["ref"], since.get("granularity", "function"), len(targets))]
            result["notes"] += ["mutmut: " + note for note in since.get("notes") or []]
            if NOTHING_MATCHES in read_stream(report_dir / STREAM):
                result["notes"].append("mutmut: no mutant matches the changed functions: they are outside mutmut's "
                                       "source_paths, or hold no mutable code")
        # A measured mutant without a line is said, not shown at line 0 as if it had one.
        unlocated = [m["id"] for m in mutants if m["status"] != "Pending" and not (located.get(m["id"]) or {}).get("line")]
        if unlocated:
            reason = ((located.get(unlocated[0]) or {}).get("unlocated")
                      or _first_line(report_dir / "locate-errors.txt") or "the place helper wrote nothing for it")
            guessed = sum(1 for name in unlocated if not (located.get(name) or {}).get("file"))
            result.setdefault("notes", []).append(
                "mutmut: %d measured mutant(s) without a source line (%s%s): %s%s; details in locate-errors.txt"
                % (len(unlocated), ", ".join(unlocated[:3]), ", ..." if len(unlocated) > 3 else "", reason,
                   "; the file of %d of them is only guessed from its name" % guessed if guessed else ""))
        note = diff_note(mutants, located_state, live)
        if note:
            result.setdefault("notes", []).append(note)
        return tests, [], result


def _live_call(profile, report):
    """One `--live` call of the helper, in mutmut's working directory (the caller's)."""
    return "%s \"$W/mutmut_locate.py\" --live \"%s/%s\" \"%s/%s\"" % (
        quote([profile.options["python"]]), report, LIVE_LOCATED, report, SOURCES_FILE)


def read_located(report_dir, export):
    """The place helper's located.json (mutant name -> file, line, source, replacement, diff) and how it was found:
    "whole", "missing" (the run ended before the helper wrote it), "cut" (the helper stopped half way) or "changed"
    (read while the helper wrote it); {} unless whole."""
    path = Path(report_dir) / LOCATED
    if changed_inputs(export, report_dir, [LOCATED]):
        return {}, "changed"
    if not path.is_file() or not path.stat().st_size:
        return {}, "missing"
    try:
        located = json.loads(path.read_text())
    except ValueError:
        return {}, "cut"
    return (located, "whole") if isinstance(located, dict) else ({}, "cut")


def read_places(report_dir, export):
    """(places, state, live): read_located's places and state; when located.json is not whole, the places of the
    helper's `--live` file instead (the undetected mutants measured before the run ended), with `live` True when that
    file was read whole. The --live file is written aside and renamed over, so it is whole unless it changed while
    the export read it."""
    located, state = read_located(report_dir, export)
    places = _read_live(report_dir, export)
    if state == "whole":
        # a lookup that failed after `mutmut results` (its diff or line lost then) is filled from a take while mutmut
        # ran, of the same mutant in the same file: the statuses stay the final ones
        for name, entry in located.items():
            earlier = (places or {}).get(name)
            if isinstance(entry, dict) and isinstance(earlier, dict) and earlier.get("file") == entry.get("file") \
                    and "diff" not in entry and "diff" in earlier:
                located[name] = dict(entry, **{key: value for key, value in earlier.items()
                                               if key in PLACE_KEYS and key not in entry})
                located[name].pop("unhunked", None)
                located[name].pop("unlocated", None)
        return located, state, False
    return (places, state, True) if places is not None else ({}, state, False)


PLACE_KEYS = ("line", "source", "replacement", "hunk", "diff")  # what a take gives of a mutant's place


def _read_live(report_dir, export):
    """The helper's --live file as {name: entry}, or None when it is missing, not whole JSON, or changed while read."""
    path = Path(report_dir) / LIVE_LOCATED
    if changed_inputs(export, report_dir, [LIVE_LOCATED]) or not path.is_file():
        return None
    try:
        places = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return places if isinstance(places, dict) else None


def apply_place(mutant, info):
    """A mutant of the .meta given what the helper found of it (`info`, an entry of read_places): its line where the
    .meta keeps none (mutmut 3.8), the source line, the replacement and the material of its fingerprint."""
    if not isinstance(info, dict):
        return
    line = info.get("line")
    if isinstance(line, int) and not isinstance(line, bool) and line > 0 and info.get("file") == mutant["file"]:
        if not mutant["location"]["start"]["line"]:
            mutant["location"]["start"]["line"] = line
        # the source line of the line the mutant has, the .meta's (mutmut 3.9) or the helper's, as a finished run
        if mutant["location"]["start"]["line"] == line and isinstance(info.get("source"), str):
            mutant["sourceLine"] = info["source"]
    if isinstance(info.get("replacement"), str) and info.get("file") == mutant["file"]:
        mutant["replacement"] = info["replacement"]
    if isinstance(info.get("hunk"), dict) and info.get("file") == mutant["file"]:
        mutant["_place"] = {"hunk": info["hunk"], "scope": mutant["id"].rsplit("__mutmut_", 1)[0]}


def attach_diffs(mutants, located):
    """An undetected mutant's whole change from located.json, which `replacement` has only the first line of: from
    the entry of the same mutant in the same file only."""
    for mutant in mutants:
        entry = located.get(mutant["id"])
        diff = entry.get("diff") if isinstance(entry, dict) and entry.get("file") == mutant["file"] else None
        if isinstance(diff, str) and mutant["status"] in UNDETECTED:
            mutant["diff"] = diff


DIFF_LOST = {
    "missing": "the run ended before progon took them, and mutants/ did not outlive it",
    "cut": "the place helper's located.json is cut: it stopped before the end",
    "changed": "the place helper's located.json changed while it was read",
}
LIVE_LOST = ("measured after the last time progon took them while mutmut ran (every %d s, and once more at a stop "
             "within its few seconds), or their lookup failed then (see progon/loop-mutants.log and %s), and mutants/ did "
             "not outlive the run" % (LIVE_SECONDS, LIVE_ERRORS))


def diff_note(mutants, located_state, live=False):
    """The note of the undetected mutants without their diff and why, None when every one has it or located.json
    was read whole: the helper writes the diff of each mutant it places, and one it did not place is said apart.
    `live`: the places came from the helper's --live file (read_places)."""
    if located_state == "whole":
        return None
    lacking = sum(1 for m in mutants if m["status"] in UNDETECTED and not isinstance(m.get("diff"), str))
    if not lacking:
        return None
    return "mutmut: %d survived, untested or timed-out mutant(s) without their diff: %s" % (
        lacking, LIVE_LOST if live else DIFF_LOST[located_state])


def name_file(name):
    """The file a mutant's name makes (its module path): the components before the last one that starts with `x_` or
    `xǁ` (a function or a class method), as a path ending in .py."""
    parts = name.split(".")
    last = max((i for i, part in enumerate(parts) if part.startswith(("x_", "xǁ"))), default=len(parts))
    return "/".join(parts[:last]) + ".py"


def read_meta(report_dir, export, selection):
    """The mutants of mutmut's per-file data a run that died left (its .meta files, through the declared exports):
    each selected key with its exit code's status, a key not checked Pending; M the selected keys of the files read
    whole. A file skipped, changed while read or not JSON is not whole: its mutants are not known (M unknown). Without
    a version progon knows, or a server that takes declared exports, the live counter, with why."""
    decision, reason = channel_decision(report_dir)
    version = _version(report_dir)
    if decision is None and version is None and not (report_dir.parent / MUTANTS_FILE).is_file():
        return None  # the run never got to mutmut: nothing to say of its mutants
    if version not in SUPPORTED_VERSIONS or decision != ENABLED or changed_inputs(export, report_dir,
                                                                                    [VERSION_FILE, CHANNEL_FILE]):
        return read_counter(report_dir.parent / MUTANTS_FILE, "the run ended before mutmut's results, and its .meta "
                            "are not read (%s)" % (reason or "mutmut %s" % (version or "of an unknown version")))
    if export is None or not export.sent:
        return read_counter(report_dir.parent / MUTANTS_FILE, "the run ended before mutmut's results, and the server "
                            "does not take declared exports (mutmut's .meta)")
    if export.marker is None:
        return read_counter(report_dir.parent / MUTANTS_FILE, "the run ended before mutmut's results, and the "
                            "export of mutmut's .meta was cut")
    targets = (selection or {}).get("targets") or []
    problems, mutants, whole, unbound = [], [], True, False
    seen, clash, lost = {}, {}, set()
    # no root: the export took none of the declared files (its marker says why, export.incomplete_reason)
    root = None if export.root is None else Path(export.root)
    sources, under, unknown = own_data(report_dir, export)
    why = export.incomplete_reason()
    if why and not _only_others_hurt(export, sources, under):
        problems.append(why)
        whole = False
    paths = _own_meta(export, root, sources, under)
    # A diff is taken on the VM from mutants/, which does not outlive the run: after `mutmut results` (located.json,
    # whole when a results.txt was cut after it), else while mutmut ran (the --live file, its undetected mutants).
    located, located_state, live = read_places(report_dir, export)
    if not paths and not (live and located):
        # mutmut wrote no per-file data before the run ended: no plan is known, nothing of a mutant
        return read_counter(report_dir.parent / MUTANTS_FILE, "the run ended before mutmut's results and before it "
                            "wrote any .meta")
    if not paths:
        problems.append("no .meta of mutmut's reached the client")
        whole = False
    read = set()
    for path in paths:
        relative = path.relative_to(root).as_posix()
        source = _meta_source(relative, under)
        if source is None:
            continue  # outside meta_dir: none of mutmut's data
        local = export.file(relative)
        try:
            if local is None:
                raise ValueError("not whole (skipped or changed while read)")
            document = json.loads(Path(local).read_text(encoding="utf-8"))
            codes = document["exit_code_by_key"]
            if not isinstance(codes, dict):
                raise ValueError("no exit codes")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # a file mutmut was rewriting (it does not write it atomically): its mutants are not known
            problems.append("%s: %s" % (relative, exc))
            whole = False
            lost.add(source)
            continue
        read.add(source)
        spans = document.get("source_span_by_key") if isinstance(document.get("source_span_by_key"), dict) else {}
        for key, code in sorted(codes.items()):
            if targets and not _selected(key, targets):
                continue  # outside the run's names: not selected, nothing of the run's own (a clash included)
            if key in seen:
                # the same name in two .meta (a copy of one the project's tests keep, read when the list of mutmut's
                # own files is not known): which file's mutant it is cannot be told, whatever their codes
                clash.setdefault(key, [seen[key][0]]).append(code)
                continue
            span = spans.get(key)
            seen[key] = (code, source, span[0] if isinstance(span, list) and span and isinstance(span[0], int) else 0)
    recovered = set()
    if live:
        # an undetected mutant the --live file took of a .meta that did not reach the client whole (cut while mutmut
        # rewrote it, or left out of the export: one of the files mutmut mutates whose .meta was not read): its
        # result as mutmut gave it then
        for key, info in sorted(located.items()):
            code = info.get("code") if isinstance(info, dict) else None
            if not isinstance(code, int) or isinstance(code, bool) or EXIT_STATUSES.get(code) not in UNDETECTED \
                    or not isinstance(info.get("file"), str) or (targets and not _selected(key, targets)):
                continue
            if info["file"] in lost or (sources is not None and info["file"] in sources and info["file"] not in read) \
                    or (sources is None and info["file"] not in read and (why or not paths)):
                # without the list (every .meta read, as the helper did), any file the export may have left out
                if key in seen:
                    if seen[key][1] != info["file"]:
                        # a .meta read (a copy) and the take of a file not read both name it: which it is, unknown
                        clash.setdefault(key, [seen[key][0]]).append(code)
                    continue
                seen[key] = (code, info["file"], 0)
                recovered.add(key)
    if recovered:
        problems.append("%d undetected mutant(s) of .meta not read whole, taken while mutmut ran" % len(recovered))
        whole = False
    for key, (code, source, line) in seen.items():
        if key in clash:
            # records that disagree: none of them is its result; a signal among them is a kill bound to nothing
            # the file its name makes, not one of the records' (which file's mutant it is cannot be told)
            mutant = model.new_mutant(key, name_file(key), "mutmut", "Pending", 0, pending_reason="result lost")
            mutant["statusReason"] = "two .meta (or a .meta and a take while mutmut ran) name it: its file and its " \
                                     "result are not known"
            mutant["_clash"] = True
            if any(c in SIGNAL_CODES for c in clash[key]):
                unbound = True
        elif code is None or code == INTERRUPTED:
            # not checked (or its test run interrupted): nothing shows its attempt did not start (mutmut runs
            # several at once and writes a result only when one ends)
            mutant = model.new_mutant(key, source, "mutmut", "Pending", line, pending_reason="result lost")
            mutant["statusReason"] = "mutmut wrote no result of it before the run ended"
        else:
            mapped = EXIT_STATUSES.get(code, "RuntimeError") if isinstance(code, int) else "RuntimeError"
            mutant = model.new_mutant(key, source, "mutmut", mapped, line, status_reason="mutmut exit code %s" % code
                                      + (" (taken while mutmut ran: its .meta did not outlive the run whole)"
                                         if key in recovered else ""))
            if code in SIGNAL_CODES:
                unbound = bind_signal(mutant, code) or unbound
        mutants.append(mutant)
    if clash:
        problems.append("%d mutant(s) with records of two files" % len(clash))
        whole = False
    plan = sum(1 for m in mutants if m["status"] != "Ignored") if whole else None
    complete = whole and not any(m["status"] == "Pending" for m in mutants)
    result = model.new_mutation(
        "mutmut", mutants, model.COMPLETE if complete else model.PARTIAL, "per-mutant", plan_size=plan,
        incomplete_reason=None if complete else
        "; ".join(["the run ended before mutmut's results: read from its .meta"] + problems),
        bound_kernel_oom=0, unbound_signal=unbound, reused=0)
    notes = []
    if unknown:
        notes.append("mutmut: which .meta under mutants/ are mutmut's own is not known (%s): every one was read, "
                     "a .meta the project's tests keep and mutmut copied there included" % unknown)
    for mutant in mutants:
        if not mutant.pop("_clash", False):  # a name two files give has no place of either
            apply_place(mutant, located.get(mutant["id"]))
    unlocated = sum(1 for m in mutants if not m["location"]["start"]["line"])
    if unlocated:
        notes.append("mutmut: %d mutant(s) without a source line (their .meta keeps no span: mutmut 3.8)" % unlocated)
    attach_diffs(mutants, located)
    note = diff_note(mutants, located_state, live)
    if note:
        notes.append(note)
    if notes:
        result["notes"] = notes
    return result


# The version of the mutmut the run starts (the PATH's), read by the interpreter of its launcher: `#!<python>`, or
# distlib's sh trampoline (a python path with spaces, or too long a line): `#!/bin/sh`, then
# `'''exec' <python> "$0" "$@"`, <python> "quoted" or `/usr/bin/env "<path>"`. Any other launcher: no version.
VERSION_PROBE = r"""progon_mm_python=; progon_mm_quoted=; progon_mm_env=; progon_mm_line=; progon_mm_next=; progon_mm_t=
progon_mm_bin=$(command -v mutmut 2>/dev/null)
if [ -n "$progon_mm_bin" ] && { { IFS= read -r progon_mm_line && { IFS= read -r progon_mm_next || progon_mm_next=; }; } < "$progon_mm_bin"; } 2>/dev/null; then
  case "$progon_mm_line" in
    "#!/bin/sh")
      case "$progon_mm_next" in
        "'''exec' "*' "$0" "$@"')
          progon_mm_t=${progon_mm_next#"'''exec' "}; progon_mm_t=${progon_mm_t%' "$0" "$@"'}
          case "$progon_mm_t" in
            '"'*'"') progon_mm_t=${progon_mm_t#\"}; progon_mm_quoted=${progon_mm_t%\"} ;;
            '/usr/bin/env "'*'"') progon_mm_t=${progon_mm_t#'/usr/bin/env "'}; progon_mm_quoted=${progon_mm_t%\"}; progon_mm_env=/usr/bin/env ;;
            *' '*|*'"'*) ;;
            *) progon_mm_python=$progon_mm_t ;;
          esac ;;
      esac ;;
    "#!"*) progon_mm_python=${progon_mm_line#??} ;;
  esac
fi
progon_mm_probe='import importlib.metadata as m; print(m.version("mutmut"))'
progon_mm_version=
if [ -n "$progon_mm_quoted" ]; then
  progon_mm_version=$($progon_mm_env "$progon_mm_quoted" -c "$progon_mm_probe" 2>/dev/null)
elif [ -n "$progon_mm_python" ]; then
  progon_mm_version=$($progon_mm_python -c "$progon_mm_probe" 2>/dev/null)
fi"""


SIGSEGV = -11  # mutmut never sends SIGSEGV: the test process died of it by itself or another's hand
SIGNAL_CODES = (-11, -9)  # mutmut's `segfault`: a test process ended by a signal


class Conflict:
    """The codes of a key whose records disagree: none of them is evidence of its result."""

    def __init__(self, codes):
        self.codes = list(codes)  # a code may be any JSON value


def baseline_ran(report_dir):
    """Whether a --baseline-without stage ran after this one: its report directory (`<this one>-baseline`) is there."""
    report_dir = Path(report_dir)
    return not report_dir.name.endswith("-baseline") and report_dir.with_name(report_dir.name + "-baseline").is_dir()


def meta_trusted(report_dir, export):
    """Whether this run's mutmut writes .meta progon reads: the runner recorded a version progon knows and its channel
    decision says enabled, neither changed while read. A code the runner's lookup took from them counts only then."""
    decision, _ = channel_decision(report_dir)
    return (decision == ENABLED and _version(report_dir) in SUPPORTED_VERSIONS
            and not changed_inputs(export, report_dir, [VERSION_FILE, CHANNEL_FILE]))


def meta_readable(report_dir, export):
    """Whether this run's .meta may be read: meta_trusted, and the declared exports came whole enough to have a
    marker."""
    return (meta_trusted(report_dir, export)
            and export is not None and export.sent and export.marker is not None and export.root is not None)


def meta_codes(report_dir, export):
    """({mutant key: {source file: exit code}}, listed) of the .meta files that arrived whole, only from a run whose
    .meta may be read (empty otherwise): each record with the file its .meta is the data of; listed: whether they are
    the .meta of the recorded list of files mutmut mutates (mutmut-sources.json), so none of them is a copy."""
    codes = {}
    if not meta_readable(report_dir, export):
        return codes, False
    root = Path(export.root)
    sources, under, _ = own_data(report_dir, export)
    for path in _own_meta(export, root, sources, under):
        relative = path.relative_to(root).as_posix()
        source = _meta_source(relative, under)
        if source is None:
            continue
        local = export.file(relative)
        try:
            document = json.loads(Path(local).read_text(encoding="utf-8")) if local else None
        except (OSError, ValueError):
            document = None
        found = document.get("exit_code_by_key") if isinstance(document, dict) else None
        for key, code in (found if isinstance(found, dict) else {}).items():
            codes.setdefault(key, {})[source] = code
    return codes, sources is not None


def own_code(file, listed, records):
    """The code that is evidence of a mutant's run among the records of its name ({source file: code}). `file` is its
    file as the location helper found it (None when it did not: a name alone does not tell `src/calc/core.py` from
    `calc/core.py`). With it, that file's record, a Conflict when a record of another file disagrees, None without one;
    without it, the records of mutmut's own listed files (no copy among them): their code, a Conflict when they
    disagree; else (none listed: any record may be a copy's) None, bound to nothing."""
    records = records or {}
    if file is None:
        codes = list(records.values()) if listed else []
        if not codes:
            return None
        return codes[0] if all(code == codes[0] for code in codes) else Conflict(codes)
    if file not in records:
        return None  # only a copy's record, or none: no evidence of this mutant's run
    own = records[file]
    others = [code for source, code in records.items() if source != file and code != own]
    return Conflict([own] + others) if others else own


def meta_dir(profile):
    """Where mutmut's per-file data is under repo/: `<workdir>/mutants/` (`mutants/` for the repository's root)."""
    return targets_module.workdir_prefix(profile) + "mutants/"


def recorded_meta_dir(report_dir, export):
    """meta_dir as the runner recorded it (META_DIR_FILE); without it (an older client's run, or the file changed while
    read or not one path ending in `mutants/`), as the declared export names it (`repo/<meta_dir>**/*.meta`,
    export_paths). None when neither says."""
    value = None
    if not changed_inputs(export, report_dir, [META_DIR_FILE]):
        try:
            text = (Path(report_dir) / META_DIR_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = None
        if text is not None:
            value = text[:-1] if text.endswith("\n") else text
    if _a_meta_dir(value):
        return value
    declared = [found.group(1) for found in (DECLARED_RE.fullmatch(d) for d in ((export.marker or {}).get("declared")
                                                                               or []) if isinstance(d, str)) if found]
    return declared[0] if len(declared) == 1 and _a_meta_dir(declared[0]) else None


def _a_meta_dir(value):
    """Whether `value` is a meta_dir: one relative path, `mutants/` or ending in `/mutants/`, of no `..`."""
    return (isinstance(value, str) and "\n" not in value and not value.startswith("/")
            and (value == "mutants/" or value.endswith("/mutants/"))
            and ".." not in value.split("/") and "." not in value.split("/"))


def own_data(report_dir, export):
    """(the files mutmut mutates, its meta_dir, None), or (None, meta_dir or None, why) when which .meta are its data
    is not known: no list (mutated_sources), or no meta_dir to find their .meta under."""
    sources, unknown = mutated_sources(report_dir, export)
    under = recorded_meta_dir(report_dir, export)
    if sources is not None and under is None:
        return None, None, "where its .meta are under repo/ is not known (no %s, no declared export of them)" \
            % META_DIR_FILE
    return sources, under, unknown


def mutated_sources(report_dir, export):
    """(the workdir-relative files the run's mutmut mutates, None) as the runner recorded them (SOURCES_FILE), or
    (None, why) when they are not known: not recorded (a wrapper, an older client's run, the walk failed), changed
    while read, or not a list of paths."""
    path = Path(report_dir) / SOURCES_FILE
    if changed_inputs(export, report_dir, [SOURCES_FILE]):
        return None, "%s changed while it was read" % SOURCES_FILE
    if not path.is_file():
        return None, _walk_failure(Path(report_dir) / SOURCES_ERRORS)
    try:
        listed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "%s is not whole JSON" % SOURCES_FILE
    if not isinstance(listed, list) or not all(isinstance(item, str) for item in listed):
        return None, "%s is not a list of paths" % SOURCES_FILE
    return {posixpath.normpath(item) for item in listed}, None


def _walk_failure(errors):
    """Why the runner recorded no list: a fixed reason naming the file with the walk's stderr, never its text (a
    project's output, kept whole in that file)."""
    try:
        failed = errors.stat().st_size > 0
    except OSError:
        failed = False
    if not failed:
        return "the runner recorded no %s" % SOURCES_FILE
    return "the walk of the files mutmut mutates failed (its errors in %s)" % SOURCES_ERRORS


def _meta_source(relative, under):
    """The workdir-relative file a .meta is the data of, as mutmut names it (`<meta_dir><file>.meta`); None for a
    path not under `under`. With no meta_dir known (own_data says so in a note), the part after the last directory
    named `mutants`, a name only: such a run's .meta are not told from copies."""
    if under is None:
        parts = relative.split("/")
        last = max(i for i, part in enumerate(parts[:-1]) if part == "mutants")
        return "/".join(parts[last + 1:])[:-len(".meta")]
    if not relative.startswith(under):
        return None
    return relative[len(under):-len(".meta")]


def _own_meta(export, root, sources, under):
    """The exported .meta that are mutmut's data: under meta_dir, of a file in `sources`; every one under mutants/
    when `sources` is None (not known)."""
    paths = [p for p in export.listed("", "*.meta") if "/mutants/" in "/" + p.relative_to(root).as_posix()]
    if sources is None or under is None:
        return paths
    found = []
    for path in paths:
        source = _meta_source(path.relative_to(root).as_posix(), under)
        if source is not None and posixpath.normpath(source) in sources:
            found.append(path)
    return found


def _only_others_hurt(export, sources, under):
    """Whether what the export lost (export.incomplete_reason) touched none of mutmut's own .meta: true only when the
    marker names each file skipped or changed and none of them is the .meta of a file in `sources`. An export that
    failed, hit a limit, or names fewer skipped files than it counts, may have lost any of them."""
    marker = export.marker or {}
    if sources is None or under is None or not export.sent or export.marker is None:
        return False
    if marker.get("failed") or marker.get("limit_hit"):
        return False
    if (marker.get("skipped_total") or 0) > len(marker.get("skipped") or []):
        return False
    own = ["repo/%s%s.meta" % (under, source) for source in sources]
    # a path ending in `/` is a directory not read (unreadable, or a link not followed): every file under it is lost;
    # a marker from a server before `format` 2 named a directory it could not open without the `/`, as `unreadable`
    # (files.concerns): such an entry may be a directory too
    lost = set(export.not_whole())
    if not (isinstance(marker.get("format"), int) and marker["format"] >= 2):
        lost |= {str(e.get("path", "")) + "/" for e in marker.get("skipped") or []
                 if isinstance(e, dict) and str(e.get("reason", "")).startswith("unreadable")}
    return not any(path == gone or (gone.endswith("/") and path.startswith(gone)) for gone in lost for path in own)


def bind_signal(mutant, code):
    if isinstance(code, Conflict):
        # records that disagree prove nothing of it; a signal among them is a kill bound to no attempt
        return any(c in SIGNAL_CODES for c in code.codes)
    return _bind_signal(mutant, code)


def _bind_signal(mutant, code):
    """What a signal code of a test run proves (only evidence bound to the mutant's own run changes a status): SIGSEGV
    is never mutmut's, so the mutant is Pending, `signal`; SIGKILL mutmut sends itself (its CPU limit, from factors of
    the project's config progon does not read), so it stays as mutmut gives it. Returns True for a kill bound to no
    attempt (the run then warns)."""
    if code == SIGSEGV:
        mutant["status"] = "Pending"
        mutant["pendingReason"] = "signal"
        mutant["statusReason"] = "its test process died of SIGSEGV, a signal mutmut does not send"
        return False
    return True


def _version(report_dir):
    try:
        return (Path(report_dir) / VERSION_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def read_counter(path, reason):
    """The live counter (`done<TAB>total<TAB>survived`) when nothing per mutant is left: K of M; no data, why, without
    one."""
    try:
        fields = Path(path).read_text(encoding="utf-8").strip().split("\t")
        done, total = int(fields[0]), int(fields[1]) if len(fields) > 1 and fields[1] else None
    except (OSError, ValueError, IndexError):
        return model.new_mutation("mutmut", [], model.NONE, "per-mutant", incomplete_reason=reason, reused=0)
    # R 0 on every path: mutmut keeps no state
    return model.new_mutation("mutmut", [], model.COUNTER, "counter", plan_size=total, done=done,
                              incomplete_reason=reason, reused=0)


PYTEST_FAILED_RE = re.compile(r"^(?:FAILED|ERROR) (\S+?)(?:::(\S+))?(?: - (.*))?$")


def module_file(name):
    """The file a mutant name points at when mutmut's data does not name it: its module path, the components before
    the last one that starts with `x_` or `xǁ` (`pkg.x_tools.x_f__mutmut_1` → `pkg/x_tools.py`), as mutmut reads its
    own names. mutmut leaves `__init__` and a leading `src` out of a name, so this is a guess for those."""
    parts = name.split(".")
    last = max((i for i, part in enumerate(parts) if part.startswith(("x_", "xǁ"))), default=len(parts))
    return "/".join(parts[:last]) + ".py"


def _first_line(path):
    try:
        return next((line for line in Path(path).read_text(errors="replace").splitlines() if line.strip()), None)
    except OSError:
        return None


def initial_failures(text):
    """mutmut runs the tests once for its stats; when they fail it prints `failed to collect stats`
    after pytest's output, whose short summary has `FAILED <file>::<test> - <message>` lines."""
    if "failed to collect stats" not in text:
        return []
    tests = []
    for line in text.splitlines():
        match = PYTEST_FAILED_RE.match(line.strip())
        if match:
            suite, name, message = match.groups()
            tests.append(initial_failure(name or "(file)", suite, message))
    if not tests:
        tests.append(initial_failure("(initial test run)", "mutmut", "failed to collect stats: the tests failed "
                                     "before any mutant ran; see stream.log"))
    return tests


def since_module_git_show(profile, base, path):
    """The text of `path` (relative to the source's directory, as `--since` names files) at commit `base` of the
    profile's one source. `./` makes git read the path from that directory, which may be below the top of its tree
    (`<rev>:<path>` alone is read from the top)."""
    from ..since import _git
    return _git(profile.sources[0]["repo"], "show", "%s:./%s" % (base, path)).decode("utf-8")


def file_patterns(module):
    """The names of the functions and methods of one module, not of its submodules: mutmut matches with fnmatch, whose
    `*` crosses dots, so `<module>.*` would also take `<module>.<sub>.x_f` (and for a package's `__init__` the whole
    package)."""
    return ["%s.x_*" % module, "%s.xǁ*" % module]


def mutant_module(path):
    """The module part of mutmut 3.8 mutant names for a workdir-relative .py path (`get_mutant_name`)."""
    module = path[:-len(".py")].replace("/", ".")
    if module.startswith("src."):
        module = module[len("src."):]
    if module.endswith(".__init__"):
        module = module[:-len(".__init__")]
    return module


def function_spans(source):
    """{mangled name: (first line, last line)} of what mutmut mutates: top-level functions (`x_f`) and the methods of
    top-level classes (`xǁCǁm`), each from its first decorator to its last line."""
    spans = {}

    def span(node):
        return min([node.lineno] + [d.lineno for d in node.decorator_list]), node.end_lineno

    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans["x_" + node.name] = span(node)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    spans["xǁ%sǁ%s" % (node.name, item.name)] = span(item)
    return spans


ISOLATIONS = ("fork", "forkserver", "spawn")  # mutmut's ProcessIsolation values (3.8.1 has the first two)


def run_isolation(report_dir):
    """The process isolation the run's mutmut used, as the runner recorded it from mutmut's own config after the
    preparation (ISOLATION_FILE), or None when it is not known (no such file: a wrapper, an interpreter not found,
    a config mutmut could not read; or a value that is none of mutmut's)."""
    if report_dir is None:
        return None
    try:
        value = (Path(report_dir) / ISOLATION_FILE).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    return value if value in ISOLATIONS else None


class _NotKnown(Exception):
    """What mutmut would read from its config cannot be told (it would fail on it, or reads it from outside workdir)."""


def _config_setting(local):
    """mutmut's config reader (`_config_reader` of mutmut 3.8.1 to 3.10.0) over the snapshot's workdir files `local`
    ({workdir-relative path: local path}): `[tool.mutmut]` of pyproject.toml when it has that table, else `[mutmut]`
    of setup.cfg, its lists split at line breaks. Returns setting(key) → the value, or None when not set. _NotKnown
    when mutmut would fail on a file."""
    import configparser
    import tomllib
    if "pyproject.toml" in local:
        try:
            data = tomllib.loads(Path(local["pyproject.toml"]).read_text(encoding="utf-8"))
            table = data["tool"]["mutmut"]
        except KeyError:
            table = None
        except (OSError, ValueError, TypeError) as exc:
            raise _NotKnown("pyproject.toml: %s" % exc) from None
        if table is not None:
            if not isinstance(table, dict):
                raise _NotKnown("pyproject.toml: [tool.mutmut] is not a table")
            return table.get
    parser = configparser.ConfigParser()
    try:
        if "setup.cfg" in local:
            parser.read_string(Path(local["setup.cfg"]).read_text(encoding="utf-8"))

        def setting(key):
            if not parser.has_option("mutmut", key):
                return None
            value = parser.get("mutmut", key)
            return [x for x in value.split("\n") if x] if "\n" in value else [value]
        for key in ("source_paths", "paths_to_mutate", "only_mutate", "do_not_mutate"):
            setting(key)  # an interpolation mutmut would fail on fails here
    except (OSError, ValueError, configparser.Error) as exc:
        raise _NotKnown("setup.cfg: %s" % exc) from None
    return setting


def _paths_setting(setting, key):
    value = setting(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _NotKnown("%s is not a list of paths" % key)
    return value


def _guessed_source_paths(local, workdir):
    """mutmut's `_guess_source_paths`, in the run directory `/work/repo/<workdir>` (script.REPO): `lib`, `src`, then the
    directory's own name and its variants, then `<name>.py`."""
    from ..script import REPO
    name = posixpath.basename(posixpath.normpath(REPO + "/" + workdir))

    def is_dir(path):
        return any(other.startswith(path + "/") for other in local)

    for candidate in ("lib", "src", name, name.replace("-", "_"), name.replace(" ", "_"), name.replace("-", ""),
                      name.replace(" ", "")):
        if is_dir(candidate):
            return [candidate]
    if name + ".py" in local:
        return [name + ".py"]
    raise _NotKnown("mutmut finds no source path to mutate")


def mutated_files(local, workdir):
    """The workdir-relative .py files of `local` ({workdir-relative path: local path}) that mutmut 3.8.1 to 3.10.0
    mutates, as its `walk_mutatable_files` takes them (the runner's mutmut_sources.py asks mutmut itself, after the
    run's preparation): each of its source paths walked, a file kept when no `only_mutate` glob is set or one takes its
    path, and no `do_not_mutate` glob does (fnmatch, case-sensitive as on the VM). None when that cannot be told from
    the snapshot."""
    try:
        setting = _config_setting(local)
        paths = (_paths_setting(setting, "source_paths") or _paths_setting(setting, "paths_to_mutate")
                 or _guessed_source_paths(local, workdir))
        only = _paths_setting(setting, "only_mutate")
        never = _paths_setting(setting, "do_not_mutate")
    except _NotKnown:
        return None
    found = set()
    for path in paths:
        clean = str(PurePosixPath(path))
        if clean.startswith("/") or ".." in clean.split("/"):
            return None  # files outside workdir: not in what the client can read
        if clean == ".":
            found.update(local)
        elif clean in local:
            found.add(clean)
        else:
            found.update(name for name in local if name.startswith(clean + "/"))
    return {name for name in found if name.endswith(".py")
            and (not only or any(fnmatch.fnmatchcase(name, p) for p in only))
            and not any(fnmatch.fnmatchcase(name, p) for p in never)}


def function_lines(local):
    """({`module.key`: source lines}, {module}) of what mutmut mutates in the workdir's .py files ({workdir-relative
    path: local path}), named as its mutants are; a file that cannot be read or parsed adds no line, its module is in
    the second set."""
    found, unread = {}, set()
    for path, source in sorted(local.items()):
        if not path.endswith(".py"):
            continue
        module = mutant_module(path)
        try:
            spans = function_spans(Path(source).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            unread.add(module)
            continue
        for key, (first, last) in spans.items():
            found["%s.%s" % (module, key)] = last - first + 1
    return found, unread


MUTANT_NUMBERS = 10000  # the mutant numbers a pattern's suffix is tried with: more than any one function has


@functools.lru_cache(maxsize=256)
def _suffix_takes(suffix):
    """Whether the pattern's part after `__mutmut_` matches some mutant number."""
    return any(fnmatch.fnmatch(str(number), suffix) for number in range(1, MUTANT_NUMBERS))


def countable(pattern):
    """Whether pattern_takes can tell the functions a name pattern takes: one with `__mutmut_`, or one ending in `*`
    (`pkg.mod.*`, `pkg.mod.x_*`, `pkg.*.x_f*`) whose match cannot depend on the mutant's number: no `?` or `[` and,
    after its first `*`, no digit (`pkg.mod.x_*2*` takes `x_large__mutmut_2` but not `x_large__mutmut_1`). Another
    (`pkg.mod.f*[0-9]`) has no weight known."""
    if "__mutmut_" in pattern:
        return True
    if not pattern.endswith("*") or "?" in pattern or "[" in pattern:
        return False
    return not any(c.isdigit() for c in pattern.partition("*")[2])


def _numbered(pattern):
    """Whether the pattern takes only some of its functions' mutant numbers: its part after `__mutmut_` is not `*`."""
    return "__mutmut_" in pattern and pattern.rsplit("__mutmut_", 1)[1].strip("*") != ""


def pattern_takes(pattern, function):
    """Whether the (countable) name pattern takes mutants of `function` (`module.key`): as mutmut filters, by fnmatch
    or equality of a mutant's name `<function>__mutmut_<n>`, for some n. A function's name has no `__mutmut_`, so a
    pattern that has it takes `function` when its part before the last one matches the function and its part after
    matches a number; one ending in `*` takes it when it takes its first mutant."""
    if "__mutmut_" in pattern:
        head, suffix = pattern.rsplit("__mutmut_", 1)
        return fnmatch.fnmatch(function, head) and _suffix_takes(suffix)
    return _selected(function + "__mutmut_1", [pattern])


def pattern_may_reach(pattern, module):
    """Whether the pattern may take a mutant of `module`: its literal start (up to the first wildcard) and the module's
    `module.` prefix agree, one starting with the other. Never False for a pattern that takes one."""
    literal = re.split(r"[*?\[]", pattern, maxsplit=1)[0]
    return literal.startswith(module + ".") or (module + ".").startswith(literal)


def _hunk(found):
    """The helper's hunk when it has its form (module text of mutmut_locate.py), else None."""
    if not isinstance(found, dict):
        return None
    first, lines, changed, new = (found.get(k) for k in ("first", "lines", "changed", "new"))
    if not (isinstance(first, int) and not isinstance(first, bool) and first >= 1):
        return None
    if not (isinstance(lines, list) and lines and all(isinstance(x, str) for x in lines)):
        return None
    if not (isinstance(changed, list) and len(changed) == len(lines) and all(isinstance(x, bool) for x in changed)
            and changed[0] and changed[-1]):
        return None
    if not (isinstance(new, list) and all(isinstance(x, str) for x in new)):
        return None
    return found


def _names_its_function(name, area):
    """Whether the function area `area` is the definition the mutant name means: `<module>.x_<f>__mutmut_<n>` the
    function `f` in no class, `<module>.xǁ<C>ǁ<m>__mutmut_<n>` the method `m` whose innermost compound statement is the
    class `C`."""
    if area.kind != place.FUNCTION:
        return False
    function = name.rpartition(".")[2].split("__mutmut_")[0]
    if function.startswith("xǁ"):
        parts = function.split("ǁ")
        if len(parts) != 3:
            return False
        _, class_name, method = parts
        innermost = area.path[0] if area.path else None
        return (area.name == method and innermost is not None and innermost["kind"] == "class"
                and innermost["header"][:1] == [class_name])
    if not function.startswith("x_"):
        return False
    return area.name == function[2:] and all(step["kind"] != "class" for step in area.path)
