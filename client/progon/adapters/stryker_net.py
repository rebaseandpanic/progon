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
`{a..b}` spans of its changed lines (`apply_since`); with named targets `--since REF` the same, within the targets.
Stryker.NET's own `--since` is never used.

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

A run whose test projects are all on xUnit v3 gets `--test-runner mtp` (`test_runner_choice`, `runner_lines`): on
Stryker.NET's default VSTest runner their tests run out of the test host, and no mutant is ever covered or active.

`--split` divides the `--mutate` globs the caller names, or in a diff run the
changed source files with their spans; exclusions (`!...`) go to every part. The files Stryker.NET
mutates by default follow from the project analysis, so a split without targets
or `--since` is refused.
"""

import json
import os
import posixpath
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import model
from .. import targets as targets_module
from ..death import read_stop
from ..errors import NothingToMutate, UsageError
from .base import (CHANNEL_FILE, DISABLED, MUTANTS_FILE, STATE_FAILED, STATE_OK, changed_inputs, channel_decision,
                   loop_log, loop_output, quote, resource_text)
from .mutation import (MutationAdapter, initial_failure, mte_fingerprint, mte_mutants, prune_json,
                       prune_mte_report, read_report_or_none, read_stream, tool_pipeline, unreadable_reason)

REPORTS = "stryker/reports"  # Stryker.NET's reports in progon's --output, which holds no other file there
# The baseline of a full run with --baseline (Stryker.NET's --with-baseline, disk provider): the state file progon
# keeps, and where Stryker.NET 5 loads and saves it, `<--output>/baseline/<current branch>/stryker-report.json`.
BASELINE_STATE = "stryker-net-baseline.json"
BASELINE_BRANCH = "progon"
BASELINE_ROOT = "progon-baseline-root"  # the tag of an empty root commit: every file differs from it
STREAM = "stream.log"
# The live channel of Stryker.NET's HTML report (`--reporter html --open-report:html`): the report written before the
# first test holds every mutant (`app.report`) and the address of its server-sent events, one `mutant-tested` event
# per mutant tested. progon keeps a copy of that first report and the events as they come.
SUPPORTED_VERSIONS = ("4.16.0", "5.2.0")  # dotnet-stryker versions whose channel progon reads (`dotnet tool list`)
START_HTML = "stryker-net-start.html"
EVENTS = "stryker-net-events.txt"
CHANNEL_LOG = "stryker-net-channel.log"  # `connect <epoch>` and `exit <curl status> <epoch>` per connection
CHANNEL_HEADERS = "stryker-net-channel.headers"  # the headers of the events' response (curl -D)
HTML_DEFAULT_NAME = "mutation-report"
REPORTER_OPTION = ("--reporter", "-r")
OPEN_REPORT_OPTION = ("--open-report", "-o")
CHANNEL_ARGS_MARK = "@PROGON_SNET_CHANNEL@"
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
DEFAULT_COMMAND = ["dotnet", "stryker"]  # options.command when the profile names none


def option_values(args, names):
    """(the values of the options `names` in `args`, `args` without them), in every form Stryker.NET's command line
    takes: `--name value`, `--name=value`, `--name:value` (and the short forms the same way)."""
    values, rest, index = [], [], 0
    while index < len(args):
        argument = args[index]
        for name in names:
            if argument == name and index + 1 < len(args):
                values.append(args[index + 1])
                index += 2
                break
            if argument.startswith(name + "=") or argument.startswith(name + ":"):
                values.append(argument[len(name) + 1:])
                index += 1
                break
        else:
            rest.append(argument)
            index += 1
    return values, rest


CONFIG_OPTION = ("--config-file", "-f")
TEST_PROJECT_OPTION = ("--test-project", "-tp")
SOLUTION_OPTION = ("--solution", "-s")
SOURCE_PROJECT_OPTION = ("--project", "-p")
MUTATE_OPTION = ("--mutate", "-m")
# Stryker.NET's choice of test runner (vstest, mtp); 4.12.0 named it --testrunner, 4.13.0 and later --test-runner
TEST_RUNNER_OPTION = ("--test-runner", "--testrunner", "-t")
TEST_RUNNER_SINCE = (4, 13)  # the first dotnet-stryker whose command line has --test-runner
RUNNER_RECORD = "stryker-net-runner.txt"  # the test runner progon gave Stryker.NET: `mtp`, or `config` (the config's)
RUNNER_ARGS_MARK = "@PROGON_SNET_RUNNER@"
# Stryker.NET's own diff and baseline modes: progon chooses them (`--since REF` with named targets, `--baseline`).
OWN_MODE_OPTIONS = ("--since", "--with-baseline")


def config_file_argument(args):
    """(the `--config-file`/`-f` value in `args` or None, `args` without it)."""
    values, rest = option_values(args, CONFIG_OPTION)
    return (values[-1] if values else None), rest


def _workdir_name(profile, given):
    """A path of the command line (relative to workdir, or absolute in the container) as a snapshot-relative name."""
    given = given.replace("\\", "/")
    if given.startswith("/"):
        return posixpath.normpath(given)[len("/work/repo/"):] if given.startswith("/work/repo/") else None
    return posixpath.normpath(targets_module.workdir_prefix(profile) + given)


def project_config(profile, files):
    """(snapshot-relative name, local path) of the config Stryker.NET reads in `workdir`: `--config-file` of the
    profile's args (UsageError when the snapshot has no such file), else the first of CONFIG_NAMES there; (None,
    None) without one. `files`: the snapshot's files."""
    given, _ = config_file_argument(profile.options.get("args") or [])
    if given:
        name = _workdir_name(profile, given)
        if name not in files:
            raise UsageError("stryker-net: the config file %s of options.args is not in the snapshot" % given)
        return name, files[name]
    prefix = targets_module.workdir_prefix(profile)
    for name in (prefix + candidate for candidate in CONFIG_NAMES):
        if name in files:
            return name, files[name]
    return None, None


def _turned_on(section, key):
    """Whether Stryker.NET takes the config's `since` or `baseline` as on: the key is there and not `enabled: false`
    (FileConfigReader: an object present is enabled unless it says otherwise)."""
    value = section.get(key)
    return value is not None and not (isinstance(value, dict) and value.get("enabled") is False)


def own_command(profile):
    """Whether the profile's command is not `dotnet stryker`: it may change directory before Stryker.NET reads
    `stryker-config.json` from its own working directory."""
    return list(profile.options.get("command") or DEFAULT_COMMAND) != DEFAULT_COMMAND


def unseen_configs(profile, files, keep_since):
    """(the Stryker.NET configs of the snapshot progon cannot vouch for, the config in workdir they compete with or
    None, those of them progon can read) for a profile whose command is not `dotnet stryker` and so may change
    directory (anywhere in the snapshot) before Stryker.NET reads its config, with no `--config-file` in the args.

    With a config in `workdir` (handed to Stryker.NET by absolute path: `snapshot_extras`), every other config of the
    snapshot competes with it: the command may mean that one, with its own unit filter, mutate list, since or
    baseline. Without one, progon passes none, and a config it would have to change for this run (a `since` it turns
    off unless `keep_since`, a `baseline`; one it cannot read) is the run's whenever the command reads it. Empty
    when progon knows the config. `files`: {snapshot-relative name: local path}."""
    if not own_command(profile) or config_file_argument(profile.options.get("args") or [])[0]:
        return [], None, []
    own = project_config(profile, files)[0]
    found, readable = [], []
    for name in _read_by_default(files):
        if name == own:
            continue
        try:
            section = read_project_config(name, files[name])
        except UsageError:
            section = None
        if own is not None or section is None or _turned_on(section, "baseline") \
                or (not keep_since and _turned_on(section, "since")):
            found.append(name)
            if section is not None:
                readable.append(name)
    return found, own, readable


def _read_by_default(files):
    """The configs of `files` Stryker.NET reads when it runs in their directory, sorted: of each directory the first of
    CONFIG_NAMES there (a `stryker-config.yaml` beside a `stryker-config.json` is never read)."""
    chosen = {}
    for name in files:
        base = posixpath.basename(name)
        if base not in CONFIG_NAMES:
            continue
        directory = posixpath.dirname(name)
        if directory not in chosen or CONFIG_NAMES.index(base) < CONFIG_NAMES.index(posixpath.basename(chosen[directory])):
            chosen[directory] = name
    return sorted(chosen.values())


def refuse_unseen_configs(profile, files, keep_since):
    """UsageError when `unseen_configs` finds any: Stryker.NET would run with a config progon did not plan with (a
    since in the run's tree, which is no git repository, stops it: "Could not locate git repository")."""
    found, own, readable = unseen_configs(profile, files, keep_since)
    if not found:
        return
    workdir = targets_module.workdir_prefix(profile).rstrip("/") or "."
    if own is not None:
        what = "the config in workdir, %s, competes with %s, which it may read instead" % (own, ", ".join(found))
        readable = readable + [own]
    else:
        what = ("%s sets a since or baseline that progon has to turn off for this run (or cannot read)"
                % ", ".join(found))
    if readable:
        how = ("name the config Stryker.NET reads in options.args, relative to workdir, e.g. [\"--config-file\", "
               "\"%s\"] (progon hands Stryker.NET that file, or its own copy, by absolute path), or run Stryker.NET "
               "in workdir" % posixpath.relpath(readable[0], workdir))
    else:
        how = ("progon reads a config only as JSON (comments allowed): give the one Stryker.NET reads as "
               "stryker-config.json and name it in options.args (`--config-file`, relative to workdir), or run "
               "Stryker.NET in workdir")
    raise UsageError("stryker-net: options.command is not `dotnet stryker`, so progon cannot tell which directory "
                     "Stryker.NET reads its config in, and %s; %s" % (what, how))


def read_project_config(name, path, text=False):
    """The settings of the project config `name` (local `path`), with its text when `text`; UsageError for YAML
    (progon has no YAML reader), a file that is not JSON or cannot be read: progon has to turn the config's own
    baseline off in every run, and its since in most."""
    try:
        if not name.endswith(".json"):
            raise ValueError("a YAML config, which progon cannot read")
        try:
            content = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError("it cannot be read: %s" % (exc.strerror if isinstance(exc, OSError) else exc)) from None
        section = config_section(read_json_config(content))
        if section is None:
            raise ValueError("not a Stryker.NET config object")
    except ValueError as exc:
        raise UsageError("%s: progon turns the config's own baseline (and in diff and --full runs its since) off for "
                         "the run and cannot read it (%s); give it as stryker-config.json (comments are fine)"
                         % (name, exc)) from None
    return (section, content) if text else section


# Stryker.NET's MTP runner then runs each test alone (perTest, or perTestInIsolation with a new test host each) to
# record what it covers, and logs nothing per test below debug but a warning on a test that times out or whose coverage
# is not acknowledged; the capture ends with its own line, else the mutants' plan comes after it
COVERAGE_CAPTURE_RE = re.compile(r"Capturing per-test(?:-in-isolation)? coverage for (\d+) tests")
COVERAGE_CAPTURED_RE = re.compile(r"coverage capture complete|total mutants will be tested|mutants got status"
                                  r"|Test run for \"|test coverage capture failed", re.IGNORECASE)


class StrykerNetAdapter(MutationAdapter):
    name = "stryker-net"
    default_install = "dotnet tool restore"
    default_worker_memory_mib = 1024
    extra_options = {"command": (_command_option, ["dotnet", "stryker"]),
                     "config_since": (_since_option, "keep")}

    def validate_options(self, options, fail):
        result = super().validate_options(options, fail)
        for key in ("args", "command"):
            for argument in result[key]:
                if any(argument == name or argument.startswith(name + ":") or argument.startswith(name + "=")
                       for name in OWN_MODE_OPTIONS):
                    fail(key, "%s is progon's to choose: `--since REF` on the command line, `--full --baseline` for a "
                              "baseline" % argument.split(":", 1)[0].split("=", 1)[0])
        for names in (CONFIG_OPTION, TEST_PROJECT_OPTION):
            if option_values(result["command"], names)[0]:
                fail("command", "%s belongs in options.args, where progon reads it (the config progon changes, the test "
                                "projects whose files are not the product's)" % names[0])
        return result

    def check_mode(self, selection, profile):
        """A diff run and a run of named targets choose the mutated files themselves: a `--mutate` of the profile's
        args or command would add files to them (Stryker.NET takes every --mutate as one list)."""
        files = _local_files(profile)
        name, path = project_config(profile, files)
        if name is not None:
            read_project_config(name, path)  # refused in every run when it cannot be read
        # a run of named targets keeps the config's since unless config_since is off (or --since: apply_since)
        refuse_unseen_configs(profile, files, keep_since=selection.get("mode") == "targets"
                              and profile.options["config_since"] != "off")
        if selection.get("mode") in ("diff", "targets"):
            for key in ("args", "command"):
                if option_values(profile.options[key], MUTATE_OPTION)[0]:
                    raise UsageError("stryker-net: mutate is chosen by progon in diff and target runs; remove --mutate "
                                     "from options.%s and move its patterns to selection.default or the config's "
                                     "mutate, or run with --full" % key)

    def snapshot_extras(self, profile, selection, src):
        """The project's Stryker.NET config as progon's run needs it, and the check of the files a diff run names by
        character spans.

        The config (the one Stryker.NET reads: `--config-file` of the args, relative to workdir and handed over by
        absolute path, else stryker-config.json/.yml/.yaml in workdir, handed over by absolute path too when options.command is
        not `dotnet stryker`; `refuse_unseen_configs` for one elsewhere) gets its own `baseline` left out unless the run is `--full --baseline` (progon passes
        `--with-baseline` itself), and its own `since` turned off in a run whose mutants progon decides (a diff run
        without named targets, a `--full` run) or with `config_since = "off"`: Stryker.NET's own since would narrow
        or widen the run behind progon's back. A YAML config, or one that is not JSON, is refused in every run (its
        baseline could not be turned off). The rest of the config (unit filter, exclusions) stays the project's.

        The spans were counted on the files as they were when the run was planned (`span_sums`, POSIX cksum): the
        snapshot must hold those very files, and the test fragment checks again after `prepare`.

        A run whose test projects are all on xUnit v3 gets Stryker.NET's MTP test runner (`selection["test_runner"]`),
        one that mixes them with others is refused (`test_runner_choice`), unless the profile's command line or the
        config chooses a test runner (a `test-runner` of null chooses none, as Stryker.NET reads it).
        """
        for path, expected in _part_sums(selection).items():
            if "%d %d" % posix_cksum((Path(src) / path).read_bytes()) != expected:
                raise UsageError("stryker-net: %s changed while the run was prepared; start it again" % path)
        # a link that names nothing in the snapshot (its file left out) is no config Stryker.NET can read
        files = {name: Path(src) / name for name in _snapshot_names(src) if (Path(src) / name).is_file()}
        managed = selection.get("mode") in ("diff", "full")
        # with --since progon decides the mutants (changed lines) for named targets too
        keep_since = not managed and not selection.get("since") and profile.options["config_since"] != "off"
        # again on the snapshot as it goes: it holds the source tree's symlinks too, which the planning's list of
        # the project's files (regular files only) does not
        refuse_unseen_configs(profile, files, keep_since)
        name, path = project_config(profile, files)
        given = list(profile.options["command"]) + list(profile.options["args"])
        if not option_values(given, TEST_RUNNER_OPTION)[0] and not (
                name is not None and read_project_config(name, path).get("test-runner") is not None) \
                and test_runner_choice(profile, files, Path(src)) == "mtp":
            selection["test_runner"] = "mtp"
        if name is None:
            return {}
        section, content = read_project_config(name, path, text=True)
        # what the live channel needs of it (test_fragment): the project's own reporters, the report's file name
        selection["config_channel"] = {"reporters": "reporters" in section, "open_report": "open-report" in section}
        if keep_since and "baseline" not in section:  # nothing to change
            if config_file_argument(profile.options["args"])[0] or own_command(profile):
                # by absolute path, as progon read it (relative to workdir): a command that changes directory before
                # Stryker.NET reads its config (relative to its own) reads the same file, not another one
                selection["config_file"] = "/work/repo/" + name
            return {}
        extras = {NO_SINCE_CONFIG: without_since(content, name, since=keep_since, baseline=False)}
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
        """{repository-relative file: changed line ranges} of the changed `.cs`/`.fs` files that may be the product's:
        not under obj/ or bin/ and not known to be a test project's. Which project compiles a file is Stryker.NET's
        to decide (a project may compile a file outside its directory, `<Compile Include="../Shared/X.cs">`, and two
        projects may share a directory): a file is left out only when its directory's nearest project file is the
        only one there and is a test project (`test_project_dirs`), and no other project file of the sources
        includes it; every other file is a candidate Stryker.NET's mutate filter takes or leaves.

        The whole change set (already narrowed to `since_paths`), not only the workdir: Stryker.NET runs in the
        test project, and the project it mutates is next to it. A file whose lines were only removed has no range.
        """
        candidates = _product_candidates([path for path, ranges in since["changes"].items() if ranges], profile,
                                         _local_files(profile))
        return {path: ranges for path, ranges in since["changes"].items() if path in candidates}

    def apply_since(self, selection, since, profile):
        """A diff run without named targets (the default, or `--since REF`): each candidate (`changed_sources`) with
        `{a..b}` spans of its changed lines, absolute in the run, so Stryker.NET's mutate filter keeps only the mutants
        that lie inside them in the project it mutates, whatever else changed (a test project's `.csproj` widens
        nothing).

        Includes limit it as Stryker.NET would: the profile's `selection.default` (repository-relative, as progon
        anchors it) and the config's `mutate` (the full path, or the path from the project that compiles the file;
        when that project is not known, from any project of the sources) take the files, and their ranged includes
        cut the spans to where both allow. Exclusions go to Stryker.NET as they are, with the spans (a command-line
        `--mutate` replaces the config's list, so progon passes the config's exclusions too): a candidate or a span
        is dropped beforehand only when an exclusion certainly covers it whole. Named targets with `--since REF` are
        the same: the targets take the files and cut the spans (the config's mutate does not: a command-line
        --mutate replaces it). Stryker.NET's own --since is never used: it reads a git diff of the tree it builds in,
        where build output (bin/, obj/, a BaseIntermediateOutputPath elsewhere, TestResults) is a change to it."""
        if selection.get("mode") == "targets":  # with --since the config's since is turned off for them too
            refuse_unseen_configs(profile, _local_files(profile), keep_since=False)
        sources = self.changed_sources(since, profile)
        if not sources:
            raise NothingToMutate("%s: no changed or added %s source lines that may be the product's since %s (obj/, "
                                  "bin/ and the test projects left out)"
                                  % (self.name, "/".join(SOURCE_EXTENSIONS), since["ref"]))
        named = selection.get("mode") == "targets"
        local = _local_files(profile)
        name, path = project_config(profile, local)
        config_mutate = []
        # Named targets are the run's --mutate, which replaces the config's list (Stryker.NET): they alone take files
        if name is not None and not named:
            config_mutate = [p for p in read_project_config(name, path).get("mutate") or [] if isinstance(p, str)]
        profile_patterns = list(selection["targets"])
        projects = _project_counts(local)
        links, unknown = _compile_links(local)
        tests = test_project_dirs(profile, local)
        targets, weights, sums, forms_of, target_forms = [], {}, {}, {}, {}
        for path, ranges in sorted(sources.items()):
            forms = _path_forms(path, projects, links, tests, unknown)
            if not _takes(profile_patterns, (path,), (path,)) or not any(
                    _takes(config_mutate, names, names) for _, names in forms):
                continue  # out of scope: its lines are never read (a file that is not text may lie there)
            try:
                data = Path(local[path]).read_bytes()
                allowed = [_span_numbers(span) for span in character_spans(data, ranges)]
            except (KeyError, OSError, ValueError) as exc:
                raise UsageError("%s: the changed lines of %s cannot be told to Stryker.NET as character spans (%s); "
                                 "name the file as a target, or run with --full" % (self.name, path, exc)) from None
            # Each ranged include its own --mutate: Stryker.NET joins the spans of one pattern that touch, so the spans
            # of two includes in one pattern would take a mutant that crosses from one into the other
            for group in _cut_groups(allowed, profile_patterns, (path,)):
                group = _covered_out(group, profile_patterns, (path,))
                # The config's mutate, per path form: each with its own names, so one project's include allows only
                # that project's form.
                # One path string two projects know the file by (a parent's `<Compile Include="Plugin/X.cs">` of a file
                # in its subproject) gets the spans of both: Stryker.NET takes a mutant any --mutate pattern keeps.
                kept_by_form = {}
                for form, names in forms:
                    if _takes(config_mutate, names, names):
                        kept = _covered_out(_cut(group, config_mutate, names), config_mutate, names)
                        if kept:
                            kept_by_form.setdefault(form, set()).update(kept)
                per_form = {form: "".join("{%d..%d}" % span for span in sorted(kept))
                            for form, kept in kept_by_form.items()}
                if not per_form:
                    continue
                union = sorted({_span_numbers("{" + piece) for spans in per_form.values()
                                for piece in spans.split("{")[1:]})
                target = path + "".join("{%d..%d}" % span for span in union)
                if target in weights:
                    continue
                targets.append(target)
                weights[target] = sum(last - first + 1 for first, last in ranges)
                sums[path] = "%d %d" % posix_cksum(data)  # the very bytes the spans were counted on
                if list(per_form) != [path]:
                    forms_of.setdefault(path, {}).update(per_form)  # the forms of the file (its exclusions use them)
                    target_forms[target] = per_form  # this --mutate's own spans in each form
        if not targets and named:
            raise NothingToMutate("%s: none of the targets %s holds a changed source line since %s (changed: %s)"
                                  % (self.name, " ".join(t for t in profile_patterns if not t.startswith("!")),
                                     since["ref"], ", ".join(sorted(sources))))
        if not targets:
            raise NothingToMutate("%s: none of the changed source lines since %s is in what the profile's "
                                  "selection.default and the config's mutate take (changed: %s)"
                                  % (self.name, since["ref"], ", ".join(sorted(sources))))
        selection["targets"] = targets + [p for p in profile_patterns if p.startswith("!")]
        selection["since"] = {"ref": since["ref"], "base": since["base"], "spans": weights, "span_sums": sums,
                              "passthrough": [p for p in config_mutate if p.startswith("!")]}
        if forms_of:
            selection["since"]["forms"] = forms_of
            selection["since"]["target_forms"] = target_forms
        if unknown:
            selection["since"]["notes"] = ["stryker-net: not every compile item can be told (%s%s): the changed files "
                                           "are given in the form of every project, and Stryker.NET keeps those its "
                                           "project compiles" % ("; ".join(unknown[:3]),
                                                                 "; ..." if len(unknown) > 3 else "")]
        return selection

    def split_units(self, selection, profile, explicit, since, files):
        spans = (selection.get("since") or {}).get("spans")
        if spans:
            # the spans of the changed files; exclusions are no unit, part_selection gives them to every part
            return [(target, spans[target]) for target in selection["targets"] if target in spans]
        if explicit:
            return _target_weights(selection["targets"], profile, files)
        if since is None:
            return super().split_units(selection, profile, explicit, since, files)
        return [(path, sum(last - first + 1 for first, last in ranges))
                for path, ranges in sorted(self.changed_sources(since, profile).items())]

    # A named --mutate glob weighs the source lines of the files it takes; a span, the lines it overlaps.
    explicit_basis = "file-lines"

    def describe_selection(self, selection):
        since = selection.get("since") or {}
        if since.get("spans"):
            files = [t for t in selection["targets"] if not t.startswith("!")]
            count = sum(len(CHARACTER_SPAN_RE.search(t).group(0).split("}{")) for t in files)
            # a file has one --mutate per ranged target that takes it: files are counted once
            return "--since %s: %d range(s) in %d file(s)" % (since["ref"], count, len({_target_path(t) for t in files}))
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

    def drop_unmeasured_state(self, name, path, mutants):
        """The kept baseline report loses the mutants this run did not measure (Pending), so the next run tests them
        again; the measured ones stay. A report that cannot be rewritten is not kept."""
        if name != BASELINE_STATE:
            return STATE_OK
        pending = {m["id"] for m in mutants if m.get("status") == "Pending"}
        if not pending:
            return STATE_OK
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            files = document.get("files") if isinstance(document, dict) else None
            if not isinstance(files, dict) or not all(isinstance(f, dict) and isinstance(f.get("mutants"), list)
                                                      for f in files.values()):
                return STATE_FAILED
            for entry in files.values():
                entry["mutants"] = [m for m in entry["mutants"]
                                    if not (isinstance(m, dict) and str(m.get("id")) in pending)]
            Path(path).write_text(json.dumps(document), encoding="utf-8")
        except (OSError, ValueError):
            return STATE_FAILED
        return STATE_OK

    def test_fragment(self, profile, selection, ctx):
        from .mutation import workers
        output = ctx.report_dir + "/stryker"
        runner = selection.get("test_runner") == "mtp"
        argv = list(profile.options["command"]) + ["--concurrency", workers(profile), "--reporter", "json",
                                                   "--reporter", "progress", CHANNEL_ARGS_MARK, "--log-to-file",
                                                   "--output", output, "--skip-version-check"]
        if runner:
            argv.append(RUNNER_ARGS_MARK)
        lines = ['mkdir -p "%s"' % output] + channel_lines(profile, selection, ctx, output,
                                                           runner_lines(profile, ctx) if runner else [])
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
        args = list(profile.options["args"])
        if selection.get("config_file"):
            argv += ["--config-file", selection["config_file"]]
            args = config_file_argument(args)[1]  # progon's copy of that config, not the original
        forms_of = (selection.get("since") or {}).get("forms") or {}
        spans_of = (selection.get("since") or {}).get("spans") or {}
        for target in selection["targets"]:
            if target.startswith("!"):
                argv += ["--mutate", absolute_pattern(target, ctx.repo_dir)]
                # The profile's exclusion in every other form of the files it names, with its own spans.
                match = CHARACTER_SPAN_RE.search(target)
                for path, forms in sorted(forms_of.items()):
                    for form in forms if glob_matches(target, path) else ():
                        if form != path:
                            argv += ["--mutate", absolute_pattern("!" + _glob_literal(form)
                                                                  + (match.group(0) if match else ""), ctx.repo_dir)]
                continue
            if target not in spans_of:  # a target the user named: a glob as written
                argv += ["--mutate", absolute_pattern(target, ctx.repo_dir)]
                continue
            # A file of a diff run: its path matched literally, with the spans of each form Stryker.NET may know it by.
            path = _target_path(target)
            target_forms = (selection.get("since") or {}).get("target_forms") or {}
            for form, spans in (target_forms.get(target) or forms_of.get(path) or {path: target[len(path):]}).items():
                argv += ["--mutate", absolute_pattern(_glob_literal(form) + spans, ctx.repo_dir)]
        for pattern in (selection.get("since") or {}).get("passthrough") or []:
            argv += ["--mutate", pattern]  # the config's exclusions, which a command-line --mutate would drop
        argv += args
        sums = _part_sums(selection)
        for path in sorted(sums):
            # The spans of this part were counted on the file as uploaded: a file `prepare` rewrote would put them on
            # other code. Only the files of this part's spans are checked.
            lines.append("if [ \"$(cksum < %s | awk '{ print $1, $2 }')\" != %s ]; then printf 'progon: prepare "
                         "changed %%s, whose changed lines were given to Stryker.NET as character spans of the file "
                         "as uploaded; name it as a target or run with --full\\n' %s >> %s; printf '1\\n' > %s; "
                         "exit 0; fi"
                         % (quote([ctx.repo_dir.rstrip("/") + "/" + path]), quote([sums[path]]), quote([path]),
                            quote([ctx.report_dir + "/" + STREAM]), quote([ctx.exit_file])))
        monitor = resource_text("stryker_net_progress.awk")
        lines += [
            "cat > \"$W/stryker-net-progress.awk\" <<'PROGON_AWK_EOF'",
            monitor.rstrip("\n"),
            "PROGON_AWK_EOF",
            # not on the runner's output (base.loop_output): its `sleep` outlives the loop it is stopped with, and
            # would hold that open for up to its period after the runner ended
            "( while :; do",
            "    progon_loop_bound %s" % loop_log("mutants"),
            "    for log in \"%s\"/logs/log-*.txt; do" % output,
            "      if [ -f \"$log\" ]; then awk -f \"$W/stryker-net-progress.awk\" \"$log\" > \"$P/mutants.tsv.tmp\""
            " && mv \"$P/mutants.tsv.tmp\" \"$P/mutants.tsv\"; fi",
            "    done",
            "    sleep 5",
            "  done ) %s &" % loop_output("mutants"),
            "progon_monitor=$!",
            # the xdg-open stub of the channel on Stryker.NET's PATH only
            'progon_snet_saved_path=$PATH; PATH=$progon_snet_path; export PATH',
            tool_pipeline(argv, ctx, ctx.report_dir + "/" + STREAM).replace(" " + CHANNEL_ARGS_MARK,
                                                                              " $progon_snet_args", 1).replace(
                " " + RUNNER_ARGS_MARK, " $progon_snet_runner", 1),
            'PATH=$progon_snet_saved_path; export PATH',
            "kill \"$progon_monitor\" 2>/dev/null",
            'if [ -n "$progon_snet_channel" ]; then kill "$progon_snet_channel" 2>/dev/null; '
            'if [ -f "$W/progon-curl.pid" ]; then kill "$(cat "$W/progon-curl.pid")" 2>/dev/null; fi; fi',
        ] + saved
        return "\n".join(lines)

    def quiet_phase(self, activity, current=None):
        """Stryker.NET's per-test coverage capture: one test run per test, none of them logged at its log level. It
        starts at its line `Capturing per-test coverage for N tests` (or `per-test-in-isolation`); a line of the test
        stage it writes while it captures (a test's warning) keeps it; its end line, the mutants' plan or a mutant's
        test run after it, or another stage ends it."""
        if activity is None:
            return current
        stage, _, line = activity.partition(": ")
        found = COVERAGE_CAPTURE_RE.search(line)
        if found:
            return "Stryker.NET's per-test coverage capture of %s tests" % found.group(1)
        if current and stage == "test" and not COVERAGE_CAPTURED_RE.search(line):
            return current
        return None

    def early_oom_phase(self, phase, activity, quiet):
        if (activity or "").rstrip().endswith("Initial test run started."):
            return "initial test run"
        return quiet

    def fingerprint(self, mutation, snapshot):
        """The shared hook of mutation-testing-elements reports, the area the whole file. Stryker.NET keys a file by
        its path in the container's repository: `file` is relative to the snapshot's root, not to workdir. A run
        without its JSON report takes the material from the first HTML report (the plan) and the status from the
        live channel: the same hook, the same checks."""
        mte_fingerprint(mutation, snapshot, from_root=True)

    def collect(self, report_dir, options, selection, export=None):
        # A linked file is keyed by its project's path joined with `../` (`/work/repo/Calc/../Shared/X.cs`).
        report, broken = json_report_path(report_dir)
        try:
            read = read_report_or_none(Path(report_dir) / report, lambda key, mutant: posixpath.normpath(key)) \
                if report else None
        except (OSError, ValueError) as exc:
            # a report cut off (the run died while Stryker.NET wrote it): the live channel may still have it all
            read, broken = None, "the JSON report cannot be read (%s)" % exc
        mutants, unreadable, nameless = read or (None, 0, 0)
        logs = sorted((Path(report_dir) / "stryker" / "logs").glob("log-*.txt"))
        # The trace log has the initial run's output; the console says when Stryker.NET stopped over it.
        tests = initial_failures("\n".join(read_stream(path) for path in logs + [Path(report_dir) / STREAM]))
        channel_notes = []
        decision, reason = channel_decision(report_dir)
        if decision == DISABLED:
            channel_notes.append("stryker-net: no result of a mutant is kept on the way (%s): a run that dies before "
                                 "its report leaves only the counter" % reason)
        if mutants is None:
            result = read_live(Path(report_dir), export)
            if result is None:
                # no first report: what the live counter holds, with why
                result = read_counter(Path(report_dir).parent / MUTANTS_FILE,
                                      "the run ended before Stryker.NET's report" + (
                                          " and its results were not kept on the way (%s)" % reason
                                          if decision == DISABLED else ""))
            stopped = read_stop(Path(report_dir).parent / "progon") is not None
            if result is None and (broken or (decision == DISABLED and stopped)):
                # nothing left but why: the report cut off, or results not kept on the way of a stopped run (one that
                # ended by itself has no result: the summary gives the tool's own error line)
                result = model.new_mutation("stryker-net", [], model.NONE, "per-mutant", incomplete_reason=broken or (
                    "the run ended before Stryker.NET's report and its results were not kept on the way (%s)"
                    % reason))
            if result is None and stopped and (
                    coverage_note([], logs + [Path(report_dir) / STREAM])
                    or _read_record(Path(report_dir) / RUNNER_RECORD) == "mtp"):
                # a run stopped (its timeout) with no data, but what it was: the test runner progon chose, why it went
                # slow (the coverage line comes before Stryker.NET's first report). A run that ended by itself gets no
                # result: the summary then gives the tool's own error line (`exit N, no mutation report: ...`)
                result = model.new_mutation("stryker-net", [], model.NONE, "per-mutant",
                                            incomplete_reason="the run was stopped before Stryker.NET's report")
            if result is None:
                return tests, [], None
            if broken and broken not in (result.get("incomplete_reason") or ""):
                result["incomplete_reason"] = "; ".join(filter(None, [broken, result.get("incomplete_reason")]))
                if result["completeness"] == model.COMPLETE:
                    result["completeness"] = model.PARTIAL
            if result["completeness"] in (model.COUNTER, model.NONE):
                channel_notes = []  # its reason says why
            mutants = result["mutants"]
        else:
            for mutant in mutants:
                if mutant["status"] == "Pending" and not mutant.get("pendingReason"):
                    # the report of a run stopped on the way: nothing shows its attempt did not start
                    mutant["pendingReason"] = "result lost"
            # a record of no id is of the plan, not listed (unlisted); one of an id is listed, its result lost
            listed = sum(1 for m in mutants if m["status"] != "Ignored")
            result = {"tool": "stryker-net", "mutants": mutants, "plan_size": listed + nameless}
            problems = [unreadable_reason(unreadable)] if unreadable else []
            if nameless:
                result["unlisted"] = nameless
            if unreadable:
                result["unreadable"] = unreadable
            changed = changed_inputs(export, report_dir, [report])
            if changed:
                # the tool's own report, read while it was written: what it holds is not known to be whole
                problems.append("changed while it was read: %s" % ", ".join(changed))
            if problems:
                result.update(completeness=model.PARTIAL, incomplete_reason="; ".join(problems))
        if (selection or {}).get("baseline"):
            # Stryker.NET's baseline gives kept results without saying which: R is not known (never made up)
            result["reused"] = None
            channel_notes.append("stryker-net: R unknown: Stryker.NET does not say which results its baseline gave")
        else:
            result["reused"] = 0  # only --full --baseline reuses results
        if testhost_crashed(mutants, Path(report_dir) / "stryker" / "logs"):
            # no crash is bound to a mutant's own attempt as a kill for memory: the statuses stay, the run warns
            result["unbound_signal"] = True
        notes = channel_notes + list(result.get("notes") or []) + list((selection.get("since") or {}).get("notes")
                                                                        or [])
        heap = heap_note(mutants, Path(report_dir) / "stryker" / "logs")
        if heap:
            notes.append(heap)
        if _read_record(Path(report_dir) / RUNNER_RECORD) == "mtp":
            notes.append(RUNNER_NOTE)
        coverage = coverage_note(mutants, logs + [Path(report_dir) / STREAM])
        if coverage:
            notes.append(coverage)
        note = unmatched_note(mutants, selection.get("targets") or [], selection.get("character_spans") or [])
        if note:
            notes.append(note)
        if notes:
            result["notes"] = notes
        return tests, [], result


MTP_CRASH = "The test host crashed or became unreachable while testing this mutant"
LOG_CRASHES = ("Test host process crashed", "A test host crashed during this run")


def testhost_crashed(mutants, logs):
    """Whether a test host died during the mutations: Microsoft Testing Platform's RuntimeError of a mutant says so,
    VSTest only in its trace (`--log-to-file`). The cause is not known (a kernel OOM kill, a signal, the test itself:
    VSTest reports exit code 0 for it), and VSTest tests mutants in groups, giving the others of a crashed group a
    Timeout: no mutant's status changes for it, the run says its Killed and Timeout results may be affected."""
    if any(m["status"] == "RuntimeError" and MTP_CRASH in (m.get("statusReason") or "") for m in mutants):
        return True
    return _logs_say(logs, LOG_CRASHES)


# VSTest's test host log (`--log-to-file`: `<name>.host.<time>_<pid>_<n>.txt`), its lines of a failed test: the test
# marked failed, then the exception it failed with, the type first (as xUnit's VSTest adapter writes them)
HOST_LOG_RE = re.compile(r".+\.host\..+\.txt\Z")
FAILED_TEST_RE = re.compile(r"testhost\.dll, .*\[FAIL\]\s*\Z")
OUT_OF_MEMORY_FAILURE_RE = re.compile(r"testhost\.dll, \[[^]]*\]\s+System\.OutOfMemoryException : ")
HEAP_NOTE = ("stryker-net: a test failed with System.OutOfMemoryException (VSTest's test host log): Killed results "
             "may come from the managed heap running out, which Stryker.NET reports as a kill (client/docs/profiles.md)")


def heap_note(mutants, logs):
    """The run's line when a mutant is Killed and VSTest's test host log under `logs` records a test that failed with
    OutOfMemoryException, else None. The .NET runtime throws it when the GC heap reaches its limit (below the
    container's memory by default, so no kernel OOM kill follows) and Stryker.NET records the mutant as Killed, its
    report and events the same as any other kill; code may throw it itself, and the log does not say which mutant's
    attempt (or the initial test run) it was: no mutant's status changes for it. Only the record of a failed test
    counts, in a test host log (a mention of the type elsewhere, as in Stryker.NET's own log, does not). Microsoft
    Testing Platform writes no such log."""
    if not any(m["status"] == "Killed" for m in mutants):
        return None
    for path in sorted(Path(logs).rglob("*.txt")) if Path(logs).is_dir() else ():
        if not HOST_LOG_RE.match(path.name):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                failed = False
                for line in handle:
                    if failed and OUT_OF_MEMORY_FAILURE_RE.search(line):
                        return HEAP_NOTE
                    failed = bool(FAILED_TEST_RE.search(line.rstrip("\r\n")))
        except OSError:
            continue
    return None


RUNNER_NOTE = ("stryker-net: test runner mtp (an xUnit v3 test project; progon chose it, as Stryker.NET's default "
               "VSTest runner reaches none of its tests' coverage or mutants): a test-runner in options.args or the "
               "config chooses another")
# Stryker.NET's line when no test of the coverage run covered any mutant (CoverageAnalyser); and its log's line for each
# project it mutates (the coverage line does not name the project)
COVERAGE_FAILED = "It looks like the test coverage capture failed"
# the log file quotes the path (`[INF] Found project "/p/A.csproj" to mutate.`), the console does not
# (`[21:22:53 INF] Found project /p/A.csproj to mutate.`)
MUTATED_PROJECT_RE = re.compile(r'\bINF\] Found project "?(.+?)"? to mutate\.')
COVERAGE_NOTE = ("stryker-net: Stryker.NET's test coverage capture failed (its log): it tests every mutant against all "
                 "the tests, many times slower than a run with coverage")
NO_KILL_NOTE = ("; and no mutant was killed: the tests may not run the mutated code at all (an xUnit v3 test project "
                "on Stryker.NET's VSTest runner does not), so the survivors may be false")
SOME_COVERAGE_NOTE = ("stryker-net: Stryker.NET's test coverage capture failed for at least one of the run's %d mutated "
                      "projects (its log does not say which): it tests that project's mutants against all its tests, "
                      "many times slower than with coverage; if its tests do not run the mutated code at all (an xUnit "
                      "v3 test project on Stryker.NET's VSTest runner does not), its survivors are false")


def coverage_note(mutants, logs):
    """The run's line when Stryker.NET's console or log under `logs` (files) says its coverage capture failed, else
    None: it then tests the mutants of that project against every test. Stryker.NET captures the coverage of each
    mutated project apart and names none in that line: with one mutated project (or none named) it is the whole run,
    and with no mutant Killed among those it measured (Killed, Survived, Timeout) the line says the survivors may be
    false (no test saw a mutant either); with several, the line says so of the one it failed for."""
    found, projects = False, set()
    for path in logs:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    found = found or COVERAGE_FAILED in line
                    match = MUTATED_PROJECT_RE.search(line)
                    if match:
                        projects.add(match.group(1))
        except OSError:
            continue
    if not found:
        return None
    if len(projects) > 1:
        return SOME_COVERAGE_NOTE % len(projects)
    measured = [m for m in mutants if m["status"] in ("Killed", "Survived", "Timeout")]
    if measured and not any(m["status"] == "Killed" for m in measured):
        return COVERAGE_NOTE + NO_KILL_NOTE
    return COVERAGE_NOTE


def _read_record(path):
    """The first line of a small record the runner wrote, or None."""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(64).strip()
    except OSError:
        return None


def _logs_say(logs, markers):
    """Whether a line of a text log under `logs` (Stryker.NET's --log-to-file: its own and VSTest's) has a marker."""
    for path in sorted(Path(logs).rglob("*.txt")) if Path(logs).is_dir() else ():
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                if any(marker in line for line in handle for marker in markers):
                    return True
        except OSError:
            continue
    return False


def _given(args, names):
    """The first option of `names` in `args`, in any form (`--name`, `--name value`, `--name:value`), or None."""
    for argument in args:
        for name in names:
            if argument == name or argument.startswith(name + ":") or argument.startswith(name + "="):
                return argument
    return None


CONFIG_RECORD = "stryker-net-config.txt"  # none, copied <its path>, or skipped: why; progon reads its `none` alone
CONFIG_COPY = "stryker-net-config"  # a copy of the config, where collect reads the name of the reports
CONFIG_COPY_LIMIT = 1048576  # bytes: a larger config is not copied (its name of the reports is not known then)


def config_lines(profile, selection, ctx):
    """Shell lines that find the config Stryker.NET reads, as it is after `prepare` (which may write it): progon's
    copy, the args' --config-file, else the first of its names in workdir; flatten it for the channel's check of its
    reporters ($progon_snet_cfg, $progon_snet_flat, $progon_snet_cfgwhy when progon cannot read it), and keep a copy
    of it in the results (CONFIG_COPY, at most CONFIG_COPY_LIMIT bytes; CONFIG_RECORD says which file it is), where
    collect reads the name it gives the reports as Stryker.NET reads it (`report_name_of_run`). Only a
    file of the project is copied: a regular file of one name (no symbolic or hard link), in a folder of the run's
    snapshot (`repo`) once its links are resolved; any other, skipped with the reason, leaves the name unknown."""
    root = ctx.workdir
    if profile.workdir != "." and root.endswith("/" + profile.workdir):
        root = root[:-len(profile.workdir) - 1]
    given_config = selection.get("config_file") or config_file_argument(profile.options["args"])[0]
    if given_config:
        find = ["progon_snet_cfg=%s" % quote([given_config])]
    else:
        find = ["progon_snet_cfg=",
                "for progon_f in %s; do if [ -f \"$progon_f\" ]; then progon_snet_cfg=$progon_f; break; fi; done"
                % " ".join(CONFIG_NAMES)]
    record = quote([ctx.report_dir + "/" + CONFIG_RECORD])
    copy = quote([ctx.report_dir + "/" + CONFIG_COPY])
    return find + [
        "progon_snet_flat=",
        "progon_snet_cfgwhy=",
        'if [ -n "$progon_snet_cfg" ]; then',
        '  case "$progon_snet_cfg" in *.json) ;; *) progon_snet_cfgwhy="the config $progon_snet_cfg is not JSON, which'
        ' progon reads" ;; esac',
        '  if [ -z "$progon_snet_cfgwhy" ] && ! progon_snet_flat=$(tr -d \'\\r\\n\' < "$progon_snet_cfg" 2>/dev/null);'
        ' then progon_snet_flat=; progon_snet_cfgwhy="the config $progon_snet_cfg cannot be read"; fi',
        'fi',
        "if [ -z \"$progon_snet_cfg\" ]; then printf 'none\\n' > %s" % record,
        "elif [ -L \"$progon_snet_cfg\" ]; then printf 'skipped: a symbolic link\\n' > %s" % record,
        "elif [ ! -f \"$progon_snet_cfg\" ]; then printf 'skipped: no such regular file\\n' > %s" % record,
        'else',
        '  progon_snet_root=$(cd %s 2>/dev/null && pwd -P) || progon_snet_root=' % quote([root]),
        '  progon_snet_dir=$(cd "$(dirname -- "$progon_snet_cfg")" 2>/dev/null && pwd -P) || progon_snet_dir=',
        '  case "$progon_snet_dir/" in',
        '    "$progon_snet_root"/*)',
        # one name of the file only: a hard link may be another file's content under the name of the config
        '      if [ "$(ls -ld -- "$progon_snet_cfg" 2>/dev/null | awk \'{ print $2 }\')" = 1 ]; then',
        '        progon_snet_size=$(wc -c < "$progon_snet_cfg" 2>/dev/null | tr -d \' \')',
        '      else progon_snet_size=linked; fi ;;',
        '    *) progon_snet_size=outside ;;',
        '  esac',
        '  if [ -z "$progon_snet_root" ]; then progon_snet_size=outside; fi',
        '  case "$progon_snet_size" in',
        "    outside) printf 'skipped: not a file of the project\\n' > %s ;;" % record,
        "    linked) printf 'skipped: a file of several hard links\\n' > %s ;;" % record,
        "    ''|*[!0-9]*) printf 'skipped: it cannot be read\\n' > %s ;;" % record,
        '    *) if [ "$progon_snet_size" -gt %d ]; then printf \'skipped: over %d bytes\\n\' > %s'
        % (CONFIG_COPY_LIMIT, CONFIG_COPY_LIMIT, record),
        "       elif cp \"$progon_snet_cfg\" %s 2>/dev/null; then printf 'copied %%s\\n' \"$progon_snet_cfg\" > %s"
        % (copy, record),
        "       else printf 'skipped: it cannot be copied\\n' > %s; fi ;;" % record,
        '  esac',
        'fi',
    ]


def channel_lines(profile, selection, ctx, output, after_config=()):
    """Shell lines before Stryker.NET: the channel decision into progon-channel.txt and, when enabled, the xdg-open stub
    ($progon_snet_path), the arguments of the HTML reporter ($progon_snet_args) and the background reader of the
    report's events ($progon_snet_channel). The channel needs Stryker.NET's own reporters (a --reporter of the command
    line replaces the config's), a dotnet-stryker version progon reads (`dotnet tool list --local`, from workdir) and
    curl; anything else runs as before, with the reason. `after_config`: lines that read the config ($progon_snet_flat)
    and may stop the run, so they come before the reader starts."""
    channel = ctx.report_dir + "/" + CHANNEL_FILE
    lines = ['progon_snet_args=', 'progon_snet_path=$PATH', 'progon_snet_channel=']
    given = list(profile.options["command"]) + list(profile.options["args"])
    config = selection.get("config_channel") or {}
    refused = None
    own = _given(given, REPORTER_OPTION) or _given(given, OPEN_REPORT_OPTION)
    if own:
        refused = "the profile's command line sets %s" % own.split(":", 1)[0].split("=", 1)[0]
    elif config.get("reporters") or config.get("open_report"):
        refused = "the project's config sets %s" % ("reporters" if config.get("reporters") else "open-report")
    elif list(profile.options["command"]) != ["dotnet", "stryker"]:
        refused = "the command is not `dotnet stryker`, whose version progon reads"
    lines += config_lines(profile, selection, ctx) + list(after_config)
    if refused:
        return lines + ["printf '%%s\\n' %s > %s" % (quote(["disabled: " + refused]), quote([channel]))]
    start, events, log, headers = (ctx.report_dir + "/" + name for name in (START_HTML, EVENTS, CHANNEL_LOG,
                                                                             CHANNEL_HEADERS))
    versions = "|".join(SUPPORTED_VERSIONS)
    # Any "reporters" or "open-report" in the config, even in a comment, turns the channel off; so does a config
    # progon cannot read (config_lines): the run as before.
    effective = [
        "progon_snet_own=",
        'case "$progon_snet_flat" in *\'"reporters"\'*|*\'"open-report"\'*) progon_snet_own="the config'
        ' $progon_snet_cfg sets reporters of its own" ;; esac',
        'if [ -z "$progon_snet_own" ] && [ -n "$progon_snet_cfgwhy" ]; then progon_snet_own=$progon_snet_cfgwhy; fi',
    ]
    return lines + effective + [
        'progon_snet_version=$(dotnet tool list --local 2>/dev/null | awk \'$1 == "dotnet-stryker" { print $2; exit }\')',
        'if [ -n "$progon_snet_own" ]; then',
        '  printf \'disabled: %%s\\n\' "$progon_snet_own" > %s' % quote([channel]),
        'elif ! command -v curl >/dev/null 2>&1; then',
        "  printf 'disabled: curl is not in the image\\n' > %s" % quote([channel]),
        'else case "$progon_snet_version" in',
        '  %s)' % versions,
        '    mkdir -p "$W/progon-bin" && printf \'#!/bin/sh\\nexit 0\\n\' > "$W/progon-bin/xdg-open" && '
        'chmod +x "$W/progon-bin/xdg-open"',
        '    progon_snet_args="--reporter html --open-report:html"; progon_snet_path="$W/progon-bin:$PATH"',
        '    printf \'enabled\\n\' > %s' % quote([channel]),
        # the first report, whole, names the port of its events; a copy is kept: the last report replaces it. It
        # is the one HTML file of the output's reports, whatever the config names it (report-file-name), a hidden
        # one too (`.custom` names `.custom.html`, `.json` an empty name: `.html`, `..json` names `..html`)
        '    ( progon_port=',
        '      while [ -z "$progon_port" ]; do',
        '        progon_loop_bound %s' % loop_log("channel"),
        '        for progon_h in %s; do' % " ".join(quote([output]) + "/reports/" + pattern
                                                     for pattern in ("*.html", ".?*.html", ".html", "..html")),
        '          if [ -f "$progon_h" ] && grep -q "</html>" "$progon_h" 2>/dev/null; then',
        '            progon_port=$(sed -n \'s/.*sse="http:\\/\\/localhost:\\([0-9][0-9]*\\)\\/".*/\\1/p\''
        ' "$progon_h" | head -n 1)',
        '            if [ -n "$progon_port" ]; then cp "$progon_h" %s; break; fi' % quote([start]),
        '          fi',
        '        done',
        '        [ -n "$progon_port" ] || sleep 1',
        '      done',
        # -D: the response's headers as they come, the proof the reader was answered; the first connection's only
        # (curl empties the file as it starts a transfer: a later one would erase what the first was answered)
        '      progon_hdr=%s' % quote([headers]),
        '      while :; do',
        '        progon_loop_bound %s' % loop_log("channel"),
        '        printf \'connect %%s\\n\' "$(date -u +%%s)" >> %s' % quote([log]),
        '        curl -sN -D "$progon_hdr" "http://localhost:$progon_port/" >> %s 2>/dev/null &' % quote([events]),
        '        echo $! > "$W/progon-curl.pid"',
        '        progon_hdr=/dev/null',
        '        wait $!',
        '        printf \'exit %%s %%s\\n\' "$?" "$(date -u +%%s)" >> %s' % quote([log]),
        '        sleep 1',
        # not on the runner's output, as the monitor's: its `sleep` would hold that open after it
        '      done ) %s &' % loop_output("channel"),
        '    progon_snet_channel=$! ;;',
        "  *) printf 'disabled: dotnet-stryker %%s is not a version whose report progon reads on the way (%s)\\n' "
        '"${progon_snet_version:-of an unknown version}" > %s ;;' % (", ".join(SUPPORTED_VERSIONS), quote([channel])),
        'esac; fi',
    ]


SSE_LINE_RE = re.compile(r"\r\n|\n|\r")
EVENT_ID_RE = re.compile(r'"id"\s*:\s*"([^"]+)"')


def read_events(path):
    """The server-sent events Stryker.NET's HTML report sends, as the WHATWG rules read them (a line ends with CRLF,
    LF or CR; an empty line dispatches the event; Stryker.NET mixes CRLF and LF): ([(event, data)], the ids of an event
    cut off before its end, how many such events name no id)."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], set(), 0
    parts = SSE_LINE_RE.split(text)
    remainder = parts.pop()  # after the last line end: a line not finished
    frames, event, data, cut, unreadable = [], None, [], set(), 0
    for line in parts:
        if line == "":
            if data:
                frames.append((event or "message", "\n".join(data)))
            event, data = None, []
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data or remainder or event:
        found = EVENT_ID_RE.search("\n".join(data + [remainder]))
        if found:
            cut.add(found.group(1))
        else:
            unreadable += 1
    return frames, cut, unreadable


def _start_report(path):
    """The `app.report` object of Stryker.NET's HTML report. ValueError when the page has none or it is cut."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    index = text.find("app.report = ")
    if index < 0:
        raise ValueError("no app.report in it")
    document, _ = json.JSONDecoder().raw_decode(text, index + len("app.report = "))
    return document


STOP_EXIT = 143  # the status `wait` gives for curl ended by TERM, which the runner's stop sends its session


def channel_whole(path, headers, stopped_at=None):
    """Whether the reader of the events held one connection from its start to the end of the run: exactly one
    `connect` and no `exit` (curl ended while Stryker.NET still sent; a reconnection may miss the event that was on
    its way), and the server answered it (`headers`: a 2xx status line; `connect` is written before curl starts).
    Stryker.NET keeps the events until a reader connects, so a late connection loses none. No log: the reader never
    connected.

    A run stopped (its timeout, a cancel: `stopped_at`, the epoch of the runner's stop file) sends curl TERM together
    with Stryker.NET, and the reader may still write that curl ended: an `exit 143` (TERM) at or after the stop is the
    stop's, not a break, and what the log has after it comes after the stop too. Before it, the one `connect`. Another
    signal (a KILL for memory: 137) or curl's own end stays a break, at the stop too: nothing shows it was the stop's.
    `headers` are the first connection's (the reader gives a later one none)."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
        status = Path(headers).read_text(encoding="utf-8", errors="replace").split(None, 2)
    except OSError:
        return False
    answered = len(status) >= 2 and status[0].startswith("HTTP/") and status[1].startswith("2")
    entries = [line.split() for line in text.splitlines() if line.strip()]
    if stopped_at is not None:
        for index, entry in enumerate(entries):
            if entry[0] == "exit" and _stop_exit(entry, stopped_at):
                entries = entries[:index]  # the reader up to the stop
                break
    return answered and [entry[0] for entry in entries] == ["connect"]


def _stop_exit(entry, stopped_at):
    """Whether `exit <status> <epoch>` of the reader's log is curl ended by the TERM of the run's stop at `stopped_at`."""
    try:
        return len(entry) == 3 and int(entry[1]) == STOP_EXIT and int(entry[2]) >= int(stopped_at)
    except ValueError:
        return False


def report_name_of_run(report_dir):
    """The name the config the run's Stryker.NET read gave its reports, read in the runner's copy of it (CONFIG_COPY,
    a file of the project like any other of the results) as Stryker.NET 5.2.0 reads it: JSON (UTF-8, a byte order mark
    skipped, as its StreamReader does) with comments skipped, the `report-file-name` of the root's `stryker-config`
    object only, normalized as its ReportFileNameInput does (`report_file_name`); `mutation-report` without the key,
    and without a config (the runner's record CONFIG_RECORD says `none`: the one thing progon reads in it). None when
    it is not known: a config without its copy (one not copied, a run of an earlier progon), a YAML config (progon
    has no YAML reader), one that is not such JSON, or a value Stryker.NET would refuse. Whether the name may name a
    file is `pick_json_report`'s to say."""
    try:
        with open(Path(report_dir) / CONFIG_COPY, encoding="utf-8-sig") as handle:
            document = read_json_config(handle.read(CONFIG_COPY_LIMIT + 1))
    except FileNotFoundError:
        try:
            with open(Path(report_dir) / CONFIG_RECORD, "rb") as handle:
                record = handle.read(64)  # `none` is all it may say; more is not it
        except OSError:
            return None
        return HTML_DEFAULT_NAME if record == b"none\n" else None  # Stryker.NET ran without a config
    except (OSError, ValueError):
        return None
    section = document.get("stryker-config") if isinstance(document, dict) else None
    if not isinstance(section, dict):
        return None  # Stryker.NET refuses a config without it
    return report_file_name(section.get("report-file-name"))


def report_file_name(value):
    """The name of the reports for a config's `report-file-name`, as Stryker.NET 5.2.0's ReportFileNameInput makes it:
    none or blank, `mutation-report`; an extension .json or .html taken out (every `.json` or `.html` of the name, as
    its String.Replace does), which may leave it empty (`.json` names `.json` and `.html`). None for a value it
    refuses: not a string, or a character no file name has on Linux."""
    if value is None:
        return HTML_DEFAULT_NAME
    if not isinstance(value, str):
        return None
    if not value.strip():
        return HTML_DEFAULT_NAME
    if "/" in value or "\0" in value:
        return None
    dot = value.rfind(".")
    extension = value[dot:] if dot >= 0 else ""
    if extension == ".json":
        value = value.replace(".json", "")
    elif extension == ".html":
        value = value.replace(".html", "")
    return value


def pick_json_report(reports, name):
    """(the file name of Stryker.NET's JSON report in its reports directory `reports`, or None; why there is none, or
    None). With the name the run's config gave the reports: `<name>.json`, whatever else is there, so another file is
    never read in its place. Without one: the one JSON file there of the mutation-testing-elements schema (an object
    with `files`; another reporter's JSON, such as gitlab_quality.json, is not one), else the default name. Several
    are not told apart: only their count is said, the names stay in the results. A name that is no plain name of a
    file in `reports` (`report_name_ok`) is none: no file outside it is ever opened."""
    if name is not None and report_name_ok(name):
        return name + ".json", None
    try:
        candidates = sorted(path for path in Path(reports).glob("*.json") if path.is_file())
    except OSError:
        candidates = []
    found = [path.name for path in candidates if _mte_document(path)]
    if len(found) > 1:
        return None, ("%d JSON reports of the mutation-testing-elements schema, and no name of the reports progon could "
                      "read in the config: which one is this run's is not known" % len(found))
    return (found[0] if found else HTML_DEFAULT_NAME + ".json"), None


def report_name_ok(name):
    """Whether `name` names a file of the reports directory itself by `<name>.json` (`<name>.html`): a string with no
    `/`, `\\` or NUL; `.` and `..` are names too (`..json`, `...json`, as Stryker.NET writes them). The one check of
    every name of the reports progon reads."""
    return isinstance(name, str) and not any(c in name for c in "/\\\0")


def _mte_document(path):
    """Whether the file holds a JSON object with a `files` object, as a mutation-testing-elements report does."""
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return False
    return isinstance(document, dict) and isinstance(document.get("files"), dict)


def json_report_path(report_dir):
    """(the path of Stryker.NET's JSON report relative to `report_dir`, or None; why there is none to read, or None):
    `pick_json_report` in progon's --output, with the name the config of the run gives (`report_name_of_run`)."""
    found, why = pick_json_report(Path(report_dir) / REPORTS, report_name_of_run(report_dir))
    return (REPORTS + "/" + found if found else None), why


def read_counter(path, reason):
    """The live counter (`done<TAB>total<TAB>survived`) of a run without a report: K of M, no mutant; None when there
    is no counter either."""
    try:
        fields = Path(path).read_text(encoding="utf-8").strip().split("\t")
        done, total = int(fields[0]), int(fields[1]) if len(fields) > 1 and fields[1] else None
    except (OSError, ValueError, IndexError):
        return None
    return model.new_mutation("stryker-net", [], model.COUNTER, "counter", plan_size=total, done=done,
                              incomplete_reason=reason)


def read_live(report_dir, export):
    """A run without Stryker.NET's JSON report: the mutants of the first HTML report (all of the plan: Pending the
    ones to test), each Pending one given the status of its event. None when there is no first report."""
    path = report_dir / START_HTML
    if not path.is_file():
        return None
    problems = []
    try:
        document = _start_report(path)
        # each mutant keeps its `_place` (the plan's location and the file's source): the status comes from the
        # events, the material from the plan, fingerprinted as the JSON report's (`fingerprint`)
        mutants, records, nameless = mte_mutants(document, START_HTML, lambda key, mutant: posixpath.normpath(key))
    except (OSError, ValueError) as exc:
        return model.new_mutation("stryker-net", [], model.NONE, "per-mutant",
                                  incomplete_reason="the first HTML report cannot be read: %s" % exc)
    changed = changed_inputs(export, report_dir, [START_HTML, EVENTS, CHANNEL_LOG, CHANNEL_HEADERS])
    if changed:
        # read while the runner still wrote them: what they hold is not known to be whole
        problems.append("changed while it was read: %s" % ", ".join(changed))
    plan = [m for m in mutants if m["status"] != "Ignored"]
    # a record of the plan that cannot be read: its mutant's result is lost (one of no id is not listed: unlisted)
    lost = {m["id"] for m in mutants if m.get("pendingReason")}
    if records:
        problems.append(unreadable_reason(records, "the first HTML report"))
    frames, cut, unreadable = read_events(report_dir / EVENTS)
    known = {m["id"] for m in mutants}
    tested = {}
    for event, data in frames:
        if event != "mutant-tested":
            continue
        try:
            item = json.loads(data)
            key, status = str(item["id"]), item["status"]
        except (ValueError, KeyError, TypeError):
            found = EVENT_ID_RE.search(data)
            if found:
                cut.add(found.group(1))
            else:
                unreadable += 1
            continue
        if item["id"] is None or key not in known:
            # an event of no mutant of the first report (no id, an empty or a foreign one): whose result it was is
            # not known
            unreadable += 1
            continue
        tested.setdefault(key, []).append((status, item.get("statusReason")))
    ids = [m["id"] for m in mutants]
    if len(set(ids)) != len(ids):
        # an event could not be told which mutant it is
        return model.new_mutation("stryker-net", [], model.COUNTER, "counter", plan_size=len(plan) + nameless,
                                  done=len(set(tested) | cut),
                                  incomplete_reason="the ids of the first HTML report repeat: only a count is kept",
                                  unreadable=unreadable + records)
    if not any(m["status"] == "Pending" for m in mutants):
        problems.append("the JSON report is missing: read from the last HTML report")
    # a connection log read while it changed does not show the channel whole
    # an event that could not be read, its mutant not known, may be any mutant's: no gap can be ruled out then
    # ... and the events must be there to be read: an answer with no readable file of them shows no gap ruled out
    events_read = (report_dir / EVENTS).is_file() and os.access(report_dir / EVENTS, os.R_OK)
    stop = read_stop(report_dir.parent / "progon")
    whole = (channel_whole(report_dir / CHANNEL_LOG, report_dir / CHANNEL_HEADERS, stop[0] if stop else None)
             and not changed and not unreadable and events_read)
    if not whole:
        problems.append("the channel of events was late or broken: a mutant without its event may have been tested")
    # Stryker.NET says when a mutant's test run ends, never when one starts, may test several mutants in one test
    # session, and sends results it queued while no reader was connected; the stop reaches curl and Stryker.NET
    # together: some mutants without an event may have been under test, or had a result on its way, at the stop
    caveat = whole and bool(stop)
    for mutant in mutants:
        if mutant["status"] != "Pending" or mutant["id"] in lost:
            continue
        results = tested.get(mutant["id"], [])
        statuses = {status for status, _ in results}
        if mutant["id"] in cut or len(statuses) > 1 or (statuses and not statuses <= set(model.MUTANT_STATUSES)):
            mutant["pendingReason"] = "result lost"
        elif statuses and statuses != {"Pending"}:
            mutant["status"] = statuses.pop()
            if results[-1][1]:
                mutant["statusReason"] = results[-1][1]
        else:
            # with the channel whole from the start an untested mutant has no event; with gaps its result is not known
            mutant["pendingReason"] = "not reached" if whole else "result lost"
    if caveat and any(m.get("pendingReason") == "not reached" for m in mutants):
        # said only when a mutant is left not reached; no bound: neither the concurrency nor the data gives one
        problems.append("the run was stopped: some of the mutants not reached may have been under test, or had a "
                        "result on its way, at the stop")
    pending = any(m["status"] == "Pending" for m in mutants)
    return model.new_mutation(
        "stryker-net", mutants, model.PARTIAL if pending or problems else model.COMPLETE, "per-mutant",
        plan_size=len(plan) + nameless, unreadable=unreadable + records, unlisted=nameless,
        incomplete_reason="; ".join(problems) or "the run ended before Stryker.NET's JSON report: read from its HTML "
                                                 "report and its events")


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
    """{snapshot-relative path: local path} of the profile's sources; {} for a profile without them. A config that is
    a symlink is one of them when it names a file the snapshot takes, as in the snapshot, which keeps the link:
    Stryker.NET reads what it names. One that names a file left out of the snapshot (or nothing) is none."""
    from ..snapshot import snapshot_files, snapshot_links
    sources = getattr(profile, "sources", None)
    if not sources:
        return {}
    files = snapshot_files(sources)
    found = snapshot_links(sources)
    for name in found:
        if posixpath.basename(name) in CONFIG_NAMES:
            target = _link_target(name, files, found)
            if target is not None:
                files[name] = files[target]
    return files


def _link_target(name, files, found):
    """The snapshot-relative name of the file of `files` the link `name` names, through links of `found` ({name:
    local path}) on the way, by their text (as the run's tree resolves them); None when it names none of them."""
    for _ in range(40):  # the kernel's limit of links on a path
        try:
            target = os.readlink(found[name])
        except OSError:
            return None
        if target.startswith("/"):
            return None  # outside the tree: the snapshot refuses it
        name = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
        if name in files:
            return name
        if name not in found:
            return None
    return None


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


def _project_counts(files):
    """{repository-relative directory ("" for the root): how many project files it holds}."""
    counts = {}
    for name in files:
        if name.endswith(PROJECT_FILES):
            directory = posixpath.dirname(name)
            counts[directory] = counts.get(directory, 0) + 1
    return counts


MSBUILD_FILES = (".props", ".targets")


def _xml_items(local, tag):
    """The `Include` values of the `tag` items of an MSBuild file (`local`), read with an XML parser (any quotes, any
    encoding the file declares, entities expanded); ValueError when it is not XML."""
    import xml.etree.ElementTree as ElementTree
    try:
        data = Path(local).read_bytes()
    except OSError:
        return []  # not there to read: MSBuild cannot build with it either
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ValueError(str(exc)) from None
    return [element.get("Include") for element in root.iter()
            if element.tag.rpartition("}")[2] == tag and element.get("Include") is not None]


def _msbuild_item(directory, value):
    """One item of an `Include` as a repository-relative path or MSBuild wildcard (`%xx` unescaped, `\\` as `/`);
    None for one progon cannot resolve (a property or item reference, a path outside the repository)."""
    value = re.sub(r"%([0-9A-Fa-f]{2})", lambda match: chr(int(match.group(1), 16)), value.strip())
    value = value.replace("\\", "/")
    if not value or "$(" in value or "@(" in value or "%(" in value or value.startswith("/"):
        return None
    resolved = posixpath.normpath(posixpath.join(directory, value))
    return None if resolved == ".." or resolved.startswith("../") else resolved


def _msbuild_matches(item, path):
    """Whether the MSBuild item `item` (a path, or a wildcard with `*`, `?`, `**`) takes `path`; every other character,
    `[` and `]` among them, is itself."""
    if "*" not in item and "?" not in item:
        return item == path
    out, index = [], 0
    while index < len(item):
        if item.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif item.startswith("**", index):
            out.append(".*")
            index += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(item[index], re.escape(item[index])))
            index += 1
    return bool(re.fullmatch("".join(out), path))


def _compile_links(files):
    """({project directory: [item]}, [what progon cannot tell]): the `<Compile Include>` items of the project files
    of the sources (`files`: {name: local path}), and the reasons the compile items of some project may be more than
    those: a project file that is not XML, an item with a property or item reference, compile items in a
    `.props`/`.targets` file (imported by projects, `Directory.Build.props` among them)."""
    links, unknown = {}, []
    for name, local in sorted(files.items()):
        if not name.endswith(PROJECT_FILES + MSBUILD_FILES):
            continue
        try:
            values = _xml_items(local, "Compile")
        except ValueError as exc:
            if name.endswith(PROJECT_FILES):
                unknown.append("%s is not XML progon can read (%s)" % (name, exc))
            continue
        if name.endswith(MSBUILD_FILES):
            if values:
                unknown.append("%s has compile items" % name)
            continue
        directory = posixpath.dirname(name)
        for value in values:
            for piece in value.split(";"):
                if not piece.strip():
                    continue
                item = _msbuild_item(directory, piece)
                if item is None:
                    unknown.append("%s includes %s" % (name, piece.strip()))
                else:
                    links.setdefault(directory, []).append(item)
    return links, unknown


def _target_weights(targets, profile, files):
    """The `--split` units of named targets (repository-relative, as check_targets gives them): a glob weighs the lines
    of the product's source files it takes (`_product_candidates`) less those a `!` glob without spans excludes, each
    file once in a run; a target with `{a..b}` spans, the lines of its file the spans overlap. None (not known) for a
    target that takes no such file, or whose file is not text Stryker.NET reads the same way. `!` targets are no unit:
    every part keeps them."""
    names = sorted(files)
    candidates = _product_candidates(names, profile, files)
    exclusions = [t for t in targets if t.startswith("!") and not CHARACTER_SPAN_RE.search(t)]
    units = []
    for target in dict.fromkeys(t for t in targets if not t.startswith("!")):
        if CHARACTER_SPAN_RE.search(target):
            path = _target_path(target)
            try:
                lines = span_lines(Path(files[path]).read_bytes(), _pattern_spans(target)) if path in files else []
            except (OSError, ValueError):
                lines = []
            weight = sum(last - first + 1 for first, last in lines)
            units.append((target, weight, {path: lines}) if lines else (target, None))
            continue
        covers = {}
        for name in names:
            if name in candidates and glob_matches(target, name) and not any(glob_matches(x, name) for x in exclusions):
                try:
                    covers[name] = len(targets_module.text_lines(Path(files[name]).read_bytes()))
                except OSError:
                    covers = None
                    break
        units.append((target, sum(covers.values()), covers) if covers else (target, None))
    return units


def span_lines(data, spans):
    """The inclusive line ranges of a file's bytes `data` that Stryker.NET spans [(start, end)] overlap, counted as
    `character_spans` counts positions (UTF-16 code units, each line with its `\\n`). ValueError when the file is not
    text Stryker.NET reads the same way."""
    mark, encoding = next(((m, name) for m, name in BYTE_ORDER_MARKS if data.startswith(m)), (b"", "utf-8"))
    text = data[len(mark):].decode(encoding)
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    taken, begin = [], 0
    for number, line in enumerate(lines, 1):
        stop = begin + _utf16_units(line) + 1
        if any(start < stop and end > begin for start, end in spans):
            if taken and taken[-1][1] == number - 1:
                taken[-1][1] = number
            else:
                taken.append([number, number])
        begin = stop
    return taken


def _product_candidates(paths, profile, local):
    """Those of the repository-relative `paths` that may be the product's source (`changed_sources`): `.cs`/`.fs`, not
    under obj/ or bin/, and not certainly a test project's. `local`: the sources' files {name: local path}."""
    projects = _project_counts(local)
    links, unknown = _compile_links(local)
    tests = test_project_dirs(profile, local)
    found = set()
    for path in paths:
        owner = _owner(path, projects)
        if not path.endswith(SOURCE_EXTENSIONS) or set(path.split("/")) & BUILD_DIRS:
            continue
        if (owner is not None and projects[owner] == 1 and owner in tests and not unknown
                and not _linkers(path, owner, links)):
            continue  # certainly a test project's file: no other project compiles it
        found.add(path)
    return found


def _linkers(path, owner, links):
    """The directories of the projects other than the file's own whose `<Compile Include>` takes `path`."""
    return sorted(d for d, items in links.items() if d != owner and any(_msbuild_matches(i, path) for i in items))


def _glob_literal(path):
    """`path` as a file glob of Stryker.NET (DotNet.Globbing) that matches that path only: its glob characters as
    one-character classes."""
    return "".join("[%s]" % char if char in "[]*?{}" else char for char in path)


def _target_path(target):
    """The path of a target of a diff run, its spans left out (a path may hold `{` itself)."""
    return CHARACTER_SPAN_RE.sub("", target)


def _path_forms(path, projects, links, tests=(), unknown=()):
    """[(form, names)]: the paths Stryker.NET may know a file by, in the project that compiles it, each with the names
    its mutate filter matches (the full path and the path from that project). In its own project, the file's path;
    in a project that includes it from elsewhere (`<Compile Include="../Shared/X.cs">`), that project's directory
    joined with the relative path, not normalized (`Calc/../Shared/X.cs`), as Stryker.NET 5.1.0 has it. A file in no
    project directory that no project file names (an include through an MSBuild property, a props file) may be any
    project's: every project directory's form; and so is any file when some compile items cannot be told
    (`unknown`, `_compile_links`). A test project's own form is left out (`tests`: its directories): Stryker.NET
    mutates the product, not the test project."""
    owner = _owner(path, projects)
    forms = []
    if owner is not None and not (owner in tests and projects[owner] == 1):
        forms.append((path, ("/work/repo/" + path, path[len(owner) + 1:] if owner else path)))
    linkers = _linkers(path, owner, links)
    if unknown or (owner is None and not linkers):
        linkers = sorted(set(linkers) | {d for d in projects if d and d != owner})
    for directory in linkers:
        relative = posixpath.relpath(path, directory or ".")
        form = directory + "/" + relative if directory else path
        forms.append((form, ("/work/repo/" + form, relative)))
    if not forms and not projects:
        forms.append((path, ("/work/repo/" + path, path)))  # no project file in the sources: nothing to tell
    return forms


def _part_sums(selection):
    """The checksums of the files whose spans are this selection's (a part's own, not its group's)."""
    sums = (selection.get("since") or {}).get("span_sums") or {}
    own = {_target_path(t) for t in selection.get("targets") or [] if not t.startswith("!")}
    return {path: value for path, value in sums.items() if path in own}


def _owner(path, projects):
    """The directory of the project `path` belongs to: the deepest one of `projects` it lies in; None for none."""
    owners = [d for d in projects if d == "" or path.startswith(d + "/")]
    return max(owners, key=len) if owners else None


def test_project_dirs(profile, files):
    """The directories of the run's test projects, as Stryker.NET takes them: the args' `--test-project`/`-tp`
    (which replace the config's list), else the config's `test-projects` (paths relative to workdir); in solution mode
    (`run_solution`) the solution's test projects (`is_test_project`); else the workdir itself when a project file lies
    directly in it (Stryker.NET then runs in that test project). Empty when none can be told: every project's source
    file is then the product's. A config that cannot be read is refused."""
    declared, _ = option_values(profile.options.get("args") or [], TEST_PROJECT_OPTION)
    if not declared:
        name, path = project_config(profile, files)
        if name is not None:
            declared = [p for p in read_project_config(name, path).get("test-projects") or [] if isinstance(p, str)]
    if declared:
        found = set()
        for project in declared:
            clean = _workdir_name(profile, project)
            if clean is None:
                continue
            directory = posixpath.dirname(clean) if clean.endswith(PROJECT_FILES) else clean
            found.add("" if directory in ("", ".") else directory)
        return found
    root = _source_root(files)
    solution = run_solution(profile, files, root) if root is not None else None
    if solution is not None:
        # solution mode (a project file next to the solution is a product): the solution's test projects
        from .dotnet import solution_projects
        try:
            members = solution_projects(solution, root)
        except (UsageError, SyntaxError, OSError):
            return set()
        return {posixpath.dirname(m.resolve().relative_to(root.resolve()).as_posix()) for m in members
                if root.resolve() in m.resolve().parents and m.is_file() and is_test_project(m, root)}
    workdir = targets_module.workdir_prefix(profile).rstrip("/")
    if any(posixpath.dirname(name) == workdir and name.endswith(PROJECT_FILES) for name in files):
        return {workdir}
    return set()


def run_test_projects(profile, files, src):
    """The test project files Stryker.NET 5.2.0 takes for the run (local paths), as far as progon can tell; empty when
    it cannot. Its solution is the one of `--solution`/`-s` (args or command), else the config's `solution`, else the
    one `.sln`/`.slnx` in `workdir`; the run is in solution mode when that solution lies in `workdir` itself
    (Stryker.NET's IsSolutionContext; it then refuses `--test-project`): its products are the solution's projects that
    are no test projects, those the `--project`/`-p` filter keeps (args or command, else the config's `project`: a part
    of the project file's container path, any case). Else target-project mode: its test projects are the args'
    `--test-project`/`-tp`, else the config's `test-projects` (a project file, or a directory with one
    `.csproj`/`.fsproj`), else the one project file in `workdir`; its candidates are what they reference, those the
    filter keeps (without one, with test projects named, the project file of `workdir` when it is none of them), and
    Stryker.NET mutates one: the only one, else the one every test project references, else it stops (progon decides
    nothing then). Either way the run's test projects are those that reference (an unconditional ProjectReference) a
    product it mutates; one that references none is not known to be in the run (Stryker.NET may match it by an
    assembly reference) and is left out. Paths are relative to `workdir`, as Stryker.NET reads them. `files`: the
    snapshot's files; `src`: its directory."""
    from .dotnet import solution_projects
    given_options = list(profile.options.get("command") or []) + list(profile.options.get("args") or [])
    name, path = project_config(profile, files)
    section = read_project_config(name, path) if name is not None else {}

    def local(given):
        clean = _workdir_name(profile, given.replace("\\", "/"))
        return None if clean is None else (src / clean if clean not in ("", ".") else src)

    known = {Path(p).resolve() for p in files.values()}

    def own(directory, suffixes):
        # the snapshot's files only (a local tree may hold others)
        return sorted(p for p in directory.iterdir() if p.resolve() in known and p.name.endswith(suffixes)) \
            if directory is not None and directory.is_dir() else []

    def is_test(project):
        return is_test_project(project, src)

    def kept(products, fragment):
        # Stryker.NET matches the filter against the project file's path in the container
        return [p for p in products if fragment is None or fragment.replace("\\", "/").lower() in
                ("/work/repo/" + p.resolve().relative_to(src.resolve()).as_posix()).lower()]

    workdir = local(".") or src
    wanted = option_values(given_options, SOURCE_PROJECT_OPTION)[0] or (
        [section["project"]] if isinstance(section.get("project"), str) else [])
    fragment = wanted[-1] if wanted else None
    solution = run_solution(profile, files, src)
    if solution is not None:
        try:
            members = solution_projects(solution, src)
        except (UsageError, SyntaxError, OSError):
            # a solution progon cannot read (its error names the dotnet adapter's options): Stryker.NET's build says why
            return []
        roles = [(member, is_test(member)) for member in members if member.is_file()]
        if any(test is None for _, test in roles):
            return []  # a project progon cannot read or tell test from product: it decides nothing
        tests = [m for m, test in roles if test]
        selected = {p.resolve() for p in kept([m for m, test in roles if test is False], fragment)}
        references = {t: set(_project_references(t, src)) for t in tests}
        if any(None in refs for refs in references.values()):
            return []  # a reference progon cannot resolve: it cannot tell what the run tests
        return [t for t in tests if selected & references[t]]
    declared, _ = option_values(profile.options.get("args") or [], TEST_PROJECT_OPTION)
    if not declared:
        declared = [p for p in section.get("test-projects") or [] if isinstance(p, str)]
    tests = []
    if declared:
        for target in filter(None, map(local, declared)):
            projects = [target] if target.is_file() else own(target, (".csproj", ".fsproj"))
            tests += projects if len(projects) == 1 else []
        mine = own(workdir, (".csproj", ".fsproj"))
        if fragment is None and len(mine) == 1 and mine[0].resolve() not in {t.resolve() for t in tests}:
            fragment = "/work/repo/" + mine[0].resolve().relative_to(src.resolve()).as_posix()
    else:
        tests = own(workdir, (".csproj", ".fsproj"))
        tests = tests if len(tests) == 1 else []
    references = {t: set(_project_references(t, src)) for t in tests}
    if any(None in refs for refs in references.values()):
        return []  # a reference progon cannot resolve: it cannot tell what Stryker.NET mutates
    candidates = kept(sorted({r for refs in references.values() for r in refs
                              if src.resolve() in r.parents and r.is_file() and is_test(r) is False}), fragment)
    if len(candidates) > 1:
        candidates = [c for c in candidates if all(c.resolve() in refs for refs in references.values())]
    if len(candidates) != 1:
        return []  # Stryker.NET stops: no project, or several, to mutate
    product = candidates[0].resolve()
    return [t for t in tests if product in references[t]]


def run_solution(profile, files, src):
    """The solution of Stryker.NET's solution mode (a local path), or None for target-project mode: the solution of
    `--solution`/`-s` (args or command), else of the config's `solution`, else the one `.sln`/`.slnx` of the snapshot
    in `workdir`, when it lies in `workdir` itself (Stryker.NET's IsSolutionContext). `files`: the snapshot's files
    {name: local path}; `src`: the local directory they lie in."""
    given_options = list(profile.options.get("command") or []) + list(profile.options.get("args") or [])
    name, path = project_config(profile, files)
    section = read_project_config(name, path) if name is not None else {}
    workdir_name = targets_module.workdir_prefix(profile).rstrip("/")
    workdir = src / workdir_name if workdir_name else src
    named = option_values(given_options, SOLUTION_OPTION)[0] or (
        [section["solution"]] if isinstance(section.get("solution"), str) else [])
    if named:
        clean = _workdir_name(profile, named[-1].replace("\\", "/"))
        solution = None if clean is None else src / clean
    else:
        solutions = [n for n in files if posixpath.dirname(n) == workdir_name and n.endswith((".sln", ".slnx"))]
        solution = src / solutions[0] if len(solutions) == 1 else None
    if solution is not None and solution.is_file() and solution.parent.resolve() == workdir.resolve():
        return solution
    return None


def _source_root(files):
    """The local directory the snapshot's `files` {name: local path} lie in (each name under it), or None when they
    do not share one (sources placed under other names)."""
    roots = set()
    for name, path in files.items():
        local = Path(path).as_posix()
        if not local.endswith("/" + name):
            return None
        roots.add(local[:-len(name) - 1])
    return Path(roots.pop()) if len(roots) == 1 else None


def _conditional(element, ancestors):
    """Whether an MSBuild element is under a condition: a Condition on it or around it, or a branch of a Choose
    (`When`, and `Otherwise`, which has no Condition of its own but is the case where the others are false)."""
    return (ancestors or element.get("Condition") is not None
            or element.tag.rsplit("}", 1)[-1] in ("When", "Otherwise"))


def _project_references(project, src):
    """The resolved paths of the projects every build of `project` references (`_unconditional`)."""
    return _unconditional(project, src)[2]


def unconditional_packages(project, src):
    """Lower-case names of the packages every build of `project` references (`_unconditional`)."""
    return _unconditional(project, src)[0]


def _unconditional(project, src):
    """(lower-case names of the packages and project SDKs every build of `project` references, {property: bool} of
    its IsTestProject and IsTestingPlatformApplication that every build sets, the resolved paths of the projects every
    build references, None for one progon cannot resolve or that a ProjectReference Remove or Exclude may take away,
    the lower-case names a PackageReference Remove or Exclude names, under a condition or not, left out of the first): a
    PackageReference Include, an SDK (`<Project Sdk>`, `<Sdk Name>`, `<Import Sdk>`, without its
    version), such a property or a ProjectReference Include (relative to the project, as MSBuild evaluates an item),
    with no condition on it or around it (`_conditional`), in the project, its Directory.Build.props and .targets, and
    the files they import by a plain relative path in `src` with no condition on the Import or around it, the last
    value of a property winning (a conditional one may be off in the build Stryker.NET runs, and progon evaluates no
    condition)."""
    from .dotnet import _directory_files, _inside
    names, seen, properties, references, removed = set(), set(), {}, [], set()

    def visit(path):
        path = Path(os.path.normpath(path))
        if path in seen:
            return
        seen.add(path)
        try:
            root = ET.parse(path).getroot()
        except (SyntaxError, OSError):
            return
        walk(root, False, path)

    def sdks(value):
        names.update(n.strip().split("/", 1)[0].strip().lower() for n in (value or "").split(";") if n.strip())

    def walk(element, conditional, path):
        conditional = _conditional(element, conditional)
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "ProjectReference" and (element.get("Remove") or element.get("Exclude")):
            # a reference removed or excluded, under a condition or not: progon evaluates no item operation
            references.append(None)
        if tag == "PackageReference" and (element.get("Remove") or element.get("Exclude")):
            # a package that may be taken away: in no build for sure
            removed.update(n.strip().lower() for n in (element.get("Remove") or element.get("Exclude")).split(";")
                           if n.strip())
        if not conditional:
            if tag == "PackageReference" and element.get("Include"):
                names.update(n.strip().lower() for n in element.get("Include").split(";") if n.strip())
            elif tag == "ProjectReference" and element.get("Include"):
                # one with a property, an item or a metadata in it is None: progon evaluates none of them
                references.extend(None if any(m in n for m in ("$(", "@(", "%(")) else
                                  (project.parent / n.strip().replace("\\", "/")).resolve()
                                  for n in element.get("Include").split(";") if n.strip())
            elif tag in ("IsTestProject", "IsTestingPlatformApplication"):
                value = (element.text or "").strip()
                if value:  # an empty value leaves it unset, for MSBuild and for Stryker.NET
                    properties[tag] = value.lower() == "true"
                else:
                    properties.pop(tag, None)
            elif tag == "Project":
                sdks(element.get("Sdk"))
            elif tag in ("Sdk", "Import") and (element.get("Name") or element.get("Sdk")):
                sdks(element.get("Name") if tag == "Sdk" else element.get("Sdk"))
        target = element.get("Project") if tag == "Import" else None
        if not conditional and target and "$(" not in target and "*" not in target:
            imported = Path(os.path.normpath(path.parent / target.replace("\\", "/")))
            if imported.is_file() and _inside(imported, src):
                visit(imported)
        for child in element:
            walk(child, conditional, path)

    directory = {p.name: p for p in _directory_files(project.parent, src)}
    for path in (directory.get("Directory.Build.props"), project, directory.get("Directory.Build.targets")):
        if path is not None:
            visit(path)
    return names - removed, properties, references, removed


# the packages whose build sets IsTestProject (Microsoft.NET.Test.Sdk, MSTest.Sdk) or IsTestingPlatformApplication
# (TUnit, xUnit v3's core, which xunit.v3 brings; a library takes xunit.v3.extensibility.core), and those Stryker.NET
# itself takes for a test project's (its KnownTestPackages)
TEST_PROJECT_PACKAGES = ("microsoft.net.test.sdk", "mstest.sdk", "tunit", "tunit.engine", "mstest.testframework",
                         "xunit", "nunit")


def is_test_project(project, src):
    """Whether every build of `project` is a test project, as Stryker.NET 5.2.0 tells one (IsTestProject of its
    analyzer results), as far as progon can tell without MSBuild: IsTestingPlatformApplication true, else
    IsTestProject when set, else a reference to a package (or the project SDK) of TEST_PROJECT_PACKAGES or of xUnit v3
    (XUNIT_V3_PACKAGE_RE), each one unconditional (`_unconditional`: a test package only under a Condition leaves a
    product a product). None when the project file cannot be read, or a PackageReference Remove or Exclude names a
    test package (progon evaluates no item operation)."""
    from .dotnet import XUNIT_V3_PACKAGE_RE
    try:
        ET.parse(project)
    except (SyntaxError, OSError):  # SyntaxError: ElementTree's ParseError
        return None
    packages, properties, _, removed = _unconditional(project, src)
    if any(p in TEST_PROJECT_PACKAGES or XUNIT_V3_PACKAGE_RE.match(p) for p in removed):
        return None  # a test package a Remove or Exclude may take away: progon evaluates no item operation
    if properties.get("IsTestingPlatformApplication"):
        return True
    if "IsTestProject" in properties:
        return properties["IsTestProject"]
    return any(p in TEST_PROJECT_PACKAGES or XUNIT_V3_PACKAGE_RE.match(p) for p in packages)


def run_test_frameworks(profile, files, src):
    """(the run's test projects on xUnit v3, its other test projects), snapshot-relative names. A test project is one
    `dotnet test` would run (`is_test_project`); on xUnit v3 when every build of it references `xunit.v3`,
    `xunit.v3.core` or `xunit.v3.mtp-vN` (`unconditional_packages`). When progon cannot read or tell one of them
    (`is_test_project` None), both are empty: it decides nothing, and Stryker.NET's build says what it says."""
    from .dotnet import XUNIT_V3_PACKAGE_RE
    xunit3, others = [], []
    for path in run_test_projects(profile, files, src):
        test = is_test_project(path, src)
        if test is None:
            return [], []  # a test project progon cannot read or tell: it decides nothing
        if not test:
            continue
        name = path.resolve().relative_to(src.resolve()).as_posix()
        (xunit3 if any(XUNIT_V3_PACKAGE_RE.match(p) for p in unconditional_packages(path, src)) else others).append(name)
    return xunit3, others


def test_runner_choice(profile, files, src):
    """"mtp" when every test project of the run is on xUnit v3 (`run_test_frameworks`), else None; UsageError for a run
    whose test projects mix xUnit v3 with others. An xUnit v3 test project is a program xunit.runner.visualstudio
    starts out of the test host, where Stryker.NET's VSTest runner (its default) reaches neither the coverage nor the
    active mutant: every mutant would survive. Stryker.NET runs all the test projects of a run on one test runner, and
    its MTP runner cannot run a VSTest-only one: a mixed run would be wrong either way, so it does not start. The caller
    asks only when the profile and the config choose no test runner (that choice stays, without this check)."""
    xunit3, others = run_test_frameworks(profile, files, src)
    if xunit3 and others:
        raise UsageError(
            "stryker-net: the run's test projects mix xUnit v3 (%s) with others (%s), and progon picks a test runner "
            "only for a run all on xUnit v3: Stryker.NET tests all of a run's test projects on one runner, its default "
            "VSTest runner reaches no test of an xUnit v3 project, and its MTP runner only MTP test projects. If they "
            "all run on MTP, set --test-runner mtp in options.args; else test them in separate kinds or profiles "
            "(workdir the test project, or --test-project in options.args from a workdir without the solution: "
            "Stryker.NET refuses --test-project when the solution is in workdir). This check reads options.args, "
            "options.command and the Stryker.NET config of the sources; a config a prepare step writes is read only "
            "on the VM, after it" % (", ".join(xunit3), ", ".join(others)))
    return "mtp" if xunit3 else None


def runner_lines(profile, ctx):
    """Shell lines before Stryker.NET of a run that gives it the MTP test runner: `$progon_snet_runner` is
    `--test-runner mtp`, empty when the config as `prepare` left it sets the test runner: a JSON config whose
    `stryker-config` object has a string `test-runner`, as Stryker.NET reads it (`stryker_net_runner.awk`; null sets
    none, nor does a comment), a YAML one (only `prepare` can write one: the snapshot's is refused) with a
    `test-runner:` line of a value. A dotnet-stryker older than 4.13.0 (`dotnet tool list --local`, with the command
    `dotnet stryker`) stops the run before it starts, naming the version to install, and leaves no RUNNER_RECORD:
    the record (`mtp` or `config`) is of a Stryker.NET that started."""
    record = quote([ctx.report_dir + "/" + RUNNER_RECORD])
    stream = quote([ctx.report_dir + "/" + STREAM])
    lines = [
        'progon_snet_runner="--test-runner mtp"',
        "cat > \"$W/stryker-net-runner.awk\" <<'PROGON_AWK_EOF'",
        resource_text("stryker_net_runner.awk").rstrip("\n"),
        "PROGON_AWK_EOF",
        'case "$progon_snet_cfg" in',
        '  *.json) if [ -n "$(awk -f "$W/stryker-net-runner.awk" "$progon_snet_cfg" 2>/dev/null)" ]; then'
        ' progon_snet_runner=; fi ;;',
        "  ?*) if grep -Eq '^[[:space:]]+test-runner:[[:space:]]*[^[:space:]#~]' \"$progon_snet_cfg\" 2>/dev/null &&"
        " ! grep -Eq '^[[:space:]]+test-runner:[[:space:]]*(null|Null|NULL)[[:space:]]*(#.*)?$' \"$progon_snet_cfg\""
        " 2>/dev/null; then progon_snet_runner=; fi ;;",
        'esac',
    ]
    if list(profile.options["command"]) == ["dotnet", "stryker"]:
        lines += [
            'progon_snet_trv=$(dotnet tool list --local 2>/dev/null | awk \'$1 == "dotnet-stryker" { print $2; exit }\')',
            'if [ -n "$progon_snet_runner" ] && [ -n "$progon_snet_trv" ] && printf \'%%s\\n\' "$progon_snet_trv" | '
            "awk -F. '{ exit !($1 < %d || ($1 == %d && $2 < %d)) }'; then"
            % (TEST_RUNNER_SINCE[0], TEST_RUNNER_SINCE[0], TEST_RUNNER_SINCE[1]),
            "  printf 'progon: the test project uses xUnit v3, which Stryker.NET tests only with its MTP test runner "
            "(--test-runner mtp), and dotnet-stryker %%s has no --test-runner: install dotnet-stryker %d.%d.0 or later "
            "in the tool manifest\\n' \"$progon_snet_trv\" >> %s; printf '1\\n' > %s; exit 0" % (
                TEST_RUNNER_SINCE[0], TEST_RUNNER_SINCE[1], stream, quote([ctx.exit_file])),
            'fi',
        ]
    lines.append('if [ -n "$progon_snet_runner" ]; then printf \'mtp\\n\' > %s; else printf \'config\\n\' > %s; fi'
                 % (record, record))
    return lines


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
        elif char == "{" and "}" in pattern[index:] and ".." not in pattern[index:pattern.index("}", index)]:
            close = pattern.index("}", index)
            out.append("(?:%s)" % "|".join(re.escape(a) for a in pattern[index + 1:close].split(",")))
            index = close + 1
        elif char == "[" and "]" in pattern[index:]:
            close = pattern.index("]", index)
            body = pattern[index + 1:close]
            negated = body.startswith("!")  # DotNet.Glob's negation, `[!W]`; a regex's is `^`
            body = body[1:] if negated else body
            out.append("[%s%s]" % ("^" if negated else "", body.replace("\\", "\\\\").replace("^", "\\^")))
            index = close + 1
        else:
            out.append(re.escape(char))
            index += 1
    return re.compile("".join(out) + r"\Z")


def glob_matches(pattern, path):
    """Whether the file glob `pattern` (its spans and a leading `!` left out) takes `path`."""
    return bool(_glob_regex(CHARACTER_SPAN_RE.sub("", pattern.lstrip("!"))).match(path))


def _span_numbers(text):
    first, last = text.strip("{}").split("..")
    return int(first), int(last)


def _pattern_spans(pattern):
    return [_span_numbers(t) for t in re.findall(r"\{\d+\.\.\d+\}", pattern)]


def _takes(patterns, certain, possible):
    """Whether the mutate `patterns` may take a file Stryker.NET certainly knows by the names `certain`, and maybe by
    `possible`: no exclusion without spans matches a certain name, and without includes or with one matching a
    possible name."""
    includes = [p for p in patterns if not p.startswith("!")]
    if any(p.startswith("!") and not CHARACTER_SPAN_RE.search(p) and any(glob_matches(p, n) for n in certain)
           for p in patterns):
        return False
    return not includes or any(glob_matches(p, n) for p in includes for n in possible)


def _cut(spans, patterns, names):
    """`spans` (character intervals of one file `_takes` accepted) cut to the spans of the includes that match it
    (`names`) when every one of them has spans: Stryker.NET keeps a mutant inside an include's span and a changed
    line's span, which is a mutant inside their intersection."""
    matching = [p for p in patterns if not p.startswith("!") and any(glob_matches(p, n) for n in names)]
    if matching and all(CHARACTER_SPAN_RE.search(p) for p in matching):
        allowed = [s for p in matching for s in _pattern_spans(p)]
        spans = sorted({(max(a, c), min(b, d)) for a, b in spans for c, d in allowed if max(a, c) < min(b, d)})
    return spans


def _cut_groups(spans, patterns, names):
    """`_cut`, one group per include when every include matching the file is ranged (each its own --mutate), else the
    one group `_cut` gives."""
    matching = [p for p in patterns if not p.startswith("!") and any(glob_matches(p, n) for n in names)]
    if len(matching) < 2 or not all(CHARACTER_SPAN_RE.search(p) for p in matching):
        cut = _cut(spans, patterns, names)
        return [cut] if cut else []
    groups = []
    for pattern in matching:
        cut = _cut(spans, [pattern], names)
        if cut and cut not in groups:
            groups.append(cut)
    return groups


def _covered_out(spans, patterns, names):
    """`spans` without those one ranged exclusion matching the file (`names`) holds whole: Stryker.NET would drop
    every mutant in them. An exclusion is never subtracted from a span: a mutant that only overlaps it stays
    Stryker.NET's (it passes the exclusion on)."""
    exclusions = [s for p in patterns if p.startswith("!") and CHARACTER_SPAN_RE.search(p)
                  and any(glob_matches(p, n) for n in names) for s in _pattern_spans(p)]
    return [(a, b) for a, b in spans if not any(low <= a and b <= high for low, high in exclusions)]


def _crc_table():
    table = []
    for index in range(256):
        crc = index << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else crc << 1
        table.append(crc & 0xFFFFFFFF)
    return table


_CRC_TABLE = _crc_table()


def posix_cksum(data):
    """(CRC, length) as POSIX `cksum` prints them for `data`."""
    crc = 0
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[(crc >> 24) ^ byte]
    length = len(data)
    while length:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[(crc >> 24) ^ (length & 0xFF)]
        length >>= 8
    return (~crc) & 0xFFFFFFFF, len(data)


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
    return character_spans(Path(path).read_bytes(), [(first, last)])[0]


def character_spans(data, ranges):
    """The spans (`character_span`) of the line `ranges` [(first, last)] of a file's bytes `data`, read once."""
    for first, last in ranges:
        targets_module.check_line_range(first, last)
    mark, encoding = next(((m, name) for m, name in BYTE_ORDER_MARKS if data.startswith(m)), (b"", "utf-8"))
    try:
        text = data[len(mark):].decode(encoding)
    except UnicodeDecodeError:
        raise ValueError("the file is not valid %s, so its character offsets are not known; give the span as "
                         "{start..end} in characters" % encoding.upper()) from None
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()  # the line break of the last line ends it, it starts no line
    units = [_utf16_units(line) + 1 for line in lines]  # with the line's \n
    if not text.endswith("\n") and units:
        units[-1] -= 1
    spans = []
    for first, last in ranges:
        targets_module.check_line_range(first, last, len(lines))
        start = sum(units[:first - 1])
        spans.append("{%d..%d}" % (start, start + sum(units[first - 1:last])))
    return spans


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
