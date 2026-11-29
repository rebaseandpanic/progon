"""PHP adapter: PHPUnit (the default) or Pest, from the project's `vendor/bin`.

One run of the tool writes three things: the JUnit report (`--log-junit`), PHPUnit's event log (`--log-events-text`)
and TeamCity messages on the console (`--teamcity`), which the live progress filter reads. The results come from the
JUnit report; the event log adds what the report leaves out: the reason of a skipped or incomplete test (the report has
an empty `<skipped/>` for both), Pest's `todo`, and the issues PHPUnit records for a test (risky, deprecations,
warnings, notices) or for the whole run (a PHPUnit warning about the configuration). An incomplete test is `other`
(client/docs/model.md); Pest's todo is skipped, `todo`.

The tool's exit is judged by `collect`, from its reports (the runner always gets 0, or 2 for a runner that is not
in vendor/bin): a failed test explains it; a selection of none (exit 1, an empty report) is no test executed; an issue
fails its test only when it is all a failed run (exit 1) has, by the settings PHPUnit 13.4.8 computes (Merger,
ShellExitCodeCalculator) from the configuration the run read (copied when the tool starts, after the preparation) and
the args; beside a failed test, issues stay listed (which ones PHPUnit counted is not known); an exit nothing explains
fails the `php` stage. A class whose setUpBeforeClass() errored or skipped it, which the JUnit report leaves out, is a
test `(setUpBeforeClass)` or `(skipped class)`.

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
CONFIG_COPY = "phpunit-config.xml"  # the PHPUnit configuration the run read, copied when the tool starts
CONFIG_NAMES = ("phpunit.xml", "phpunit.dist.xml", "phpunit.xml.dist")  # PHPUnit's XmlConfigurationFileFinder
MISSING = "missing"  # the exit file's word for a runner that is not in vendor/bin
REPO_ROOT = "/work/repo/"
RUNNERS = ("phpunit", "pest")
VALUE_FLAGS = ("--filter", "--group", "--exclude-group", "--testsuite")
DEFAULT_ALLOW = list(VALUE_FLAGS) + ["paths"]
OWN_FLAGS = ("--log-junit", "--log-events-text", "--log-events-verbose-text", "--teamcity", "--log-teamcity",
             "--colors", "--no-output", "--no-results", "--list-tests", "--list-groups", "--list-suites")
# Composer's latest composer.phar when the image has none: an HTTP error fails the download (-f), and the file must
# run as Composer before it is used
COMPOSER_INSTALL = ('if ! command -v composer >/dev/null 2>&1; then mkdir -p "$COMPOSER_HOME/bin" && curl -fsSL -o '
                    '"$COMPOSER_HOME/bin/composer.phar" https://getcomposer.org/download/latest-stable/composer.phar && '
                    'php "$COMPOSER_HOME/bin/composer.phar" --version >/dev/null && '
                    'mv "$COMPOSER_HOME/bin/composer.phar" "$COMPOSER_HOME/bin/composer" && '
                    'chmod +x "$COMPOSER_HOME/bin/composer"; fi && composer install --no-interaction --no-progress')
INSIDE_ERROR = "An error occurred inside PHPUnit."
LOCATION_RE = re.compile(r"^Location: (.+):(\d+)$")
# the last ` in <path> on line N` (or `:N`) is the place: the message can name another (`previously declared in`)
FATAL_RE = re.compile(r"^(?:PHP )?Fatal error: +(.+) in (/.+?)(?: on line |:)(\d+)$")
TRACE_LINE_RE = re.compile(r"^(?:at )?(.+\.php):(\d+)$")  # PHPUnit: `path:line`; Pest: `at path:line`
FRAME_RE = re.compile(r"^#\d+ (/.+?)\((\d+)\)")  # a PHP stack frame after a fatal error
PEST_AT_RE = re.compile(r"^at \S.*:\d+$")
DATA_SET_RE = re.compile(r'^(.+?) with data set (?:"(.*)"|#(\d+))$')
EMPTY_REPORT_RE = re.compile(r"<testsuites\s*/>")

# The event log (PHPUnit 13.4.8's Event asString()): `Test Skipped (Class::method)`, an issue's `(Class::method, issue
# triggered by test code calling into first-party code, ignored by baseline) in path:line`, its message on the lines
# after it, up to the next event's line.
EVENT_RE = re.compile(r"^Test (Skipped|Marked Incomplete|Considered Risky|Triggered (?:PHP |PHPUnit )?"
                      r"(?:Deprecation|Warning|Notice|Error)) \((.+?)\)(?: in (.+):(\d+))?$")
RUNNER_EVENT_RE = re.compile(r"^Test Runner Triggered (PHPUnit Warning|PHPUnit Deprecation|PHPUnit Notice|Warning|"
                             r"Deprecation) \((.*)$")
HOOK_ERRORED_RE = re.compile(r"^(Before First|After Last) Test Method Errored \((.+)::(\w+)\)$")
SUITE_SKIPPED_RE = re.compile(r"^Test Suite Skipped \((.+?), (.*)\)$")
# the first line of an event: what ends the message of the one before it
EVENT_START_RE = re.compile(r"^(Test |PHPUnit |Bootstrap |Event Facade |Data Provider |Before |After |Pre |Post |"
                            r"Extension |Child Process |Garbage |Test Runner |Test Suite )")
# An event's kind → its category (the failOn settings name them)
CATEGORIES = {"Skipped": "skipped", "Marked Incomplete": "incomplete", "Considered Risky": "risky",
              "Triggered Deprecation": "deprecation", "Triggered PHP Deprecation": "deprecation",
              "Triggered PHPUnit Deprecation": "phpunit-deprecation", "Triggered PHPUnit Notice": "phpunit-notice",
              "Triggered PHPUnit Warning": "phpunit-warning", "Triggered Warning": "warning",
              "Triggered PHP Warning": "warning", "Triggered Notice": "notice", "Triggered PHP Notice": "notice",
              "Triggered Error": "error", "PHPUnit Warning": "phpunit-warning",
              "PHPUnit Deprecation": "phpunit-deprecation", "PHPUnit Notice": "phpunit-notice", "Warning": "warning",
              "Deprecation": "deprecation"}
# what PHPUnit does not count for its exit (its issue filter, its baseline): listed, never failing
IGNORED_MARKS = ("suppressed using operator", "ignored by test", "ignored by filter", "ignored by baseline")
# PHPUnit 13.4.8 (TextUI/Configuration/Merger.php, TextUI/ShellExitCodeCalculator.php): each setting is the command
# line's --fail-on-X when given, else the XML's failOnX (false, but failOnPhpunitWarning true); failOnAllIssues turns all
# on; each failOnX then turns its own on; --do-not-fail-on-X turns it off, last. Deprecations by their trigger.
POLICY_SETTINGS = ("deprecation", "self-deprecation", "direct-deprecation", "indirect-deprecation",
                   "phpunit-deprecation", "phpunit-notice", "phpunit-warning", "incomplete", "notice", "risky",
                   "skipped", "warning")
ALL_ISSUES = ("deprecation", "phpunit-deprecation", "phpunit-notice", "phpunit-warning", "incomplete", "notice",
              "risky", "skipped", "warning")
XML_DEFAULTS = {"phpunit-warning": True}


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
                    # a value that starts with `-` is given as `--flag=-value`: else it is the next flag
                    if index >= len(args) or args[index].startswith("-"):
                        raise UsageError("php: %s needs a value (one that starts with -: %s=-value)" % (name, name))
                    value = args[index]
                if not value:
                    raise UsageError("php: %s needs a value, not an empty one" % name)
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
        """What `collect` needs from the snapshot, noted in the selection: workdir (Pest's paths start there). The
        configuration's failOn settings are read from the copy the run makes (`phpunit-config.xml`), after its
        preparation."""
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
                                                                                 EXIT_FILE, CONFIG_COPY))),
            # the configuration the tool reads, as it is now (after the preparation): its failOn settings
            _config_copy(profile.options["args"], r(CONFIG_COPY)),
            "if [ -x %s ]; then" % quote([binary]),
            "  { %s 2>&1; printf '%%s\\n' \"$?\" > %s; } | progon_progress > %s" % (quote(argv), r(EXIT_FILE),
                                                                                   r(CONSOLE)),
            "else",
            "  echo %s > %s; printf '%%s\\n' %s > %s" % (
                quote(["progon: %s is not there: the project's dependencies are not installed (composer install)"
                       % binary]), r(CONSOLE), MISSING, r(EXIT_FILE)),
            "fi",
            # The tool's own exit is judged by `collect` (a failed test, a selection of none, or a failed stage), from
            # its reports: the runner gets 0, or 2 for a runner that is not there.
            'if [ "$(cat %s 2>/dev/null)" = %s ]; then c=2; else c=0; fi' % (r(EXIT_FILE), MISSING),
            "printf '%%s\\n' \"$c\" > %s" % quote([ctx.exit_file]),
        ])

    def progress_awk(self):
        # a name's end: the next attribute (TeamCity writes a quote of the name as |')
        tail = "' (locationHint|message|details|duration|flowId|nodeId|parentNodeId)=.*"

        def rule(message, kind, pattern=r".*"):
            return junit.ProgressRule(r"^##teamcity\[%s name='%s" % (message, pattern), kind,
                                      head=r"##teamcity\[%s name='" % message, tail=tail)
        # A test counts by its first outcome: testFailed and testIgnored come before the testFinished of the same test.
        # A risky test (PHPUnit: a testFailed without details; Pest: a testIgnored with PHPUnit's risky message) passes
        # live, unless the project fails risky tests, which the report says.
        risky = "' message='This test did not perform any assertions'"
        # the total: the tests the run will run, as the tool counts them before the first (data sets each one)
        count = junit.ProgressRule(r"^##teamcity\[testCount count='[0-9]+'", "total",
                                   head=r"##teamcity\[testCount count='", tail="' .*")
        return junit.progress_program([
            count,
            rule("testSuiteStarted", "suite-start"), rule("testSuiteFinished", "suite-end"),
            rule("testFailed", "pass", r".*' message='[^']*' details=''"), rule("testFailed", "fail"),
            rule("testIgnored", "pass", ".*" + risky), rule("testIgnored", "skip"), rule("testFinished", "pass")],
            default_suite="tests")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        selection = selection or {}
        console = _read(report_dir / CONSOLE)
        code = _read(report_dir / EXIT_FILE).strip()
        if code == MISSING:
            return [], [model.new_stage("php", "fail", console.strip() or "the runner is not in vendor/bin",
                                        report_dir / CONSOLE)], None
        prefix = _prefix(selection.get("workdir"))
        pest = options["runner"] == "pest"
        events = parse_events(_read(report_dir / EVENTS_FILE))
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
            _list_events(test, events["tests"].get(_event_id(test, pest)) or [])
        tests += class_records(events, console, prefix)
        if not tests and not stages:
            tests += load_failures(console, prefix)
        tests = fatal_failures(console, tests)
        if stages:
            return tests, stages, None
        policy = failing_policy(_read(report_dir / CONFIG_COPY) or None, options["args"])
        # The tool's exit, explained: a failed test explains it; an issue does when it is all there is (PHPUnit
        # failed the run on its settings, and nothing else failed): that issue's test fails, or a run-level issue is
        # a failed test `(phpunit)`. Where the issues do not explain it either, the run fails its `php` stage.
        if code not in ("0", "") and not any(t["status"] == model.FAILED for t in tests):
            if code == "1" and not tests and _no_test_selected(report_dir, console):
                return tests, [], None
            if code == "1":
                for test in tests:
                    _fail_on_issues(test, policy)
                if not any(t["status"] == model.FAILED for t in tests):
                    tests += runner_failures(events["runner"], policy)
            if not any(t["status"] == model.FAILED for t in tests):
                stages.append(model.new_stage("php", "fail", "%s exited %s without a failed test or an issue its "
                                              "settings fail on (%s)" % (options["runner"], code or "with no code",
                                                                         _last_words(console)),
                                              report_dir / CONSOLE))
        if events["runner"] and not any(t["name"] == "(phpunit)" for t in tests):
            # the run's own issues, listed whole: a stage that did not fail
            stages.append(model.new_stage("phpunit-issues", "ok", "; ".join(
                "%s: %s" % (category, message) for category, message, _ in events["runner"])[:2000]))
        for test in tests:
            extra = test.get("extra") or {}
            extra.pop("_issues", None)
            if "extra" in test and not extra:
                del test["extra"]
        return tests, stages, None


def _config_copy(args, target):
    """Shell that copies the configuration PHPUnit reads (XmlConfigurationFileFinder: `--configuration`/`-c` a file,
    or a directory's phpunit.xml, phpunit.dist.xml, phpunit.xml.dist; with `--no-configuration` none) to `target`."""
    given, none = None, False
    for index, argument in enumerate(args):
        if argument in ("--configuration", "-c") and index + 1 < len(args):
            given = args[index + 1]
        elif argument.startswith("--configuration="):
            given = argument.split("=", 1)[1]
        elif argument == "--no-configuration":
            none = True
    if given is None and none:
        return ":"
    directory = given if given is not None else "."
    found = "for f in %s; do if [ -f \"$f\" ]; then cp \"$f\" %s; break; fi; done" % (
        " ".join(quote([directory + "/" + name]) for name in CONFIG_NAMES), target)
    if given is None:
        return found
    return "if [ -d %s ]; then %s; elif [ -f %s ]; then cp %s %s; fi" % (
        quote([given]), found, quote([given]), quote([given]), target)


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
    if path and pest and not path.startswith("/") and not (prefix and path.startswith(prefix)):
        path = prefix + path  # the file attribute is from workdir; a place the locator found is from the root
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
    `P\Class::__pest_evaluable_<description>` (Pest's Str::evaluable)."""
    # the JUnit layer writes a namespace with dots; PHP's own separator, which the event log keeps, is `\`
    classname = ((test.get("extra") or {}).get("classname") or (test["suite"] or [""])[0]).replace(".", "\\")
    name = test["name"]
    data = DATA_SET_RE.match(name)
    suffix = ""
    if data:
        name = data.group(1)
        suffix = "#" + (data.group(2) if data.group(2) is not None else data.group(3))
    if pest:
        return "P\\%s::%s%s" % (classname, pest_evaluable(name), suffix)
    return "%s::%s%s" % (classname, name, suffix)


def pest_evaluable(description):
    """Pest 5's method name of a test description (src/Support/Str.php, evaluable): `_` doubled, spaces `_`, every
    byte not a letter, a digit, `_` or 0x80-0xff `_`."""
    code = description.replace("_", "__").replace(" ", "_").encode("utf-8")
    code = b"__pest_evaluable_" + re.sub(rb"[^a-zA-Z0-9_\x80-\xff]", b"_", code)
    return code.decode("utf-8", errors="replace")


def _message_after(lines, index):
    """The message lines after an event's first line, up to the next event."""
    message = []
    for line in lines[index + 1:]:
        if EVENT_START_RE.match(line):
            break
        message.append(line.rstrip())
    return "\n".join(message).strip()


def parse_events(text):
    """PHPUnit's event log: {"tests": {test id: [issue]}, "runner": [(category, message, None)], "hooks": [(class,
    method, message)], "skipped_suites": [(class, reason)]}; an issue is {category, message, place, trigger,
    ignored}: a deprecation's `trigger` self, direct, indirect or unknown (PHPUnit's IssueTrigger)."""
    found = {"tests": {}, "runner": [], "hooks": [], "skipped_suites": []}
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = EVENT_RE.match(line)
        if match:
            category = CATEGORIES.get(match.group(1))
            test_id, details = _details(match.group(2))
            trigger = next((d for d in details if d.startswith(("issue triggered by", "unknown if issue"))), None)
            issue = {"category": category, "message": _message_after(lines, index),
                     "place": (match.group(3), int(match.group(4))) if match.group(3) else None,
                     "trigger": _trigger(trigger) if category == "deprecation" else None,
                     "ignored": next((d for d in details if d in IGNORED_MARKS), None)}
            if category:
                found["tests"].setdefault(test_id, []).append(issue)
            continue
        match = RUNNER_EVENT_RE.match(line)
        if match:
            # the message is in the parentheses, over as many lines as it takes
            text_lines, rest = [match.group(2)], lines[index + 1:]
            for following in rest:
                if text_lines[-1].endswith(")") or EVENT_START_RE.match(following):
                    break
                text_lines.append(following)
            message = "\n".join(text_lines).strip()
            message = message[:-1].rstrip() if message.endswith(")") else message
            found["runner"].append((CATEGORIES[match.group(1)], message, None))
            continue
        match = HOOK_ERRORED_RE.match(line)
        if match:
            found["hooks"].append((match.group(2), match.group(3), _message_after(lines, index)))
            continue
        match = SUITE_SKIPPED_RE.match(line)
        if match:
            found["skipped_suites"].append((match.group(1), match.group(2)))
    return found


def _details(text):
    """(the test's id, the details PHPUnit adds after it) of an event's parentheses: the details are its known tails
    (a trigger, an ignored mark), taken from the end; a data set's name can hold `, ` itself."""
    details = []
    while True:
        head, sep, last = text.rpartition(", ")
        if sep and (last in IGNORED_MARKS or last.startswith(("issue triggered by", "unknown if issue"))):
            details.insert(0, last)
            text = head
            continue
        return text, details


def _trigger(text):
    """self, direct, indirect or unknown, of PHPUnit's `issue triggered by <caller> calling into <callee>`."""
    match = re.match(r"issue triggered by (.+) calling into (.+)$", text or "")
    if not match:
        return "unknown"
    caller, callee = (("first-party" in side or "test code" in side) for side in match.groups())
    if callee:
        return "self"
    return "direct" if caller else "indirect"


def _list_events(test, issues):
    """The test's issues in `extra.issues` (each with its place, its trigger, an `ignored` mark), and its reason: a
    skip's, an incomplete test's (status `other`), Pest's todo."""
    for issue in issues:
        category, message = issue["category"], issue["message"]
        if category == "skipped" and test["status"] == model.SKIPPED:
            todo = message == "__TODO__"  # Pest's todo
            test["message"] = "todo" if todo else message
            if todo:
                test["rawStatus"] = "todo"
            continue
        if category == "incomplete" and test["status"] in (model.SKIPPED, model.OTHER):
            test.update(status=model.OTHER, rawStatus="incomplete", message=message)
            continue
        entry = {"kind": category, "message": message}
        shown = issue["place"] and _place(issue["place"][0], issue["place"][1], "")
        if shown:
            entry.update(file=shown[0], line=shown[1])
        if issue["trigger"]:
            entry["trigger"] = issue["trigger"]
        if issue["ignored"]:
            entry["ignored"] = issue["ignored"]
        test.setdefault("extra", {}).setdefault("issues", []).append(entry)
    test.setdefault("extra", {})["_issues"] = issues


def _fails(issue, policy):
    if issue["ignored"]:
        return False
    if issue["category"] == "deprecation":
        trigger = issue["trigger"] or "unknown"
        return policy["deprecation" if trigger == "unknown" else trigger + "-deprecation"]
    return policy.get(issue["category"], False)


def _fail_on_issues(test, policy):
    """The test fails with the first of its issues its settings fail on (the test keeps its place; where the issue was
    triggered is in the message)."""
    issues = (test.get("extra") or {}).get("_issues") or []
    for issue in issues:
        if test["status"] != model.FAILED and _fails(issue, policy):
            shown = issue["place"] and _place(issue["place"][0], issue["place"][1], "")
            test["status"] = model.FAILED
            test["rawStatus"] = issue["category"]
            test["message"] = "%s: %s%s" % (issue["category"], issue["message"].splitlines()[0] if issue["message"]
                                            else "", " (%s:%d)" % shown if shown else "")


def runner_failures(events, policy):
    """A failed test `(phpunit)` per distinct run-level issue the settings fail on (a PHPUnit warning about the
    configuration), its message whole."""
    tests, seen = [], set()
    for category, message, _ in events:
        if policy.get(category) and (category, message) not in seen:  # a warning PHPUnit repeats is one failure
            seen.add((category, message))
            tests.append(model.new_test("(phpunit)", model.FAILED, ["php"], message="%s: %s" % (category, message),
                                        rawStatus=category))
    return tests


def class_records(events, console, prefix):
    """A failed test `(setUpBeforeClass)`/`(tearDownAfterClass)` per hook of a class that errored (its message and
    place from the console's TeamCity testFailed for the class), a skipped test `(skipped class)` per class skipped in
    its setUpBeforeClass (its reason): the JUnit report has neither."""
    failed, files = {}, {}
    for line in console.splitlines():
        match = TEAMCITY_RE.match(line.strip())
        if not match:
            continue
        attributes = {k: _unescape(v) for k, v in ATTRIBUTE_RE.findall(match.group(2))}
        if match.group(1) == "testFailed":
            failed[attributes.get("name")] = attributes
        elif match.group(1) == "testSuiteStarted" and "::" in attributes.get("locationHint", ""):
            path = attributes["locationHint"].split("://", 1)[-1].split("::", 1)[0]
            files[attributes.get("name")] = (_place(path, 0, prefix) or (path, 0))[0]
    tests = []
    for classname, method, message in events["hooks"]:
        found = failed.get(classname) or {}
        fields = {"message": found.get("message") or message or "%s errored" % method, "rawStatus": "error"}
        places = _trace_places(found.get("details", ""), prefix)
        root = _test_root(files.get(classname, ""), prefix)
        own = next((p for p in places if root and p[0].startswith(root)), None)
        if own or places:
            fields.update(filePath=(own or places[0])[0], line=(own or places[0])[1])
        tests.append(model.new_test("(%s)" % method, model.FAILED, [classname.replace("\\", ".")], **fields))
    for classname, reason in events["skipped_suites"]:
        tests.append(model.new_test("(skipped class)", model.SKIPPED, [classname.replace("\\", ".")], message=reason,
                                    extra={"_issues": [{"category": "skipped", "message": reason, "place": None,
                                                        "trigger": None, "ignored": None}]}))
    return tests


PEST_ERROR_RE = re.compile(r"^\s*([A-Za-z\\]+(?:Error|Exception))\s*$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def load_failures(text, prefix=""):
    """A `(load)` failure for an error before any test ran: inside PHPUnit (a test file that does not parse: `Message:`
    and `Location: path:line`), or Pest's bootstrap (Collision: the error's class, its message, `at path:line`)."""
    if INSIDE_ERROR in text:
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
    lines = [ANSI_RE.sub("", l) for l in text.splitlines() if not l.startswith("##teamcity")]
    for index, line in enumerate(lines):
        error = PEST_ERROR_RE.match(line)
        if not error:
            continue
        rest = [l.strip() for l in lines[index + 1:index + 6] if l.strip()]
        at = next((TRACE_LINE_RE.match(l) for l in rest if l.startswith("at ") and TRACE_LINE_RE.match(l)), None)
        if not at:
            continue
        fields = {"message": "%s: %s" % (error.group(1), rest[0]) if rest else error.group(1), "rawStatus": "load"}
        place = _place(at.group(1), at.group(2), prefix)
        if place:
            fields.update(filePath=place[0], line=place[1])
        return [model.new_test("(load)", model.FAILED, ["php"], **fields)]
    return []


def _no_test_selected(report_dir, console):
    """Whether the run selected no test: PHPUnit's "No tests executed!" or Pest's run of none, an empty report."""
    path = Path(report_dir) / JUNIT_FILE
    text = _read(path)
    if not EMPTY_REPORT_RE.search(text) or "<testcase" in text:
        return False
    return "No tests executed!" in console or not any(l.strip() for l in console.splitlines()
                                                      if "Duration" not in l and not l.startswith("##teamcity"))


def _last_words(console):
    lines = [ANSI_RE.sub("", l).strip() for l in console.splitlines() if l.strip() and not l.startswith("##teamcity")]
    return lines[-1][:200] if lines else "no output"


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


def failing_policy(config_text, args):
    """{setting: whether an issue of it fails the run} as PHPUnit 13.4.8 computes it (Merger, ShellExitCodeCalculator):
    from the configuration the run read (`config_text`, its root's failOn* attributes) and the args' flags."""
    import xml.etree.ElementTree as ElementTree
    xml = {}
    if config_text:
        try:
            root = ElementTree.fromstring(config_text.encode("utf-8"))
        except ElementTree.ParseError:
            root = None  # PHPUnit says what is wrong with it
        if root is not None:
            for attribute, value in root.attrib.items():
                if attribute.startswith("failOn"):
                    xml[_setting(attribute[len("failOn"):])] = value == "true"
    cli, cli_off = {}, set()
    for argument in args:
        if argument.startswith("--fail-on-"):
            cli[argument[len("--fail-on-"):]] = True
        elif argument.startswith("--do-not-fail-on-"):
            cli_off.add(argument[len("--do-not-fail-on-"):])

    def value(setting):
        if setting in cli:
            return cli[setting]
        return xml.get(setting, XML_DEFAULTS.get(setting, False))
    policy = {setting: False for setting in POLICY_SETTINGS}
    if value("all-issues"):
        policy.update({setting: True for setting in ALL_ISSUES})
    for setting in POLICY_SETTINGS:
        if setting.endswith("-deprecation") and setting != "phpunit-deprecation":
            continue
        if value(setting):
            policy[setting] = True
        if setting in cli_off:
            policy[setting] = False
    for kind in ("self", "direct", "indirect"):
        setting = kind + "-deprecation"
        policy[setting] = policy["deprecation"] or value(setting)
        if setting in cli_off:
            policy[setting] = False
    return policy


def _setting(name):
    """`PhpunitWarning` → `phpunit-warning` (the flag's form)."""
    return re.sub(r"(?<!^)([A-Z])", r"-\1", name).lower()
