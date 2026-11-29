"""JS adapter: real reports of tests/samples/js-vitest (vitest 2.1.9) and js-jest (jest 29.7, Node 22), and of
tests/samples/js-node (the Node test runner, Node 26) and js-playwright (Playwright Test 1.65) run through progon.

The Node and Playwright expectations follow from each sample test's design (its source), not from the reports: a
test that fails does so at its assertion with a marker of its own (`e2e-add`, `e2e-title`, ...), a hook that throws
fails the tests under it at the hook's line, a Playwright test that fails once passes on its retry.
"""

import collections
import json
import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from progon import model
from progon.adapters.js import JsAdapter
from progon.errors import UsageError
from progon.script import _progress_function
from progon.summary import skip_reason, test_detail_lines, verdict

FIXTURES = Path(__file__).parent / "fixtures" / "js"


def collect(runner):
    tests, _, _ = JsAdapter().collect(FIXTURES / runner, {"runner": runner}, {})
    return {(t["suite"][0], t["name"]): t for t in tests}


def collect_all(fixture):
    """(tests, stages) of a Node or Playwright fixture (its directory names the runner)."""
    tests, stages, _ = JsAdapter().collect(FIXTURES / fixture, {"runner": fixture.split("-")[0]}, {})
    return tests, stages


def outcomes(tests):
    """The multiset of (suite, name, status): a duplicate is seen, not hidden by a dict."""
    return collections.Counter((t["suite"][0], t["name"], t["status"]) for t in tests)


def has_marker(text, marker):
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(marker), text or "") is not None


def report(tests, stages=()):
    data = model.new_report({"run_id": "r", "project": "p", "kind": "k", "vm": "vm1", "adapter": "js"})
    data["results"]["tests"] = tests
    data["stages"] = list(stages)
    return data


def profile(runner="vitest", allow=("files", "-t", "--project"), default=()):
    return types.SimpleNamespace(options={"runner": runner, "install": "", "args": []},
                                 selection={"default": list(default), "allow": list(allow)})


class VitestTest(unittest.TestCase):
    def test_outcomes_and_locations(self):
        tests = collect("vitest")
        self.assertEqual({key: t["status"] for key, t in tests.items()}, {
            ("src/math.test.js", "add > adds"): model.PASSED,
            ("src/math.test.js", "add > is wrong on purpose"): model.FAILED,
            ("src/math.test.js", "add > is skipped"): model.SKIPPED,
            ("src/other.test.js", "throws"): model.FAILED,
            ("src/other.test.js", "passes"): model.PASSED,
        })
        wrong = tests[("src/math.test.js", "add > is wrong on purpose")]
        self.assertEqual(wrong["message"], "expected 4 to be 5 // Object.is equality")
        self.assertEqual((wrong["filePath"], wrong["line"]), ("src/math.test.js", 11))
        self.assertEqual(tests[("src/other.test.js", "throws")]["line"], 4)
        # vitest writes a bare <skipped/>: no reason to show.
        self.assertEqual(skip_reason(tests[("src/math.test.js", "add > is skipped")]), "no reason recorded")


class JestTest(unittest.TestCase):
    def test_outcomes_and_file_failure(self):
        tests = collect("jest")
        self.assertEqual({key: t["status"] for key, t in tests.items()}, {
            ("src/math.test.js", "add > adds"): model.PASSED,
            ("src/math.test.js", "add > is wrong on purpose"): model.FAILED,
            ("src/math.test.js", "add > is skipped"): model.SKIPPED,
            ("src/broken.test.js", "(file)"): model.FAILED,
        })
        self.assertEqual(tests[("src/math.test.js", "add > is wrong on purpose")]["line"], 9)
        # Jest's JSON report has no skip reason.
        self.assertEqual(skip_reason(tests[("src/math.test.js", "add > is skipped")]), "no reason recorded")
        broken = tests[("src/broken.test.js", "(file)")]
        self.assertTrue(broken["message"].startswith("Cannot find module './module-that-does-not-exist'"))


class NarrowingTest(unittest.TestCase):
    def test_files_and_the_name_pattern_in_each_runners_own_flag(self):
        adapter = JsAdapter()
        cases = (
            ("vitest", ["src/lib/", "-t", "renders"], {"files": ["src/lib/"], "pattern": "renders", "projects": []},
             "src/lib/ -t renders"),
            ("jest", ["--testNamePattern=renders"], {"files": [], "pattern": "renders", "projects": []}, "-t renders"),
            ("node", ["test/a.test.js", "--test-name-pattern", "add s"],
             {"files": ["test/a.test.js"], "pattern": "add s", "projects": []},
             "test/a.test.js --test-name-pattern add s"),
            ("playwright", ["tests/a.spec.js:12", "--grep", "title", "--project", "chromium", "--project=narrow"],
             {"files": ["tests/a.spec.js:12"], "pattern": "title", "projects": ["chromium", "narrow"]},
             "tests/a.spec.js:12 --grep title --project chromium --project narrow"),
        )
        for runner, args, wanted, described in cases:
            with self.subTest(runner=runner):
                selection = adapter.parse_narrowing(args, profile(runner))
                self.assertEqual({k: selection[k] for k in wanted}, wanted)
                self.assertEqual(adapter.describe_selection(selection), described)

    def test_another_runners_flag_or_an_unknown_one_is_refused(self):
        for runner, args in (("vitest", ["--watch"]), ("node", ["-t", "x"]), ("vitest", ["--grep", "x"]),
                             ("node", ["--project", "a"]), ("playwright", ["-t", "x"]), ("jest", ["--project", "a"]),
                             ("playwright", ["--grep"])):
            with self.subTest(runner=runner, args=args), self.assertRaises(UsageError):
                JsAdapter().parse_narrowing(args, profile(runner))

    def test_what_the_profile_allows(self):
        with self.assertRaises(UsageError):
            JsAdapter().parse_narrowing(["--project", "a"], profile("playwright", allow=("files", "-t")))
        with self.assertRaises(UsageError):
            JsAdapter().parse_narrowing(["--test-name-pattern", "a"], profile("node", allow=("files",)))
        self.assertEqual(JsAdapter().parse_narrowing([], profile("node", default=["test/"]))["files"], ["test/"])


C = "test/calc.test.js"
S = "test/strings.test.ts"
NODE_FAILURES = {(C, "add fails"): (10, "e2e-add"), (C, "throws"): (14, "e2e-throw"),
                 (C, "outer > inner fails"): (34, "e2e-inner"), (C, "hooked > first"): (42, "e2e-hook"),
                 (C, "hooked > second"): (42, "e2e-hook"), (S, "shout fails"): (15, "e2e-ts")}


class NodeTest(unittest.TestCase):
    """js-node: calc.test.js and strings.test.ts (Node's type stripping)."""

    def test_every_test_once_with_its_outcome_and_the_describes_not_counted(self):
        P, F, K = model.PASSED, model.FAILED, model.SKIPPED
        tests, stages = collect_all("node")
        self.assertEqual(outcomes(tests), collections.Counter([
            (C, "adds", P), (C, "add fails", F), (C, "throws", F), (C, "skipped", K), (C, "todo passes", P),
            (C, "todo fails", P), (C, "outer > inner passes", P), (C, "outer > inner fails", F),
            (C, "outer > inner skipped", K), (C, "hooked > first", F), (C, "hooked > second", F), (C, "slow", P),
            (S, "shouts", P), (S, "shout fails", F)]))
        self.assertEqual(stages, [])
        self.assertEqual(verdict(report(tests))[1], "FAILED")

    def test_each_failure_at_its_assertion_or_hook_with_its_own_marker(self):
        tests, _ = collect_all("node")
        failed = {(t["suite"][0], t["name"]): t for t in tests if t["status"] == model.FAILED}
        self.assertEqual(set(failed), set(NODE_FAILURES))
        for key, (line, marker) in NODE_FAILURES.items():
            with self.subTest(test=key):
                self.assertEqual((failed[key]["filePath"], failed[key]["line"]), (key[0], line))
                self.assertTrue(has_marker(failed[key]["message"].splitlines()[0], marker), failed[key]["message"])

    def test_skip_reasons_and_todo_as_passed_with_its_reason(self):
        tests, _ = collect_all("node")
        by = {t["name"]: t for t in tests}
        self.assertEqual([(by[n]["status"], by[n].get("message")) for n in ("skipped", "outer > inner skipped")],
                         [(model.SKIPPED, "not today"), (model.SKIPPED, "not now")])
        # a todo test counts as passed whatever its body did (the report's contract), its reason kept
        self.assertEqual([(by[n]["status"], by[n]["rawStatus"], by[n]["message"]) for n in ("todo passes", "todo fails")],
                         [(model.PASSED, "todo", "later"), (model.PASSED, "todo", "later too")])

    def test_narrowed_runs(self):
        P, F, K = model.PASSED, model.FAILED, model.SKIPPED
        cases = (("node-file", [(S, "shouts", P), (S, "shout fails", F)], "FAILED"),
                 ("node-skipped", [(C, "skipped", K)], "NOT GREEN (no test executed)"),
                 ("node-todo", [(C, "todo passes", P), (C, "todo fails", P)], "GREEN"),
                 ("node-nomatch", [], "NOT GREEN (no test executed)"))
        for fixture, wanted, result in cases:
            with self.subTest(fixture=fixture):
                tests, stages = collect_all(fixture)
                self.assertEqual((outcomes(tests), stages), (collections.Counter(wanted), []))
                self.assertEqual(verdict(report(tests))[1], result)

    def test_a_file_that_does_not_load_next_to_one_that_does(self):
        tests, _ = collect_all("node-broken")
        broken = [t for t in tests if t["name"] == "(file)"]
        self.assertEqual([(t["suite"], t["filePath"], t["line"], t["rawStatus"], t["status"]) for t in broken],
                         [(["broken/syntax.js"], "broken/syntax.js", 3, "file-failed", model.FAILED)])
        self.assertTrue(broken[0]["message"])
        self.assertEqual(sum(1 for t in tests if t["suite"] == [C]), 12)  # calc's results stay

    def test_typescript_through_a_loader_is_placed_in_the_typescript_file(self):
        tests, _ = collect_all("node-tsx")
        failed = [t for t in tests if t["status"] == model.FAILED]
        self.assertEqual([(t["name"], t["filePath"], t["line"]) for t in failed], [("enum fails", "tsx/shifted.ts", 22)])
        self.assertTrue(has_marker(failed[0]["message"], "e2e-tsx"))


A = "tests/app.spec.js"
CH, NA = A + " [chromium]", A + " [narrow]"


class PlaywrightTest(unittest.TestCase):
    """js-playwright: two projects (chromium, narrow), one retry."""

    def test_every_test_once_per_project_with_its_outcome(self):
        P, F, K = model.PASSED, model.FAILED, model.SKIPPED
        tests, stages = collect_all("playwright")
        each = lambda name, status: [(CH, name, status), (NA, name, status)]
        self.assertEqual(outcomes(tests), collections.Counter(
            each("shows the heading", P) + each("has another title", F) + each("is skipped", K) + each("is flaky", P)
            + each("is fixme", K) + [(CH, "fits wide", P), (NA, "fits wide", F)] + each("group > clicks the button", P)
            + each("hooked > first", F) + each("hooked > second", F) + each("waits", P)))
        self.assertEqual(stages, [])

    def test_retries_flaky_on_one_record_and_a_failure_on_every_attempt_another(self):
        tests, _ = collect_all("playwright")
        records = [(t["suite"][0], t["name"], t["status"], t.get("rawStatus"), t.get("extra", {}).get("flaky"),
                    t.get("extra", {}).get("attempts")) for t in tests if t["name"] in ("is flaky", "fits wide")]
        self.assertEqual(sorted(records, key=str), sorted([
            (CH, "is flaky", model.PASSED, "flaky", True, 2), (NA, "is flaky", model.PASSED, "flaky", True, 2),
            (CH, "fits wide", model.PASSED, "passed", None, None), (NA, "fits wide", model.FAILED, "failed", None, 2)],
            key=str))

    def test_each_failure_at_its_assertion_or_hook_with_its_own_marker(self):
        tests, _ = collect_all("playwright")
        wanted = {"has another title": (12, "e2e-title"), "fits wide": (29, "e2e-width"),
                  "hooked > first": (41, "e2e-hook"), "hooked > second": (41, "e2e-hook")}
        failed = [t for t in tests if t["status"] == model.FAILED]
        self.assertEqual(len(failed), 7)
        for test in failed:
            with self.subTest(test=(test["suite"][0], test["name"])):
                line, marker = wanted[test["name"]]
                self.assertEqual((test["filePath"], test["line"]), (A, line))
                self.assertTrue(has_marker(test["message"], marker), test["message"])

    def test_skip_and_fixme_reasons(self):
        tests, _ = collect_all("playwright")
        self.assertEqual(sorted((t["suite"][0], t["name"], t["message"]) for t in tests if t["status"] == model.SKIPPED),
                         sorted([(CH, "is fixme", "fixme"), (NA, "is fixme", "fixme"), (CH, "is skipped", "not today"),
                                 (NA, "is skipped", "not today")]))

    def test_the_attachments_of_failed_attempts_are_named_not_summarized(self):
        tests, _ = collect_all("playwright")
        title = next(t for t in tests if t["suite"] == [CH] and t["name"] == "has another title")
        attachments = title["extra"]["attachments"]
        self.assertTrue(attachments and all(a.startswith("js/attachments/") for a in attachments))
        self.assertTrue(any(a.endswith("trace.zip") for a in attachments))
        self.assertTrue(any(a.endswith(".png") for a in attachments))
        lines = test_detail_lines(title, Path("/runs/r/results"))
        shown = lines[lines.index("attachments:") + 1:]
        self.assertEqual(shown, ["  /runs/r/results/" + a for a in attachments])
        passed = next(t for t in tests if t["suite"] == [CH] and t["name"] == "shows the heading")
        self.assertNotIn("attachments", passed.get("extra", {}))

    def test_narrowed_runs(self):
        P, F, K = model.PASSED, model.FAILED, model.SKIPPED
        both = lambda name: collections.Counter([(CH, name, P), (NA, name, P)])
        for fixture, wanted, result in (("playwright-grep", both("shows the heading"), "GREEN"),
                                        ("playwright-line", both("shows the heading"), "GREEN"),
                                        ("playwright-nomatch", collections.Counter(), "NOT GREEN (no test executed)")):
            with self.subTest(fixture=fixture):
                tests, stages = collect_all(fixture)
                self.assertEqual((outcomes(tests), stages), (wanted, []))
                self.assertEqual(verdict(report(tests))[1], result)
        tests, _ = collect_all("playwright-project")
        self.assertEqual({t["suite"][0] for t in tests}, {CH})
        self.assertEqual(collections.Counter(t["status"] for t in tests), collections.Counter({P: 5, F: 3, K: 2}))

    def test_a_run_that_cannot_start_is_a_failed_stage(self):
        # the web server exited before it was ready: no test, the run's own error
        tests, stages = collect_all("playwright-webdead")
        self.assertEqual(tests, [])
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")
        # the image's browsers are not the package's: the tests that needed a browser fail, and the run fails on it
        tests, stages = collect_all("playwright-oldbrowser")
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertTrue(stages[0]["reason"].startswith("the browser did not start"))
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")


class FragmentTest(unittest.TestCase):
    """The runner's fragment, run by sh in a project tree with stand-ins for npx and node, which record each argument
    on a line of its own and the environment they were given; the Playwright stand-in writes a JSON report naming
    attachments in test-results/ and in a configured output directory."""

    TOOL = """#!/bin/sh
{ printf 'call %s\\n' "$(basename "$0")"; for a in "$@"; do printf 'arg %s\\n' "$a"; done
  printf 'json %s\\nforce %s\\nnocolor %s\\ncache %s\\n' "${PLAYWRIGHT_JSON_OUTPUT_NAME:-}" "${FORCE_COLOR:-}" \\
    "${NO_COLOR:-}" "${npm_config_cache:-}"; } >> "$PROGON_TOOL_LOG"
case "$1" in *js_attachments.js) exec "$PROGON_REAL_NODE" "$@";; esac
if [ -n "${PLAYWRIGHT_JSON_OUTPUT_NAME:-}" ]; then
  mkdir -p test-results/t-chromium out/elsewhere
  printf 'trace' > test-results/t-chromium/trace.zip; printf 'png' > out/elsewhere/shot.png
  printf 'passed' > test-results/t-chromium/passed.png
  cat > "$PLAYWRIGHT_JSON_OUTPUT_NAME" <<EOF
{"config": {"rootDir": "$PWD/tests"}, "suites": [{"title": "a.spec.js", "file": "a.spec.js", "specs": [
 {"title": "t", "file": "a.spec.js", "line": 3, "tests": [{"projectName": "chromium", "status": "unexpected", "results": [
  {"status": "failed", "attachments": [{"name": "trace", "path": "$PWD/test-results/t-chromium/trace.zip"},
                                        {"name": "screenshot", "path": "$PWD/out/elsewhere/shot.png"}]},
  {"status": "passed", "attachments": [{"name": "screenshot", "path": "$PWD/test-results/t-chromium/passed.png"}]}]}]}]}]}
EOF
fi
exit 1
"""

    def run_fragment(self, runner, selection=None, args=()):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        (work / "bin").mkdir()
        repo = work / "repo"
        repo.mkdir()
        for name in ("npx", "node"):
            (work / "bin" / name).write_text(self.TOOL)
            (work / "bin" / name).chmod(0o755)
        adapter = JsAdapter()
        checked = adapter.validate_options({"runner": runner, "install": "", "args": list(args)},
                                           lambda key, message: self.fail(message))
        prof = types.SimpleNamespace(options=checked, selection={"default": [], "allow": ["files", "-t", "--project"]})
        ctx = types.SimpleNamespace(report_dir=str(work / "r"), exit_file=str(work / "exit"), scratch_dir=str(work / "s"))
        chosen = dict({"files": [], "pattern": None, "projects": [], "runner": runner}, **(selection or {}))
        script = "progon_progress() { cat; }\n" + adapter.test_fragment(prof, chosen, ctx)
        env = dict(os.environ, PATH="%s:%s" % (work / "bin", os.environ["PATH"]), PROGON_TOOL_LOG=str(work / "tool.log"),
                   PROGON_REAL_NODE=shutil.which("node") or "/nonexistent", **adapter.environment(prof, ctx))
        env.pop("NO_COLOR", None) if runner in ("node", "playwright") else None
        subprocess.run(["sh", "-c", script], cwd=str(repo), env=env, check=True, capture_output=True)
        log = (work / "tool.log").read_text().splitlines()
        first = [i for i, l in enumerate(log) if l.startswith("call ")]
        call = log[first[0]:first[1] if len(first) > 1 else len(log)]
        return types.SimpleNamespace(
            work=work, tool=call[0][len("call "):], argv=[l[len("arg "):] for l in call if l.startswith("arg ")],
            env={l.split(" ", 1)[0]: (l.split(" ", 1) + [""])[1] for l in call if not l.startswith(("call ", "arg "))},
            exit=(work / "exit").read_text().strip(), report=work / "r")

    def test_each_runners_command_report_and_environment(self):
        cases = (
            ("vitest", {"files": ["src/a b.test.js"], "pattern": "add s"}, "npx",
             ["--no-install", "vitest", "run", "--reporter=verbose", "--reporter=junit", "--outputFile.junit=%(r)s/junit.xml",
              "-t", "add s", "--bail", "src/a b.test.js"]),
            ("jest", {"files": ["src/a.test.js"], "pattern": "x"}, "npx",
             ["--no-install", "jest", "--ci", "--verbose", "--json", "--outputFile=%(r)s/jest.json", "-t", "x", "--bail",
              "src/a.test.js"]),
            ("node", {"files": ["test/a b.test.js"], "pattern": "add s"}, "node",
             ["--enable-source-maps", "--test", "--test-reporter=%(r)s/js_node_progress.mjs",
              "--test-reporter-destination=stdout", "--test-reporter=junit",
              "--test-reporter-destination=%(r)s/node-junit.xml", "--test-name-pattern", "add s", "--bail",
              "test/a b.test.js"]),
            ("playwright", {"files": ["tests/a.spec.js:3"], "pattern": "t i", "projects": ["chromium"]}, "npx",
             ["--no-install", "playwright", "test", "--reporter=list,json", "--pass-with-no-tests", "--grep", "t i",
              "--project", "chromium", "--bail", "tests/a.spec.js:3"]),
        )
        for runner, selection, tool, argv in cases:
            with self.subTest(runner=runner):
                run = self.run_fragment(runner, selection, args=["--bail"])
                self.assertEqual(run.tool, tool)
                self.assertEqual(run.argv, [a % {"r": run.report} for a in argv])
                self.assertEqual(run.exit, "1")  # the tool's own exit, recorded
                self.assertTrue((run.report / "stream.log").is_file())
                self.assertEqual(run.env["cache"], "%s/s/npm" % run.work)
                self.assertEqual(run.env["force"], "0")
                self.assertEqual(run.env["nocolor"], "" if runner in ("node", "playwright") else "1")
                if runner == "node":
                    self.assertTrue((run.report / "js_node_progress.mjs").is_file())
                if runner == "playwright":
                    self.assertEqual(run.env["json"], "%s/playwright.json" % run.report)

    @unittest.skipUnless(shutil.which("node"), "node is not installed in this environment")
    def test_playwright_attachments_of_failed_attempts_copied_wherever_they_were(self):
        run = self.run_fragment("playwright")
        copied = sorted(p.relative_to(run.report / "attachments").as_posix()
                        for p in (run.report / "attachments").rglob("*") if p.is_file())
        self.assertEqual(copied, ["out/elsewhere/shot.png", "test-results/t-chromium/trace.zip"])  # not the passed one's
        tests, _, _ = JsAdapter().collect(run.report, {"runner": "playwright"}, {})
        self.assertEqual(sorted(tests[0]["extra"]["attachments"]),
                         ["js/attachments/out/elsewhere/shot.png", "js/attachments/test-results/t-chromium/trace.zip"])


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class JsProgressTest(unittest.TestCase):
    def run_filter(self, runner):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(JsAdapter()) + ["progon_progress"])
        data = (FIXTURES / runner / "stream.log").read_bytes()
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        counts = sorted(tuple(l.split("\t")) for l in (directory / "counts.tsv").read_text().splitlines())
        failures = sorted((directory / "failures.tsv").read_text().splitlines())
        return counts, failures

    def test_vitest_verbose_lines(self):
        counts, failures = self.run_filter("vitest")
        # vitest's verbose reporter does not print skipped tests; they appear only in the JUnit report.
        self.assertEqual(counts, [("src/math.test.js", "1", "1", "0", "-"), ("src/other.test.js", "1", "1", "0", "-")])
        self.assertEqual(failures, ["src/math.test.js\tadd > is wrong on purpose", "src/other.test.js\tthrows"])

    def test_jest_verbose_lines(self):
        counts, failures = self.run_filter("jest")
        self.assertEqual(counts, [("src/math.test.js", "1", "1", "1", "-")])
        self.assertEqual(failures, ["src/math.test.js\tis wrong on purpose"])

    def run_prefix(self, fixture, until=None):
        """The filter over a real console as far as the first line holding `until`: what `progon status` shows
        then."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(JsAdapter()) + ["progon_progress"])
        lines = (FIXTURES / fixture / "stream.log").read_text().splitlines(True)
        if until is not None:
            lines = lines[:next(i for i, l in enumerate(lines) if until in l) + 1]
        data = "".join(lines).encode()
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        counts = {l.split("\t")[0]: l.split("\t")[1:4] for l in (directory / "counts.tsv").read_text().splitlines()}
        failures_file = directory / "failures.tsv"
        return counts, sorted(failures_file.read_text().splitlines()) if failures_file.exists() else []

    def test_node_per_test_each_file_a_suite_the_describes_not_counted(self):
        counts, failures = self.run_prefix("node", until="PROGON-NODE fail test/calc.test.js\thooked > second")
        self.assertEqual(counts[C], ["4", "5", "2"])  # slow is still running
        counts, failures = self.run_prefix("node")
        self.assertEqual(counts, {C: ["5", "5", "2"], S: ["1", "1", "0"]})
        self.assertEqual(failures, sorted("%s\t%s" % key for key in NODE_FAILURES))

    def test_node_a_file_that_did_not_load(self):
        counts, failures = self.run_prefix("node-broken")
        self.assertEqual((counts["broken/syntax.js"], counts[C]), (["0", "1", "0"], ["5", "5", "2"]))
        self.assertIn("broken/syntax.js\t(file)", failures)

    def test_playwright_per_test_and_project_a_retry_replacing_the_failure(self):
        counts, failures = self.run_prefix("playwright", until="[chromium] \u203a tests/app.spec.js:19:1 \u203a is flaky (")
        self.assertIn(CH + "\tis flaky", failures)  # its first attempt failed
        counts, failures = self.run_prefix("playwright", until="[chromium] \u203a tests/app.spec.js:19:1 \u203a is flaky (retry #1)")
        self.assertNotIn(CH + "\tis flaky", failures)  # its retry passed
        counts, failures = self.run_prefix("playwright", until="[narrow] \u203a tests/app.spec.js:27:1 \u203a fits wide (retry #1)")
        self.assertIn(NA + "\tfits wide", failures)  # failed on both attempts
        self.assertNotIn(CH + "\tfits wide", failures)
        counts, failures = self.run_prefix("playwright")
        self.assertEqual(counts, {CH: ["5", "3", "2"], NA: ["4", "4", "2"]})
        self.assertEqual(failures, sorted([CH + "\thas another title", CH + "\thooked > first", CH + "\thooked > second",
                                           NA + "\thas another title", NA + "\tfits wide", NA + "\thooked > first",
                                           NA + "\thooked > second"]))


if __name__ == "__main__":
    unittest.main()
