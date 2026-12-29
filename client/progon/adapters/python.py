"""Python stack adapter: stdlib unittest (one file at a time, or discover) and pytest.

Modes (`[kind.X.options] mode`):
- `unittest-files` (default): every file matching `pattern` under `start` runs
  on its own, `python3 <file> -v`, as projects that keep `unittest.main()` in
  each test file run them. Each file is one suite.
- `unittest-discover`: `python3 -m unittest discover -s <start> -p <pattern> -v`;
  with narrowing arguments, `python3 -m unittest -v <names or files>` instead.
- `pytest`: `python3 -m pytest -v --junit-xml=...`, parsed from JUnit XML.
Both unittest modes run through progon's runner (python_unittest_runner.py), which runs them as those commands do
and records each failure's exception before unittest formats it.

A file counts only if it ran at least one test that was not skipped; a file
that crashed before its tests ran is a failure of its own.
"""

import json
import posixpath
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text

STREAM_FILE = "stream.log"
PYTEST_EXIT_FILE = "pytest-exit.txt"  # pytest's own exit
PYTEST_NO_TESTS = 5  # pytest.ExitCode.NO_TESTS_COLLECTED
# The live progress filter with the runner whose lines it reads (python_progress.awk). Set in the pipe's own subshell:
# the tests do not see it.
PROGRESS = "{ PROGON_PYTHON_MODE=%s; export PROGON_PYTHON_MODE; progon_progress; }"
FILE_MARK = "PROGON-FILE "
EXIT_MARK = "PROGON-EXIT "
SEPARATOR = "=" * 70
DASHES = "-" * 70
RESULT_RE = re.compile(r"^(?P<desc>\S.*?) \.\.\. (?P<result>ok|FAIL|ERROR|skipped (?P<reason>'.*'|\".*\")|expected failure|unexpected success)$")
# A test whose result line is still open: it is running, or its subtests follow.
# Output of the test body (stderr, prints) may follow the dots on the same line.
OPEN_RE = re.compile(r"^(?P<desc>\S.*?) \.\.\. ?(?P<noise>.*)$")
# The result alone on a line: the test wrote to the stream between its name and its result.
BARE_RESULT_RE = re.compile(r"^(?P<result>ok|FAIL|ERROR|skipped (?P<reason>'.*'|\".*\")|expected failure|unexpected success)$")
# A test with a docstring is printed as two lines: `test_x (mod.Class.test_x)`, then `First docstring line ... ok`.
HEADER_RE = re.compile(r"^\S+ \((?:[\w.]|<locals>)+\)$")
# An indented subtest repeats the parent's description before its message and/or parameters.
SUBTEST_SUFFIX = r"(?: \[.*\]| \(.*\))"
SUBTEST_SUFFIX_RE = re.compile(SUBTEST_SUFFIX + "+")
DOTTED_RE = re.compile(r"\([\w.]+\)")
DETAIL_RE = re.compile(r"^(?P<kind>FAIL|ERROR|UNEXPECTED SUCCESS): (?P<desc>.+)$")
RAN_RE = re.compile(r"^Ran (\d+) tests? in ")
FRAME_RE = re.compile(r'^\s*File "(?:/work/repo/)?([^"]+)", line (\d+)')
PYTEST_LOCATION_RE = re.compile(r"^(\S+\.py):(\d+): ", re.MULTILINE)
MODES = ("unittest-files", "unittest-discover", "pytest")
OUTPUT_TAIL_LINES = 50


class PythonAdapter(Adapter):
    name = "python"
    console_file = STREAM_FILE

    def validate_options(self, options, fail):
        allowed = {"mode", "start", "pattern", "python", "args", "timeout_plugin"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        mode = options.get("mode", "unittest-files")
        if mode not in MODES:
            fail("mode", "must be one of %s" % ", ".join(MODES))
        result = {"mode": mode, "start": ".", "pattern": "*_test.py" if mode == "unittest-files" else "test*.py",
                  "python": "python3", "args": ["-v"] if mode == "unittest-files" else [], "timeout_plugin": False}
        if "start" in options:
            start = options["start"]
            if not isinstance(start, str) or not start or start.startswith("/") or ".." in Path(start).parts:
                fail("start", "must be a relative directory")
            result["start"] = start
        for key in ("pattern", "python"):
            if key in options:
                if not isinstance(options[key], str) or not options[key]:
                    fail(key, "must be a non-empty string")
                result[key] = options[key]
        if "args" in options:
            args = options["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                fail("args", "must be a list of strings")
            result["args"] = list(args)
        if "timeout_plugin" in options:
            if not isinstance(options["timeout_plugin"], bool):
                fail("timeout_plugin", "must be true or false")
            if mode != "pytest" and options["timeout_plugin"]:
                fail("timeout_plugin", "applies to mode = \"pytest\" only")
            result["timeout_plugin"] = options["timeout_plugin"]
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", [])
        if not isinstance(default, list) or not all(isinstance(p, str) and p for p in default):
            fail("default", "must be a list of paths")
        allow = selection.get("allow", ["paths", "-k"])
        if not isinstance(allow, list) or not all(a in ("paths", "-k") for a in allow):
            fail("allow", "may contain \"paths\" and \"-k\"")
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        paths = []
        keyword = None
        index = 0
        while index < len(args):
            token = args[index]
            if token == "-k":
                check_allowed("-k", profile.selection["allow"], "python")
                if profile.options["mode"] != "pytest":
                    raise UsageError("python: -k needs mode = \"pytest\"")
                index += 1
                if index >= len(args):
                    raise UsageError("python: -k needs an expression")
                keyword = args[index]
            elif token.startswith("-"):
                raise UsageError("python: unknown narrowing argument %s" % token)
            else:
                check_allowed("paths", profile.selection["allow"], "python")
                if token.startswith("/") or ".." in Path(token).parts or "'" in token:
                    raise UsageError("python: path must be relative: %s" % token)
                paths.append(token)
            index += 1
        return {"paths": paths or list(profile.selection["default"]), "keyword": keyword}

    def describe_selection(self, selection):
        parts = list(selection["paths"])
        if selection["keyword"]:
            parts += ["-k", selection["keyword"]]
        return " ".join(parts)

    def environment(self, profile, ctx):
        return {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}

    def test_fragment(self, profile, selection, ctx):
        options = profile.options
        report = ctx.report_dir
        lines = ['mkdir -p "%s"' % report]
        if options["mode"] == "pytest":
            argv = [options["python"], "-m", "pytest", "-v", "-p", "no:cacheprovider",
                    "--junit-xml=%s/junit.xml" % report]
            if options["timeout_plugin"]:
                argv.append("--timeout=%d" % profile.test_timeout_seconds)
            if selection["keyword"]:
                argv += ["-k", selection["keyword"]]
            argv += options["args"] + selection["paths"]
            raw = quote([report + "/" + PYTEST_EXIT_FILE])
            lines += ["rm -f %s %s" % (raw, quote([report + "/junit.xml"])),
                      "{ %s 2>&1; printf '%%s\\n' \"$?\" > %s; } | %s > \"%s/%s\""
                      % (quote(argv), raw, PROGRESS % "pytest", report, STREAM_FILE),
                      # pytest's exit 5 is "no tests collected": `collect` decides from pytest's own report and
                      # output whether the selection matched none (no test executed) or the run was cut (a failed
                      # stage); any other exit stays the run's
                      'c=$(cat %s 2>/dev/null); if [ "$c" = %d ]; then c=0; fi' % (raw, PYTEST_NO_TESTS),
                      "printf '%%s\\n' \"${c:-1}\" > %s" % quote([ctx.exit_file])]
            return "\n".join(lines)
        # unittest runs under progon's runner (python_unittest_runner.py): the same run and output, and each failure's
        # exception as unittest holds it, before it is formatted, in unittest-facts.jsonl
        runner = "%s/%s" % (report, UNITTEST_RUNNER)
        lines += ["cat > \"%s\" <<'PROGON_PY_EOF'" % runner, resource_text(UNITTEST_RUNNER).rstrip("\n"),
                  "PROGON_PY_EOF", 'export PROGON_UNITTEST_FACTS="%s/%s"' % (report, FACTS_FILE)]
        if options["mode"] == "unittest-discover":
            if selection["paths"]:
                # Narrowed: unittest takes modules, classes, test ids or file paths directly.
                argv = [options["python"], runner, "-v"] + options["args"] + selection["paths"]
            else:
                argv = [options["python"], runner, "discover", "-s", options["start"], "-p",
                        options["pattern"], "-v"] + options["args"]
            lines.append("{ printf '%s%%s\\n' %s; %s 2>&1; rc=$?; printf '\\n%s%%s\\n' \"$rc\";"
                         " printf '%%s\\n' \"$rc\" > \"%s\"; } | %s > \"%s/%s\""
                         % (FILE_MARK, quote([options["start"]]), _with_timeout(argv, profile.test_timeout_seconds),
                            EXIT_MARK, ctx.exit_file, PROGRESS % "unittest", report, STREAM_FILE))
            return "\n".join(lines)
        # unittest-files: one python process per file, in sorted order.
        files_list = ctx.scratch_dir + "/python-files.txt"
        if selection["paths"]:
            lines.append(": > %s" % quote([files_list]))
            for path in selection["paths"]:
                lines.append("if [ -d %s ]; then find %s -type f -name %s | LC_ALL=C sort >> %s; else printf '%%s\\n' %s >> %s; fi"
                             % (quote([path]), quote([path]), quote([options["pattern"]]), quote([files_list]),
                                quote([path]), quote([files_list])))
        else:
            lines.append("find %s -type f -name %s | LC_ALL=C sort > %s"
                         % (quote([options["start"]]), quote([options["pattern"]]), quote([files_list])))
        # stdin of the loop is the file list: the tests must not read it.
        run = _with_timeout([options["python"], runner, "--file", '"$f"'] + options["args"], profile.test_timeout_seconds,
                            raw_index=3, stdin_null=True)
        lines.append("{ all=0; while IFS= read -r f; do printf '%s%%s\\n' \"$f\"; PROGON_UNITTEST_FILE=\"$f\";"
                     " export PROGON_UNITTEST_FILE; %s 2>&1; rc=$?;"
                     " printf '\\n%s%%s\\n' \"$rc\"; if [ \"$rc\" -ne 0 ]; then all=1; fi; done < %s;"
                     " printf '%%s\\n' \"$all\" > \"%s\"; } | %s > \"%s/%s\""
                     % (FILE_MARK, run, EXIT_MARK, quote([files_list]), ctx.exit_file, PROGRESS % "unittest", report,
                        STREAM_FILE))
        return "\n".join(lines)

    def progress_awk(self):
        return resource_text("python_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        if options["mode"] == "pytest":
            tests = junit.parse_dir(report_dir, "junit.xml", suite_from="classname",
                                    location_from=_pytest_location)
            exit_path = report_dir / PYTEST_EXIT_FILE
            if exit_path.is_file() and exit_path.read_text().strip() == str(PYTEST_NO_TESTS):
                why = _not_an_empty_selection(report_dir, tests)
                if why:
                    return tests, [model.new_stage("pytest", "fail", "pytest exited %d (no tests collected), but %s"
                                                   % (PYTEST_NO_TESTS, why), report_dir / STREAM_FILE)], None
            return tests, [], None
        stream = report_dir / STREAM_FILE
        text = stream.read_text(errors="replace") if stream.is_file() else ""
        return (parse_stream(text, by_module=options["mode"] == "unittest-discover",
                             facts=read_facts(report_dir / FACTS_FILE)), [], None)


# pytest's summary line, framed by `=` or (-q) not: `==== 4 deselected, 1 warning in 0.05s ====`, `no tests ran in
# 0.01s`; a run of none has no count of a test that ran in it
PYTEST_SUMMARY_RE = re.compile(r"^(?:=+ )?(?P<counts>.+?) in [\d.]+s(?: \(\d+:\d\d:\d\d\))?(?: =+)?$")
PYTEST_COUNT_RE = re.compile(r"^(?:no tests ran|\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|"
                              r"warnings?|rerun|reruns|subtests? passed|subtests? failed))$")
PYTEST_RAN_RE = re.compile(r"^([1-9]\d*) (?:passed|failed|errors?|skipped|xfailed|xpassed|rerun|reruns)$")
PYTEST_COLOR_RE = re.compile(r"\x1b\[[0-9;]*m")


def _ran_none(line):
    """Whether `line` is pytest's summary of a run in which no test ran."""
    match = PYTEST_SUMMARY_RE.match(line.strip())
    if not match:
        return False
    counts = [part.strip() for part in match.group("counts").split(",")]
    return all(PYTEST_COUNT_RE.match(c) for c in counts) and not any(PYTEST_RAN_RE.match(c) for c in counts)


def _not_an_empty_selection(report_dir, tests):
    """Why pytest's exit 5 is not a selection that matched none, or None: a report with tests, or none that can be
    read, or an output that does not show a collection of none ended normally (a plugin's `pytest.exit` stops it with
    `!!!`)."""
    import xml.etree.ElementTree as ET
    if tests:
        return "its report holds %d test(s)" % len(tests)
    path = Path(report_dir) / "junit.xml"
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        return "its JUnit report cannot be read (%s)" % exc
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites or any(s.get("tests") != "0" for s in suites) or any(True for _ in root.iter("testcase")):
        return "its JUnit report does not say zero tests"
    stream = Path(report_dir) / STREAM_FILE
    lines = PYTEST_COLOR_RE.sub("", stream.read_text(errors="replace")).splitlines() if stream.is_file() else []
    if any(line.startswith("!!!") for line in lines):
        return "the run was stopped (%s)" % next(l for l in lines if l.startswith("!!!")).strip("! ")
    if not any(_ran_none(line) for line in lines):
        return "its output has no summary line of a run in which no test ran"
    return None


def _with_timeout(argv, seconds, raw_index=None, stdin_null=False):
    """`timeout` around a command when the image has it. argv[raw_index] is already shell text."""
    words = []
    for index, arg in enumerate(argv):
        words.append(arg if index == raw_index else quote([arg]))
    command = " ".join(words) + (" < /dev/null" if stdin_null else "")
    return ("if command -v timeout >/dev/null 2>&1; then timeout %ds %s; else %s; fi" % (seconds, command, command))


def _pytest_location(text):
    match = PYTEST_LOCATION_RE.search(text or "")
    if match:
        return match.group(1), int(match.group(2))
    return None


def _split_blocks(text):
    """The stream → [(file, lines, exit code or None)]."""
    blocks = []
    current = None
    for line in text.splitlines():
        if line.startswith(FILE_MARK):
            name = line[len(FILE_MARK):]
            current = [name[2:] if name.startswith("./") else name, [], None]
            blocks.append(current)
        elif line.startswith(EXIT_MARK) and current is not None:
            try:
                current[2] = int(line[len(EXIT_MARK):].strip())
            except ValueError:
                current[2] = None
            current = None
        elif current is not None:
            current[1].append(line)
    return [tuple(b) for b in blocks]


FIXTURE_NAMES = ("setUpClass", "tearDownClass", "setUpModule", "tearDownModule")
LOADER_FAILURE = "unittest.loader._FailedTest"


def _is_fixture(desc):
    return bool(HEADER_RE.fullmatch(desc) and desc.partition(" (")[0] in FIXTURE_NAMES)


def _loader_test_id(desc):
    """Translate a loader failure's module name and its modern or legacy display target."""
    name, _, target = desc.partition(" (")
    test_id = LOADER_FAILURE + "." + name
    if target in (test_id + ")", LOADER_FAILURE + ")") and all(part.isidentifier() for part in name.split(".")):
        return test_id
    return None


def _short_name(desc):
    """`test_x (pkg.mod.Class.test_x)` → `Class.test_x`; a class or module fixture's (`setUpClass (pkg.mod.Class)`)
    keeps its phase and its whole name; other descriptions stay as they are."""
    loader_id = _loader_test_id(desc)
    if loader_id is not None:
        return _id_short(loader_id)
    match = re.match(r"^(\S+) \(([\w.]+)\)(.*)$", desc)
    if not match:
        return desc
    method, dotted, rest = match.groups()
    if method in FIXTURE_NAMES:
        return desc
    parts = dotted.split(".")
    if len(parts) >= 2 and parts[-1] == method:
        return ".".join(parts[-2:]) + rest
    return dotted + rest


def _detail_key(desc):
    """A failure section's key: the test's id (unique across modules and subtests), else its short name."""
    return _test_id(desc) or _short_name(desc)


def _details(lines):
    """Read failure sections by test ID or short name, and collect parent IDs from subtest headings."""
    details = {}
    failed_subtest_parents = set()
    index = 0
    while index < len(lines):
        if lines[index] == SEPARATOR and index + 2 < len(lines):
            match = DETAIL_RE.match(lines[index + 1])
            dashes = index + 2 if lines[index + 2] == DASHES else (
                index + 3 if index + 3 < len(lines) and lines[index + 3] == DASHES else None)
            if match and dashes is not None:
                body = []
                cursor = dashes + 1
                while cursor < len(lines) and lines[cursor] not in (SEPARATOR,) and not (
                        lines[cursor] == DASHES and cursor + 1 < len(lines) and RAN_RE.match(lines[cursor + 1])):
                    body.append(lines[cursor])
                    cursor += 1
                desc = match.group("desc")
                test_id = _test_id(desc)
                details.setdefault(test_id or _short_name(desc), (match.group("kind"), body))
                if test_id is not None:
                    parent, separator, _ = test_id.partition(" ")
                    if separator:
                        failed_subtest_parents.add(parent)
                index = cursor
                continue
        index += 1
    return details, failed_subtest_parents


TRACEBACK_HEADER = "Traceback (most recent call last):"
GROUP_HEADER_RE = re.compile(r"^\s*\+ Exception Group Traceback \(most recent call last\):$")
CHAIN_LINES = ("The above exception was the direct cause of the following exception:",
               "During handling of the above exception, another exception occurred:")


CAPTURE_LINES = ("Stdout:", "Stderr:")  # unittest -b puts the captured output below the traceback under these
MARGIN_RE = re.compile(r"^\s*\| ?")


def _chain_at(body, index):
    """Whether a chained exception's section starts after `index`: an empty line, a chain line, an empty line."""
    return (body[index].strip() in CHAIN_LINES and index >= 1 and not body[index - 1].strip()
            and index + 1 < len(body) and not body[index + 1].strip())


def _embedded_at(body, index):
    """Whether `index` starts text a message carries rather than a section unittest wrote: a traceback header (a
    `traceback.format_exc()` in the message), or the output -b captured."""
    line = body[index]
    return (line == TRACEBACK_HEADER or bool(GROUP_HEADER_RE.match(line))
            or (line in CAPTURE_LINES and index >= 1 and not body[index - 1].strip()))


def _traceback(body):
    """(frames, exception lines) of the exception a failure ends with, read from the left: a section is a header
    (or none: an exception CPython prints without frames), its frames (the indented lines after it), its exception
    line, and that exception's message. A chain line between empty lines (`raise ... from`, an exception while
    handling another) starts the next section, unless the message already holds text of its own first: a traceback
    header (an embedded `traceback.format_exc()`, whose chains are its own) or the output -b captured; from there on
    everything is the message. The last section read is the failure: its frames and its exception, first line first.
    An exception group's lines are read without their `| ` margin. Where a message holds a whole chain without a
    header before it, the text cannot tell it from unittest's own chain: it is read as unittest's."""
    index = 0
    frames, exception = [], []
    while True:
        while index < len(body) and not body[index].strip():
            index += 1
        if index >= len(body):
            return frames, exception
        group = bool(GROUP_HEADER_RE.match(body[index]))
        if group or body[index] == TRACEBACK_HEADER:
            index += 1

        def view(line):
            return MARGIN_RE.sub("", line, count=1) if group and MARGIN_RE.match(line) else line
        frames = []
        while index < len(body) and (view(body[index]).startswith((" ", "\t")) or not body[index].strip()):
            match = FRAME_RE.match(view(body[index]))
            if match:
                frames.append((match.group(1), int(match.group(2))))
            elif not frames and body[index].strip():
                break  # indented, but no frame before it: an exception printed without frames (a group's `| `)
            index += 1
        start = index
        following = None
        cursor = start + 1
        while cursor < len(body):
            if _embedded_at(body, cursor):
                break
            if _chain_at(body, cursor):
                following = cursor + 1
                break
            cursor += 1
        end = len(body) if following is None else cursor - 1
        exception = [MARGIN_RE.sub("", body[start], count=1).strip()] if start < len(body) else []
        exception += [line.rstrip() for line in body[start + 1:end]]
        while exception and not exception[-1].strip():
            exception.pop()
        if following is None:
            return frames, exception
        index = following


def _failure_fields(body):
    while body and not body[-1].strip():
        body = body[:-1]
    frames, exception = _traceback(body)
    message = "\n".join(exception) if exception else None
    file_path = line = None
    for path, number in frames:  # the deepest frame in the repository
        if not path.startswith("/"):
            file_path, line = path, number
    return message, "\n".join(body).strip() or None, file_path, line


def _file_failure_fields(lines):
    """A file that failed before its tests: its traceback from its first header or frame line (the file may print
    before it); without one, a run that stopped at its arguments (unittest's usage, then the error), whose last line
    says what failed: that line first, the output below it."""
    lines = list(lines)
    while lines and not lines[-1].strip():
        lines.pop()
    start = next((i for i, line in enumerate(lines)
                  if line == TRACEBACK_HEADER or GROUP_HEADER_RE.match(line) or FRAME_RE.match(line)), None)
    if start is not None:
        message, _, file_path, line_no = _failure_fields(lines[start:])
        return message, "\n".join(lines).strip() or None, file_path, line_no
    text = [line.rstrip() for line in lines if line.strip()]
    if not text:
        return None, None, None, None
    return "\n".join([text[-1]] + text[:-1]), "\n".join(lines).strip(), None, None


def _parent_name(desc):
    """The short name of the test a subtest's description belongs to: `test_x (pkg.mod.Class.test_x) [b] (i=2)` →
    `Class.test_x` (a subtest's message in brackets and its parameters are its own)."""
    match = re.match(r"^(\S+ \((?:[\w.]|<locals>)+\))", desc)
    return _short_name(match.group(1)) if match else desc.split(" (", 1)[0]


def _module_of(desc):
    """Modern and legacy test descriptions give the module before the class, if present."""
    loader_id = _loader_test_id(desc)
    if loader_id is not None:
        return _id_module(loader_id)
    if "<locals>" in desc:
        test_id = _test_id(desc, parent_only=True)
        if test_id is not None:
            return _id_module(test_id)
    match = re.match(r"^(\S+) \(([\w.]+)\)", desc)
    if not match:
        return None
    name, target = match.groups()
    parts = target.split(".")
    if name in ("setUpClass", "tearDownClass"):
        return ".".join(parts[:-1]) or None  # pkg.mod.Class
    if name in ("setUpModule", "tearDownModule"):
        return target
    class_tail = 2 if len(parts) >= 2 and parts[-1] == name else 1
    return ".".join(parts[:-class_tail]) or None


UNITTEST_RUNNER = "python_unittest_runner.py"
REPO_PREFIX = "/work/repo/"
FACTS_FILE = "unittest-facts.jsonl"


class Facts:
    """The records of progon's unittest runner, by file ("" in discover mode): for each process that ran it, in the
    order they started, its runs ([outcome records], testsRun) when every run of it recorded every outcome (else
    None), and its failures {test id: [(message, place)]} in the order they were recorded."""

    def __init__(self):
        self.procs = {}


def _fact_place(frames):
    place = (None, None)
    for frame in frames or []:  # the deepest frame in the repository
        if not (isinstance(frame, list) and len(frame) == 2 and isinstance(frame[0], str)):
            continue
        path_, number = frame
        if path_.startswith(REPO_PREFIX):
            place = (posixpath.normpath(path_[len(REPO_PREFIX):]), number)
    return place


def _fact_file(record):
    return posixpath.normpath(record["file"]) if record.get("file") else ""


def read_facts(path):
    """The records of progon's unittest runner (python_unittest_runner.py) → Facts; empty without them."""
    facts = Facts()
    if not Path(path).is_file():
        return facts
    order, procs = [], {}
    for line in Path(path).read_text(errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or not isinstance(record.get("proc"), str) \
                or not isinstance(record.get("file", ""), str):
            continue
        key = (_fact_file(record), record["proc"])
        kind = record.get("kind")
        if kind == "start":
            if key not in procs:
                order.append(key)
                procs[key] = {"runs": {}, "failures": {}, "bad": False}
            continue
        proc = procs.get(key)
        if proc is None:
            continue  # a record of a process that did not say it started: none of it is sure
        run = proc["runs"].setdefault(record.get("run"), [[], None])
        if kind == "done":
            run[1] = record
        elif kind == "outcome" and record.get("outcome") in OUTCOMES and isinstance(record.get("id"), str):
            run[0].append(record)
            if record["outcome"] in ("fail", "error"):
                message, _ = _record_message(record)
                proc["failures"].setdefault(record["id"], []).append((message, _fact_place(record.get("frames"))))
        else:
            proc["bad"] = True
    for file, proc_id in order:
        proc = procs[(file, proc_id)]
        runs = []
        for number in sorted(proc["runs"], key=lambda n: (not isinstance(n, int), n if isinstance(n, int) else 0)):
            outcomes, done = proc["runs"][number]
            whole = (isinstance(number, int) and done is not None and done.get("records") == len(outcomes)
                     and isinstance(done.get("testsRun"), int))
            runs.append((outcomes, done["testsRun"]) if whole else None)
        complete = runs if runs and not proc["bad"] and all(r is not None for r in runs) else None
        facts.procs.setdefault(file, []).append({"runs": complete, "failures": proc["failures"]})
    return facts


# the runner's outcome → (status, unittest's result word, as the text has it)
OUTCOMES = {"pass": (model.PASSED, "ok"), "xfail": (model.PASSED, "expected"), "skip": (model.SKIPPED, "skipped"),
            "fail": (model.FAILED, "FAIL"), "error": (model.FAILED, "ERROR"), "xpass": (model.FAILED, "unexpected")}


def _id_short(test_id):
    """`pkg.mod.Class.test_x` → `Class.test_x`; a class or module fixture's (`setUpClass (pkg.mod.Class)`) keeps its
    phase, as the text names it."""
    if " (" in test_id:
        return _short_name(test_id)
    parts = test_id.split(".")
    return ".".join(parts[-2:])


def _id_module(test_id):
    if " (" in test_id:
        return _module_of(test_id)
    parts = test_id.split(".")
    return ".".join(parts[:-2]) if len(parts) > 2 else None


def _record_message(record):
    """(message, trace) of a recorded failure, from the text unittest formatted for it: its exception line is the first
    line at the margin after the last line of its last frame (an exception's message may embed another traceback:
    that is below it), else the last line naming its type; else the text as the report's is read."""
    text = record.get("text") or ""
    lines = text.rstrip("\n").splitlines()
    exc = record.get("exc") if isinstance(record.get("exc"), str) else None
    start = None
    last = record.get("last")
    if isinstance(last, list) and len(last) == 2:
        mark = '  File "%s", line %s,' % (last[0], last[1])
        found = [i for i, line in enumerate(lines) if line.startswith(mark)]
        if found:
            start = next((i for i in range(found[-1] + 1, len(lines)) if lines[i] and not lines[i].startswith(" ")), None)
    if start is not None and exc and not (lines[start] == exc or lines[start].startswith(exc + ":")):
        start = None
    if start is None and exc:
        start = next((i for i in reversed(range(len(lines))) if lines[i] == exc or lines[i].startswith(exc + ": ")), None)
    if start is None:
        message, trace, _, _ = _failure_fields(lines)
        return message, trace
    return "\n".join(lines[start:]).strip(), text.strip() or None


def _from_outcomes(records, file, by_module):
    """The tests of a process's complete outcome records: each named by its id (a subtest by its test's and what
    unittest adds to it: its message in brackets, its parameters), whatever the text shows; `extra.key` is the full id
    of the test a result stands for (a subtest's test), what a baseline matches."""
    tests = []
    for record in records:
        parent = record.get("parent") if isinstance(record.get("parent"), str) else None
        own = record["id"]
        base = parent or own
        name = _id_short(base) + (own[len(base):] if parent and own.startswith(parent) else
                                  (" " + own if parent else ""))
        name = name.replace("\n", "\\n")
        status, raw = OUTCOMES[record["outcome"]]
        message = trace = file_path = line_no = None
        if status == model.SKIPPED:
            message = record.get("reason") or None
        elif status == model.FAILED:
            if record["outcome"] == "xpass":
                message = "unexpected success"
            else:
                message, trace = _record_message(record)
                file_path, line_no = _fact_place(record.get("frames"))
        suite = (_id_module(base) or file) if by_module else file
        extra = {"key": base}
        if parent:
            extra["subtestOf"] = _id_short(parent)
        tests.append(model.new_test(name, status, [suite], message=message, trace=trace, filePath=file_path,
                                    line=line_no, rawStatus=raw, extra=extra))
    return tests


def _test_id(desc, *, parent_only=False):
    """The id unittest gives the test a description names: `test_x (pkg.mod.Class.test_x) (value=2)` →
    `pkg.mod.Class.test_x (value=2)` (before Python 3.11 the parentheses hold `pkg.mod.Class`); None for another."""
    loader_id = _loader_test_id(desc)
    if loader_id is not None:
        return loader_id
    match = re.match(r"^([A-Za-z_]\w*) \(((?:(?:[A-Za-z_]\w*|<locals>)\.)*[A-Za-z_]\w*)\)("
                     + SUBTEST_SUFFIX + r"*)$",
                     desc.split("\n", 1)[0])
    if not match:
        return None
    method, dotted, rest = match.groups()
    if parent_only:
        rest = ""
    if dotted.endswith("." + method):
        return dotted + rest  # Python 3.11 and later: the id itself
    if method in FIXTURE_NAMES:
        return None  # a fixture's description is no test's
    return dotted + "." + method + rest  # before 3.11: the class


def _take_fact(failures, desc):
    """The next recorded failure of this test (by its id) in its own process's records, or None: no record, or none
    that is surely this test's, and the text is read. Only a failure's message and place: never who it is."""
    test_id = _test_id(desc)
    if not failures or test_id is None or not failures.get(test_id):
        return None
    return failures[test_id].pop(0)


def _with_capture(message, body):
    """The fact's message, with the output -b captured below the exception in the text, when the text has it."""
    lines = [line.rstrip() for line in body]
    first = (message or "").split("\n", 1)[0]
    after = max((i for i, line in enumerate(lines) if line == first), default=None)
    if after is None:
        return message
    for index in range(after + 1, len(lines)):
        if lines[index] in CAPTURE_LINES and not lines[index - 1].strip():
            return "\n".join([message] + lines[index - 1:]).rstrip()
    return message


def _qualified_header(desc, active=None):
    """A test or fixture description that can start a new test while another is open."""
    if not desc or not HEADER_RE.fullmatch(desc):
        return False
    name, _, target = desc.partition(" (")
    if name in FIXTURE_NAMES or name == "unittest.case.FunctionTestCase" or _loader_test_id(desc) is not None:
        return True
    target = target[:-1]
    parts = target.split(".")
    if not name.isidentifier() or len(parts) < 2 or not all(p.isidentifier() or p == "<locals>" for p in parts):
        return False
    if parts[-1] == name or active is None or not HEADER_RE.fullmatch(active):
        return True
    # A legacy header names only the class. In modern output, the same class is
    # evidence for a legacy-shaped header; an unrelated dotted label is not.
    method, _, active_target = active.partition(" (")
    suffix = "." + method + ")"
    return not active_target.endswith(suffix) or target == active_target[:-len(suffix)]


def _starts_test(desc, active, details):
    return bool(desc and (_qualified_header(desc, active) or _detail_key(desc) in details))


def _is_subtest(desc, parent):
    return (parent is not None and desc.startswith(parent)
            and SUBTEST_SUFFIX_RE.fullmatch(desc, len(parent)) is not None)


def _legacy_join(line, header, active=None):
    """A legacy opening followed on the same line by another plausible header."""
    opened = OPEN_RE.match(line)
    if opened is None:
        return None
    desc = header or opened.group("desc")
    method = desc.partition(" ")[0]
    if not HEADER_RE.fullmatch(desc) or desc.endswith("." + method + ")"):
        return None  # modern unittest puts the subtest on its own line
    parent = _test_id(desc)
    if parent is None:
        return None
    tail = opened.group("noise")
    following = OPEN_RE.match(tail)
    if following is None and active is not None and not _qualified_header(desc, active):
        return None  # unrelated legacy-shaped output cannot end an open modern test
    if _qualified_header(following.group("desc") if following else tail):
        return parent, tail
    return None


def _after_hidden_subtests(line, header, parents):
    """Older unittest versions can append the next test's header without printing the failed subtest."""
    while (joined := _legacy_join(line, header)) and joined[0] in parents:
        _, tail = joined
        line, header = tail, None
    return line, header


def parse_stream(text, by_module=False, facts=None):
    """unittest verbose stream → tests. With `by_module` (discover mode) the suite is each test's module. `facts`
    (read_facts): a failure's message and place as unittest held them, where progon's runner recorded them; the
    text of the report is read for the others. A file whose runs recorded every outcome (facts.outcomes) has its tests
    from them; any other's are read from the text, and a test the text names only by where its line stands (a
    docstring line, a result after output, a name that is no test id) is marked `extra.unsure`."""
    tests = []
    taken = {}
    for file, lines, exit_code in _split_blocks(text):
        first_index = len(tests)
        details, failed_subtest_parents = _details(lines)
        # this block's process: the next one of its file, in the order they started
        key = "" if by_module else posixpath.normpath(file)
        procs = getattr(facts, "procs", {}).get(key) or []
        taken[key] = taken.get(key, -1) + 1
        proc = procs[taken[key]] if taken[key] < len(procs) else None
        failures = {k: list(v) for k, v in proc["failures"].items()} if proc else {}
        runs = proc["runs"] if proc else None
        reported = {i: int(m.group(1)) for i, line in enumerate(lines) if (m := RAN_RE.match(line))}
        ran = sum(reported.values()) if reported else None
        if runs is not None and [n for _, n in runs] == list(reported.values()):
            # each run unittest reported here recorded every outcome: the tests are the records'
            from_records = [t for outcomes, _ in runs for t in _from_outcomes(outcomes, file, by_module)]
            tests += from_records
            _block_end(tests, first_index, file, lines, exit_code, ran=ran, running=None, lost=0,
                       executed=sum(1 for t in from_records if t["status"] != model.SKIPPED), by_module=by_module)
            continue
        results = []  # (description, result, skip reason, indented, named by its own id)
        open_desc = None
        header = None
        sub_header = None  # the indented header of a subtest of a test with a docstring
        sub_open = None  # such a subtest whose result follows its output
        subtest_parent = None  # a confirmed parent, kept across tentative custom openings
        sub_parents = set()
        top_level = accounted = lost = 0
        candidates = []  # possible results that may instead be output, in stream order
        unnamed_running = False
        last_summary = max(reported, default=-1)
        for index, line in enumerate(lines):
            inline_join = False
            if failed_subtest_parents:
                line, header = _after_hidden_subtests(line, header, failed_subtest_parents)
            if exit_code == 124 or (exit_code != 0 and index > last_summary):
                joined = _legacy_join(line, header, open_desc if open_desc not in sub_parents else None)
                if joined:
                    # The interruption can cut off the failure headings that explain this line.
                    header = None
                    while joined:
                        _, line = joined
                        joined = _legacy_join(line, None)
                    inline_join = True
            stripped = line.strip()
            indented = line.startswith((" ", "\t"))
            match = RESULT_RE.match(stripped)
            opened = OPEN_RE.match(line) if not match or " ... " in match.group("desc") else None
            opening_candidate = None
            if match and opened:
                # The second separator can belong to output of the test after the first.
                opening = opened.group("desc")
                if _qualified_header(opening) and _test_id(opening) is not None:
                    opening_candidate = (opening, match.group("result"), match.group("reason"))
                    match = None
                else:
                    opened = None
            summary_count = reported.get(index)
            summary = summary_count is not None
            desc = (match or opened).group("desc") if match or opened else line
            if indented and _is_subtest(desc.strip(), subtest_parent):
                open_desc = subtest_parent
            active = open_desc if open_desc not in sub_parents else None
            # The standard doctest docstring repeats the ID, even for a single-module target.
            doctest_id = _test_id(header) if header is not None and desc.startswith("Doctest: ") else None
            doctest = doctest_id is not None and desc == "Doctest: " + doctest_id
            qualified = inline_join or _starts_test(desc, active, details)
            pending_test = _starts_test(header, active, details)
            has_separator = bool(match or opened)
            docstring = not qualified and has_separator and pending_test
            next_header = not indented and (inline_join or doctest or docstring or
                                            (qualified and (has_separator or
                                                            not _starts_test(active, None, details))))
            if next_header or summary:
                sub_header = sub_open = subtest_parent = None
                unnamed_running = False
            if candidates and (summary or next_header):
                remaining = summary_count - top_level - len(sub_parents) if summary else None
                distinct = {(result, reason) for _, result, reason in candidates}
                if (remaining == len(candidates) + 1 and not _starts_test(open_desc, None, details)
                        and len({open_desc, *(desc for desc, _, _ in candidates)}) == remaining):
                    # The count fits the unfinished custom test and each following custom outcome.
                    results.extend((desc, result, reason, False, False) for desc, result, reason in candidates)
                    top_level += len(candidates)
                elif len(distinct) == 1 and (remaining is None or remaining > 0):
                    result, reason = next(iter(distinct))
                    results.append((open_desc, result, reason, False, False))
                    if not _is_fixture(open_desc):
                        top_level += 1
                candidates.clear()
                open_desc = active = None
                if not (doctest or docstring):
                    header = None
            if inline_join and not has_separator:
                # The join ends the previous opening, but its final header still needs a docstring.
                open_desc = None
                unnamed_running = True
                following = OPEN_RE.match(lines[index + 1]) if index + 1 < len(lines) else None
                if following and not _starts_test(following.group("desc"), None, details):
                    header = line
                continue
            bare = None if match else (BARE_RESULT_RE.match(stripped) if open_desc is not None
                                       and not indented else None)
            if match or bare:
                if match:
                    if indented and not _is_subtest(desc, open_desc):
                        continue
                    sure = _test_id(desc) is not None
                    if (not next_header and not indented and active is not None
                            and not _is_subtest(desc, active) and sub_header is None and sub_open is None):
                        if _test_id(active, parent_only=True) not in failed_subtest_parents:
                            candidates.append((desc, match.group("result"), match.group("reason")))
                        header = None
                        continue
                    # the line after a header without its result is that test's docstring line, whatever it holds
                    # (a docstring may hold parentheses: "Reads rows (v2)."), or a line of output that looked like a
                    # header before a test's own line: the text cannot tell which, so neither is sure
                    if not indented and (sub_header is not None or
                                         (header is not None and (pending_test or doctest))):
                        if sub_header is not None:
                            desc, indented = sub_header, True  # a subtest's docstring line
                        elif not sure:
                            desc = header
                        sure = False
                elif sub_open is not None:
                    desc, match, indented, sure = sub_open, bare, True, False
                else:
                    desc, match, sure = open_desc, bare, False  # a result after output: by where it stands
                sub_header = sub_open = None
                if indented and open_desc is not None:
                    sub_parents.add(open_desc)  # the parent gets no result line of its own
                    subtest_parent = open_desc
                    candidates.clear()
                results.append((desc, match.group("result"), match.group("reason"), indented,
                                sure and _test_id(desc) is not None))
                header = None
                if not indented:
                    if not _is_fixture(desc):
                        top_level += 1
                    open_desc = subtest_parent = None
                    candidates.clear()
                continue
            if opened and sub_header is not None:
                sub_open, sub_header = sub_header, None  # the subtest's output follows its docstring line
                continue
            if opened:
                if doctest or docstring:
                    desc = header
                elif not next_header and active is not None and (_qualified_header(active) or _test_id(active) is not None):
                    # The ellipsis can be output of the open test.
                    header = None
                    continue
                open_desc = desc
                header = None
                if opening_candidate and _test_id(desc, parent_only=True) not in failed_subtest_parents:
                    candidates.append(opening_candidate)
                continue
            if not summary and not indented and (qualified or HEADER_RE.match(line)):
                header = line
                if next_header:
                    open_desc = None
                continue
            if indented and _is_subtest(stripped, open_desc):
                sub_header = stripped
                continue
            if summary:
                counted = top_level + len(sub_parents)
                lost += max(0, summary_count - counted)
                accounted += counted
                top_level = 0
                sub_parents.clear()
                open_desc = None
                header = None
        if lost and len(reported) > 1 and reported[last_summary] == accounted:
            # Test output can quote an earlier summary. The final count already explains these results.
            ran, lost = reported[last_summary], 0
        running = open_desc if ran is None or _qualified_header(open_desc) else None
        if by_module and exit_code == 124 and ran is None and running is None and _starts_test(header, None, details):
            running = header
        executed = 0
        for desc, result, reason, indented, sure in results:
            name = _short_name(desc)
            message = trace = file_path = line_no = None
            if result in ("ok", "expected failure"):
                status = model.PASSED
            elif result.startswith("skipped"):
                status = model.SKIPPED
                message = reason[1:-1] or None  # remove the enclosing quotes from unittest's display
            else:
                status = model.FAILED
                kind, body = details.get(_detail_key(desc), details.get(name, (None, [])))
                message, trace, file_path, line_no = _failure_fields(body)
                fact = _take_fact(failures, desc) if sure else None
                if fact is not None:
                    # the exception as unittest held it; what the text shows below it (-b's captured output) stays
                    message, (file_path, line_no) = _with_capture(fact[0], body), fact[1]
                if result == "unexpected success":
                    message = "unexpected success"
            if status != model.SKIPPED:
                executed += 1
            suite = (_module_of(desc) or file) if by_module else file
            extra = {"subtestOf": _parent_name(desc)} if indented else {}
            if not sure:
                extra["unsure"] = True  # named by where its line stands, not by its id
            else:
                extra["key"] = _test_id(desc, parent_only=True)
            tests.append(model.new_test(name, status, [suite], message=message, trace=trace, filePath=file_path,
                                        line=line_no, rawStatus=result.split(" ", 1)[0], extra=extra or None))
        _block_end(tests, first_index, file, lines, exit_code, ran=ran, running=running, executed=executed,
                   lost=lost, by_module=by_module, unnamed_running=unnamed_running)
    return tests


def _block_end(tests, first_index, file, lines, exit_code, ran, running, executed, lost, *, by_module,
               unnamed_running=False):
    """What a file's tests do not say: lost results, a timeout, a test still running, a file that failed by itself
    or ran no test."""
    output_tail = "\n".join([l for l in lines if l.strip()][-OUTPUT_TAIL_LINES:])
    if lost > 0:
        tests.append(model.new_test("(unparsed tests)", model.FAILED, [file],
                                    message="unittest ran %d tests, progon read the result of %d: %d lost (the "
                                    "output of tests mixes into the result lines; run with args = [\"-b\"])"
                                    % (ran, ran - lost, lost), rawStatus="count-mismatch",
                                    extra={"output": output_tail}))
    failed_here = any(t["status"] == model.FAILED for t in tests[first_index:])
    if exit_code == 124:
        extra = {"output": output_tail, "timeoutScope": "suite" if by_module else "file"}
        if by_module:
            name, message = "(suite)", "the unittest suite exceeded its timeout"
            active = _test_id(running) if running else None
            if active:
                extra["lastActiveTest"] = active
                message += " (last active test: %s)" % active
        else:
            name = _short_name(running) if running else "(file)"
            message = "the file exceeded the per-file timeout"
            if running:
                message += " while this test was running"
        tests.append(model.new_test(name, model.FAILED, [file], message=message, rawStatus="timeout", extra=extra))
    elif exit_code is None and (running is not None or unnamed_running):
        name = _short_name(running) if running is not None else "(test)"
        tests.append(model.new_test(name, model.OTHER, [file], rawStatus="incomplete"))
    elif ran is None and exit_code not in (0, None):
        message, trace, file_path, line_no = _file_failure_fields(lines)
        tests.append(model.new_test("(file)", model.FAILED, [file], message=message, trace=trace,
                                    filePath=file_path, line=line_no, rawStatus="file-failed",
                                    extra={"output": output_tail}))
    elif exit_code not in (0, None) and not failed_here:
        tests.append(model.new_test("(file)", model.FAILED, [file], message="exit %d without a failed test"
                                    % exit_code, rawStatus="file-failed", extra={"output": output_tail}))
    elif executed == 0:
        tests.append(model.new_test("(file)", model.SKIPPED, [file], message="no test executed in this file",
                                    rawStatus="no-tests"))
