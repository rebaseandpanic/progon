""".NET mutation adapter: Stryker.NET.

Runs in `workdir` (the test project directory, or a directory with a
stryker-config.json): `<command> --concurrency <workers> --reporter json
--reporter progress --log-to-file --output <report>/stryker`. The tool is
expected as a pinned local dotnet tool (`dotnet tool restore`, the default
install) or at the path `command` names.

Stryker.NET prints no progress to a non-terminal while it runs. Its log file
(always at trace level with `--log-to-file`) records how many mutants will be
tested and each finished test run with the mutant ids it covered, so a small
monitor in the runner turns that file into the progress counter. Survivors
are not known before the report, so live progress shows done/total only.
A diff run without targets (the default, or `--since REF`) names each changed source file of the product with the
`{a..b}` spans of its changed lines (`apply_since`); with named targets `--since REF` maps to `--since:<base>` on a
throwaway git repository.

`--mutate` patterns are handed over as absolute container paths (`/work/repo/src/Auth/X.cs`). Stryker.NET
matches a pattern against a source file's full path and against its path relative to the directory of the
project it mutates (`CsharpProjectComponentsBuilder`: `RelativePath = GetRelativePath(<project dir>, file)`;
`FilePatternMutantFilter` checks both), and that project is resolved by Stryker.NET (the test project's
references, `project`, a solution), not by progon. A path relative to the repository or to the workdir
matches neither unless the project happens to sit in that very directory; the full path matches in every
layout, for every project of a solution.

A `{a..b}` span in a pattern is Stryker.NET's own: character offsets into the file as Roslyn reads it
(`FilePattern`: `TextSpan.FromBounds`), and a mutant is kept only when its node lies entirely inside a span.
A target `file.cs:first-last` names lines instead; progon turns it into the `{a..b}` of those lines
(`character_span`) before anything is sent.

`--full --baseline` keeps Stryker.NET's baseline report between runs (`--with-baseline`, see `baseline_lines` and
`prune_baseline_report`): the run's git repository makes every file differ from the base, so every mutant gets the
kept status of a mutant with the same source text and mutator, or is tested.

`--split` divides the `--mutate` globs the caller names, or in a diff run the
changed source files with their spans; exclusions (`!...`) go to every part. The files Stryker.NET
mutates by default follow from the project analysis, so a split without targets
or `--since` is refused.
"""

import json
import posixpath
import re
from pathlib import Path

from .. import since as since_module
from .. import targets as targets_module
from ..errors import NothingToMutate, UsageError
from .base import quote, resource_text
from .mutation import MutationAdapter, initial_failure, prune_json, prune_mte_report, read_report_or_none, read_stream

REPORT = "stryker/reports/mutation-report.json"
# The baseline of a full run with --baseline (Stryker.NET's --with-baseline, disk provider): the state file progon
# keeps, and where Stryker.NET 5 loads and saves it, `<--output>/baseline/<current branch>/stryker-report.json`.
BASELINE_STATE = "stryker-net-baseline.json"
BASELINE_BRANCH = "progon"
BASELINE_ROOT = "progon-baseline-root"  # the tag of an empty root commit: every file differs from it
STREAM = "stream.log"
SOURCE_EXTENSIONS = (".cs", ".fs")
BUILD_DIRS = {"obj", "bin"}


def _command_option(value, fail, key):
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        fail(key, "must be a non-empty list, e.g. [\"dotnet\", \"stryker\"]")
    return list(value)


def _since_option(value, fail, key):
    if value not in ("keep", "off"):
        fail(key, "must be \"keep\" or \"off\"")
    return value


NO_SINCE_CONFIG = "stryker-no-since.json"


def without_since(text, source, since=False, baseline=True):
    """A Stryker.NET config (JSON, comments allowed as Stryker.NET reads them) with `since` turned off unless
    `since`, and without its `baseline` unless `baseline`; the rest is left as it is."""
    try:
        document = read_json_config(text)
    except ValueError as exc:
        raise UsageError("%s: progon has to turn the config's since or baseline off for this run, and cannot read it "
                         "as JSON: %s" % (source, exc)) from None
    section = config_section(document)
    if section is None:
        raise UsageError("%s: not a Stryker.NET config object" % source)
    if not since:
        current = section.get("since")
        if isinstance(current, dict):
            current["enabled"] = False
        else:
            section["since"] = {"enabled": False}
    if not baseline:
        section.pop("baseline", None)  # a --baseline run gets --with-baseline from progon, with the disk provider
    return json.dumps(document, indent=2).encode()


def config_section(document):
    """The settings of a Stryker.NET config: its `stryker-config` object, or the document itself."""
    section = document.get("stryker-config", document) if isinstance(document, dict) else None
    return section if isinstance(section, dict) else None


def read_json_config(text):
    """A JSON config as Stryker.NET reads it (System.Text.Json with comments skipped): `//` and `/* */` comments
    outside strings are left out before parsing. ValueError when it is not JSON then."""
    out, index, length = [], 0, len(text)
    while index < length:
        char = text[index]
        if char == '"':
            end = index + 1
            while end < length and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            out.append(text[index:end + 1])
            index = end + 1
        elif text.startswith("//", index):
            newline = text.find("\n", index)
            index = length if newline < 0 else newline
        elif text.startswith("/*", index):
            close = text.find("*/", index + 2)
            if close < 0:
                raise ValueError("an unclosed /* comment")
            index = close + 2
        else:
            out.append(char)
            index += 1
    return json.loads("".join(out))


CONFIG_NAMES = ("stryker-config.json", "stryker-config.yml", "stryker-config.yaml")  # Stryker.NET's own order


def config_file_argument(args):
    """(the `--config-file`/`-f` value in `args` or None, `args` without it)."""
    rest, value, index = [], None, 0
    while index < len(args):
        argument = args[index]
        name, equals, inline = argument.partition("=")
        if name in ("--config-file", "-f") and (equals or index + 1 < len(args)):
            value = inline if equals else args[index + 1]
            index += 1 if equals else 2
            continue
        rest.append(argument)
        index += 1
    return value, rest


def project_config(profile, files):
    """(repository-relative name, local path) of the config Stryker.NET reads in `workdir`: `--config-file` of the
    profile's args, else the first of CONFIG_NAMES there; (None, None) without one. `files`: the snapshot's files."""
    prefix = targets_module.workdir_prefix(profile)
    given, _ = config_file_argument(profile.options.get("args") or [])
    names = [posixpath.normpath(prefix + given)] if given else [prefix + name for name in CONFIG_NAMES]
    for name in names:
        if name in files:
            return name, files[name]
    return None, None


def read_project_config(name, path):
    """The settings of the project config `name` (local `path`); ValueError for YAML (progon has no YAML reader) or
    a file that is not JSON."""
    if not name.endswith(".json"):
        raise ValueError("a YAML config, which progon cannot read")
    section = config_section(read_json_config(Path(path).read_text(encoding="utf-8")))
    if section is None:
        raise ValueError("not a Stryker.NET config object")
    return section


class StrykerNetAdapter(MutationAdapter):
    name = "stryker-net"
    default_install = "dotnet tool restore"
    default_worker_memory_mib = 1024
    extra_options = {"command": (_command_option, ["dotnet", "stryker"]),
                     "config_since": (_since_option, "keep")}

    def snapshot_extras(self, profile, selection, src):
        """The project's Stryker.NET config as progon's run needs it, and copies of the files a diff run names by
        character spans.

        The config (the one Stryker.NET reads: `--config-file` of the args, else stryker-config.json/.yml/.yaml in
        workdir) gets its own `baseline` left out unless the run is `--full --baseline` (progon passes
        `--with-baseline` itself), and its own `since` turned off in a run whose mutants progon decides (a diff run
        without named targets, a `--full` run) or with `config_since = "off"`: Stryker.NET's own since would narrow
        or widen the run behind progon's back. A YAML config, or one that is not JSON, is refused in such a run;
        with named targets it is left as it is. The rest of the config (unit filter, exclusions) stays the project's.

        The spans are counted on the files as they were uploaded; the test fragment checks that `prepare` left them
        so (`span_files`), since a rewritten file would put the spans on other code.
        """
        extras = {}
        spans = (selection.get("since") or {}).get("span_files") or []
        for index, path in enumerate(spans):
            extras["stryker-span-%d" % index] = (Path(src) / path).read_bytes()
        files = {name: Path(src) / name for name in _snapshot_names(src)}
        name, path = project_config(profile, files)
        if name is None:
            return extras
        managed = selection.get("mode") in ("diff", "full")
        keep_since = not managed and (profile.options["config_since"] != "off" or bool(selection.get("since")))
        text = Path(path).read_text(encoding="utf-8")
        try:
            section = read_project_config(name, path)
        except ValueError as exc:
            if managed or not keep_since:
                raise UsageError("%s: progon turns the config's own since and baseline off for this run and cannot "
                                 "read it (%s); give it as stryker-config.json, or name targets"
                                 % (name, exc)) from None
            return extras  # named targets: Stryker.NET reads the config as it is
        if keep_since and "baseline" not in section:
            return extras  # nothing to change
        extras[NO_SINCE_CONFIG] = without_since(text, name, since=keep_since, baseline=False)
        selection["config_file"] = "/work/repo/.progon-run/" + NO_SINCE_CONFIG  # for test_fragment
        return extras

    def check_targets(self, selection, profile, files, hidden):
        """Targets come back relative to the repository; `test_fragment` makes them absolute.

        `file.cs:first-last` becomes `file.cs{a..b}`; the targets written with `{a..b}` are kept in
        `character_spans`, for the note of a run whose mutate filter removed every mutant.
        """
        written = selection["targets"]
        targets, notes = targets_module.check_file_globs(written, profile, files, hidden, SOURCE_EXTENSIONS,
                                                         self.name, anchor="repository", line_span=character_span)
        result = dict(selection, targets=targets)
        characters = [checked for checked, given in zip(targets, written) if CHARACTER_SPAN_RE.search(given)]
        if characters:
            result["character_spans"] = characters
        return result, notes

    def changed_sources(self, since, profile):
        """{repository-relative file: changed line ranges} of the changed source files of the product: not under
        obj/ or bin/, and not in a test project (`test_project_dirs`).

        The whole change set (already narrowed to `since_paths`), not only the workdir: Stryker.NET runs in the
        test project, and the project it mutates is next to it. A file whose lines were only removed has no range.
        """
        tests = test_project_dirs(profile, _local_files(profile))
        found = {}
        for path, ranges in since["changes"].items():
            if (path.endswith(SOURCE_EXTENSIONS) and not set(path.split("/")) & BUILD_DIRS
                    and not any(path.startswith(directory) for directory in tests) and ranges):
                found[path] = ranges
        return found

    def apply_since(self, selection, since, profile):
        """A diff run without named targets (the default, or `--since REF`): each changed source file of the product
        with `{a..b}` spans of its changed lines, so Stryker.NET's mutate filter keeps only the mutants that lie
        inside them, whatever else changed (a test project's `.csproj` widens nothing). The profile's
        `selection.default` and the `mutate` of the project config limit it: only files they take, only the spans
        a ranged target allows, and their exclusions go to Stryker.NET with the spans (a command-line `--mutate`
        replaces the config's list). Named targets with `--since REF`: Stryker.NET's own `--since:` (files)."""
        sources = self.changed_sources(since, profile)
        if not sources:
            raise NothingToMutate("%s: no changed or added %s source lines of the product since %s (obj/, bin/ and "
                                  "the test projects left out)" % (self.name, "/".join(SOURCE_EXTENSIONS),
                                                                    since["ref"]))
        if selection.get("mode") == "targets":
            includes = [CHARACTER_SPAN_RE.sub("", t) for t in selection["targets"] if not t.startswith("!")]
            if includes and not any(glob_matches(pattern, path) for pattern in includes for path in sources):
                raise NothingToMutate("%s: none of the targets %s holds a changed source line since %s (changed: %s)"
                                      % (self.name, " ".join(includes), since["ref"], ", ".join(sorted(sources))))
            selection["since"] = {"ref": since["ref"], "base": since["base"], "needs_patch": True}
            return selection
        local = _local_files(profile)
        name, path = project_config(profile, local)
        config_mutate = []
        if name is not None:
            try:
                config_mutate = [p for p in read_project_config(name, path).get("mutate") or [] if isinstance(p, str)]
            except ValueError as exc:
                raise UsageError("%s: a diff run takes the config's mutate patterns into its own and turns its since "
                                 "off, and progon cannot read it (%s); give it as stryker-config.json, or name targets"
                                 % (name, exc)) from None
        scopes = [("selection.default", list(selection["targets"])), ("mutate of " + (name or ""), config_mutate)]
        projects = _project_dirs(local)
        targets, weights = [], {}
        for path, ranges in sorted(sources.items()):
            try:
                changed = [_span_numbers(character_span(local[path], first, last)) for first, last in ranges]
            except (KeyError, ValueError) as exc:
                raise UsageError("%s: the changed lines of %s cannot be told to Stryker.NET as character spans (%s); "
                                 "name the file as a target, or run with --full" % (self.name, path, exc)) from None
            names = (path, "/work/repo/" + path, _relative_to_project(path, projects))
            allowed = changed
            for scope, patterns in scopes:
                allowed = _limit(allowed, patterns, names)
                if not allowed:
                    break
            if not allowed:
                continue
            target = path + "".join("{%d..%d}" % span for span in allowed)
            targets.append(target)
            weights[target] = sum(last - first + 1 for first, last in ranges)
        if not targets:
            raise NothingToMutate("%s: none of the changed source lines since %s is in what the profile's "
                                  "selection.default and the config's mutate take (changed: %s)"
                                  % (self.name, since["ref"], ", ".join(sorted(sources))))
        selection["targets"] = targets + [p for p in selection["targets"] if p.startswith("!")]
        selection["since"] = {"ref": since["ref"], "base": since["base"], "spans": weights,
                              "span_files": sorted(t.split("{", 1)[0] for t in targets),
                              "passthrough": [p for p in config_mutate if p.startswith("!")]}
        return selection

    def split_units(self, selection, profile, explicit, since, files):
        spans = (selection.get("since") or {}).get("spans")
        if spans:
            return [(target, spans[target]) for target in selection["targets"]]
        if explicit or since is None:
            return super().split_units(selection, profile, explicit, since, files)
        return [(path, sum(last - first + 1 for first, last in ranges))
                for path, ranges in sorted(self.changed_sources(since, profile).items())]

    def describe_selection(self, selection):
        since = selection.get("since") or {}
        if since.get("spans"):
            files = [t for t in selection["targets"] if not t.startswith("!")]
            count = sum(len(CHARACTER_SPAN_RE.search(t).group(0).split("}{")) for t in files)
            return "--since %s: %d range(s) in %d file(s)" % (since["ref"], count, len(files))
        return super().describe_selection(selection)

    def shared_target(self, target):
        return target.startswith("!")

    def environment(self, profile, ctx):
        return {"DOTNET_CLI_HOME": ctx.scratch_dir + "/dotnet", "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                "DOTNET_NOLOGO": "1", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1"}

    def state_files(self, profile):
        return [BASELINE_STATE]

    def prune_state(self, name, path):
        return prune_json(path, prune_baseline_report) if name == BASELINE_STATE else 0

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        output = ctx.report_dir + "/stryker"
        argv = list(profile.options["command"]) + ["--concurrency", workers(profile), "--reporter", "json",
                                                   "--reporter", "progress", "--log-to-file", "--output", output,
                                                   "--skip-version-check"]
        lines = ['mkdir -p "%s"' % output]
        saved = []
        if ctx.state_dir:
            lines += baseline_lines(ctx.repo_dir, output, ctx.state_dir + "/" + BASELINE_STATE,
                                    ctx.report_dir + "/" + STREAM, ctx.exit_file)
            # Stryker.NET 5.1.0 refuses a baseline without a project version ("Project version cannot be empty when
            # baseline is enabled"); the stored report is named after the current branch, which is the same name.
            argv += ["--with-baseline:%s" % BASELINE_ROOT, "--version", BASELINE_BRANCH]
            stored = "%s/baseline/%s/stryker-report.json" % (output, BASELINE_BRANCH)
            saved = ["if [ -f %s ]; then cp %s %s; fi" % (quote([stored]), quote([stored]),
                                                          quote([ctx.state_dir + "/" + BASELINE_STATE]))]
        elif (selection.get("since") or {}).get("needs_patch"):
            argv.append("--since:%s" % since_module.BASE_TAG)  # named targets with --since
        args = list(profile.options["args"])
        if selection.get("config_file"):
            argv += ["--config-file", selection["config_file"]]
            args = config_file_argument(args)[1]  # progon's copy of that config, not the original
        for target in selection["targets"]:
            argv += ["--mutate", absolute_pattern(target, ctx.repo_dir)]
        for pattern in (selection.get("since") or {}).get("passthrough") or []:
            argv += ["--mutate", pattern]  # the config's exclusions, which a command-line --mutate would drop
        argv += args
        spans = (selection.get("since") or {}).get("span_files") or []
        for index, path in enumerate(spans):
            # The spans were counted on the file as uploaded: a file `prepare` rewrote would get them on other code.
            lines.append("if ! cmp -s %s %s; then printf 'progon: prepare changed %%s, whose changed lines were given "
                         "to Stryker.NET as character spans of the file as uploaded; name it as a target or run with "
                         "--full\\n' %s >> %s; printf '1\\n' > %s; exit 0; fi"
                         % (quote(["%s/.progon-run/stryker-span-%d" % (ctx.repo_dir.rstrip("/"), index)]),
                            quote([ctx.repo_dir.rstrip("/") + "/" + path]), quote([path]),
                            quote([ctx.report_dir + "/" + STREAM]), quote([ctx.exit_file])))
        monitor = resource_text("stryker_net_progress.awk")
        lines += [
            "cat > \"$W/stryker-net-progress.awk\" <<'PROGON_AWK_EOF'",
            monitor.rstrip("\n"),
            "PROGON_AWK_EOF",
            "( while :; do",
            "    for log in \"%s\"/logs/log-*.txt; do" % output,
            "      if [ -f \"$log\" ]; then awk -f \"$W/stryker-net-progress.awk\" \"$log\" > \"$P/mutants.tsv.tmp\""
            " && mv \"$P/mutants.tsv.tmp\" \"$P/mutants.tsv\"; fi",
            "    done",
            "    sleep 5",
            "  done ) &",
            "progon_monitor=$!",
            "{ %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (quote(argv), ctx.exit_file, ctx.report_dir, STREAM),
            "kill \"$progon_monitor\" 2>/dev/null",
        ] + saved
        return "\n".join(lines)

    def collect(self, report_dir, options, selection):
        mutants = read_report_or_none(Path(report_dir) / REPORT)
        logs = sorted((Path(report_dir) / "stryker" / "logs").glob("log-*.txt"))
        # The trace log has the initial run's output; the console says when Stryker.NET stopped over it.
        tests = initial_failures("\n".join(read_stream(path) for path in logs + [Path(report_dir) / STREAM]))
        if mutants is None:
            return tests, [], None
        result = {"tool": "stryker-net", "mutants": mutants}
        notes = list((selection.get("since") or {}).get("notes") or [])
        note = unmatched_note(mutants, selection.get("targets") or [], selection.get("character_spans") or [])
        if note:
            notes.append(note)
        if notes:
            result["notes"] = notes
        return tests, [], result


def prune_baseline_report(document):
    """The kept Stryker.NET baseline report, as its baseline filter can use it: only Killed and Timeout results, and
    the files keyed by their path relative to the report's `projectRoot`.

    Stryker.NET 5.1.0 writes the report's files under their full path (`JsonReport`: `FullPath`) and its baseline
    filter looks a file up by its path relative to the project under test (`BaselineMutantFilter`: `RelativePath`,
    `CsharpProjectComponentsBuilder`), which `projectRoot` is; so a report it saved never matches a file on the next
    run. A key outside `projectRoot` (another project of a solution) is left as it is: it matches nothing, and those
    mutants are tested again.
    """
    dropped = prune_mte_report(document)
    root = document.get("projectRoot")
    files = document.get("files")
    if isinstance(root, str) and root and isinstance(files, dict):
        prefix = root.rstrip("/") + "/"
        document["files"] = {key[len(prefix):] if key.startswith(prefix) else key: value
                             for key, value in files.items()}
    return dropped


def _local_files(profile):
    """{snapshot-relative path: local path} of the profile's sources; {} for a profile without them."""
    from ..snapshot import snapshot_files
    sources = getattr(profile, "sources", None)
    return snapshot_files(sources) if sources else {}


def _snapshot_names(src):
    """The snapshot-relative names of the files of the local snapshot `src`, without progon's tooling directory."""
    import os
    names = []
    for base, dirs, files in os.walk(src):
        relative = os.path.relpath(base, src)
        if relative == ".":
            dirs[:] = [d for d in dirs if d != ".progon-run"]
        names += [posixpath.normpath(posixpath.join(relative.replace(os.sep, "/"), f)) for f in files]
    return names


PROJECT_FILES = (".csproj", ".fsproj")


def _project_dirs(files):
    """The repository-relative directories (with a trailing `/`, "" for the root) that hold a project file."""
    return {posixpath.dirname(name) + "/" if "/" in name else "" for name in files if name.endswith(PROJECT_FILES)}


def _relative_to_project(path, projects):
    """`path` relative to the deepest directory of `projects` it lies in, as Stryker.NET's `RelativePath`."""
    owners = [d for d in projects if path.startswith(d)]
    return path[len(max(owners, key=len)):] if owners else path


def test_project_dirs(profile, files):
    """The repository-relative directories of the run's test projects: the config's `test-projects` and the args'
    `--test-project`/`-tp` (paths relative to workdir), else the workdir itself when a project file lies directly in
    it (Stryker.NET then runs in that test project). Empty when they cannot be told: every source file is the
    product's then."""
    prefix = targets_module.workdir_prefix(profile)
    declared = []
    name, path = project_config(profile, files)
    if name is not None:
        try:
            declared += [p for p in read_project_config(name, path).get("test-projects") or [] if isinstance(p, str)]
        except ValueError:
            pass
    args = profile.options.get("args") or []
    for index, argument in enumerate(args):
        option, equals, inline = argument.partition("=")
        if option in ("--test-project", "-tp"):
            value = inline if equals else (args[index + 1] if index + 1 < len(args) else "")
            if value:
                declared.append(value)
    if declared:
        found = set()
        for project in declared:
            clean = posixpath.normpath(prefix + project.replace("\\", "/"))
            directory = clean if not clean.endswith(PROJECT_FILES) else posixpath.dirname(clean)
            found.add("" if directory in ("", ".") else directory + "/")
        return found
    if prefix and any(name.startswith(prefix) and "/" not in name[len(prefix):] and name.endswith(PROJECT_FILES)
                      for name in files):
        return {prefix}
    return set()


def _glob_regex(pattern):
    """A regular expression for a Stryker.NET (DotNet.Globbing) file glob: `**` any directories, `*` and `?` within
    one name, `{a,b}` alternatives, `[...]` a character class."""
    out, index = [], 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif char == "*":
            out.append("[^/]*")
            index += 1
        elif char == "?":
            out.append("[^/]")
            index += 1
        elif char == "{":
            close = pattern.find("}", index)
            if close < 0:
                out.append(re.escape(char))
                index += 1
            else:
                out.append("(?:%s)" % "|".join(re.escape(a) for a in pattern[index + 1:close].split(",")))
                index = close + 1
        elif char == "[":
            close = pattern.find("]", index)
            if close < 0:
                out.append(re.escape(char))
                index += 1
            else:
                out.append(pattern[index:close + 1])
                index = close + 1
        else:
            out.append(re.escape(char))
            index += 1
    return re.compile("".join(out) + r"\Z")


def glob_matches(pattern, path):
    """Whether the file glob `pattern` (without spans) takes `path`."""
    return bool(_glob_regex(pattern.lstrip("!")).match(path))


def _span_numbers(text):
    first, last = text.strip("{}").split("..")
    return int(first), int(last)


def _limit(spans, patterns, names):
    """The parts of `spans` (character intervals of one file, known by `names`: repository-relative, full and
    project-relative) that the mutate `patterns` take: with includes, only a file one of them matches, cut to the
    spans of the matching includes when all of them have spans; none when an exclusion without spans matches. An
    exclusion with spans is left to Stryker.NET (it goes with the run's patterns)."""
    includes = [p for p in patterns if not p.startswith("!")]
    for pattern in (p for p in patterns if p.startswith("!") and not CHARACTER_SPAN_RE.search(p)):
        if any(glob_matches(pattern[1:], name) for name in names):
            return []
    if not includes:
        return spans
    matching = [p for p in includes if any(glob_matches(CHARACTER_SPAN_RE.sub("", p), name) for name in names)]
    if not matching:
        return []
    if any(not CHARACTER_SPAN_RE.search(p) for p in matching):
        return spans
    allowed = [_span_numbers(t) for p in matching for t in re.findall(r"\{\d+\.\.\d+\}", p)]
    cut = []
    for first, last in spans:
        for low, high in allowed:
            if max(first, low) < min(last, high):
                cut.append((max(first, low), min(last, high)))
    return sorted(set(cut))


def baseline_lines(repo_dir, output, state_file, stream, exit_file):
    """Shell lines before Stryker.NET in a run with its baseline: the git repository `--with-baseline` asks, and the
    kept baseline report where Stryker.NET loads it.

    `--with-baseline:<ref>` turns on Stryker.NET's since filter, which runs before the baseline filter and ignores
    every mutant of a file that did not change since `<ref>` (Stryker.NET 5.1.0, `MutantFilter` order). So `<ref>`
    is BASELINE_ROOT, an empty root commit: every file of the tree, committed on the branch BASELINE_BRANCH (whose
    name names the stored report), differs from it, every mutant stays pending, and the baseline filter then gives a
    mutant the status the kept report has for a mutant of the same source text and mutator. A failure ends the
    fragment with exit 1 and git's message in the stream.
    """
    git = "git -C %s" % quote([repo_dir])
    log = ">> %s 2>&1" % quote([stream])
    fail = "{ printf 'progon: the git repository and the baseline for --with-baseline could not be prepared\\n' %s; " \
           "printf '1\\n' > %s; exit 0; }" % (log, quote([exit_file]))
    stored = "%s/baseline/%s" % (output, BASELINE_BRANCH)
    return [
        "if ! command -v git >/dev/null 2>&1; then printf 'progon: --baseline with Stryker.NET needs git in the "
        "image\\n' %s; printf '1\\n' > %s; exit 0; fi" % (log, quote([exit_file])),
        "%s init -q %s && %s symbolic-ref HEAD refs/heads/%s %s || %s" % (git, log, git, BASELINE_BRANCH, log, fail),
        "%s config user.name progon %s && %s config user.email progon@localhost %s && %s config commit.gpgsign false %s"
        " || %s" % (git, log, git, log, git, log, fail),
        'progon_root=$(%s commit-tree "$(%s mktree < /dev/null)" -m "progon: empty root" 2>> %s) && '
        '%s tag -f %s "$progon_root" %s || %s' % (git, git, quote([stream]), git, BASELINE_ROOT, log, fail),
        "%s add -A %s && %s commit -q --no-verify -m 'progon: the tree of the run' %s || %s" % (git, log, git, log,
                                                                                               fail),
        "mkdir -p %s && if [ -f %s ]; then cp %s %s/stryker-report.json; fi || %s"
        % (quote([stored]), quote([state_file]), quote([state_file]), quote([stored]), fail),
    ]


CHARACTER_SPAN_RE = re.compile(r"(?:\{\d+\.\.\d+\})+$")
# StreamReader's byte order marks, longest first (File.ReadAllText); without one the file is UTF-8.
BYTE_ORDER_MARKS = ((b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"),
                    (b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


def character_span(path, first, last):
    """Lines first..last (1-based, inclusive) of a source file as the Stryker.NET span `{start..end}`.

    Stryker.NET reads a file with `File.ReadAllText` (the byte order mark picks the encoding and is dropped, UTF-8
    without one) and Roslyn counts positions in UTF-16 code units, so a CRLF is two. `start` is the first character
    of line `first`; `end` is the end of line `last` with its line break, so the last statement of the range lies
    inside the span. Lines end at `\n`, as git and editors number them. ValueError when the range is not lines of
    the file, or the file is not text Stryker.NET reads the same way.
    """
    targets_module.check_line_range(first, last)
    data = Path(path).read_bytes()
    mark, encoding = next(((m, name) for m, name in BYTE_ORDER_MARKS if data.startswith(m)), (b"", "utf-8"))
    try:
        text = data[len(mark):].decode(encoding)
    except UnicodeDecodeError:
        raise ValueError("the file is not valid %s, so its character offsets are not known; give the span as "
                         "{start..end} in characters" % encoding.upper()) from None
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # the line break of the last line ends it, it starts no line
    targets_module.check_line_range(first, last, len(lines))
    units = [_utf16_units(line) + 1 for line in lines]  # with the line's \n
    if not text.endswith("\n"):
        units[-1] -= 1
    start = sum(units[:first - 1])
    return "{%d..%d}" % (start, start + sum(units[first - 1:last]))


def _utf16_units(text):
    return len(text) + sum(1 for char in text if ord(char) > 0xFFFF)


def absolute_pattern(target, repo_dir):
    """A repository-relative `--mutate` pattern as the absolute path Stryker.NET matches against a file's full path."""
    exclude = "!" if target.startswith("!") else ""
    return exclude + repo_dir.rstrip("/") + "/" + target[len(exclude):]


FILTER_REASON = "Removed by "  # BroadcastMutantFilter: "Removed by <filter>"
MUTATE_FILTER = FILTER_REASON + "mutate filter"  # FilePatternMutantFilter
SHOWN_TARGETS = 3


def unmatched_note(mutants, targets, character_spans=()):
    """Why a run that names files tested no mutant, when Stryker.NET's mutate filter removed every one, or None.

    Stryker.NET builds, runs the tests, mutates and compiles the whole project and captures coverage before it
    applies the filter (StrykerRunner), then prints `0 total mutants will be tested` and stops; the report keeps
    every mutant with its reason.

    With a `{a..b}` span among the patterns the file may well be in the project: a span keeps only the mutants that
    lie entirely inside it. `character_spans`: the patterns the caller wrote with `{a..b}` (characters, not lines).
    """
    included = [t for t in targets if not t.startswith("!")]
    # The filters see every mutant but one that did not compile or was ignored before them (by a comment); the
    # mutate filter is the first of them, so when the patterns match no file it removes every mutant it sees.
    seen = [m for m in mutants if m["status"] != "CompileError"
            and not (m["status"] == "Ignored" and not (m.get("statusReason") or "").startswith(FILTER_REASON))]
    removed = sum(1 for m in seen if m.get("statusReason") == MUTATE_FILTER)
    if not included or not removed or removed < len(seen):
        return None
    shown = ", ".join(included[:SHOWN_TARGETS]) + (" (+%d more)" % (len(included) - SHOWN_TARGETS)
                                                   if len(included) > SHOWN_TARGETS else "")
    if not any(CHARACTER_SPAN_RE.search(t) for t in included):
        return ("stryker-net: the --mutate patterns matched no source file of the project(s) Stryker.NET mutated: "
                "%d of %d mutant(s) removed by its mutate filter, 0 tested; patterns: %s (the files they name are "
                "not in the project(s) under test: a test project, another project of the repository)"
                % (removed, len(mutants), shown))
    hint = ""
    if any(t in character_spans for t in included):
        hint = "; {a..b} counts characters from the start of the file, not lines: file.cs:first-last names lines"
    return ("stryker-net: the --mutate patterns kept no mutant of the project(s) Stryker.NET mutated: %d of %d "
            "mutant(s) removed by its mutate filter, 0 tested; patterns: %s (no mutant lies entirely inside a {a..b} "
            "span, or the files they name are not in the project(s) under test)%s"
            % (removed, len(mutants), shown, hint))


INITIAL_OUTPUT_RE = re.compile(r'\[DBG\] Initial test run output: "(.*?)"\. \([0-9a-f]+\)', re.DOTALL)
CONTINUED_RE = re.compile(r"\[WRN\] \d+ tests are failing\. Stryker will continue")
STOPPED = "Initial testrun has more than 50% failing tests."


def initial_failures(text):
    """Tests that failed in Stryker.NET's initial test run.

    With some tests failing it goes on (`[WRN] N tests are failing. Stryker will continue but outcome
    will be impacted.`); with half of them or more it stops (`Initial testrun has more than 50% failing
    tests.`). Either way its trace log has that run's output: per failed test its full name, a blank
    line, then the message lines.
    """
    if not CONTINUED_RE.search(text) and STOPPED not in text:
        return []
    output = INITIAL_OUTPUT_RE.search(text)
    lines = [l.rstrip() for l in (output.group(1) if output else "").splitlines()]
    starts = [i for i in range(len(lines) - 1) if lines[i].strip() and not lines[i + 1].strip()]
    tests = []
    for number, start in enumerate(starts):
        end = starts[number + 1] if number + 1 < len(starts) else len(lines)
        message = "\n".join(l.strip() for l in lines[start + 2:end] if l.strip()) or None
        suite, _, name = lines[start].strip().rpartition(".")
        tests.append(initial_failure(name or lines[start].strip(), suite or "initial test run", message))
    if not tests:
        tests.append(initial_failure("(initial test run)", "stryker-net", "tests failed in the initial test run; "
                                     "see the Stryker.NET log"))
    return tests
