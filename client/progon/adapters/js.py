"""JS/TS stack adapter: vitest (JUnit report), jest (JSON report), the Node test runner (`node --test`, the records of
progon's reporter, js_node_progress.mjs) or Playwright Test (JSON report).

Dependencies are installed the lockfile way (`npm ci` by default) with the
npm cache under the run's scratch directory. Live progress comes from the
runner's console, only the run's runner's lines (PROGON_JS_RUNNER): vitest and jest verbose lines, the lines of
progon's reporters for Node and for Playwright (js_playwright_progress.cjs). The suite of a test is its file
(Playwright: its file and project).
"""

import collections
import json
import posixpath
import re
import urllib.parse
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text

STREAM_FILE = "stream.log"
RUNNERS = ("vitest", "jest", "node", "playwright")
NARROWING = {"vitest": ("-t", "--testNamePattern"), "jest": ("-t", "--testNamePattern"),
             "node": ("--test-name-pattern",), "playwright": ("--grep", "-g")}
NODE_RECORDS = "node-records.jsonl"
PLAYWRIGHT_JSON = "playwright.json"
ATTACHMENTS = "attachments"
ATTACHMENTS_TABLE = "attachments.tsv"
ATTACHMENTS_SCRIPT = "js_attachments.js"
NODE_REPORTER = "js_node_progress.mjs"
PLAYWRIGHT_REPORTER = "js_playwright_progress.cjs"
REPO_PREFIX = "/work/repo/"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# a place in the snapshot in Node's output: a stack frame `at fn (file:///work/repo/test/a.test.js:12:5)` (or without
# `file://`), the head of a load error `file:///work/repo/broken/a.js:3`
# a frame of a Node stack, `at fn (file:///work/repo/test/my%20suite.test.js:12:5)` or `at /work/repo/a.js:3:1`, and the
# head of a load error, `file:///work/repo/broken/a.js:3`: the place as a path from the repository root
NODE_FRAME_RE = re.compile(r"^\s*at (?:.*? \()?((?:file://)?/.+?):(\d+):\d+\)?\s*$")
NODE_LOAD_RE = re.compile(r"^\s*((?:file://)?/work/repo/.+?):(\d+)\s*$")
NODE_ERROR_RE = re.compile(r"^\s*(\w*Error\b.*)$")
# Playwright's own error when a browser does not start (the first line of an attempt's error)
LAUNCH_DIAGNOSIS_RE = re.compile(r"Executable doesn't exist at |Host system is missing dependencies|"
                                 r"Failed to launch (?:the )?browser process")
BROWSER_START_RE = re.compile(r"^(?:\w*Error: )?browserType\.launch(?:Persistent(?:Context)?)?:")
PLAYWRIGHT_STATUSES = {"passed": model.PASSED, "failed": model.FAILED, "timedOut": model.FAILED,
                       "skipped": model.SKIPPED, "interrupted": model.OTHER}
LOCATION_RES = (
    re.compile(r"❯ (?:/work/repo/)?(\S+?):(\d+):\d+"),            # vitest:  ❯ src/a.test.ts:12:5
    re.compile(r"at .*?\((?:/work/repo/)?([^()\s]+?):(\d+):\d+\)"),    # V8 frame: at fn (/work/repo/src/a.test.ts:12:5)
)
OUTPUT_TAIL_LINES = 50


def _not_from_the_tests(error):
    """Whether an error of an attempt comes from Playwright itself, not from the tests' code: no location and no
    frame of the project in its stack (a browser that did not start fails its fixture so; an error a test throws, with
    the same words, has its place in the spec)."""
    if error.get("location"):
        return False
    stack = _clean(error.get("stack") or "")
    return not any("node_modules/" not in f for f, _ in node_frames(stack))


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
            if runner == "node":
                for index, arg in enumerate(args):
                    value = arg.split("=", 1)[1] if arg.startswith("--test-isolation=") else (
                        args[index + 1] if arg == "--test-isolation" and index + 1 < len(args) else None)
                    if value is not None and value != "process":
                        # the tests' records are told apart by the process of their file
                        fail("args", "--test-isolation=%s: progon needs each file in a process of its own" % value)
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
        """Files (playwright also `file:line`), test name patterns in the runner's own flag (vitest and jest `-t`: the
        last one counts, its value the next argument whatever it is, as before; node `--test-name-pattern`,
        repeatable: a test runs when it matches any; playwright `--grep`, one), playwright's `--project` (repeatable).
        For node and playwright a flag's value is the next argument unless that is a flag too (`--grep=-x` gives a
        value that starts with a dash)."""
        legacy = profile.options["runner"] in ("vitest", "jest")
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
                    if index >= len(args) or (args[index].startswith("-") and not legacy):
                        raise UsageError("js: %s needs a value (`%s=VALUE` for one that starts with a dash)"
                                         % (name, name))
                    value = args[index]
                if not value and not legacy:
                    raise UsageError("js: %s needs a value" % name)
                if kind == "--project":
                    projects.append(value)
                elif legacy:
                    patterns = [value]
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
            # progon's reporter: its records of every test into the report directory, the tests the run's report
            # is made of, and one line per finished test on stdout, for the live progress; source maps: a loader's
            # (--import tsx) failure places are the TypeScript file's lines
            reporter = "%s/%s" % (report, NODE_REPORTER)
            argv = ["node", "--enable-source-maps", "--test", "--test-reporter=%s" % reporter,
                    "--test-reporter-destination=stdout"]
            for pattern in selection.get("patterns") or ([selection["pattern"]] if selection.get("pattern") else []):
                argv.append("--test-name-pattern=%s" % pattern)  # one argument: a value may start with a dash
            argv += profile.options["args"] + selection["files"]
            return "\n".join(['mkdir -p "%s"' % report, "cat > \"%s\" <<'PROGON_JS_EOF'" % reporter,
                              resource_text(NODE_REPORTER).rstrip("\n"), "PROGON_JS_EOF",
                              'export PROGON_NODE_RECORDS="%s/%s"' % (report, NODE_RECORDS), self._run(argv, ctx)])
        if runner == "playwright":
            # list for people, json for the report, progon's for the live progress (each attempt by test id)
            reporter = "%s/%s" % (report, PLAYWRIGHT_REPORTER)
            argv = ["npx", "--no-install", "playwright", "test", "--reporter=list,json,%s" % reporter,
                    "--pass-with-no-tests"]
            # the files first: a --project (the profile's or the narrowing's) takes every argument after it that is
            # no flag
            argv += selection["files"] + profile.options["args"]
            if selection["pattern"]:
                argv.append("--grep=%s" % selection["pattern"])  # one argument: a value may start with a dash
            argv += [p for project in selection.get("projects", []) for p in ("--project", project)]
            # the attachments of failed attempts (traces, screenshots), wherever the project's outputDir puts them,
            # go with the run's results: the JSON report names them
            script = "%s/%s" % (report, ATTACHMENTS_SCRIPT)
            return "\n".join([
                'mkdir -p "%s"' % report, "cat > \"%s\" <<'PROGON_JS_EOF'" % reporter,
                resource_text(PLAYWRIGHT_REPORTER).rstrip("\n"), "PROGON_JS_EOF",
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
        runner = "node" if argv[0] == "node" else argv[2]
        return "\n".join([
            'mkdir -p "%s"' % report,
            # the live progress reads this runner's lines only
            "export PROGON_JS_RUNNER=%s" % quote([runner]),
            "{ %s%s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (env + " " if env else "", quote(argv), ctx.exit_file, report, STREAM_FILE),
        ])

    def progress_awk(self):
        return resource_text("js_progress.awk")

    def progress_input(self):
        """Time-based flushes even while the test runner has no console output."""
        return "js_progress_clock.mjs", resource_text("js_progress_clock.mjs")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        stream = report_dir / STREAM_FILE
        if options["runner"] == "node":
            text = stream.read_text(errors="replace") if stream.is_file() else ""
            tests, problems = parse_node(report_dir / NODE_RECORDS, text)
            return tests, _one_stage(problems, stream), None
        if options["runner"] == "playwright":
            path = report_dir / PLAYWRIGHT_JSON
            if not path.is_file():
                return [], [], None
            tests, problems = parse_playwright(json.loads(path.read_text()), _attachments(report_dir))
            return tests, _one_stage(problems, stream), None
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

def _one_stage(problems, stream):
    """The adapter's reasons, as one failed test stage."""
    return [model.new_stage("test", "fail", "; ".join(problems), stream)] if problems else []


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


def _node_place(stack, file, entry):
    """The frame of the test's own file in its stack, else of the file it runs in, else the first inside the
    snapshot that is not a dependency's."""
    frames = node_frames(stack)
    for wanted in (file, entry):
        own = [f for f in frames if f[0] == wanted]
        if own:
            return own[0]
    others = [f for f in frames if "node_modules/" not in f[0]]
    return others[0] if others else (None, None)


NODE_OUTCOMES = {"pass": model.PASSED, "todo": model.PASSED, "skip": model.SKIPPED, "fail": model.FAILED}


def _read_records(path):
    """(records, unreadable lines) of the reporter's file, or None without it. Lines end with LF only: a name may
    hold U+2028 and other characters other splitters break lines at."""
    records, bad = [], 0
    if not Path(path).is_file():
        return None
    for line in Path(path).read_text(errors="replace").split("\n"):
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(value, dict) and isinstance(value.get("kind"), str):
            records.append(value)
        else:
            bad += 1
    return records, bad


def _node_message(record):
    message = record.get("message") or ""
    note = record.get("note") or ""
    if note and note not in message and record.get("failureType") == "hookFailed":
        return "%s: %s" % (note, message) if message else note
    return message or note or "failed"


def parse_node(path, console):
    """(tests, problems) of the records progon's reporter wrote (js_node_progress.mjs), and its console for a file
    that did not load.

    The suite is the file a test runs in (from the repository root), the name its describe and parent test names
    and its own. A describe or a parent test is no test of its own (its subtests are; an empty one is nothing) unless
    it failed by itself (a hook of it threw, or its body did): then it is one failure, at its own line. A file's own
    failure (a top-level `after` that threw) is `(file)`; so is a file that did not load (its error from the console).
    The run answers for what it ran only when the reporter recorded its end, each file whose process passed said what
    it ran, and as many tests and describes as it said: otherwise that is a problem."""
    read = _read_records(path)
    if read is None:
        return [], ["progon's reporter wrote no records of the Node test runner's run"]
    records, bad = read
    problems = []
    if bad:
        problems.append("%d record(s) of progon's reporter cannot be read: the records do not answer for the run" % bad)
    ends = [r for r in records if r["kind"] == "summary"]
    if len(ends) != 1:
        problems.append("progon's reporter recorded no end of the Node test runner's run: the run, or its records, "
                        "were cut short" if not ends else "progon's reporter recorded the run's end %d times" % len(ends))
    end = ends[-1] if ends else {}
    per_file = collections.Counter(r.get("file") for r in records if r["kind"] == "entry")
    if any(n > 1 for n in per_file.values()):
        # a Node whose test events carry no entryFile: each test looks like Node's own entry for a file
        problems.append("the test events of Node %s do not tell a test from Node's entry for its file (no "
                        "entryFile): progon needs a Node whose events carry it (checked with 26.13.1)"
                        % (end.get("node") or "(unknown version)"))
    # as many records of each kind as the reporter says it wrote before its end
    wrote = end.get("records") if isinstance(end.get("records"), dict) else None
    if ends and wrote is not None:
        for kind in ("test", "entry", "own", "file-summary"):
            got = sum(1 for r in records if r["kind"] == kind)
            if wrote.get(kind) != got:
                problems.append("progon's reporter wrote %s %s record(s), %d are there: the records do not answer "
                                "for the run" % (wrote.get(kind), kind, got))
    elif ends:
        problems.append("progon's reporter's end of the run does not say what it wrote")
    nodes = {}
    for r in records:
        if r["kind"] == "test" and isinstance(r.get("entry"), str):
            key = (r["entry"], r.get("id"))
            if key in nodes:
                problems.append("progon's reporter recorded test %s of %s twice" % (r.get("id"), r["entry"]))
            nodes[key] = r
    summaries = {r.get("entry"): r.get("counts") or {} for r in records if r["kind"] == "file-summary"}
    entries = {}
    for r in records:
        if r["kind"] == "entry" and isinstance(r.get("file"), str):
            entries[r["file"]] = bool(r.get("passed"))
    for entry, passed in sorted(entries.items()):
        shown = _snapshot_path(entry) or entry
        if entry not in summaries:
            if passed:
                problems.append("the Node test runner's process for %s ended without saying what it ran (did it exit "
                                "before its tests?)" % shown)
            continue
        counts = summaries[entry]
        mine = [n for (e, _), n in nodes.items() if e == entry]
        got = (sum(1 for n in mine if n.get("type") != "suite"), sum(1 for n in mine if n.get("type") == "suite"))
        if got != (counts.get("tests"), counts.get("suites")):
            problems.append("progon's reporter recorded %d tests and %d describes of %s, the Node test runner ran %s "
                            "and %s" % (got[0], got[1], shown, counts.get("tests"), counts.get("suites")))
    # Node's own count of the run: its tests and the entries of files without one (a file that did not load, or ran
    # none), its describes
    counts = end.get("counts") if isinstance(end.get("counts"), dict) else None
    if counts is not None:
        with_tests = {e for (e, _), n in nodes.items() if n.get("type") != "suite"}
        tests_seen = sum(1 for n in nodes.values() if n.get("type") != "suite") + len(set(entries) - with_tests)
        suites_seen = sum(1 for n in nodes.values() if n.get("type") == "suite")
        if (tests_seen, suites_seen) != (counts.get("tests"), counts.get("suites")):
            problems.append("the Node test runner counted %s tests and %s describes in the run, progon's reporter's "
                            "records hold %d and %d: the records do not answer for the run"
                            % (counts.get("tests"), counts.get("suites"), tests_seen, suites_seen))
    for entry in sorted({e for e, _ in nodes} - set(entries)):
        problems.append("the Node test runner ran tests of %s outside a process of its own (progon needs process "
                        "isolation)" % (_snapshot_path(entry) or entry))

    def names(node):
        parts = [node.get("name") or ""]
        parent = node.get("parent")
        seen = set()
        while parent and (node["entry"], parent) in nodes and parent not in seen:
            seen.add(parent)
            up = nodes[(node["entry"], parent)]
            parts.insert(0, up.get("name") or "")
            parent = up.get("parent")
        return " > ".join(parts)

    def parent_test(node):
        """The outermost test (not a describe) a subtest (`t.test`) runs under, as `extra` of the subtest: its full
        name (`parentTest`) and its id in the file's process (`parentTestId`, what tells two tests of one name apart);
        None for a test that runs under none. Its failures are one failure of that test."""
        found = None
        parent = node.get("parent")
        seen = set()
        while parent and (node["entry"], parent) in nodes and parent not in seen:
            seen.add(parent)
            up = nodes[(node["entry"], parent)]
            if up.get("type") != "suite":
                found = up
            parent = up.get("parent")
        return {"parentTest": names(found), "parentTestId": str(found.get("id"))} if found is not None else None

    tests = []
    ran = set()
    for node in nodes.values():
        entry = node["entry"]
        suite = _snapshot_path(entry) or entry
        ran.add(entry)
        file = _snapshot_path(node.get("file") or "") or suite
        container = node.get("type") == "suite" or (node.get("children") or 0) > 0
        status = NODE_OUTCOMES.get(node.get("outcome"), model.FAILED)
        # a describe runs under no test: its own failure is its own; a test with subtests that failed by itself is
        # one failure of the test it runs under, as its subtests are
        under = parent_test(node) if node.get("type") != "suite" else None
        if container:
            if status != model.FAILED or node.get("failureType") == "subtestsFailed":
                continue
            place = _node_place(node.get("stack"), file, suite)
            tests.append(model.new_test(names(node), model.FAILED, [suite], message=_node_message(node),
                                        trace=node.get("stack") or None, filePath=place[0] or file,
                                        line=place[1] if place[0] else node.get("line"),
                                        rawStatus=node.get("failureType") or "failed",
                                        extra=dict(under or {}, ownFailure=True)))
            continue
        fields = {"rawStatus": node.get("outcome")}
        if under is not None:
            fields["extra"] = under
        if status == model.SKIPPED or node.get("outcome") == "todo":
            fields["message"] = node.get("reason") or None
        if status == model.FAILED:
            place = _node_place(node.get("stack"), file, suite)
            fields.update(message=_node_message(node), trace=node.get("stack") or None,
                          filePath=place[0] or file, line=place[1] if place[0] else node.get("line"))
        tests.append(model.new_test(names(node), status, [suite], **fields))
    for r in records:
        if r["kind"] == "own" and isinstance(r.get("entry"), str):
            suite = _snapshot_path(r["entry"]) or r["entry"]
            place = _node_place(r.get("stack"), _snapshot_path(r.get("file") or "") or suite, suite)
            tests.append(model.new_test("(file)", model.FAILED, [suite],
                                        message="a hook of the file failed: %s" % _node_message(r),
                                        trace=r.get("stack") or None, filePath=place[0] or suite,
                                        line=place[1] if place[0] else r.get("line"),
                                        rawStatus=r.get("failureType") or "failed", extra={"ownFailure": True}))
    for entry, passed in sorted(entries.items()):
        if not passed and entry not in ran and entry not in summaries:
            suite = _snapshot_path(entry) or entry
            tests.append(_node_file_failure(suite, console))
    return tests, problems


def _node_file_failure(suite, console):
    """`(file)`: the error Node printed for a file it could not load (the output before progon's reporter names the
    file, relative to the directory the tests run in), at the line of that file its error names, else unknown."""
    lines = console.splitlines()

    def names_it(line):
        if not line.startswith("PROGON-NODE file-fail "):
            return False
        shown = line[len("PROGON-NODE file-fail "):]
        return suite == shown or suite.endswith("/" + shown)
    entry = next((i for i, l in enumerate(lines) if names_it(l)), len(lines))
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
    return model.new_test("(file)", model.FAILED, [suite],
                          message=message or "the file did not load",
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
            message = _clean(error.get("message") or "")
            # Playwright itself (no place in the project), or its own diagnosis of a browser that cannot run, also
            # from a fixture of the project's that launches one (its call is then the error's place)
            if BROWSER_START_RE.match(first) and (_not_from_the_tests(error) or LAUNCH_DIAGNOSIS_RE.search(message)):
                extra["browserStart"] = first
                break
        if "browserStart" in extra:
            break
    if status == "skipped" or (results and all(r.get("status") == "skipped" for r in results)):
        notes = [a for a in test.get("annotations", []) if a.get("type") in ("skip", "fixme")]
        reason = (notes[0].get("description") or notes[0]["type"]) if notes else None
        return model.new_test(name, model.SKIPPED, [suite], duration, message=reason, rawStatus="skipped",
                              filePath=file, line=spec.get("line"), extra=extra)
    passed_once = any(r.get("status") == "passed" for r in results)
    if status == "flaky" and not passed_once:
        # failed, then skipped on a retry (test.skip on testInfo.retry): Playwright calls it flaky; no attempt passed,
        # so its failure stays
        status = "unexpected"
        results = [r for r in results if r.get("status") not in ("skipped",)] or results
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
