"""JS/TS stack adapter: vitest (JUnit report), jest (JSON report), the Node test runner (`node --test`, JUnit report)
or Playwright Test (JSON report).

Dependencies are installed the lockfile way (`npm ci` by default) with the
npm cache under the run's scratch directory. Live progress comes from the
runner's console: vitest and jest verbose lines, Node's TAP, Playwright's
`list` lines. The suite of a test is its file (Playwright: its file and
project).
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
NODE_FRAME_RE = re.compile(r"(?:file://)?/work/repo/([^\s():]+):(\d+)(?::\d+)?")
NODE_CAUSE_RE = re.compile(r"^\s*cause: (.+)$", re.MULTILINE)
NODE_ERROR_RE = re.compile(r"^\s*(\w*Error\b.*)$")
BROWSER_START = "browserType.launch"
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
        """Files (playwright also `file:line`), a test name pattern in the runner's own flag (vitest and jest `-t`,
        node `--test-name-pattern`, playwright `--grep`), playwright's `--project`."""
        runner = profile.options["runner"]
        files = []
        pattern = None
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
                    if index >= len(args):
                        raise UsageError("js: %s needs a value" % name)
                    value = args[index]
                if kind == "--project":
                    projects.append(value)
                else:
                    pattern = value
            elif token.startswith("-"):
                raise UsageError("js: unknown narrowing argument %s for %s (a test name pattern: %s)"
                                 % (token, runner, " or ".join(NARROWING[runner])))
            else:
                check_allowed("files", profile.selection["allow"], "js")
                files.append(token)
            index += 1
        return {"files": files or list(profile.selection["default"]), "pattern": pattern, "projects": projects,
                "runner": runner}

    def describe_selection(self, selection):
        parts = list(selection["files"])
        if selection["pattern"]:
            parts += [NARROWING[selection.get("runner", "vitest")][0], selection["pattern"]]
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
            if selection["pattern"]:
                argv += ["--test-name-pattern", selection["pattern"]]
            argv += profile.options["args"] + selection["files"]
            return "\n".join(['mkdir -p "%s"' % report, "cat > \"%s\" <<'PROGON_JS_EOF'" % reporter,
                              resource_text(NODE_REPORTER).rstrip("\n"), "PROGON_JS_EOF", self._run(argv, ctx)])
        if runner == "playwright":
            argv = ["npx", "--no-install", "playwright", "test", "--reporter=list,json", "--pass-with-no-tests"]
            if selection["pattern"]:
                argv += ["--grep", selection["pattern"]]
            argv += [p for project in selection.get("projects", []) for p in ("--project", project)]
            argv += profile.options["args"] + selection["files"]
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
            text = stream.read_text(errors="replace") if stream.is_file() else ""
            return (parse_node(path, text) if path.is_file() else []), [], None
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

def _node_place(failure):
    """A `locate` hook: the frame of the failing test's own file in the stack, else the first frame inside the
    snapshot (not a dependency)."""
    frames = [(m.group(1), int(m.group(2))) for m in NODE_FRAME_RE.finditer(failure.text or "")]
    own = [f for f in frames if f[0] == failure.file]
    if own:
        return own[0]
    others = [f for f in frames if "node_modules/" not in f[0]]
    return others[0] if others else None


def parse_node(path, console):
    """The tests of a Node test runner JUnit report: the suite is the test's file, the name its describe path (the
    innermost one Node writes as the case's class) and its own. Node reports a file whose tests did not run as a case
    named for the file: passed (nothing in it matched the selection) it is no test; failed (it did not load) it is
    `(file)`, with the error and place its console shows."""
    tests = []
    for test in junit.parse_file(path, suite_from="file", locate=_node_place):
        file = test["suite"][0]
        if test["name"] == file:
            if test["status"] == model.FAILED:
                tests.append(_node_file_failure(file, console, test))
            continue
        if test["status"] == model.FAILED and "'hookFailed'" in (test.get("trace") or ""):
            # Node names the hook ("failed running beforeEach hook"); the hook's own error is the cause
            cause = NODE_CAUSE_RE.search(test["trace"])
            if cause:
                test["message"] = "%s: %s" % (test.get("message") or "a hook failed", cause.group(1).strip())
        group = (test.get("extra") or {}).get("classname")
        if group and group != "test":
            test["name"] = "%s > %s" % (group, test["name"])
        tests.append(test)
    return tests


def _node_file_failure(file, console, case):
    """`(file)`: the error Node printed for a file it could not load (the output before progon's reporter names the
    file), at the line of that file it names, else unknown."""
    lines = console.splitlines()
    mark = "PROGON-NODE fail %s\t%s" % (file, file)
    entry = next((i for i, l in enumerate(lines) if l == mark), len(lines))
    block = []
    for line in reversed(lines[:entry]):
        if line.startswith("PROGON-NODE ") or line.startswith("  > "):
            break
        block.insert(0, line)
    message = next((m.group(1) for m in map(NODE_ERROR_RE.match, block) if m), None)
    place = next(((f, int(n)) for f, n in (m.groups() for m in NODE_FRAME_RE.finditer("\n".join(block))) if f == file),
                 (file, None))
    return model.new_test("(file)", model.FAILED, [file], case.get("duration") or 0,
                          message=message or case.get("message") or "the file did not load",
                          trace="\n".join(block).strip() or None, filePath=place[0], line=place[1],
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
    starts = [t for t in tests if t["status"] == model.FAILED and BROWSER_START in (t.get("trace") or "")]
    if starts:
        problems.append("the browser did not start (%d test(s)): %s" % (len(starts), starts[0]["message"]))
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
        return model.new_test(name, model.PASSED, [suite], duration, rawStatus=results[-1].get("status") if results
                              else "passed", filePath=file, line=spec.get("line"), extra=extra)
    last = results[-1] if results else {}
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
