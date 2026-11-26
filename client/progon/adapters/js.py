"""JS/TS stack adapter: vitest (JUnit report) or jest (JSON report).

Dependencies are installed the lockfile way (`npm ci` by default) with the
npm cache under the run's scratch directory. Live progress comes from the
runner's verbose console output. The suite of a test is its file.
"""

import json
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text

STREAM_FILE = "stream.log"
RUNNERS = ("vitest", "jest")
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
        allow = selection.get("allow", ["files", "-t"])
        if not isinstance(allow, list) or not all(a in ("files", "-t") for a in allow):
            fail("allow", "may contain \"files\" and \"-t\"")
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        files = []
        pattern = None
        index = 0
        while index < len(args):
            token = args[index]
            if token in ("-t", "--testNamePattern"):
                check_allowed("-t", profile.selection["allow"], "js")
                index += 1
                if index >= len(args):
                    raise UsageError("js: -t needs a test name pattern")
                pattern = args[index]
            elif token.startswith("-"):
                raise UsageError("js: unknown narrowing argument %s" % token)
            else:
                check_allowed("files", profile.selection["allow"], "js")
                files.append(token)
            index += 1
        return {"files": files or list(profile.selection["default"]), "pattern": pattern}

    def describe_selection(self, selection):
        parts = list(selection["files"])
        if selection["pattern"]:
            parts += ["-t", selection["pattern"]]
        return " ".join(parts)

    def environment(self, profile, ctx):
        return {"npm_config_cache": ctx.scratch_dir + "/npm", "CI": "true", "NO_COLOR": "1", "FORCE_COLOR": "0"}

    def preparation(self, profile, ctx):
        return [profile.options["install"]] if profile.options["install"] else []

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        if profile.options["runner"] == "vitest":
            argv = ["npx", "--no-install", "vitest", "run", "--reporter=verbose", "--reporter=junit",
                    "--outputFile.junit=%s/junit.xml" % report]
        else:
            argv = ["npx", "--no-install", "jest", "--ci", "--verbose", "--json", "--outputFile=%s/jest.json" % report]
        if selection["pattern"]:
            argv += ["-t", selection["pattern"]]
        argv += profile.options["args"] + selection["files"]
        return "\n".join([
            'mkdir -p "%s"' % report,
            "{ %s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
            % (quote(argv), ctx.exit_file, report, STREAM_FILE),
        ])

    def progress_awk(self):
        return resource_text("js_progress.awk")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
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
