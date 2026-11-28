"""Robot Framework adapter.

`python3 -m robot --console quiet --listener <progon listener> --output <report>/output.xml --log NONE
--report NONE [args] [narrowing] <paths>` in `workdir`. Results come from `output.xml` (Robot Framework 6.1
and 7), which has, per test, its suite, the source file and line, the status and message, and the
keyword that failed; the xUnit file would drop the keyword and the line.

Live progress: Robot's console prints a test's name when it starts and its status when it ends, on one
line, so it is replaced by progon's listener (robot_listener.py), which writes one line per finished test
and per finished suite; robot_progress.awk counts them. A suite is the full name of the test's suite
(`Tests.Calc`), as in the report.

A selection that matches no test (exit 252 with `contains no tests`, or `tasks`) reads as "no test executed", not as a
broken command; 252 for invalid options or data stays a failure of the command.

Narrowing: Robot's own `--test`, `--suite`, `--include`, `--exclude` (and `-t`, `-s`, `-i`, `-e`, also with
`=`), and paths; the profile's `allow` names which are permitted.

`test_timeout_seconds` bounds the whole run: a watchdog marks the run timed out (the file `timed-out`; Robot's
exit code is its number of failed tests, so 124 is no timeout), sends TERM to Robot and every process below it
(a library's child may hold the output pipe open), and KILLs what is left `term_grace_seconds` later. Robot
stops gracefully on the first SIGTERM and still writes output.xml, failing the running test with `Execution
terminated by signal`; that test is reported as a timeout. Without output.xml (killed, or stuck in native
code), or without such a test, the run has a `(robot)` timeout. A test's own `[Timeout]` is a failure of that
test.

A failed suite teardown fails every test of that suite that passed, as Robot's own result model does when it
reads output.xml (the XML keeps the status a test had before the teardown ran), so `--nostatusrc` cannot make
such a run green.
"""

import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from .. import model
from ..errors import UsageError
from .base import Adapter, check_allowed, quote, resource_text

STREAM = "stream.log"
OUTPUT = "output.xml"
EXIT = "exit-code"
LISTENER = "robot_listener.py"
REPO = "/work/repo/"
OPTIONS = {"--test": "--test", "-t": "--test", "--suite": "--suite", "-s": "--suite",
           "--include": "--include", "-i": "--include", "--exclude": "--exclude", "-e": "--exclude"}
ALLOW = ("paths", "--test", "--suite", "--include", "--exclude")
TERMINATED = "Execution terminated by signal"
TIMED_OUT = "timed-out"  # written by the watchdog: test_timeout_seconds fired (Robot's exit code may be anything)
# `progon_robot_tree PID`: PID and every live process below it, from /proc (POSIX sh, no pgrep).
TREE_FUNCTION = [
    "progon_robot_tree() {",
    '  progon_tree_list=" $1 "; progon_tree_more=1',
    '  while [ "$progon_tree_more" = 1 ]; do',
    "    progon_tree_more=0",
    "    for progon_tree_dir in /proc/[0-9]*; do",
    "      progon_tree_p=${progon_tree_dir#/proc/}",
    '      case "$progon_tree_list" in *" $progon_tree_p "*) continue ;; esac',
    '      { read -r progon_tree_stat < "$progon_tree_dir/stat"; } 2>/dev/null || continue',
    "      set -- ${progon_tree_stat##*) }",
    '      case "$progon_tree_list" in *" $2 "*) progon_tree_list="$progon_tree_list$progon_tree_p "; progon_tree_more=1 ;; esac',
    "    done",
    "  done",
    '  echo $progon_tree_list',
    "}",
]
NO_TESTS_EXIT = "252"
# [ ERROR ] Suite 'X' contains no tests matching name 'Y'. (an RPA suite: "contains no tasks")
NO_TESTS_TEXTS = ("contains no tests", "contains no tasks")
TAIL_LINES = 30


class RobotAdapter(Adapter):
    name = "robot"
    console_file = STREAM
    term_grace_seconds = 5  # between TERM (Robot writes output.xml) and KILL

    def validate_options(self, options, fail):
        allowed = {"python", "args"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"python": "python3", "args": []}
        if "python" in options:
            if not isinstance(options["python"], str) or not options["python"]:
                fail("python", "must be a non-empty string")
            result["python"] = options["python"]
        if "args" in options:
            args = options["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
                fail("args", "must be a list of Robot Framework options, e.g. [\"--variable\", \"ENV:ci\"]")
            result["args"] = list(args)
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", ["."])
        if (not isinstance(default, list) or not default
                or not all(isinstance(p, str) and p and not p.startswith(("-", "/")) for p in default)):
            fail("default", "must be a non-empty list of paths (test files or directories)")
        allow = selection.get("allow", list(ALLOW))
        if not isinstance(allow, list) or not all(a in ALLOW for a in allow):
            fail("allow", "may contain %s" % ", ".join('"%s"' % a for a in ALLOW))
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        options = []
        paths = []
        index = 0
        while index < len(args):
            token = args[index]
            name, _, value = token.partition("=") if token.startswith("--") else (token, "", "")
            if name in OPTIONS:
                option = OPTIONS[name]
                check_allowed(option, profile.selection["allow"], "robot")
                if not value:
                    index += 1
                    if index >= len(args):
                        raise UsageError("robot: %s needs a value" % token)
                    value = args[index]
                options += [option, value]
            elif token.startswith("-"):
                raise UsageError("robot: unknown narrowing argument %s (known: %s, paths)"
                                 % (token, ", ".join(sorted(OPTIONS))))
            else:
                check_allowed("paths", profile.selection["allow"], "robot")
                if token.startswith("/") or ".." in Path(token).parts:
                    raise UsageError("robot: path must be relative to workdir: %s" % token)
                paths.append(token)
            index += 1
        return {"options": options, "paths": paths or list(profile.selection["default"])}

    def describe_selection(self, selection):
        return " ".join(selection["options"] + selection["paths"])

    def environment(self, profile, ctx):
        return {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        before = [profile.options["python"], "-m", "robot", "--console", "quiet", "--listener"]
        after = (["--output", report + "/" + OUTPUT, "--log", "NONE", "--report", "NONE"] + profile.options["args"]
                 + selection["options"] + selection["paths"])
        # Every argument is quoted; the listener's path in the runner's scratch directory is the only expansion.
        command = '%s "$W/%s" %s' % (quote(before), LISTENER, quote(after))
        no_tests = " ".join("-e %s" % quote([text]) for text in NO_TESTS_TEXTS)
        timed_out = '"%s/%s"' % (report, TIMED_OUT)
        return "\n".join([
            'mkdir -p "%s"' % report,
            "cat > \"$W/%s\" <<'PROGON_PY_EOF'" % LISTENER,
            resource_text(LISTENER).rstrip("\n"),
            "PROGON_PY_EOF",
        ] + TREE_FUNCTION + [
            # Robot in the background with a watchdog: at the deadline it marks the run timed out, sends TERM to Robot
            # and every process below it (a library's child may hold the output pipe), and KILLs what is left after
            # the grace. The tree is read before Robot ends, while its children are still its own.
            "{ %s 2>&1 &" % command,
            "  progon_robot=$!",
            "  ( progon_i=0",
            '    while [ "$progon_i" -lt %d ]; do sleep 1; kill -0 "$progon_robot" 2>/dev/null || exit 0;'
            " progon_i=$((progon_i + 1)); done" % profile.test_timeout_seconds,
            "    : > %s" % timed_out,
            '    progon_tree=$(progon_robot_tree "$progon_robot"); kill -TERM $progon_tree 2>/dev/null',
            "    progon_i=0",
            '    while [ "$progon_i" -lt %d ] && kill -0 "$progon_robot" 2>/dev/null; do sleep 1;'
            " progon_i=$((progon_i + 1)); done" % self.term_grace_seconds,
            '    kill -KILL $progon_tree $(progon_robot_tree "$progon_robot") 2>/dev/null ) >/dev/null 2>&1 &',
            "  progon_robot_watch=$!",
            '  wait "$progon_robot"; rc=$?',
            '  if [ -f %s ]; then wait "$progon_robot_watch"; else kill "$progon_robot_watch" 2>/dev/null; fi' % timed_out,
            "  printf '%%s\\n' \"$rc\" > \"%s/%s\"; printf '%%s\\n' \"$rc\" > \"%s\"; }"
            " | progon_progress > \"%s/%s\"" % (report, EXIT, ctx.exit_file, report, STREAM),
            # 252 is also invalid options or data; only "contains no tests" (or tasks) means that nothing matched.
            "if [ \"$(cat \"%s/%s\")\" = %s ] && grep -q %s \"%s/%s\"; then printf '0\\n' > \"%s\"; fi"
            % (report, EXIT, NO_TESTS_EXIT, no_tests, report, STREAM, ctx.exit_file),
        ])

    def progress_awk(self):
        return resource_text("robot_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        exit_code = _read(report_dir / EXIT).strip()
        timed_out = (report_dir / TIMED_OUT).is_file()
        output = report_dir / OUTPUT
        if not output.is_file() or not output.stat().st_size:
            stream = _read(report_dir / STREAM)
            if exit_code == "" or (exit_code == NO_TESTS_EXIT and any(t in stream for t in NO_TESTS_TEXTS)):
                return [], [], None  # nothing matched the selection: not green (no test executed), by the core's rule
            tail = "\n".join(stream.splitlines()[-TAIL_LINES:])
            status = "timeout" if timed_out else "crashed"
            return [model.new_test("(robot)", model.FAILED, ["robot"], message="robot wrote no output.xml (exit %s)"
                                   % exit_code, trace=tail or None, rawStatus=status)], [], None
        return parse_output(output, timed_out=timed_out), [], None


def _read(path):
    return path.read_text(errors="replace") if path.is_file() else ""


def parse_output(path, timed_out=False):
    """`output.xml` → CTRF test records, one per test, the suite being the chain of suite names."""
    root = ET.parse(path).getroot()
    tests = []
    for suite in root.findall("suite"):
        _walk(suite, [], tests)
    if timed_out:
        for test in tests:
            if test["status"] == model.FAILED and TERMINATED in (test.get("message") or ""):
                test["rawStatus"] = "timeout"
                test["message"] = "the run passed test_timeout_seconds while this test ran: " + test["message"]
                break
        else:  # stopped where no test ran (a suite setup or teardown), or before Robot marked one
            tests.append(model.new_test("(robot)", model.FAILED, ["robot"], rawStatus="timeout",
                                        message="the run passed test_timeout_seconds; no running test is named "
                                                "in output.xml"))
    return tests


def _walk(suite, names, tests):
    names = names + [suite.get("name") or "?"]
    source = _relative(suite.get("source"))
    full = ".".join(names)
    first = len(tests)
    for child in suite:
        if child.tag == "suite":
            _walk(child, names, tests)
        elif child.tag == "test":
            tests.append(_test(child, full, source))
    teardown = _failed_teardown(suite)
    if teardown is not None:
        # As Robot's own result model does: a failed suite teardown fails every test of the suite that did not skip.
        for test in tests[first:]:
            if test["status"] == model.PASSED:
                test["status"] = model.FAILED
                test["message"] = "Parent suite teardown failed:\n" + teardown
            elif test["status"] == model.FAILED:
                test["message"] = (test.get("message") or "") + "\n\nAlso parent suite teardown failed:\n" + teardown


def _failed_teardown(suite):
    """The message of the suite's own teardown when it failed (RF 7 `type="TEARDOWN"`, RF 6 the same), or None."""
    for child in suite:
        if child.tag == "kw" and (child.get("type") or "").upper() == "TEARDOWN":
            status = child.find("status")
            if status is not None and status.get("status") == "FAIL":
                messages = [(m.text or "").strip() for m in child.iter("msg") if m.get("level") == "FAIL"]
                return (status.text or "").strip() or (messages[-1] if messages else "the suite teardown failed")
    return None


STATUSES = {"PASS": model.PASSED, "FAIL": model.FAILED, "SKIP": model.SKIPPED, "NOT RUN": model.SKIPPED}


def _test(element, suite, source):
    status_element = element.find("status")
    raw = status_element.get("status") if status_element is not None else None
    status = STATUSES.get(raw, model.OTHER)
    message = (status_element.text or "").strip() if status_element is not None else ""
    fields = {"filePath": source, "line": int(element.get("line")) if (element.get("line") or "").isdigit() else None}
    if status == model.FAILED:
        chain = _failed_chain(element)
        if chain and chain[-1] == message:
            chain.pop()  # the innermost failure message is the test's own message
        if chain:
            fields["trace"] = "\n".join(chain)
    if raw not in STATUSES:
        fields["rawStatus"] = (raw or "no status").lower()
    return model.new_test(element.get("name") or "?", status, [suite], _duration_ms(status_element),
                          message=message or None, **fields)


def _failed_chain(element):
    """The keywords that failed, outermost first, as `Owner.Keyword` with the failure message of the innermost."""
    chain = []
    current = element
    while True:
        failed = None
        for child in current:
            if child.tag in ("kw", "for", "while", "if", "try", "group") or child.tag == "iter" or child.tag == "branch":
                status = child.find("status")
                if status is not None and status.get("status") == "FAIL":
                    failed = child
        if failed is None:
            break
        if failed.tag == "kw":
            owner = failed.get("owner") or failed.get("library")
            name = failed.get("name") or "?"
            chain.append("%s.%s" % (owner, name) if owner else name)
        current = failed
    message = None
    for msg in current.iter("msg"):
        if msg.get("level") == "FAIL":
            message = (msg.text or "").strip()
    if message:
        chain.append(message)
    return chain


def _relative(source):
    if not source:
        return None
    return source[len(REPO):] if source.startswith(REPO) else source


def _duration_ms(status):
    if status is None:
        return 0
    if status.get("elapsed") is not None:  # Robot Framework 7: seconds
        try:
            return int(round(float(status.get("elapsed")) * 1000))
        except ValueError:
            return 0
    start, end = status.get("starttime"), status.get("endtime")  # Robot Framework 6: 20231128 20:13:01.123
    try:
        parsed = [datetime.strptime(t, "%Y%m%d %H:%M:%S.%f") for t in (start, end)]
    except (TypeError, ValueError):
        return 0
    return max(0, int((parsed[1] - parsed[0]).total_seconds() * 1000))
