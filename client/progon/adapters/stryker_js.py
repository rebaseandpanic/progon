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
which runs every mutant and rewrites the file. Any other run gets `--incrementalFile` of a new file in the
scratch directory, so a project config with `incremental: true` reuses nothing either.

`--split` divides the `--mutate` patterns the caller names, or the
`file:first-last` entries of `--since`, weighted by their line count. The
config's own `mutate` set is not listed (a config can be JavaScript), so a
split without targets or `--since` is refused. Exclusion patterns (`!...`)
go to every part.
"""

import fnmatch
from pathlib import Path

from .. import targets as targets_module
from ..errors import NothingToMutate, UsageError
from .base import quote, resource_text
from .mutation import (MutationAdapter, initial_failure, prune_json, prune_mte_report, read_report_or_none, read_stream,
                       string_option)

REPORT = "mutation.json"
STREAM = "stream.log"
INCREMENTAL = "stryker-incremental.json"
INCREMENTAL_OPTIONS = ("--incremental", "--incrementalFile")
ISOLATED_INCREMENTAL = "stryker-incremental-unused.json"  # under the scratch directory, outside the snapshot
# StrykerJS also mutates the scripts inside HTML, Vue and Svelte files (its instrumenter parses them).
SOURCE_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".html", ".htm", ".vue", ".svelte")
TEST_PATTERNS = ("*.test.*", "*.spec.*", "*/__tests__/*", "*/test/*", "*.d.ts")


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


class StrykerJsAdapter(MutationAdapter):
    name = "stryker-js"
    default_install = "npm ci --no-audit --no-fund"
    extra_options = {"command": (_command_option, ["npx", "--no-install", "stryker", "run"]),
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
                                                         SOURCE_EXTENSIONS, self.name)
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

    def split_units(self, selection, profile, explicit, since, files):
        if selection.get("since"):
            return [(entry, _range_lines(entry)) for entry in selection["targets"]]
        return super().split_units(selection, profile, explicit, since, files)

    def shared_target(self, target):
        return target.startswith("!")

    def environment(self, profile, ctx):
        return {"npm_config_cache": ctx.scratch_dir + "/npm", "CI": "true", "NO_COLOR": "1", "FORCE_COLOR": "0"}

    def state_files(self, profile):
        return [INCREMENTAL]

    def prune_state(self, name, path):
        return prune_json(path, prune_mte_report) if name == INCREMENTAL else 0

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        argv = list(profile.options["command"])
        if profile.options["config"]:
            argv.append(profile.options["config"])
        argv += ["--concurrency", workers(profile), "--reporters", "json,progress-append-only"]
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
        lines = ['mkdir -p "%s"' % ctx.report_dir]
        if isolated:
            lines.append("rm -f %s" % quote([isolated]))
        return "\n".join(lines + [
            "{ %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (quote(argv), ctx.exit_file, ctx.report_dir, STREAM),
            "if [ -f %s ]; then cp %s \"%s/%s\"; fi" % (quote([profile.options["report"]]),
                                                         quote([profile.options["report"]]), ctx.report_dir, REPORT),
        ])

    def progress_awk(self):
        return resource_text("stryker_js_progress.awk")

    def collect(self, report_dir, options, selection):
        mutants = read_report_or_none(Path(report_dir) / REPORT)
        tests = initial_failures(read_stream(Path(report_dir) / STREAM))
        return tests, [], None if mutants is None else {"tool": "stryker-js", "mutants": mutants}


INITIAL_HEADER = "One or more tests failed in the initial test run:"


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
