"""PHP adapter: PHPUnit (the default) or Pest, from the project's `vendor/bin`.

One run of the tool writes three things: the JUnit report (`--log-junit`), PHPUnit's event log (`--log-events-text`)
and TeamCity messages on the console (`--teamcity`), which the live progress filter reads. The results come from the
JUnit report; the event log adds what the report leaves out: the reason of a skipped or incomplete test (the report has
an empty `<skipped/>` for both), Pest's `todo`, and the issues PHPUnit records for a test (risky, deprecations,
warnings, notices) or for the whole run (a PHPUnit warning about the configuration). An incomplete test is `other`
(client/docs/model.md); Pest's todo is skipped, `todo`.

The project's `failOn*` settings (its `phpunit.xml`/`phpunit.xml.dist`, or the `--configuration` of the profile's
args) and the `--fail-on-*`/`--do-not-fail-on-*` flags of the args decide, as for PHPUnit's own exit code, whether an
issue fails its test (PHPUnit warnings fail by default, as PHPUnit's do); otherwise the test keeps its outcome and lists
the issue in `extra.issues`. That holds when the tool failed the run (its exit is not 0): the tool decides, and Pest
does not fail on what PHPUnit's settings would; when it passed, every issue is listed and fails nothing. A run-level
issue that is all a failed run has to show for its exit is a failed test `(phpunit)`.

A failure's place is the first `path:line` of its trace in the tests' own tree (the top directory of the test's file:
an assertion in a trait or a helper of the tests is placed there, an exception thrown in `src/` where the test called
it), else the first one in the snapshot (never `vendor/`); a path from the repository root. Its message is the first
line after the test's name (Pest writes the name and the message together). A selection that matches no test
(PHPUnit's "No tests executed!", Pest's empty report: an empty `<testsuites/>` with exit 1, or exit 0) is "no test
executed". An error inside PHPUnit before any test ran (a test file that does not parse: exit 255, `Location:
path:line`) is a failed test `(load)` at that place. A PHP fatal error stops PHP without a report: the TeamCity
messages tell the tests that ended, and the test that was running fails with the error (else a failed test `(fatal)`).
"""

import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote

CONSOLE = "console.log"
JUNIT_FILE = "junit.xml"
EVENTS_FILE = "events.txt"
EXIT_FILE = "php-exit.txt"
MISSING = "missing"  # the exit file's word for a runner that is not in vendor/bin
REPO_ROOT = "/work/repo/"
RUNNERS = ("phpunit", "pest")
VALUE_FLAGS = ("--filter", "--group", "--exclude-group", "--testsuite")
DEFAULT_ALLOW = list(VALUE_FLAGS) + ["paths"]
OWN_FLAGS = ("--log-junit", "--log-events-text", "--log-events-verbose-text", "--teamcity", "--log-teamcity",
             "--colors", "--no-output", "--no-results", "--list-tests", "--list-groups", "--list-suites")
COMPOSER_INSTALL = ('if ! command -v composer >/dev/null 2>&1; then mkdir -p "$COMPOSER_HOME/bin" && curl -sS -o '
                    '"$COMPOSER_HOME/bin/composer" https://getcomposer.org/download/latest-stable/composer.phar && '
                    'chmod +x "$COMPOSER_HOME/bin/composer"; fi && composer install --no-interaction --no-progress')
INSIDE_ERROR = "An error occurred inside PHPUnit."
LOCATION_RE = re.compile(r"^Location: (.+):(\d+)$")
FATAL_RE = re.compile(r"^(?:PHP )?Fatal error: +(.+?) in (/.+?)(?: on line |:)(\d+)$")
TRACE_LINE_RE = re.compile(r"^(?:at )?(.+\.php):(\d+)$")  # PHPUnit: `path:line`; Pest: `at path:line`
FRAME_RE = re.compile(r"^#\d+ (/.+?)\((\d+)\)")  # a PHP stack frame after a fatal error
PEST_AT_RE = re.compile(r"^at \S.*:\d+$")
DATA_SET_RE = re.compile(r'^(.+?) with data set (?:"(.*)"|#(\d+))$')
EMPTY_REPORT_RE = re.compile(r"<testsuites\s*/>")

# The event log: `Test Skipped (Class::method)` and its message on the next line(s).
EVENT_RE = re.compile(r"^Test (Skipped|Marked Incomplete|Considered Risky|Triggered (?:PHP |PHPUnit )?"
                      r"(?:Deprecation|Warning|Notice|Error)) \((.+?)(?:, issue triggered by [^)]*)?\)"
                      r"(?: in (.+):(\d+))?$")
RUNNER_EVENT_RE = re.compile(r"^Test Runner Triggered (PHPUnit Warning|PHPUnit Deprecation|Warning|Deprecation) "
                             r"\((.*?)\)?$")
# An event's kind → the failOn category of phpunit.xml (`failOnRisky`) and of the flag (`--fail-on-risky`).
CATEGORIES = {"Skipped": "skipped", "Marked Incomplete": "incomplete", "Considered Risky": "risky",
              "Triggered Deprecation": "deprecation", "Triggered PHP Deprecation": "deprecation",
              "Triggered PHPUnit Deprecation": "phpunit-deprecation", "Triggered Warning": "warning",
              "Triggered PHP Warning": "warning", "Triggered PHPUnit Warning": "phpunit-warning",
              "Triggered Notice": "notice", "Triggered PHP Notice": "notice",
              "PHPUnit Warning": "phpunit-warning", "PHPUnit Deprecation": "phpunit-deprecation",
              "Warning": "warning", "Deprecation": "deprecation"}
CONFIG_ATTRIBUTES = {"failOnSkipped": "skipped", "failOnIncomplete": "incomplete", "failOnRisky": "risky",
                     "failOnDeprecation": "deprecation", "failOnPhpunitDeprecation": "phpunit-deprecation",
                     "failOnWarning": "warning", "failOnPhpunitWarning": "phpunit-warning", "failOnNotice": "notice",
                     "failOnEmptyTestSuite": "empty-test-suite"}
ALL_ISSUES = ("deprecation", "phpunit-deprecation", "warning", "phpunit-warning", "notice", "risky", "incomplete",
              "skipped")
DEFAULT_FAILING = ("phpunit-warning",)  # PHPUnit's own default: a PHPUnit warning fails the run


class PhpAdapter(Adapter):
    name = "php"
    console_file = CONSOLE

    def validate_options(self, options, fail):
        allowed = {"runner", "args", "install"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        runner = options.get("runner", "phpunit")
        if runner not in RUNNERS:
            fail("runner", "must be one of: %s" % ", ".join(RUNNERS))
        args = options.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
            fail("args", "must be a list of %s arguments" % runner)
        for argument in args:
            if argument.split("=", 1)[0] in OWN_FLAGS:
                fail("args", "%s is set by progon" % argument.split("=", 1)[0])
        install = options.get("install", COMPOSER_INSTALL)
        if not isinstance(install, str):
            fail("install", "must be a shell command, or \"\" for none")
        return {"runner": runner, "args": list(args), "install": install}

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", [])
        if not isinstance(default, list) or not all(isinstance(a, str) and a for a in default):
            fail("default", "must be a list of narrowing arguments")
        allow = selection.get("allow", DEFAULT_ALLOW)
        if not isinstance(allow, list) or not all(a in DEFAULT_ALLOW for a in allow):
            fail("allow", "must be a list of: %s" % ", ".join(DEFAULT_ALLOW))
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        if not args:
            return self._narrowing(profile.selection["default"], DEFAULT_ALLOW)
        return self._narrowing(args, profile.selection["allow"])

    def _narrowing(self, args, allow):
        """{"flags": [...], "paths": [...]}: `--filter X`, `--group G`, `--exclude-group G`, `--testsuite S` (also
        `--flag=value`), and test files or directories relative to workdir."""
        flags, paths, index = [], [], 0
        while index < len(args):
            token = args[index]
            if token.startswith("-"):
                name, sep, value = token.partition("=")
                if name not in VALUE_FLAGS:
                    raise UsageError("php: unknown narrowing argument %s (known: %s, test paths)"
                                     % (name, ", ".join(VALUE_FLAGS)))
                check_allowed(name, allow, "php")
                if not sep:
                    index += 1
                    if index >= len(args):
                        raise UsageError("php: %s needs a value" % name)
                    value = args[index]
                flags += [name, value]
            else:
                check_allowed("paths", allow, "php")
                if token.startswith("/") or ".." in Path(token).parts:
                    raise UsageError("php: a test path must be relative to workdir: %s" % token)
                paths.append(token)
            index += 1
        return {"flags": flags, "paths": paths}

    def describe_selection(self, selection):
        return " ".join(selection["flags"] + selection["paths"])

    def environment(self, profile, ctx):
        return {"COMPOSER_HOME": ctx.scratch_dir + "/composer", "COMPOSER_CACHE_DIR": ctx.scratch_dir + "/composer/cache",
                "COMPOSER_NO_INTERACTION": "1"}

    def preparation(self, profile, ctx):
        if not profile.options["install"]:
            return []
        return ['export PATH="$COMPOSER_HOME/bin:$PATH"; ' + profile.options["install"]]

    def snapshot_extras(self, profile, selection, src):
        """What `collect` needs from the snapshot, noted in the selection: the project's failOn* settings (its PHPUnit
        configuration) and workdir (Pest's paths start there)."""
        selection["fail_on"] = sorted(fail_on(profile, Path(src)))
        selection["workdir"] = profile.workdir
        return {}

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        r = lambda name: quote([report + "/" + name])  # noqa: E731 - a report file, quoted
        binary = "vendor/bin/" + profile.options["runner"]
        argv = [binary, "--log-junit", report + "/" + JUNIT_FILE, "--log-events-text", report + "/" + EVENTS_FILE,
                "--teamcity"] + profile.options["args"] + selection["flags"] + selection["paths"]
        return "\n".join([
            "mkdir -p %s; rm -f %s" % (quote([report]), " ".join(r(f) for f in (JUNIT_FILE, EVENTS_FILE, CONSOLE,
                                                                                 EXIT_FILE))),
            "if [ -x %s ]; then" % quote([binary]),
            "  { %s 2>&1; printf '%%s\\n' \"$?\" > %s; } | progon_progress > %s" % (quote(argv), r(EXIT_FILE),
                                                                                   r(CONSOLE)),
            "else",
            "  echo %s > %s; printf '%%s\\n' %s > %s" % (
                quote(["progon: %s is not there: the project's dependencies are not installed (composer install)"
                       % binary]), r(CONSOLE), MISSING, r(EXIT_FILE)),
            "fi",
            'c=$(cat %s 2>/dev/null)' % r(EXIT_FILE),
            # No test selected is no test executed, not a failure of the command: PHPUnit's "No tests executed!" and
            # Pest's empty run exit 1 with an empty report (a crash leaves none, or an empty file).
            "if [ \"$c\" = 1 ] && [ -f %s ] && grep -Eq '<testsuites[[:space:]]*/>' %s && ! grep -q '<testcase' %s; "
            "then c=0; fi" % (r(JUNIT_FILE), r(JUNIT_FILE), r(JUNIT_FILE)),
            "case \"$c\" in %s) c=2 ;; '') c=1 ;; esac" % MISSING,
            "printf '%%s\\n' \"$c\" > %s" % quote([ctx.exit_file]),
        ])

    def progress_awk(self):
        def rule(message, kind, pattern=""):
            return junit.ProgressRule(r"^##teamcity\[%s name='%s" % (message, pattern), kind,
                                      head=r"##teamcity\[%s name='" % message, tail="' .*")
        # A test counts by its first outcome: testFailed and testIgnored come before the testFinished of the same test.
        # A risky test is a testFailed without details (no place): it passes (unless the project fails risky tests,
        # which the report says).
        return junit.progress_program([
            rule("testSuiteStarted", "suite-start"), rule("testSuiteFinished", "suite-end"),
            junit.ProgressRule(r"^##teamcity\[testFailed name='.*' details=''", "pass",
                               head=r"##teamcity\[testFailed name='", tail="' message=.*"),
            junit.ProgressRule(r"^##teamcity\[testFailed name='", "fail", head=r"##teamcity\[testFailed name='",
                               tail="' message=.*"),
            rule("testIgnored", "skip"), rule("testFinished", "pass")], default_suite="tests")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        selection = selection or {}
        console = _read(report_dir / CONSOLE)
        if _read(report_dir / EXIT_FILE).strip() == MISSING:
            return [], [model.new_stage("php", "fail", console.strip() or "the runner is not in vendor/bin",
                                        report_dir / CONSOLE)], None
        prefix = _prefix(selection.get("workdir"))
        pest = options["runner"] == "pest"
        events, runner_events = parse_events(_read(report_dir / EVENTS_FILE))
        failing = set(selection["fail_on"] if "fail_on" in selection else DEFAULT_FAILING)
        if _read(report_dir / EXIT_FILE).strip() in ("0", ""):
            failing = set()  # the tool passed the run: no issue fails a test
        tests, stages = [], []
        path = report_dir / JUNIT_FILE
        fatal = any(FATAL_RE.match(line.strip()) for line in console.splitlines())
        if path.is_file() and path.stat().st_size:
            try:
                tests = junit.parse_file(path, suite_from="classname", locate=lambda f: _locate(f, prefix, pest))
            except (OSError, ValueError, junit.ET.ParseError) as exc:
                if not fatal:  # a fatal error can cut the report: the console says what ran
                    stages.append(model.new_stage("collection", "fail", "the JUnit report cannot be read: %s" % exc,
                                                  path))
        for test in tests:
            _tidy(test, pest, prefix)
        if not tests and not stages:
            # No report (a fatal error stopped PHP before it was written): the TeamCity messages of the console tell
            # the tests that finished, and the test that was running when PHP stopped.
            tests = parse_teamcity(console, prefix)
        for test in tests:
            _apply_events(test, events.get(_event_id(test, pest)) or [], failing)
        if not tests and not stages:
            tests += load_failures(console)
        tests = fatal_failures(console, tests)
        if not any(t["status"] == model.FAILED for t in tests):
            tests += runner_failures(runner_events, failing)
        return tests, stages, None


def _read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _prefix(workdir):
    """workdir as the start of a path from the repository root: "" or `php app/`."""
    workdir = (workdir or ".").strip("/")
    return "" if workdir in ("", ".") else workdir + "/"


def _place(path, line, prefix):
    """(path from the repository root, line) of a path a tool printed (absolute, or relative to workdir), or None for
    one outside the repository or in vendor/."""
    if path.startswith("/"):
        if not path.startswith(REPO_ROOT):
            return None
        path = path[len(REPO_ROOT):]
    else:
        path = prefix + path
    if path.startswith(prefix + "vendor/"):
        return None
    return path, int(line)


def _test_root(own, prefix):
    """The tests' own tree of a test's file: its top directory below workdir (`tests/`)."""
    rest = own[len(prefix):] if own.startswith(prefix) else own
    return prefix + rest.split("/", 1)[0] + "/" if "/" in rest else None


def _trace_places(text, prefix):
    places = []
    for line in (text or "").splitlines():
        match = TRACE_LINE_RE.match(line.strip())
        if match:
            place = _place(match.group(1), match.group(2), prefix)
            if place:
                places.append(place)
    return places


def _locate(failure, prefix, pest):
    """The failure's place: the first `path:line` of its trace in the tests' own tree, else the first in the
    snapshot."""
    own = (failure.file or "").split("::", 1)[0]
    if own.startswith(REPO_ROOT):
        own = own[len(REPO_ROOT):]
    elif own and pest:  # Pest's file attribute starts at workdir
        own = prefix + own
    places = _trace_places(failure.text, prefix)
    root = _test_root(own, prefix) if own else None
    for place in places:
        if root and place[0].startswith(root):
            return place
    return places[0] if places else None


def _tidy(test, pest, prefix):
    """Pest's report: the file attribute holds `file::test name` from workdir, and a failure's text starts with the
    test's name and has `at path:line` lines (places, not the message)."""
    path = test.get("filePath")
    if path and "::" in path:
        path = path.split("::", 1)[0]
    if path and pest and not path.startswith("/"):
        path = prefix + path
    if path:
        test["filePath"] = path
    message = test.get("message")
    if pest and message:
        if message.startswith(test["name"]):
            message = message[len(test["name"]):]
        test["message"] = "\n".join(l for l in message.strip().splitlines() if not PEST_AT_RE.match(l.strip())) \
            or test["message"]


def _event_id(test, pest):
    """The id the event log gives the test: `Class::method` (`#name` or `#0` for a data set); Pest's
    `P\\Class::__pest_evaluable_<description>`."""
    # the JUnit layer writes a namespace with dots; PHP's own separator, which the event log keeps, is `\`
    classname = ((test.get("extra") or {}).get("classname") or (test["suite"] or [""])[0]).replace(".", "\\")
    name = test["name"]
    data = DATA_SET_RE.match(name)
    suffix = ""
    if data:
        name = data.group(1)
        suffix = "#" + (data.group(2) if data.group(2) is not None else data.group(3))
    if pest:
        return "P\\%s::__pest_evaluable_%s%s" % (classname, re.sub(r"\W", "_", name), suffix)
    return "%s::%s%s" % (classname, name, suffix)


def parse_events(text):
    """({test id: [(category, message, place or None)]}, [(category, message)] of the run) of PHPUnit's event log."""
    found, runner = {}, []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        following = lines[index + 1].strip() if index + 1 < len(lines) else ""
        match = EVENT_RE.match(line)
        if match:
            category = CATEGORIES.get(match.group(1))
            place = (match.group(3), int(match.group(4))) if match.group(3) else None
            if category:
                found.setdefault(match.group(2), []).append((category, following, place))
            continue
        match = RUNNER_EVENT_RE.match(line)
        if match:
            runner.append((CATEGORIES[match.group(1)], match.group(2).strip()))
    return found, runner


def _apply_events(test, events, failing):
    for category, message, place in events:
        shown = place and _place(place[0], place[1], "")
        if category == "skipped" and test["status"] == model.SKIPPED:
            todo = message == "__TODO__"  # Pest's todo
            test["message"] = "todo" if todo else message
            if todo:
                test["rawStatus"] = "todo"
        elif category == "incomplete" and test["status"] == model.SKIPPED:
            test.update(status=model.OTHER, rawStatus="incomplete", message=message)
        if category in failing and test["status"] != model.FAILED:
            test["status"] = model.FAILED
            test["rawStatus"] = category
            # the test keeps its own place; where the issue was triggered (a deprecated call in src/) is in the message
            test["message"] = "%s: %s%s" % (category, message, " (%s:%d)" % shown if shown else "")
        elif category not in ("skipped", "incomplete"):
            issue = {"kind": category, "message": message}
            if shown:
                issue.update(file=shown[0], line=shown[1])
            test.setdefault("extra", {}).setdefault("issues", []).append(issue)


def runner_failures(events, failing):
    """A failed test `(phpunit)` per distinct run-level issue the run fails on (a PHPUnit warning about the
    configuration)."""
    tests, seen = [], set()
    for category, message in events:
        if category in failing and (category, message) not in seen:  # a warning PHPUnit repeats is one failure
            seen.add((category, message))
            tests.append(model.new_test("(phpunit)", model.FAILED, ["php"], message="%s: %s" % (category, message),
                                        rawStatus=category))
    return tests


def load_failures(text):
    """A `(load)` failure for an error inside PHPUnit before any test ran (a test file that does not parse)."""
    if INSIDE_ERROR not in text:
        return []
    message, place = "an error occurred inside PHPUnit", None
    for line in text.splitlines():
        if line.startswith("Message:"):
            message = line[len("Message:"):].strip()
        location = LOCATION_RE.match(line.strip())
        if location and place is None:
            place = _place(location.group(1), location.group(2), "")
    fields = {"message": message, "rawStatus": "load"}
    if place:
        fields.update(filePath=place[0], line=place[1])
    return [model.new_test("(load)", model.FAILED, ["php"], **fields)]


TEAMCITY_RE = re.compile(r"^##teamcity\[(\w+)((?: \w+='(?:[^'|]|\|.)*')*) *\]$")
ATTRIBUTE_RE = re.compile(r"(\w+)='((?:[^'|]|\|.)*)'")
TEAMCITY_ESCAPES = {"'": "'", "n": "\n", "r": "\r", "|": "|", "[": "[", "]": "]"}


def _unescape(value):
    return re.sub(r"\|(.)", lambda m: TEAMCITY_ESCAPES.get(m.group(1), m.group(1)), value)


def parse_teamcity(text, prefix=""):
    """Test records of the console's TeamCity messages (`--teamcity`), for a run without a report: a test's suite is
    its class (as the JUnit layer writes it, with dots), its outcome its testFailed (one without details is a risky
    test: it passed) or testIgnored, else passed once finished; a test started and never finished is `running` in its
    extra (PHP stopped in it)."""
    tests, current, suites = [], None, []
    for line in text.splitlines():
        match = TEAMCITY_RE.match(line.strip())
        if not match:
            continue
        kind, attributes = match.group(1), {k: _unescape(v) for k, v in ATTRIBUTE_RE.findall(match.group(2))}
        hint = attributes.get("locationHint", "")
        if kind == "testSuiteStarted":
            classname = hint.split("::\\", 1)[1] if "::\\" in hint else None
            suites.append(classname.replace("\\", ".") if classname and "::" not in classname else None)
        elif kind == "testSuiteFinished" and suites:
            suites.pop()
        elif kind == "testStarted":
            path = hint.split("://", 1)[-1].split("::", 1)[0]
            current = {"name": attributes.get("name", ""), "suite": next((s for s in reversed(suites) if s), "php"),
                       "status": model.PASSED, "file": (_place(path, 0, prefix) or (path, 0))[0], "message": None,
                       "place": None, "finished": False}
            tests.append(current)
        elif kind in ("testFailed", "testIgnored") and current:
            if kind == "testFailed" and not attributes.get("details"):
                continue  # risky
            current["status"] = model.FAILED if kind == "testFailed" else model.SKIPPED
            current["message"] = attributes.get("message") or None
            places = _trace_places(attributes.get("details", ""), prefix)
            root = _test_root(current["file"], prefix)
            current["place"] = next((p for p in places if root and p[0].startswith(root)), places[0] if places else None)
        elif kind == "testFinished" and current:
            current["finished"] = True
    records = []
    for test in tests:
        fields = {"message": test["message"], "extra": {"classname": test["suite"]}}
        if test["place"]:
            fields.update(filePath=test["place"][0], line=test["place"][1])
        elif test["file"]:
            fields["filePath"] = test["file"]
        if not test["finished"]:
            fields["extra"]["running"] = True
        records.append(model.new_test(test["name"], test["status"], [test["suite"]], **fields))
    return records


def fatal_failures(text, tests):
    """`tests` with each PHP fatal error the run printed: the test that was running when PHP stopped fails with it,
    placed at its own frame of the error's trace in its tests' tree (else where the error is); a fatal error outside
    any test is a failed test `(fatal)`."""
    lines = text.splitlines()
    running = next((t for t in reversed(tests) if (t.get("extra") or {}).get("running")), None)
    for index, line in enumerate(lines):
        match = FATAL_RE.match(line.strip())
        if not match:
            continue
        place = _place(match.group(2), match.group(3), "")
        frames = [p for p in (_place(m.group(1), m.group(2), "") for m in (FRAME_RE.match(l.strip())
                                                                          for l in lines[index + 1:]) if m) if p]
        if running is not None:
            root = _test_root(running.get("filePath") or "", "")
            own = next((f for f in frames if root and f[0].startswith(root)), None)
            running.update(status=model.FAILED, rawStatus="fatal", message="PHP Fatal error: %s" % match.group(1))
            if own or place:
                running["filePath"], running["line"] = own or place
            running["extra"].pop("running", None)
            running = None
        else:
            fields = {"message": match.group(1), "rawStatus": "fatal"}
            if place:
                fields.update(filePath=place[0], line=place[1])
            tests.append(model.new_test("(fatal)", model.FAILED, ["php"], **fields))
    for test in tests:
        (test.get("extra") or {}).pop("running", None)
    return tests


def fail_on(profile, src):
    """The issue categories that fail a test: PHPUnit's default (a PHPUnit warning), then the `failOn*` attributes of
    the project's PHPUnit configuration (the `--configuration`/`-c` of the args, else phpunit.xml, else
    phpunit.xml.dist in workdir), then the args' `--fail-on-*` and `--do-not-fail-on-*` flags."""
    import xml.etree.ElementTree as ElementTree
    args = profile.options["args"]
    workdir = Path(src) / profile.workdir if profile.workdir not in ("", ".") else Path(src)
    given = None
    for index, argument in enumerate(args):
        if argument in ("--configuration", "-c") and index + 1 < len(args):
            given = args[index + 1]
        elif argument.startswith("--configuration="):
            given = argument.split("=", 1)[1]
    if given:
        candidates = [workdir / given / "phpunit.xml", workdir / given / "phpunit.xml.dist"] \
            if (workdir / given).is_dir() else [workdir / given]
    else:
        candidates = [workdir / "phpunit.xml", workdir / "phpunit.xml.dist"]
    categories = set(DEFAULT_FAILING)
    for candidate in candidates:
        if candidate.is_file():
            try:
                root = ElementTree.fromstring(candidate.read_bytes())
            except ElementTree.ParseError:
                break  # PHPUnit says what is wrong with it
            if root.get("failOnAllIssues") == "true":
                categories.update(ALL_ISSUES)
            for attribute, category in CONFIG_ATTRIBUTES.items():
                if root.get(attribute) == "true":
                    categories.add(category)
                elif root.get(attribute) == "false":
                    categories.discard(category)
            break
    for argument in args:
        if argument == "--fail-on-all-issues":
            categories.update(ALL_ISSUES)
        elif argument.startswith("--fail-on-"):
            categories.add(argument[len("--fail-on-"):])
        elif argument.startswith("--do-not-fail-on-"):
            categories.discard(argument[len("--do-not-fail-on-"):])
    return categories
