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
(mutmut 3.9 keeps the span of source each mutant changes) or, without it
(mutmut 3.8), from the diff `mutmut show` prints, matched at its offset in
the definition the mutant's name means. A mutant without a line, or whose file
only its name tells, is named in a note.

No incremental state is kept: mutmut 3.8.1 keeps a cached verdict when a test
changes, so reused state would hide a strengthened test (docs/profiles.md,
"Incremental state").

`mutmut results --all true` also lists mutants a narrowed run did not select,
as `not checked`; those are left out, so `--split` parts do not report each
other's mutants as not measured.
"""

import ast
import fnmatch
import json
import re
from pathlib import Path

from .. import model
from .. import targets as targets_module
from ..errors import NothingToMutate, ProgonError, UsageError
from .base import FENCE_FINALIZE, quote, resource_text, wrapper_option
from .mutation import MutationAdapter, initial_failure, read_stream, string_option, tool_pipeline

GRANULARITIES = ("function", "file")
NOTHING_MATCHES = "Filtered for specific mutants, but nothing matches"


def _granularity_option(value, fail, key):
    if value not in GRANULARITIES:
        fail(key, "must be one of %s" % ", ".join('"%s"' % g for g in GRANULARITIES))
    return value

STREAM = "stream.log"
RESULTS = "results.txt"
LOCATED = "located.json"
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


def _selected(name, targets):
    """Whether `mutmut run <targets>` picks the mutant `name`: as mutmut 3.8 filters, by equality or fnmatch."""
    return name in targets or any(fnmatch.fnmatch(name, pattern) for pattern in targets)


class MutmutAdapter(MutationAdapter):
    name = "mutmut"
    default_install = "python3 -m pip install --user --quiet --disable-pip-version-check mutmut==3.8.1"
    extra_options = {"python": (string_option, "python3"), "wrapper": (wrapper_option, []),
                     "since_granularity": (_granularity_option, "function")}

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

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("since"):
            return [(pattern, 1) for pattern in selection["targets"]]  # each changed function (or file) is a unit
        return super().split_units(selection, profile, explicit, since, files)

    def describe_selection(self, selection):
        if selection.get("since"):
            return "--since %s: %d %s pattern(s)" % (selection["since"]["ref"], len(selection["targets"]),
                                                     selection["since"].get("granularity", "function"))
        return super().describe_selection(selection)

    def environment(self, profile, ctx):
        return {"PYTHONDONTWRITEBYTECODE": "1"}

    def preparation(self, profile, ctx):
        commands = super().preparation(profile, ctx)
        return ['export PATH="$HOME/.local/bin:$PATH"; ' + c for c in commands]

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        report = ctx.report_dir
        argv = ["mutmut", "run", "--max-children", workers(profile)] + profile.options["args"] + selection["targets"]
        if profile.options["wrapper"]:
            argv = list(profile.options["wrapper"]) + ["--"] + argv  # the wrapper launches the unchanged tool
        helper = resource_text("mutmut_locate.py")
        return "\n".join([
            'mkdir -p "%s"' % report,
            'export PATH="$HOME/.local/bin:$PATH"',
            # mutmut redraws its counter with carriage returns; one line per redraw for the filter.
            tool_pipeline(argv, ctx, report + "/" + STREAM, filters=["tr '\\r' '\\n'"]),
        ] + ([
            # --since patterns that match no mutant: mutmut's assertion, exit 1, is "no mutant measured", not a broken
            # command. Any other exit (a wrapper's 70/71, another failure) stays.
            "if [ \"$(cat \"%s\")\" = 1 ] && grep -q %s \"%s/%s\"; then printf '0\\n' > \"%s\"; fi"
            % (ctx.exit_file, quote(["^AssertionError: " + NOTHING_MATCHES]), report, STREAM, ctx.exit_file),
        ] if selection.get("since") else []) + [
            "mutmut results --all true > \"%s/%s\" 2>/dev/null" % (report, RESULTS),
            # The place of every measured mutant, from mutmut's own diffs, in one process.
            "printf 'test: locating the mutants\\n' > \"$P/phase.txt\"",
            "cat > \"$W/mutmut_locate.py\" <<'PROGON_PY_EOF'",
            helper.rstrip("\n"),
            "PROGON_PY_EOF",
            "%s \"$W/mutmut_locate.py\" \"%s/%s\" > \"%s/%s\" 2>> \"%s/locate-errors.txt\""
            % (quote([profile.options["python"]]), report, RESULTS, report, LOCATED, report),
        ])

    def progress_awk(self):
        return resource_text("mutmut_progress.awk")

    def memory_advice(self, profile):
        return ("mutmut forks every mutant from its grown process: set process_isolation = \"forkserver\" and "
                "forkserver_warmup = \"none\" in the project's mutmut config (docs/profiles.md, \"mutmut, memory\"), "
                "or give the runner more memory_mib, or --split")

    def collect(self, report_dir, options, selection, export=None):
        report_dir = Path(report_dir)
        results = report_dir / RESULTS
        tests = initial_failures(read_stream(report_dir / STREAM))
        if not results.is_file():
            return tests, [], None
        located = {}
        path = report_dir / LOCATED
        if path.is_file() and path.stat().st_size:
            try:
                located = json.loads(path.read_text())
            except ValueError:
                located = {}  # the helper stopped half way; every mutant is then without a place, and says so
        targets = (selection or {}).get("targets") or []
        mutants = []
        for line in results.read_text(errors="replace").splitlines():
            name, sep, status = line.strip().rpartition(": ")
            if not sep or not name:
                continue
            if status == "not checked" and targets and not _selected(name, targets):
                continue  # outside the run's names: not selected, rather than not measured
            mapped = STATUSES.get(status)
            info = located.get(name) or {}
            mutants.append(model.new_mutant(name, info.get("file") or module_file(name),
                                            "mutmut", mapped or "Pending", info.get("line") or 0,
                                            replacement=info.get("replacement"),
                                            status_reason=None if mapped else "mutmut status %r" % status,
                                            source_line=info.get("source")))
        result = {"tool": "mutmut", "mutants": mutants}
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
        return tests, [], result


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
    """The text of `path` (repository-relative) at commit `base` of the profile's one source."""
    from ..since import _git
    return _git(profile.sources[0]["repo"], "show", "%s:%s" % (base, path)).decode("utf-8")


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
