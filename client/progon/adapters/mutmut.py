"""Python mutation adapter: mutmut 3.

`mutmut run --max-children <workers> [names...]`, configured by the project
(`setup.cfg` / `pyproject.toml`, section mutmut). Targets are mutant name
patterns such as `pkg.module.x_function*`; mutmut has no diff mode, so
`--since` is refused.

mutmut 3 writes no machine-readable list of results with locations. After the
run the runner collects `mutmut results --all true` (`name: status` lines),
and `mutmut show <name>` for every survivor, in parallel; a small helper (mutmut_locate.py,
run with the image's python) turns each diff into the file line, using the
function's definition line, because the diff hunk counts from the function.

No incremental state is kept: mutmut 3.8.1 keeps a cached verdict when a test
changes, so reused state would hide a strengthened test (docs/profiles.md,
"Incremental state").

`mutmut results --all true` also lists mutants a narrowed run did not select,
as `not checked`; those are left out, so `--split` parts do not report each
other's mutants as not measured.
"""

import fnmatch
import json
import re
from pathlib import Path

from .. import model
from .. import targets as targets_module
from .base import FENCE_FINALIZE, quote, resource_text, wrapper_option
from .mutation import MutationAdapter, initial_failure, read_stream, string_option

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
    extra_options = {"python": (string_option, "python3"), "wrapper": (wrapper_option, [])}

    def fence_wrapper(self, profile):
        return bool(profile.options["wrapper"])

    def finalize_fragment(self, profile):
        return list(FENCE_FINALIZE) if profile.options["wrapper"] else []

    def check_targets(self, selection, profile, files, hidden):
        targets, notes = targets_module.check_mutant_names(selection["targets"], profile, files)
        return dict(selection, targets=targets), notes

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
            'mkdir -p "%s/show"' % report,
            'export PATH="$HOME/.local/bin:$PATH"',
            # mutmut redraws its counter with carriage returns; one line per redraw for the filter.
            "{ %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | tr '\\r' '\\n' | progon_progress > \"%s/%s\""
            % (quote(argv), ctx.exit_file, report, STREAM),
            "mutmut results --all true > \"%s/%s\" 2>/dev/null" % (report, RESULTS),
            # Locations come from `mutmut show`, one process per survivor: run them in parallel and say so.
            "awk -F': ' '$NF == \"survived\" { sub(/^ +/, \"\", $1); print $1 }' \"%s/%s\" > \"$W/survivors.txt\""
            % (report, RESULTS),
            "printf 'test: locating %%s survivors\\n' \"$(wc -l < \"$W/survivors.txt\" | tr -d ' ')\" > \"$P/phase.txt\"",
            "xargs -P %d -I {} sh -c 'mutmut show \"$1\" > \"$2/show/$1.diff\" 2>/dev/null' _ {} \"%s\""
            " < \"$W/survivors.txt\"" % (workers(profile), report),
            "cat > \"$W/mutmut_locate.py\" <<'PROGON_PY_EOF'",
            helper.rstrip("\n"),
            "PROGON_PY_EOF",
            "%s \"$W/mutmut_locate.py\" \"%s/show\" > \"%s/%s\" 2>> \"%s/locate-errors.txt\""
            % (quote([profile.options["python"]]), report, report, LOCATED, report),
        ])

    def progress_awk(self):
        return resource_text("mutmut_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        results = report_dir / RESULTS
        tests = initial_failures(read_stream(report_dir / STREAM))
        if not results.is_file():
            return tests, [], None
        located = {}
        path = report_dir / LOCATED
        if path.is_file() and path.stat().st_size:
            located = json.loads(path.read_text())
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
            mutants.append(model.new_mutant(name, info.get("file") or name.split(".x_")[0].replace(".", "/") + ".py",
                                            "mutmut", mapped or "Pending", info.get("line") or 0,
                                            replacement=info.get("replacement"),
                                            status_reason=None if mapped else "mutmut status %r" % status,
                                            source_line=info.get("source")))
        return tests, [], {"tool": "mutmut", "mutants": mutants}


PYTEST_FAILED_RE = re.compile(r"^(?:FAILED|ERROR) (\S+?)(?:::(\S+))?(?: - (.*))?$")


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
