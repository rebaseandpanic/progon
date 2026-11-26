""".NET stack adapter: `dotnet test` on VSTest or on Microsoft.Testing.Platform (MTP), parsed from TRX files.

VSTest: the TRX logger, live progress from the console logger at normal
verbosity (`Passed|Failed|Skipped <name> [duration]` lines), and the per-test
timeout `--blame-hang-timeout`, which stops the test host when one test runs
longer.

MTP (the .NET 10 SDK `dotnet test` mode that a global.json `"test": {"runner":
"Microsoft.Testing.Platform"}` selects): the test application's own options —
a TRX report (`--report-trx`, or xUnit v3's `--report-xunit-trx`), the hang
dump extension's `--hangdump-timeout` when the project references it, and the
framework's filter options. Exit code 8 (zero tests ran) is ignored, so a run
that selects nothing reads as "no test executed", not as a broken command.
"""

import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import model
from ..errors import UsageError
from .base import Adapter, check_allowed, quote, resource_text

CONSOLE_FILE = "console.log"
RUNNERS = ("auto", "vstest", "mtp")
MTP_RUNNER = "microsoft.testing.platform"  # global.json test.runner, compared case-insensitively
# Arguments progon sets itself, in either mode.
OWN_ARGS = ("--logger", "-l", "--results-directory", "--blame-hang-timeout", "--filter", "--report-trx",
            "--report-xunit-trx", "--hangdump", "--hangdump-timeout", "--hangdump-type", "--ignore-exit-code")
# xUnit v3's filter options on MTP; each takes one or more values (several values of one option are an OR).
XUNIT_FILTERS = ("--filter-class", "--filter-not-class", "--filter-method", "--filter-not-method",
                 "--filter-namespace", "--filter-not-namespace", "--filter-trait", "--filter-not-trait",
                 "--filter-query")
XUNIT_V3_PACKAGE_RE = re.compile(r"^xunit\.v3(\.core)?(\.mtp-v\d+)?$")
OTHER_MTP_PACKAGES = ("mstest", "mstest.testadapter", "mstest.sdk", "nunit3testadapter")
HANG_DUMP_PACKAGE = "microsoft.testing.extensions.hangdump"
PROJECT_SUFFIXES = (".csproj", ".fsproj", ".vbproj", ".proj")
SOLUTION_SUFFIXES = (".sln", ".slnx", ".slnf")
MSBUILD_SUFFIXES = (".csproj", ".fsproj", ".vbproj", ".props", ".targets")
ANCESTOR_FILES = ("Directory.Build.props", "Directory.Build.targets", "Directory.Packages.props")
SKIPPED_DIRS = {"bin", "obj", ".git", "node_modules"}
OUTPUT_TAIL_LINES = 50
LOCATION_RE = re.compile(r" in (/work/repo/)?(\S+?):line (\d+)")
OUTCOMES = {
    "passed": (model.PASSED, None),
    "failed": (model.FAILED, None),
    "error": (model.FAILED, None),
    "aborted": (model.FAILED, None),
    "timeout": (model.FAILED, "timeout"),
    "notexecuted": (model.SKIPPED, None),
    "inconclusive": (model.SKIPPED, None),
    "pending": (model.PENDING, None),
    "passedbutrunaborted": (model.PASSED, None),
}


class DotnetAdapter(Adapter):
    name = "dotnet"
    console_file = CONSOLE_FILE

    def validate_options(self, options, fail):
        allowed = {"project", "configuration", "restore", "args", "runner"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"project": None, "configuration": None, "restore": True, "args": [], "runner": "auto"}
        if "project" in options:
            project = options["project"]
            if not isinstance(project, str) or not project or project.startswith("/") or ".." in Path(project).parts:
                fail("project", "must be a relative path to a project, solution or directory")
            result["project"] = project
        if "configuration" in options:
            if not isinstance(options["configuration"], str) or not options["configuration"]:
                fail("configuration", "must be a non-empty string")
            result["configuration"] = options["configuration"]
        if "restore" in options:
            if not isinstance(options["restore"], bool):
                fail("restore", "must be true or false")
            result["restore"] = options["restore"]
        if "args" in options:
            args = options["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
                fail("args", "must be a list of dotnet test arguments")
            for arg in args:
                if arg.split("=", 1)[0] in OWN_ARGS:
                    fail("args", "%s is set by progon" % arg)
            result["args"] = list(args)
        if "runner" in options:
            if options["runner"] not in RUNNERS:
                fail("runner", "must be one of %s" % ", ".join(RUNNERS))
            result["runner"] = options["runner"]
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("filter", "allow"):
                fail(key, "unknown key (known: allow, filter)")
        default = selection.get("filter")
        if default is not None and (not isinstance(default, str) or not default):
            fail("filter", "must be a non-empty test filter expression")
        allow = selection.get("allow", ["filter"])
        if not isinstance(allow, list) or not all(a in ("filter",) for a in allow):
            fail("allow", "may contain only \"filter\"")
        return {"filter": default, "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        """VSTest filter expressions (bare or after --filter) or xUnit v3 filter options, not both.

        Which form the run takes is known only from the snapshot (`snapshot_extras`): there the mode is
        resolved and a form the framework does not take is refused.
        """
        expressions = []
        xunit = []
        index = 0
        while index < len(args):
            token = args[index]
            flag, value = (token.split("=", 1) + [None])[:2] if token.startswith("--") else (token, None)
            if flag in XUNIT_FILTERS:
                check_allowed("filter", profile.selection["allow"], "dotnet")
                values = [value] if value is not None else []
                while value is None and index + 1 < len(args) and not args[index + 1].startswith("-"):
                    index += 1
                    values.append(args[index])
                if not values or not all(values):
                    raise UsageError("dotnet: %s needs a value" % flag)
                xunit += [flag] + values
                index += 1
                continue
            if token in ("--filter", "-f"):
                index += 1
                if index >= len(args):
                    raise UsageError("dotnet: --filter needs a value")
                token = args[index]
            elif token.startswith("--filter="):
                token = token.split("=", 1)[1]
            elif token.startswith("-"):
                raise UsageError("dotnet: unknown narrowing argument %s (give a test filter expression, or xUnit v3 "
                                 "filter options on MTP: %s)" % (token, ", ".join(XUNIT_FILTERS)))
            check_allowed("filter", profile.selection["allow"], "dotnet")
            expressions.append(token)
            index += 1
        if expressions and xunit:
            raise UsageError("dotnet: give either test filter expressions (VSTest syntax) or xUnit v3 filter "
                             "options, not both")
        if "--filter-query" in xunit and any(a in XUNIT_FILTERS and a != "--filter-query" for a in xunit):
            raise UsageError("dotnet: xUnit v3 does not combine --filter-query with the other --filter-* options")
        if xunit and profile.options["runner"] == "vstest":
            raise UsageError("dotnet: %s is an xUnit v3 option on Microsoft.Testing.Platform; this kind runs on "
                             "VSTest (options.runner = \"vstest\"): give a test filter expression" % xunit[0])
        return {"filter": combine_filters([profile.selection["filter"]] + expressions), "xunit_filters": xunit}

    def describe_selection(self, selection):
        if selection.get("xunit_filters"):
            return quote(selection["xunit_filters"])
        return "--filter %s" % selection["filter"] if selection["filter"] else ""

    def snapshot_extras(self, profile, selection, src):
        """Resolve the run's mode from the snapshot and check the narrowing against it; no file is added.

        Notes in `selection`: `runner` (vstest or mtp) and, on MTP, `mtp` = {xunit, hang_dump, target,
        hang_timeout_seconds}.
        """
        src = Path(src)
        workdir = src if profile.workdir == "." else src / profile.workdir
        runner = profile.options["runner"]
        if runner == "auto":
            runner = "mtp" if global_json_runner(workdir, src) == MTP_RUNNER else "vstest"
        selection["runner"] = runner
        if runner == "vstest":
            if selection.get("xunit_filters"):
                raise UsageError("dotnet: %s is an xUnit v3 option on Microsoft.Testing.Platform, but this run is on "
                                 "VSTest (no global.json test.runner = \"Microsoft.Testing.Platform\"): give a test "
                                 "filter expression" % selection["xunit_filters"][0])
            return {}
        project = profile.options["project"]
        packages = referenced_packages(_scan_files(workdir, project, src))
        xunit = any(XUNIT_V3_PACKAGE_RE.match(p) for p in packages)
        others = sorted(p for p in packages if p in OTHER_MTP_PACKAGES)
        if xunit and others:
            raise UsageError("dotnet: the test projects use xUnit v3 and %s on Microsoft.Testing.Platform; progon "
                             "passes one framework's options: point options.project at one framework's projects"
                             % ", ".join(others))
        if xunit and selection["filter"]:
            where = ("selection.filter %r" % profile.selection["filter"] if profile.selection["filter"]
                     else "the narrowing %r" % selection["filter"])
            raise UsageError("dotnet: %s is VSTest filter syntax; xUnit v3 on Microsoft.Testing.Platform narrows with "
                             "its own options, e.g. `-- --filter-class Ns.FooTests` or `-- --filter-method "
                             "Ns.FooTests.Bar` (%s)" % (where, ", ".join(XUNIT_FILTERS)))
        if selection.get("xunit_filters") and not xunit:
            raise UsageError("dotnet: %s is an xUnit v3 option; no xUnit v3 package is referenced under %s: give a "
                             "test filter expression" % (selection["xunit_filters"][0], profile.workdir))
        hang_dump = HANG_DUMP_PACKAGE in packages
        selection["mtp"] = {"xunit": xunit, "hang_dump": hang_dump, "target": _mtp_target(workdir, project),
                            "hang_timeout_seconds": profile.test_timeout_seconds if hang_dump else None}
        return {}

    def environment(self, profile, ctx):
        return {
            "DOTNET_CLI_HOME": ctx.scratch_dir + "/dotnet",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_NOLOGO": "1",
            "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
        }

    def preparation(self, profile, ctx):
        if not profile.options["restore"]:
            return []
        argv = ["dotnet", "restore"]
        if profile.options["project"]:
            argv.append(profile.options["project"])
        return [quote(argv)]

    def test_fragment(self, profile, selection, ctx):
        if selection["runner"] == "mtp":
            argv = self._mtp_argv(profile, selection, ctx)
        else:
            argv = self._vstest_argv(profile, selection, ctx)
        return "\n".join([
            'mkdir -p "%s"' % ctx.report_dir,
            "{ %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (quote(argv), ctx.exit_file, ctx.report_dir, CONSOLE_FILE),
        ])

    def _vstest_argv(self, profile, selection, ctx):
        argv = ["dotnet", "test"]
        if profile.options["project"]:
            argv.append(profile.options["project"])
        if profile.options["restore"]:
            argv.append("--no-restore")
        if profile.options["configuration"]:
            argv += ["--configuration", profile.options["configuration"]]
        argv += ["--results-directory", ctx.report_dir, "--logger", "trx", "--logger", "console;verbosity=normal",
                 "--blame-hang", "--blame-hang-timeout", "%ds" % profile.test_timeout_seconds,
                 "--blame-hang-dump-type", "none"]
        if selection["filter"]:
            argv += ["--filter", selection["filter"]]
        return argv + profile.options["args"]

    def _mtp_argv(self, profile, selection, ctx):
        """`dotnet test` in MTP mode: the SDK's own options, then the test application's (forwarded by the SDK)."""
        mtp = selection["mtp"]
        argv = ["dotnet", "test"] + mtp["target"]
        if profile.options["restore"]:
            argv.append("--no-restore")
        if profile.options["configuration"]:
            argv += ["--configuration", profile.options["configuration"]]
        argv += ["--results-directory", ctx.report_dir, "--no-progress", "--no-ansi", "--output", "Detailed",
                 "--report-xunit-trx" if mtp["xunit"] else "--report-trx", "--ignore-exit-code", "8"]
        if mtp["hang_dump"]:
            argv += ["--hangdump", "--hangdump-timeout", "%ds" % profile.test_timeout_seconds, "--hangdump-type", "None"]
        if selection["filter"]:
            argv += ["--filter", selection["filter"]]
        argv += selection.get("xunit_filters") or []
        return argv + profile.options["args"]

    def progress_awk(self):
        return resource_text("dotnet_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        tests = []
        for path in sorted(report_dir.rglob("*.trx")):
            tests += parse_trx(path)
        console = report_dir / CONSOLE_FILE
        text = console.read_text(errors="replace") if console.is_file() else ""
        mtp = selection.get("runner") == "mtp"
        if mtp:
            tests += mtp_hang_records(report_dir, tests, selection["mtp"].get("hang_timeout_seconds"))
        else:
            tests += hang_records(text, tests)
        if not tests and text:
            build = build_errors(text)
            if build:
                tests.append(model.new_test("(build)", model.FAILED, ["dotnet"], message="\n".join(build),
                                            rawStatus="build-failed"))
        stages = []
        if mtp and not tests:
            reason = mtp_refusal(text, selection, options)
            if reason:
                stages.append(model.new_stage("test", "fail", reason, console))
        return tests, stages, None


def global_json_runner(workdir, root):
    """global.json `test.runner` (lower case) of the first global.json from workdir up to root, as dotnet finds it.

    None when there is no global.json or it names no test runner.
    """
    directory = Path(workdir)
    root = Path(root)
    while True:
        path = directory / "global.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise UsageError("dotnet: cannot read %s to find the test runner (%s); set options.runner to "
                                 "\"vstest\" or \"mtp\"" % (path.relative_to(root), exc)) from None
            test = data.get("test") if isinstance(data, dict) else None
            runner = test.get("runner") if isinstance(test, dict) else None
            return runner.lower() if isinstance(runner, str) else None
        if directory == root or root not in directory.parents:
            return None
        directory = directory.parent


def _scan_files(workdir, project, root):
    """The MSBuild files whose package references the run's test projects see.

    A project file: that file; a solution or a directory (or none): the project files, .props and .targets
    under its directory. With each, the Directory.Build/Packages files from that directory up to the root.
    """
    target = workdir / project if project else workdir
    if target.is_file() and target.name.endswith(PROJECT_SUFFIXES):
        files, start = [target], target.parent
    else:
        start = target.parent if target.is_file() else target
        files = []
        for directory, dirs, names in os.walk(start):
            dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
            files += [Path(directory) / n for n in sorted(names) if n.endswith(MSBUILD_SUFFIXES)]
    directory = start
    while directory != root and root in directory.parents:
        directory = directory.parent
        files += [directory / n for n in ANCESTOR_FILES if (directory / n).is_file()]
    return files


def referenced_packages(files):
    """Lower-case names of the packages the files reference (PackageReference Include) and of MSBuild SDKs they use."""
    names = set()
    for path in files:
        try:
            root = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise UsageError("dotnet: cannot read %s to find the test framework: %s" % (path, exc)) from None
        for sdk in (root.get("Sdk") or "").split(";"):
            if sdk.strip():
                names.add(sdk.split("/", 1)[0].strip().lower())
        for element in root.iter():
            tag = element.tag.rsplit("}", 1)[-1]
            if tag == "PackageReference" and element.get("Include"):
                names.update(n.strip().lower() for n in element.get("Include").split(";") if n.strip())
            elif tag == "Sdk" and element.get("Name"):
                names.add(element.get("Name").strip().lower())
    return names


def _mtp_target(workdir, project):
    """MTP-mode `dotnet test` names a project with --project and a solution with --solution."""
    if not project:
        return []
    path = workdir / project
    if project.endswith(SOLUTION_SUFFIXES):
        return ["--solution", project]
    if path.is_dir() and not any(p.name.endswith(PROJECT_SUFFIXES) for p in path.iterdir()) \
            and any(p.name.endswith(SOLUTION_SUFFIXES) for p in path.iterdir()):
        return ["--solution", project]
    return ["--project", project]


def combine_filters(expressions):
    parts = [e for e in expressions if e]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return "&".join("(%s)" % p for p in parts)


def _duration_ms(text):
    """TRX duration `hh:mm:ss.fffffff` → milliseconds."""
    if not text:
        return 0
    try:
        hours, minutes, seconds = text.split(":")
        return round((int(hours) * 3600 + int(minutes) * 60 + float(seconds)) * 1000)
    except ValueError:
        return 0


def _location(trace):
    """(file, line) of the first stack frame in the snapshot (/work/repo), else of the first frame with a file.

    A framework's assertion frame (MSTest's `/_/src/TestFramework/...`) comes before the test's own frame.
    """
    matches = list(LOCATION_RE.finditer(trace))
    chosen = next((m for m in matches if m.group(1)), matches[0] if matches else None)
    return (chosen.group(2), int(chosen.group(3))) if chosen else (None, None)


def parse_trx(path):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError("%s: invalid TRX: %s" % (path, exc)) from None
    tag = lambda e: e.tag.rsplit("}", 1)[-1]
    classes = {}
    for element in root.iter():
        if tag(element) == "UnitTest":
            for child in element:
                if tag(child) == "TestMethod":
                    classes[element.get("id")] = child.get("className") or ""
    tests = []
    for result in root.iter():
        if tag(result) != "UnitTestResult":
            continue
        class_name = classes.get(result.get("testId"), "")
        name = result.get("testName") or "(unnamed)"
        if class_name and name.startswith(class_name + "."):
            name = name[len(class_name) + 1:]
        outcome = (result.get("outcome") or "").lower()
        status, raw = OUTCOMES.get(outcome, (model.OTHER, None))
        message = None
        trace = None
        stdout = []
        for element in result.iter():
            kind = tag(element)
            if kind == "Message" and element.text:
                message = element.text.strip()
            elif kind == "StackTrace" and element.text:
                trace = element.text.strip()
            elif kind == "StdOut" and element.text:
                stdout += [l for l in element.text.splitlines() if l.strip()]
        file_path = line = None
        if trace:
            file_path, line = _location(trace)
        if status == model.SKIPPED and message is None and stdout:
            # A skipped test runs no code: xUnit v3's own TRX report writes the skip reason as its output.
            message, stdout = "\n".join(stdout), []
        extra = {"testId": result.get("testId")}
        if stdout:
            extra["output"] = "\n".join(stdout[-OUTPUT_TAIL_LINES:])
        tests.append(model.new_test(name, status, [class_name or Path(path).stem], _duration_ms(result.get("duration")),
                                    message=message, trace=trace, filePath=file_path, line=line,
                                    rawStatus=raw or result.get("outcome"), extra=extra))
    return tests


HANG_LOG_LINE_RE = re.compile(r"^\[(\d+:\d{2}:\d{2})\] (\S.*)$")


def mtp_hang_records(report_dir, tests, timeout_seconds):
    """Tests the MTP hang dump extension found running when it stopped the test host.

    The extension writes `<assembly>_<pid>_hang.log` to the results directory: one `[hh:mm:ss] <full test name>`
    line per test still running, with how long it had run. Tests already in a TRX file are not repeated.
    """
    known = {"%s.%s" % (t["suite"][0], t["name"]) for t in tests}
    records = []
    for path in sorted(Path(report_dir).rglob("*_hang.log")):
        for line in path.read_text(errors="replace").splitlines():
            match = HANG_LOG_LINE_RE.match(line.strip())
            if not match or match.group(2) in known:
                continue
            name = match.group(2)
            suite = name.partition("(")[0].rpartition(".")[0]  # the name without its arguments and method
            short = name[len(suite) + 1:] if suite else name
            limit = " of %d s" % timeout_seconds if timeout_seconds else ""
            records.append(model.new_test(short, model.FAILED, [suite or "dotnet"], rawStatus="timeout",
                                          message="still running after %s when the hang dump timeout%s without test "
                                                  "activity stopped the test host" % (match.group(1), limit)))
    return records


# `Exit code: N` under a test module in MTP-mode `dotnet test` output.
MTP_EXIT_RE = re.compile(r"^Exit code: (\d+)\s*$", re.M)
VSTEST_PROJECTS_MARK = "All projects must use that test runner"


def mtp_refusal(console, selection, options):
    """Why an MTP-mode run produced no test at all, when the output says: a VSTest project, or a refused command line.

    A test application that refuses its command line exits 5 without naming the option (the SDK prints only
    `Zero tests ran`, `Exit code: 5` and `Handshake failures`), so the reason lists what progon passed.
    """
    lines = console.splitlines()
    for index, line in enumerate(lines):
        if VSTEST_PROJECTS_MARK in line:
            projects = []
            for follow in lines[index + 2:]:
                if not follow.strip():
                    break
                projects.append(follow.strip())
            return ("global.json selects Microsoft.Testing.Platform, but these test projects run on VSTest: %s; "
                    "move them to MTP (e.g. EnableMSTestRunner, xunit.v3) or set options.runner = \"vstest\" and "
                    "drop the global.json test runner" % (", ".join(projects) or "see console.log"))
    if "5" not in MTP_EXIT_RE.findall(console):
        return None
    mtp = selection["mtp"]
    passed = ["--report-xunit-trx" if mtp["xunit"] else "--report-trx"]
    if mtp["hang_dump"]:
        passed.append("--hangdump-timeout")
    passed += [a for a in (selection.get("xunit_filters") or []) if a.startswith("--")]
    if selection.get("filter"):
        passed.append("--filter")
    passed += [a for a in options.get("args") or [] if a.startswith("-")]
    needs = ("" if mtp["xunit"] else "; --report-trx needs the package Microsoft.Testing.Extensions.TrxReport "
             "in the test project (MSTest includes it, NUnit does not)")
    return ("the test application refused its command line (MTP exit code 5; it does not say which option): "
            "progon passed %s%s; options.args and the narrowing must be options the test application lists in "
            "`dotnet test --help`" % (" ".join(passed), needs))


CRASH_HEADER_RE = re.compile(r"^The tests? running when the crash occurred:\s*$")


def hang_records(console, tests):
    """Tests that were running when the test host died: a hang (blame) or a crash.

    vstest prints `The test running when the crash occurred:` followed by one
    full test name per line. With the blame collector's `inactivity time ...
    elapsed` message the host was stopped for hanging (status timeout);
    otherwise it crashed. Tests already in a TRX file are not repeated.
    """
    known = {"%s.%s" % (t["suite"][0], t["name"]) for t in tests}
    hung = None
    for line in console.splitlines():
        if "inactivity time" in line and "elapsed" in line:
            hung = line.strip()
            break
    records = []
    lines = console.splitlines()
    for index, line in enumerate(lines):
        if not CRASH_HEADER_RE.match(line.strip()):
            continue
        for follow in lines[index + 1:]:
            name = follow.strip()
            if not name:
                break
            if name in known:
                continue
            suite, _, short = name.rpartition(".")
            if hung:
                records.append(model.new_test(short or name, model.FAILED, [suite or "dotnet"], message=hung,
                                              rawStatus="timeout"))
            else:
                records.append(model.new_test(short or name, model.FAILED, [suite or "dotnet"],
                                              message="the test host crashed while this test was running",
                                              rawStatus="crashed"))
    if hung and not records:
        records.append(model.new_test("(hung test)", model.FAILED, ["dotnet"], message=hung, rawStatus="timeout"))
    return records


def build_errors(console):
    """`error CS1234:` lines of a failed build, each once."""
    seen = []
    for line in console.splitlines():
        if re.search(r": error [A-Z]+\d+:", line) and line.strip() not in seen:
            seen.append(line.strip())
    return seen
