"""JS/TS stack adapter: vitest (JUnit report), jest (JSON report), the Node test runner (`node --test`, JUnit report)
or Playwright Test (JSON report).

Dependencies are installed the lockfile way (`npm ci` by default) with the
npm cache under the run's scratch directory. Live progress comes from the
runner's console: vitest and jest verbose lines, the lines of progon's reporter
for Node (js_node_progress.mjs), Playwright's `list` lines. The suite of a test is its file (Playwright: its file and
project).
"""

import json
import posixpath
import re
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text

STREAM_FILE = "stream.log"
RUNNERS = ("vitest", "jest", "node", "playwright")
NARROWING = {"vitest": ("-t", "--testNamePattern"), "jest": ("-t", "--testNamePattern"),
             "node": ("--test-name-pattern",), "playwright": ("--grep", "-g")}
NODE_JUNIT = "node-junit.xml"
PLAYWRIGHT_JSON = "playwright.json"
ATTACHMENTS = "attachments"
ATTACHMENTS_TABLE = "attachments.tsv"
ATTACHMENTS_SCRIPT = "js_attachments.js"
NODE_REPORTER = "js_node_progress.mjs"
REPO_PREFIX = "/work/repo/"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# a place in the snapshot in Node's output: a stack frame `at fn (file:///work/repo/test/a.test.js:12:5)` (or without
# `file://`), the head of a load error `file:///work/repo/broken/a.js:3`
# a frame of a Node stack, `at fn (file:///work/repo/test/my%20suite.test.js:12:5)` or `at /work/repo/a.js:3:1`, and the
# head of a load error, `file:///work/repo/broken/a.js:3`: the place as a path from the repository root
NODE_FRAME_RE = re.compile(r"^\s*at (?:.*\()?((?:file://)?/[^()]+?):(\d+):\d+\)?\s*$")
NODE_LOAD_RE = re.compile(r"^\s*((?:file://)?/work/repo/.+?):(\d+)\s*$")
NODE_CAUSE_RE = re.compile(r"^\s*cause: (.+)$", re.MULTILINE)
NODE_ERROR_RE = re.compile(r"^\s*(\w*Error\b.*)$")
# Playwright's own error when a browser does not start (the first line of an attempt's error)
BROWSER_START_RE = re.compile(r"^(?:\w*Error: )?browserType\.launch(?:Persistent(?:Context)?)?:")
NODE_SUITE_FAIL = "PROGON-NODE fail "
PLAYWRIGHT_STATUSES = {"passed": model.PASSED, "failed": model.FAILED, "timedOut": model.FAILED,
                       "skipped": model.SKIPPED, "interrupted": model.OTHER}
LOCATION_RES = (
    re.compile(r"❯ (?:/work/repo/)?(\S+?):(\d+):\d+"),            # vitest:  ❯ src/a.test.ts:12:5
    re.compile(r"at .*?\((?:/work/repo/)?([^()\s]+?):(\d+):\d+\)"),    # V8 frame: at fn (/work/repo/src/a.test.ts:12:5)
)
OUTPUT_TAIL_LINES = 50


def _location(text):
    for pattern in LOCATION_RES:
        for match in pattern.finditer(text or ""):
            path = match.group(1)
            if "node_modules" in path:
                continue
            return path, int(match.group(2))
    return None


class JsAdapter(Adapter):
    name = "js"
    console_file = STREAM_FILE

    def validate_options(self, options, fail):
        allowed = {"runner", "install", "args"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        runner = options.get("runner", "vitest")
        if runner not in RUNNERS:
            fail("runner", "must be one of %s" % ", ".join(RUNNERS))
        result = {"runner": runner, "install": "npm ci --no-audit --no-fund", "args": []}
        if "install" in options:
            if not isinstance(options["install"], str):
                fail("install", "must be a shell command, or \"\" to skip installing")
            result["install"] = options["install"]
        if "args" in options:
            args = options["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
                fail("args", "must be a list of runner arguments")
            result["args"] = list(args)
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", [])
        if not isinstance(default, list) or not all(isinstance(p, str) and p for p in default):
            fail("default", "must be a list of file filters")
        allow = selection.get("allow", ["files", "-t", "--project"])
        if not isinstance(allow, list) or not all(a in ("files", "-t", "--project") for a in allow):
            fail("allow", "may contain \"files\", \"-t\" (a test name pattern, in the runner's own flag) and "
                          "\"--project\" (playwright)")
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        """Files (playwright also `file:line`), test name patterns in the runner's own flag (vitest and jest `-t`, one;
        node `--test-name-pattern`, repeatable: a test runs when it matches any; playwright `--grep`, one), playwright's
        `--project` (repeatable). A flag's value is the next argument unless that is a flag too (`--grep=-x` gives a
        value that starts with a dash)."""
        runner = profile.options["runner"]
        files = []
        patterns = []
        projects = []
        index = 0
        while index < len(args):
            token = args[index]
            name, value = (token.split("=", 1) + [None])[:2] if token.startswith("--") else (token, None)
            if name in NARROWING[runner] or (runner == "playwright" and name == "--project"):
                kind = "--project" if name == "--project" else "-t"
                check_allowed(kind, profile.selection["allow"], "js")
                if value is None:
                    index += 1
                    if index >= len(args) or args[index].startswith("-"):
                        raise UsageError("js: %s needs a value (`%s=VALUE` for one that starts with a dash)"
                                         % (name, name))
                    value = args[index]
                if not value:
                    raise UsageError("js: %s needs a value" % name)
                if kind == "--project":
                    projects.append(value)
                else:
                    if patterns and runner != "node":
                        raise UsageError("js: one %s for %s (a regular expression: join them with |)"
                                         % (NARROWING[runner][0], runner))
                    patterns.append(value)
            elif token.startswith("-"):
                raise UsageError("js: unknown narrowing argument %s for %s (a test name pattern: %s)"
                                 % (token, runner, " or ".join(NARROWING[runner])))
            else:
                check_allowed("files", profile.selection["allow"], "js")
                files.append(token)
            index += 1
        return {"files": files or list(profile.selection["default"]), "pattern": patterns[0] if patterns else None,
                "patterns": patterns, "projects": projects, "runner": runner,
                "workdir": "" if getattr(profile, "workdir", ".") in (".", "") else profile.workdir.strip("/") + "/"}

    def describe_selection(self, selection):
        parts = list(selection["files"])
        flag = NARROWING[selection.get("runner", "vitest")][0]
        for pattern in selection.get("patterns") or ([selection["pattern"]] if selection.get("pattern") else []):
            parts += [flag, pattern]
        parts += [p for project in selection.get("projects", []) for p in ("--project", project)]
        return " ".join(parts)

    def environment(self, profile, ctx):
        env = {"npm_config_cache": ctx.scratch_dir + "/npm", "CI": "true", "NO_COLOR": "1", "FORCE_COLOR": "0"}
        if profile.options["runner"] in ("node", "playwright"):
            # Node warns in every process that NO_COLOR is ignored next to FORCE_COLOR; FORCE_COLOR=0 is enough
            del env["NO_COLOR"]
        return env

    def preparation(self, profile, ctx):
        return [profile.options["install"]] if profile.options["install"] else []

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        runner = profile.options["runner"]
        if runner == "node":
            # progon's reporter on stdout (one line per finished test with its file, for the live progress), JUnit
            # into the report directory; source maps: a loader's (--import tsx) failure places are the TypeScript
            # file's lines
            reporter = "%s/%s" % (report, NODE_REPORTER)
            argv = ["node", "--enable-source-maps", "--test", "--test-reporter=%s" % reporter,
                    "--test-reporter-destination=stdout", "--test-reporter=junit",
                    "--test-reporter-destination=%s/%s" % (report, NODE_JUNIT)]
            for pattern in selection.get("patterns") or ([selection["pattern"]] if selection.get("pattern") else []):
                argv += ["--test-name-pattern", pattern]
            argv += profile.options["args"] + selection["files"]
            return "\n".join(['mkdir -p "%s"' % report, "cat > \"%s\" <<'PROGON_JS_EOF'" % reporter,
                              resource_text(NODE_REPORTER).rstrip("\n"), "PROGON_JS_EOF", self._run(argv, ctx)])
        if runner == "playwright":
            argv = ["npx", "--no-install", "playwright", "test", "--reporter=list,json", "--pass-with-no-tests"]
            # the files before --project: it takes every argument after it that is no flag
            argv += profile.options["args"] + selection["files"]
            if selection["pattern"]:
                argv += ["--grep", selection["pattern"]]
            argv += [p for project in selection.get("projects", []) for p in ("--project", project)]
            # the attachments of failed attempts (traces, screenshots), wherever the project's outputDir puts them,
            # go with the run's results: the JSON report names them
            script = "%s/%s" % (report, ATTACHMENTS_SCRIPT)
            return "\n".join([
                self._run(argv, ctx, env="PLAYWRIGHT_JSON_OUTPUT_NAME=%s" % quote(["%s/%s" % (report, PLAYWRIGHT_JSON)])),
                "cat > \"%s\" <<'PROGON_JS_EOF'" % script, resource_text(ATTACHMENTS_SCRIPT).rstrip("\n"), "PROGON_JS_EOF",
                'if [ -f "%s/%s" ]; then node "%s" "%s/%s" "%s/%s" "%s/%s" || :; fi' % (
                    report, PLAYWRIGHT_JSON, script, report, PLAYWRIGHT_JSON, report, ATTACHMENTS, report,
                    ATTACHMENTS_TABLE)])
        if runner == "vitest":
            argv = ["npx", "--no-install", "vitest", "run", "--reporter=verbose", "--reporter=junit",
                    "--outputFile.junit=%s/junit.xml" % report]
        else:
            argv = ["npx", "--no-install", "jest", "--ci", "--verbose", "--json", "--outputFile=%s/jest.json" % report]
        if selection["pattern"]:
            argv += ["-t", selection["pattern"]]
        argv += profile.options["args"] + selection["files"]
        return self._run(argv, ctx)

    def _run(self, argv, ctx, env=""):
        report = ctx.report_dir
        return "\n".join([
            'mkdir -p "%s"' % report,
            "{ %s%s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (env + " " if env else "", quote(argv), ctx.exit_file, report, STREAM_FILE),
        ])

    def progress_awk(self):
        return resource_text("js_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        stream = report_dir / STREAM_FILE
        if options["runner"] == "node":
            path = report_dir / NODE_JUNIT
            if not path.is_file():
                return [], [], None
            text = stream.read_text(errors="replace") if stream.is_file() else ""
            tests, problems = parse_node(path, text, selection.get("workdir", ""))
            return tests, [model.new_stage("test", "fail", p, stream) for p in problems], None
        if options["runner"] == "playwright":
            path = report_dir / PLAYWRIGHT_JSON
            if not path.is_file():
                return [], [], None
            tests, problems = parse_playwright(json.loads(path.read_text()), _attachments(report_dir))
            return tests, [model.new_stage("test", "fail", p, stream) for p in problems], None
        if options["runner"] == "vitest":
            path = report_dir / "junit.xml"
            tests = junit.parse_file(path, location_from=_location) if path.is_file() else []
        else:
            path = report_dir / "jest.json"
            tests = parse_jest(json.loads(path.read_text())) if path.is_file() else []
        if not tests:
            stream = report_dir / STREAM_FILE
            text = stream.read_text(errors="replace") if stream.is_file() else ""
            errors = [l.strip() for l in text.splitlines() if re.search(r"\b(Error|error TS\d+):", l)]
            if errors:
                tests.append(model.new_test("(run)", model.FAILED, ["js"], message="\n".join(errors[:10]),
                                            rawStatus="file-failed"))
        return tests, [], None


JEST_STATUSES = {"passed": model.PASSED, "failed": model.FAILED, "pending": model.SKIPPED, "skipped": model.SKIPPED,
                 "todo": model.PENDING, "disabled": model.SKIPPED}


def parse_jest(document):
    tests = []
    for result in document.get("testResults", []):
        file = result.get("name") or result.get("testFilePath") or "(file)"
        if file.startswith("/work/repo/"):
            file = file[len("/work/repo/"):]
        assertions = result.get("assertionResults", [])
        for assertion in assertions:
            status = JEST_STATUSES.get(assertion.get("status"), model.OTHER)
            name = " > ".join(list(assertion.get("ancestorTitles") or []) + [assertion.get("title") or "(unnamed)"])
            failures = "\n".join(assertion.get("failureMessages") or [])
            message = failures.strip().splitlines()[0] if failures.strip() else None
            location = _location(failures) if failures else None
            tests.append(model.new_test(name, status, [file], assertion.get("duration") or 0, message=message,
                                        trace=failures.strip() or None, filePath=location[0] if location else None,
                                        line=location[1] if location else None, rawStatus=assertion.get("status")))
        if not assertions and result.get("status") == "failed":
            message = (result.get("message") or "").strip()
            # jest prefixes the cause with a "● Test suite failed to run" heading.
            first = next((l.strip() for l in message.splitlines() if l.strip() and not l.strip().startswith("\u25cf")),
                         "test file failed")
            location = _location(message)
            tests.append(model.new_test("(file)", model.FAILED, [file], message=first, trace=message or None,
                                        filePath=location[0] if location else None,
                                        line=location[1] if location else None, rawStatus="file-failed"))
    return tests


# --- the Node test runner ---------------------------------------------------------------------------------------------

def _snapshot_path(location):
    """A Node location (`file://` URL or path) as a path from the repository root, or None outside the snapshot."""
    path = urllib.parse.unquote(location[len("file://"):]) if location.startswith("file://") else location
    return path[len(REPO_PREFIX):] if path.startswith(REPO_PREFIX) else None


def node_frames(text):
    """The places of a Node stack's frames inside the snapshot, in order (`at` lines only: never a path the message
    mentions)."""
    frames = []
    for line in (text or "").splitlines():
        match = NODE_FRAME_RE.match(line)
        if match:
            path = _snapshot_path(match.group(1))
            if path:
                frames.append((path, int(match.group(2))))
    return frames


def _node_place(failure):
    """A `locate` hook: the frame of the failing test's own file in the stack, else the first frame inside the
    snapshot that is not a dependency's."""
    # the cause's frames first: Node's own wrapper of a subtest's failure has a stack of its own, at the subtest's call
    text = failure.text or ""
    frames = node_frames(text.split("cause:", 1)[1]) + node_frames(text) if "cause:" in text else node_frames(text)
    own = [f for f in frames if f[0] == failure.file]
    if own:
        return own[0]
    others = [f for f in frames if "node_modules/" not in f[0]]
    return others[0] if others else None


def _suite_paths(path):
    """[(the describe and parent test names around a case, whether it names its file)] of a Node JUnit report, in the
    document's order: the nested `<testsuite>` names, outermost first."""
    paths = []

    def walk(element, names):
        for child in element:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "testsuite":
                walk(child, names + [child.get("name") or ""])
            elif tag == "testcase":
                paths.append((names, child.get("file") is not None))
    walk(ET.parse(path).getroot(), [])
    return paths


def _node_console(console):
    """What progon's reporter wrote: the files Node ran as entries of their own (file -> "pass"/"fail"), and the
    describes or parent tests that failed by themselves [(file, path, hook, line, message lines)]."""
    files, own = {}, []
    lines = console.splitlines()
    for index, line in enumerate(lines):
        if line.startswith("PROGON-NODE file-"):
            outcome, _, file = line[len("PROGON-NODE file-"):].partition(" ")
            files[file] = outcome
        elif line.startswith(NODE_SUITE_FAIL) and line.count("\t") == 3:
            file, name, hook, number = line[len(NODE_SUITE_FAIL):].split("\t")
            message = []
            for after in lines[index + 1:]:
                if not after.startswith("  > "):
                    break
                message.append(after[4:])
            own.append((file, name, hook, int(number) if number.isdigit() else None, message))
    return files, own


def parse_node(path, console, workdir=""):
    """(tests, problems) of a Node test runner JUnit report and progon's reporter's console.

    The suite is the test's file (from the repository root), the name its describe and parent test names and its own.
    A file Node ran as an entry of its own (the reporter tells which) is no test: passed, nothing in it matched the
    selection; failed, it did not load: `(file)`, with the error and place its console shows. A describe or parent test
    that failed by itself (an `after` or `before` hook that threw) is a failure of its own, at its hook's line. A report
    that names no file of its tests (a Node whose JUnit reporter writes no `file`) is a problem: its suites would be
    guesses."""
    files, own = _node_console(console)
    tests, problems = [], []
    cases = junit.parse_file(path, suite_from="file", locate=_node_place)
    paths = _suite_paths(path)
    if len(paths) != len(cases):
        paths = [([], True)] * len(cases)
    if not all(named for _, named in paths):
        problems.append("the Node test runner's JUnit report names no file of its tests: progon needs a Node whose "
                        "JUnit reporter writes the `file` attribute (Node 26 does)")
    for test, (names, _) in zip(cases, paths):
        name = test["name"]
        if not names and name in files and test["suite"][0] == workdir + name:
            if test["status"] == model.FAILED:
                tests.append(_node_file_failure(test["suite"][0], name, console, test))
            continue
        if test["status"] == model.FAILED and "'hookFailed'" in (test.get("trace") or ""):
            # Node names the hook ("failed running beforeEach hook"); the hook's own error is the cause
            cause = NODE_CAUSE_RE.search(test["trace"])
            if cause:
                test["message"] = "%s: %s" % (test.get("message") or "a hook failed", cause.group(1).strip())
        if names:
            test["name"] = " > ".join(names + [name])
        tests.append(test)
    for file, name, hook, line, message in own:
        suite = workdir + file
        text = "\n".join(message)
        tests.append(model.new_test(name, model.FAILED, [suite], message="%s: %s" % (
            "a hook of it failed" if hook in ("-", "") else hook, message[0] if message else "failed"),
            trace=text or None, filePath=suite, line=line, rawStatus=hook if hook not in ("-", "") else "failed",
            extra={"ownFailure": True}))
    return tests, problems


def _node_file_failure(suite, file, console, case):
    """`(file)`: the error Node printed for a file it could not load (the output before progon's reporter names the
    file), at the line of that file its error names, else unknown."""
    lines = console.splitlines()
    entry = next((i for i, l in enumerate(lines) if l == "PROGON-NODE file-fail %s" % file), len(lines))
    block = []
    for line in reversed(lines[:entry]):
        if line.startswith("PROGON-NODE ") or line.startswith("  > "):
            break
        block.insert(0, line)
    message = next((m.group(1) for m in map(NODE_ERROR_RE.match, block) if m), None)
    line = None
    for text in block:
        head = NODE_LOAD_RE.match(text)
        if head and _snapshot_path(head.group(1)) == suite:
            line = int(head.group(2))
            break
    if line is None:
        line = next((n for f, n in node_frames("\n".join(block)) if f == suite), None)
    return model.new_test("(file)", model.FAILED, [suite], case.get("duration") or 0,
                          message=message or case.get("message") or "the file did not load",
                          trace="\n".join(block).strip() or None, filePath=suite, line=line,
                          rawStatus="file-failed")


# --- Playwright Test --------------------------------------------------------------------------------------------------

def _attachments(report_dir):
    """{the attachment's path in the run: its path under the run's results}, from the table the runner wrote."""
    table = Path(report_dir) / ATTACHMENTS_TABLE
    found = {}
    if table.is_file():
        for row in table.read_text(errors="replace").splitlines():
            source, _, copied = row.partition("\t")
            if source and copied:
                found[source] = "js/%s/%s" % (ATTACHMENTS, copied)
    return found


def _repo_path(path):
    return path[len(REPO_PREFIX):] if path.startswith(REPO_PREFIX) else path


def _clean(text):
    return ANSI_RE.sub("", text or "")


def parse_playwright(document, attachments=None):
    """(tests, problems) of a Playwright JSON report.

    One test per spec and project: the suite is its file (from the repository root) with the project in brackets when
    it has a name; the name is its describe titles and its own. A test that passed on a retry is a pass, `flaky`, with
    its attempts; one that failed on every attempt is one failure with its attempts, its message the first line of the
    last error and its place that error's location (an assertion, or the hook that threw). The attachments of failed
    attempts are named in `extra.attachments` (paths under the run's results). Problems: an error of the run itself
    (a web server that did not start, a config that does not load) without a test, and a browser that did not start.
    """
    attachments = attachments or {}
    root = (document.get("config") or {}).get("rootDir") or REPO_PREFIX
    tests, problems = [], []

    def walk(suite, titles):
        """A file's suite, then its describes: their titles are a test's path."""
        for spec in suite.get("specs", []):
            file = _repo_path(posixpath.normpath(posixpath.join(root, spec.get("file") or suite.get("file") or "")))
            for test in spec.get("tests", []):
                tests.append(_playwright_test(file, titles + [spec.get("title") or "(unnamed)"], spec, test,
                                              attachments))
        for child in suite.get("suites", []):
            walk(child, titles + ([child["title"]] if child.get("title") else []))

    for suite in document.get("suites", []):
        walk(suite, [])
    for error in document.get("errors", []):
        text = _clean(error.get("message") or error.get("value") or "")
        first = next((l.strip() for l in text.splitlines() if l.strip()), "Playwright reported an error")
        location = error.get("location") or {}
        if location.get("file"):
            file = _repo_path(location["file"])
            tests.append(model.new_test("(file)", model.FAILED, [file], message=first, trace=text.strip() or None,
                                        filePath=file, line=location.get("line"), rawStatus="file-failed"))
        else:
            problems.append(first)
    starts = [t for t in tests if (t.get("extra") or {}).get("browserStart")]
    if starts:
        problems.append("the browser did not start (%d test(s)): %s" % (len(starts), starts[0]["extra"]["browserStart"]))
    for test in starts:
        del test["extra"]["browserStart"]
    return tests, problems


def _playwright_test(file, titles, spec, test, attachments):
    project = test.get("projectName") or ""
    suite = "%s [%s]" % (file, project) if project else file
    results = test.get("results") or []
    status = test.get("status")
    extra = {"project": project} if project else {}
    if len(results) > 1:
        extra["attempts"] = len(results)
    copied = [attachments[a["path"]] for r in results if r.get("status") not in ("passed", "skipped")
              for a in r.get("attachments", []) if a.get("path") in attachments]
    if copied:
        extra["attachments"] = copied
    duration = sum(r.get("duration") or 0 for r in results)
    name = " > ".join(titles)
    # a browser that did not start: Playwright's own launch error on the first line of an attempt's error, whatever
    # the test's outcome (an expected failure too); an assertion that merely mentions it is no such error
    for result in results:
        for error in result.get("errors") or ([result["error"]] if result.get("error") else []):
            first = next((l.strip() for l in _clean(error.get("message") or "").splitlines() if l.strip()), "")
            if BROWSER_START_RE.match(first):
                extra["browserStart"] = first
                break
        if "browserStart" in extra:
            break
    if status == "skipped" or (results and all(r.get("status") == "skipped" for r in results)):
        notes = [a for a in test.get("annotations", []) if a.get("type") in ("skip", "fixme")]
        reason = (notes[0].get("description") or notes[0]["type"]) if notes else None
        return model.new_test(name, model.SKIPPED, [suite], duration, message=reason, rawStatus="skipped",
                              filePath=file, line=spec.get("line"), extra=extra)
    if status == "flaky":
        extra["flaky"] = True
        return model.new_test(name, model.PASSED, [suite], duration, rawStatus="flaky", filePath=file,
                              line=spec.get("line"), extra=extra)
    if status == "expected":
        # as the test expected: passed, or failed where it is marked to fail (test.fail()): a pass either way, the
        # attempt's own status kept
        raw = results[-1].get("status") if results else "passed"
        return model.new_test(name, model.PASSED, [suite], duration, rawStatus=raw if raw == "passed" else
                              "expected-" + raw, filePath=file, line=spec.get("line"), extra=extra)
    last = results[-1] if results else {}
    if last.get("status") == "passed":
        # unexpected and passed: a test marked to fail (test.fail()) that passed
        return model.new_test(name, model.FAILED, [suite], duration, message="passed, though it is marked to fail "
                              "(expected status %s)" % test.get("expectedStatus", "failed"), filePath=file,
                              line=spec.get("line"), rawStatus="unexpected-pass", extra=extra)
    errors = last.get("errors") or ([last["error"]] if last.get("error") else [])
    text = "\n".join(_clean(e.get("message") or e.get("value") or "") for e in errors).strip()
    stack = _clean((last.get("error") or {}).get("stack") or "").strip()
    first = next((l.strip() for l in text.splitlines() if l.strip()), "failed")
    location = next((e.get("location") for e in errors if e.get("location")), None) or last.get("errorLocation") or {}
    raw = last.get("status") or "failed"
    return model.new_test(name, PLAYWRIGHT_STATUSES.get(raw, model.FAILED), [suite], duration, message=first,
                          trace=stack or text or None,
                          filePath=_repo_path(location["file"]) if location.get("file") else file,
                          line=location.get("line") if location.get("file") else spec.get("line"), rawStatus=raw,
                          extra=extra)
