"""JS adapter: real reports of tests/samples/js-vitest (vitest 2.1.9) and js-jest (jest 29.7, Node 22), and of
tests/samples/js-node (the Node test runner, Node 26) and js-playwright (Playwright Test 1.65) run through progon.

The Node and Playwright expectations follow from each sample test's design (its source), not from the reports: a
test that fails does so at its assertion with a marker of its own (`e2e-add`, `e2e-title`, ...), a hook that throws
fails the tests under it at the hook's line, a Playwright test that fails once passes on its retry.
"""

import collections
import io
import contextlib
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
            ("node", ["test/a.test.js", "--test-name-pattern", "add s", "--test-name-pattern=-x"],
             {"files": ["test/a.test.js"], "patterns": ["add s", "-x"], "projects": []},
             "test/a.test.js --test-name-pattern add s --test-name-pattern -x"),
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
                             ("playwright", ["--grep"]),
                             # a flag where a value is due: refused, not taken for the value
                             ("playwright", ["--grep", "--project", "chromium"]), ("node", ["--test-name-pattern", "-x"]),
                             # one --grep (a regular expression joins alternatives)
                             ("playwright", ["--grep", "a", "--grep", "b"])):
            with self.subTest(runner=runner, args=args), self.assertRaises(UsageError):
                JsAdapter().parse_narrowing(args, profile(runner))

    def test_vitest_and_jest_narrowings_as_before(self):
        # the last -t counts, and its value is the next argument whatever it is
        for runner in ("vitest", "jest"):
            with self.subTest(runner=runner):
                self.assertEqual(JsAdapter().parse_narrowing(["-t", "old", "-t", "new"], profile(runner))["pattern"], "new")
                self.assertEqual(JsAdapter().parse_narrowing(["-t", "-prefix"], profile(runner))["pattern"], "-prefix")

    def test_what_the_profile_allows(self):
        with self.assertRaises(UsageError):
            JsAdapter().parse_narrowing(["--project", "a"], profile("playwright", allow=("files", "-t")))
        with self.assertRaises(UsageError):
            JsAdapter().parse_narrowing(["--test-name-pattern", "a"], profile("node", allow=("files",)))
        self.assertEqual(JsAdapter().parse_narrowing([], profile("node", default=["test/"]))["files"], ["test/"])


C = "test/calc.test.js"
S = "test/strings.test.ts"
W = "test/with space.test.js"
NODE_FAILURES = {(C, "add fails"): (C, 11, "e2e-add"), (C, "throws"): (C, 15, "e2e-throw"),
                 (C, "outer > inner fails"): (C, 35, "e2e-inner"), (C, "hooked > first"): (C, 43, "e2e-hook"),
                 (C, "hooked > second"): (C, 43, "e2e-hook"), (C, "closing"): (C, 53, "e2e-after"),
                 (C, "checkout > pays"): (C, 61, "e2e-pays"), (C, "checkout > bills"): (C, 65, "e2e-bills"),
                 (C, "helper fails"): ("lib/helper.js", 4, "e2e-helper"),
                 (S, "shout fails"): (S, 15, "e2e-ts"), (W, "spaced fails"): (W, 5, "e2e-space")}
P, F, K = model.PASSED, model.FAILED, model.SKIPPED
CALC = [(C, "adds", P), (C, "add fails", F), (C, "throws", F), (C, "skipped", K), (C, "todo passes", P),
        (C, "todo fails", P), (C, "outer > inner passes", P), (C, "outer > inner fails", F),
        (C, "outer > inner skipped", K), (C, "hooked > first", F), (C, "hooked > second", F), (C, "closing > runs", P),
        (C, "closing", F), (C, "checkout > pays", F), (C, "checkout > ships", P), (C, "checkout > bills", F), (C, "helper fails", F),
        (C, "slow", P)]


class NodeTest(unittest.TestCase):
    """js-node: calc.test.js, strings.test.ts (Node's type stripping), with space.test.js."""

    def test_every_test_once_with_its_outcome_describes_and_parents_not_counted(self):
        tests, stages = collect_all("node")
        self.assertEqual(outcomes(tests), collections.Counter(
            CALC + [(S, "shouts", P), (S, "shout fails", F), (W, "spaced fails", F)]))
        self.assertEqual(stages, [])
        self.assertEqual(verdict(report(tests))[1], "FAILED")

    def test_each_failure_at_its_assertion_hook_or_helper_with_its_own_marker(self):
        tests, _ = collect_all("node")
        failed = {(t["suite"][0], t["name"]): t for t in tests if t["status"] == model.FAILED}
        self.assertEqual(set(failed), set(NODE_FAILURES))
        for key, (file, line, marker) in NODE_FAILURES.items():
            with self.subTest(test=key):
                self.assertEqual((failed[key]["filePath"], failed[key]["line"]), (file, line))
                self.assertTrue(has_marker(failed[key]["message"], marker), failed[key]["message"])

    def test_the_failed_subtests_of_one_test_are_one_failure_of_the_summary(self):
        # checkout's subtests pays and bills fail: one FAIL line for checkout; outer's and hooked's tests are tests of
        # a describe, each its own line
        from progon.summary import summary_lines
        tests, _ = collect_all("node")
        under = {t["name"]: (t.get("extra") or {}).get("parentTest") for t in tests if t["suite"] == [C]}
        self.assertEqual({n: p for n, p in under.items() if p}, {"checkout > pays": "checkout",
                                                                "checkout > ships": "checkout",
                                                                "checkout > bills": "checkout"})
        fails = [line for line in summary_lines(report(tests))[0] if line.startswith("FAIL %s " % C)]
        [checkout] = [line for line in fails if "checkout" in line]
        self.assertTrue(checkout.startswith("FAIL %s checkout" % C) and has_marker(checkout, "e2e-pays"), checkout)
        self.assertEqual(len([line for line in fails if "hooked" in line]), 2)

    def test_a_describe_that_failed_by_its_own_hook_is_a_failure_of_its_own(self):
        tests, _ = collect_all("node")
        closing = [t for t in tests if t["name"].startswith("closing")]
        self.assertEqual(sorted((t["name"], t["status"]) for t in closing),
                         [("closing", model.FAILED), ("closing > runs", model.PASSED)])

    def test_skip_reasons_and_todo_as_passed_with_its_reason(self):
        tests, _ = collect_all("node")
        by = {t["name"]: t for t in tests}
        self.assertEqual([(by[n]["status"], by[n].get("message")) for n in ("skipped", "outer > inner skipped")],
                         [(model.SKIPPED, "not today"), (model.SKIPPED, "not now")])
        # a todo test counts as passed whatever its body did (the report's contract), its reason kept
        self.assertEqual([(by[n]["status"], by[n]["rawStatus"], by[n]["message"]) for n in ("todo passes", "todo fails")],
                         [(model.PASSED, "todo", "later"), (model.PASSED, "todo", "later too")])

    def test_narrowed_runs(self):
        cases = (("node-file", [(S, "shouts", P), (S, "shout fails", F)], "FAILED"),
                 ("node-patterns", [(S, "shouts", P), (S, "shout fails", F), (W, "spaced fails", F)], "FAILED"),
                 ("node-skipped", [(C, "skipped", K)], "NOT GREEN (no test executed)"),
                 ("node-todo", [(C, "todo passes", P), (C, "todo fails", P)], "GREEN"),
                 ("node-nomatch", [], "NOT GREEN (no test executed)"))
        for fixture, wanted, result in cases:
            with self.subTest(fixture=fixture):
                tests, stages = collect_all(fixture)
                self.assertEqual((outcomes(tests), stages), (collections.Counter(wanted), []))
                self.assertEqual(verdict(report(tests))[1], result)

    def test_files_that_do_not_load_next_to_one_that_does(self):
        tests, _ = collect_all("node-broken")
        broken = sorted((t["suite"][0], t.get("line"), t["rawStatus"], t["status"]) for t in tests if t["name"] == "(file)")
        self.assertEqual(broken, [("broken/missing.js", None, "file-failed", model.FAILED),
                                  ("broken/syntax.js", 3, "file-failed", model.FAILED)])
        syntax = next(t for t in tests if t["suite"] == ["broken/syntax.js"])
        self.assertTrue(syntax["message"].startswith("SyntaxError"), syntax["message"])  # the load error's own type
        missing = next(t for t in tests if t["suite"] == ["broken/missing.js"])
        self.assertIn("e2e-missing", missing["message"])  # the module it imports, as Node names it
        self.assertEqual(outcomes([t for t in tests if t["suite"] == [C]]), collections.Counter(CALC))

    def test_typescript_through_a_loader_is_placed_in_the_typescript_file(self):
        tests, _ = collect_all("node-tsx")
        failed = [t for t in tests if t["status"] == model.FAILED]
        self.assertEqual([(t["name"], t["filePath"], t["line"]) for t in failed], [("enum fails", "tsx/shifted.ts", 22)])
        self.assertTrue(has_marker(failed[0]["message"], "e2e-tsx"))

    def test_frames_and_load_errors(self):
        from progon.adapters import js
        stack = ("AssertionError: see /work/repo/test/a.test.js:999 for why\n"
                 "    at check (file:///work/repo/test/my%20suite.test.js:12:5)\n"
                 "    at fail (/work/repo/test/(group)/a.test.cjs:8:4)\n"
                 "    at /work/repo/node_modules/x/index.js:3:1\n")
        # a frame's file URL decoded, a path with parentheses whole; a path the message mentions is no frame
        self.assertEqual(js.node_frames(stack), [("test/my suite.test.js", 12), ("test/(group)/a.test.cjs", 8),
                                                 ("node_modules/x/index.js", 3)])
        # the test's own file, else the file it runs in, else the first frame outside dependencies
        self.assertEqual(js._node_place(stack, "test/(group)/a.test.cjs", "x"), ("test/(group)/a.test.cjs", 8))
        self.assertEqual(js._node_place(stack, "lib/h.js", "test/my suite.test.js"), ("test/my suite.test.js", 12))
        self.assertEqual(js._node_place(stack, "lib/h.js", "lib/g.js"), ("test/my suite.test.js", 12))

    SHAPES = "shapes/"

    def test_shapes_of_tests_each_once_by_its_process_and_id(self):
        # client/tests/samples/js-node/shapes: tests named for their own file, describes with and without tests, a
        # file's own after hook, a subtest a helper registers, nesting, a path with parentheses, a name with a dash
        tests, stages = collect_all("node-shapes")
        sh = lambda name: self.SHAPES + name
        self.assertEqual(outcomes(tests), collections.Counter([
            (sh("selfname.spec.js"), "shapes/selfname.spec.js", K), (sh("selfname.spec.js"), "second", P),
            (sh("selfpass.spec.js"), "shapes/selfpass.spec.js", P),
            (sh("empty.spec.js"), "emptyfail", F),
            (sh("fileafter.spec.js"), "adds", P), (sh("fileafter.spec.js"), "(file)", F),
            (sh("helper.spec.js"), "parent > from helper", F),
            (sh("deep.spec.js"), "outer > middle > inner", P),
            (sh("(group)/paren.spec.js"), "fails in group", F),
            (sh("dash.spec.js"), "-x lead", P), (sh("dash.spec.js"), "plain", P),
            (sh("unicode.spec.js"), "line\u2028separated", P),  # a record holding U+2028 is one record
            (sh("subtests.spec.js"), "twice > step", F), (sh("subtests.spec.js"), "twice > step", F),
            (sh("subtests.spec.js"), "a > b > c", F), (sh("subtests.spec.js"), "a > b > c", F),
            (sh("subtests.spec.js"), "order > pay > card", F), (sh("subtests.spec.js"), "order > pay", F),
            (sh("subtests.spec.js"), "order > bill", F)]))
        self.assertEqual(stages, [])
        failed = {t["name"]: t for t in tests if t["status"] == model.FAILED and t["suite"] != [sh("subtests.spec.js")]}
        self.assertEqual({n: (t["filePath"], t["line"]) for n, t in failed.items()}, {
            "emptyfail": ("shapes/empty.spec.js", 5), "(file)": ("shapes/fileafter.spec.js", 5),
            "parent > from helper": ("shapes/register.js", 2), "fails in group": ("shapes/(group)/paren.spec.js", 4)})
        for name, marker in (("emptyfail", "e2e-emptyfail"), ("(file)", "e2e-after"),
                             ("parent > from helper", "e2e-helper"), ("fails in group", "e2e-paren")):
            self.assertTrue(has_marker(failed[name]["message"], marker), failed[name]["message"])
        self.assertEqual(failed["(file)"]["rawStatus"], "hookFailed")

    def test_failed_subtests_are_one_failure_of_their_test_by_its_identity_not_its_name(self):
        # shapes/subtests.spec.js: two tests named "twice", a test "a > b" and test "b" of describe "a": each its own
        # failure; order's subtest pay failed by itself and through its subtest card, bill failed: one of order
        from progon.summary import summary_lines
        tests, _ = collect_all("node-shapes")
        suite = self.SHAPES + "subtests.spec.js"
        fails = [line for line in summary_lines(report(tests))[0] if line.startswith("FAIL %s " % suite)]
        for marker in ("e2e-twice-1", "e2e-twice-2", "e2e-named", "e2e-nested"):
            with self.subTest(marker=marker):
                self.assertEqual(len([line for line in fails if has_marker(line, marker)]), 1)
        self.assertEqual(len(fails), 5)
        [order] = [line for line in fails if line.startswith("FAIL %s order" % suite)]
        self.assertRegex(order, r": 3 subtests failed, first: ")
        under = {}
        for t in tests:
            if t["suite"] == [suite]:
                extra = t.get("extra") or {}
                under.setdefault((extra.get("parentTest"), str(extra.get("parentTestId"))), []).append(t["name"])
        self.assertEqual(sorted((parent, sorted(names)) for (parent, _), names in under.items()),
                         [("a > b", ["a > b > c"]), ("a > b", ["a > b > c"]), ("order", ["order > bill", "order > pay",
                                                                                       "order > pay > card"]),
                          ("twice", ["twice > step"]), ("twice", ["twice > step"])])

    def test_a_pattern_with_a_leading_dash_and_a_subdirectory(self):
        tests, stages = collect_all("node-dash")
        self.assertEqual((outcomes(tests), stages), (collections.Counter([("shapes/dash.spec.js", "-x lead", P)]), []))
        # workdir ./app: the suite is the path from the repository root, Node's entry for the file no test
        tests, stages = collect_all("node-subdir")
        self.assertEqual((outcomes(tests), stages), (collections.Counter([("app/checks/c.spec.js", "in app", P)]), []))
        tests, stages = collect_all("node-subdir-nomatch")
        self.assertEqual((tests, stages), ([], []))
        self.assertEqual(verdict(report(tests))[1], "NOT GREEN (no test executed)")

    def test_a_file_that_exits_before_its_tests_is_a_failed_stage(self):
        tests, stages = collect_all("node-exits")
        self.assertEqual(outcomes(tests), collections.Counter([("shapes/selfpass.spec.js", "shapes/selfpass.spec.js", P)]))
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertIn("shapes/exit.spec.js ended without saying what it ran", stages[0]["reason"])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def records_without(self, fixture, drop):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copy(FIXTURES / fixture / "stream.log", directory / "stream.log")
        lines = (FIXTURES / fixture / "node-records.jsonl").read_text().splitlines()
        if drop is not None:
            (directory / "node-records.jsonl").write_text("".join(l + "\n" for l in lines if not drop(l)))
        tests, stages, _ = JsAdapter().collect(directory, {"runner": "node"}, {})
        return tests, stages

    def test_a_lost_or_unreadable_record_of_a_file_is_a_failed_stage(self):
        # node-exits: exit.spec.js's only record is Node's entry for it; selfpass's test passes
        first = (FIXTURES / "node-exits" / "node-records.jsonl").read_text().splitlines()[0]
        for case, drop in (("lost", lambda l: l == first), ("unreadable", None)):
            with self.subTest(case=case):
                if drop is None:
                    directory = Path(tempfile.mkdtemp())
                    self.addCleanup(shutil.rmtree, directory)
                    shutil.copy(FIXTURES / "node-exits" / "stream.log", directory / "stream.log")
                    lines = (FIXTURES / "node-exits" / "node-records.jsonl").read_text().splitlines()
                    (directory / "node-records.jsonl").write_text("".join(
                        (l[:-5] if l == first else l) + "\n" for l in lines))
                    tests, stages, _ = JsAdapter().collect(directory, {"runner": "node"}, {})
                else:
                    tests, stages = self.records_without("node-exits", drop)
                self.assertEqual(outcomes(tests), collections.Counter([("shapes/selfpass.spec.js",
                                                                        "shapes/selfpass.spec.js", P)]))
                self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
                self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")
        # node-shapes: the record of fileafter's own after hook lost
        tests, stages = self.records_without("node-shapes", lambda l: '"kind":"own"' in l)
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        # a Node whose events carry no entryFile: its tests look like entries of their files
        tests, stages = self.records_without("node-nomatch", None)
        lines = (FIXTURES / "node-nomatch" / "node-records.jsonl").read_text().splitlines()
        entry = next(l for l in lines if '"kind":"entry"' in l)
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "node-records.jsonl").write_text("".join(l + "\n" for l in [entry] + lines))
        _, stages, _ = JsAdapter().collect(directory, {"runner": "node"}, {})
        self.assertIn("entryFile", " ".join(s["reason"] for s in stages))

    def test_records_that_do_not_answer_for_the_run_are_a_failed_stage(self):
        # the real records of a selection nothing matched: three files whose processes passed, no test
        cases = (("no records", None), ("no end of the run", lambda l: '"kind":"summary"' in l),
                 ("a file without its summary", lambda l: '"kind":"file-summary"' in l and "calc" in l))
        for case, drop in cases:
            with self.subTest(case=case):
                tests, stages = self.records_without("node-nomatch", drop)
                self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
                self.assertNotEqual(verdict(report(tests, stages))[1], "GREEN")
        # a test record lost: fewer tests than the file's process said it ran
        tests, stages = self.records_without("node", lambda l: '"name":"adds"' in l)
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertIn("recorded", stages[0]["reason"])



A = "tests/app.spec.js"
CH, NA = A + " [chromium]", A + " [narrow]"


class PlaywrightTest(unittest.TestCase):
    """js-playwright: two projects (chromium, narrow), one retry."""

    def test_every_test_once_per_project_with_its_outcome(self):
        tests, stages = collect_all("playwright")
        each = lambda name, status: [(CH, name, status), (NA, name, status)]
        self.assertEqual(outcomes(tests), collections.Counter(
            each("shows the heading", P) + each("has another title", F) + each("is skipped", K) + each("is flaky", P)
            + each("is fixme", K) + [(CH, "fits wide", P), (NA, "fits wide", F)] + each("group > clicks the button", P)
            + each("hooked > first", F) + each("hooked > second", F) + each("fails as expected", P)
            + each("passes unexpectedly", F) + each("times out", F) + each("waits", P)))
        self.assertEqual(stages, [])

    def test_retries_flaky_on_one_record_and_a_failure_on_every_attempt_another(self):
        tests, _ = collect_all("playwright")
        records = [(t["suite"][0], t["name"], t["status"], t.get("rawStatus"), t.get("extra", {}).get("flaky"),
                    t.get("extra", {}).get("attempts")) for t in tests if t["name"] in ("is flaky", "fits wide", "times out")]
        self.assertEqual(sorted(records, key=str), sorted([
            (CH, "is flaky", P, "flaky", True, 2), (NA, "is flaky", P, "flaky", True, 2),
            (CH, "fits wide", P, "passed", None, None), (NA, "fits wide", F, "failed", None, 2),
            (CH, "times out", F, "timedOut", None, 2), (NA, "times out", F, "timedOut", None, 2)], key=str))

    def test_a_test_marked_to_fail_by_its_outcome(self):
        tests, _ = collect_all("playwright")
        marked = sorted((t["suite"][0], t["name"], t["status"], t.get("rawStatus")) for t in tests
                        if t["name"] in ("fails as expected", "passes unexpectedly"))
        self.assertEqual(marked, sorted([(CH, "fails as expected", P, "expected-failed"),
                                         (NA, "fails as expected", P, "expected-failed"),
                                         (CH, "passes unexpectedly", F, "unexpected-pass"),
                                         (NA, "passes unexpectedly", F, "unexpected-pass")]))
        unexpected = next(t for t in tests if t["name"] == "passes unexpectedly")
        self.assertEqual(unexpected["rawStatus"], "unexpected-pass")

    def test_each_failure_at_its_assertion_or_hook_with_its_own_marker(self):
        tests, _ = collect_all("playwright")
        wanted = {"has another title": (12, "e2e-title"), "fits wide": (29, "e2e-width"),
                  "hooked > first": (42, "e2e-hook"), "hooked > second": (42, "e2e-hook")}
        failed = [t for t in tests if t["status"] == model.FAILED and t["name"] in wanted]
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
        passed = next(t for t in tests if t["suite"] == [CH] and t["name"] == "shows the heading")
        self.assertNotIn("attachments", passed.get("extra", {}))

    def test_show_failed_names_the_attachments_under_the_runs_results_and_the_summary_does_not(self):
        from progon import cli
        from progon.summary import summary_lines
        runs = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, runs)
        tests, _ = collect_all("playwright")
        run_dir = runs / "p-e2e-1"
        run_dir.mkdir()
        (run_dir / "plan.json").write_text("{}")
        data = report(tests)
        (run_dir / "report.json").write_text(json.dumps(data))
        title = next(t for t in tests if t["suite"] == [CH] and t["name"] == "has another title")
        for attachment in title["extra"]["attachments"]:  # the run's results, as downloaded
            (run_dir / "results" / attachment).parent.mkdir(parents=True, exist_ok=True)
            (run_dir / "results" / attachment).write_bytes(b"")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_show(types.SimpleNamespace(runs_dir=runs, groups_dir=runs / "groups"), ["p-e2e-1", "--failed"])
        text = out.getvalue()
        for attachment in title["extra"]["attachments"]:
            self.assertIn("  %s/results/%s" % (run_dir, attachment), text.splitlines())
        self.assertNotIn("attachments", repr(summary_lines(data)))

    def test_narrowed_runs(self):
        both = lambda name: collections.Counter([(CH, name, P), (NA, name, P)])
        for fixture, wanted, result in (
                ("playwright-grep", both("shows the heading"), "GREEN"),
                ("playwright-line", collections.Counter([(CH, "shows the heading", P)]), "GREEN"),
                ("playwright-skipped", collections.Counter([(CH, "is skipped", K), (NA, "is skipped", K),
                                                            (CH, "is fixme", K), (NA, "is fixme", K)]),
                 "NOT GREEN (no test executed)"),
                ("playwright-nomatch", collections.Counter(), "NOT GREEN (no test executed)")):
            with self.subTest(fixture=fixture):
                tests, stages = collect_all(fixture)
                self.assertEqual((outcomes(tests), stages), (wanted, []))
                self.assertEqual(verdict(report(tests))[1], result)
        tests, _ = collect_all("playwright-project")
        self.assertEqual({t["suite"][0] for t in tests}, {CH})
        self.assertEqual(collections.Counter(t["status"] for t in tests), collections.Counter({P: 6, F: 5, K: 2}))

    def test_a_spec_file_that_does_not_load_is_a_failure_of_its_own(self):
        tests, stages = collect_all("playwright-brokenspec")
        self.assertEqual([(t["name"], t["filePath"], t["line"], t["status"]) for t in tests],
                         [("(file)", "tests/broken.spec.js", 3, model.FAILED)])
        self.assertEqual(stages, [])

    def test_a_run_that_cannot_start_is_a_failed_stage(self):
        # the web server exited (with 37) before it was ready: no test, the run's own error
        tests, stages = collect_all("playwright-webdead")
        self.assertEqual(tests, [])
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertIn("37", stages[0]["reason"])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")
        # the image's browsers are not the package's: the tests that needed a browser fail, and the run fails on it
        tests, stages = collect_all("playwright-oldbrowser")
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertTrue(stages[0]["reason"].startswith("the browser did not start"))
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_a_browser_start_is_told_by_the_attempts_error_not_by_a_mention_of_it(self):
        from progon.adapters import js
        def document(status, expected, message):
            return {"config": {"rootDir": "/work/repo/tests"}, "suites": [{"title": "a.spec.js", "file": "a.spec.js",
                    "specs": [{"title": "t", "file": "a.spec.js", "line": 3, "tests": [{"projectName": "", "status": status,
                    "expectedStatus": expected, "results": [{"status": "failed", "errors": [{"message": message}]}]}]}]}]}
        # an assertion whose text holds Playwright's method name: a failure, no infrastructure
        _, problems = js.parse_playwright(document("unexpected", "passed",
                                                   "Error: expect(received).toContain(expected)\nbrowserType.launch: x"))
        self.assertEqual(problems, [])
        # a test marked to fail whose browser did not start: expected, but the run cannot be green
        tests, problems = js.parse_playwright(document("expected", "failed",
                                                       "Error: browserType.launch: Executable doesn't exist at /x"))
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("the browser did not start"))


class PlaywrightRunsTest(unittest.TestCase):
    """Real runs of the Playwright sample's added kinds (e2e/.progon/js-playwright.toml)."""

    def test_an_error_in_a_browser_starts_words_from_a_test_is_its_own(self):
        # "launch words" is marked to fail and throws "browserType.launch: inconsistent response": expected failures
        tests, stages = collect_all("playwright-launchtext")
        self.assertEqual(outcomes(tests), collections.Counter([
            ("tests/launchtext.spec.js [chromium]", "launch words", P), ("tests/launchtext.spec.js [narrow]", "launch words", P)]))
        self.assertEqual(stages, [])
        self.assertEqual(verdict(report(tests, stages))[1], "GREEN")

    def test_a_browser_that_did_not_start_in_a_fixture_of_the_projects(self):
        # a worker fixture of its own launches chromium on the older image for "own launch", marked to fail
        tests, stages = collect_all("playwright-ownlaunch")
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
        self.assertIn("the browser did not start", stages[0]["reason"])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_a_failure_skipped_on_its_retry_stays_a_failure(self):
        tests, _ = collect_all("playwright-skipretry")
        sp = "tests/skipretry.spec.js"
        self.assertEqual(outcomes(tests), collections.Counter([(sp + " [chromium]", "skipped on its retry", F),
                                                              (sp + " [narrow]", "skipped on its retry", F)]))
        self.assertTrue(all(has_marker(t["message"], "e2e-skipretry") and t["line"] == 5 for t in tests))

    def test_the_profiles_project_next_to_a_file_and_line(self):
        tests, stages = collect_all("playwright-projectargs")
        self.assertEqual((outcomes(tests), stages), (collections.Counter([(CH, "shows the heading", P)]), []))

    def test_repeated_tests_each_count(self):
        tests, _ = collect_all("playwright-repeat")
        self.assertEqual(outcomes(tests), collections.Counter([(CH, "shows the heading", P)] * 2
                                                              + [(NA, "shows the heading", P)] * 2))


class NodeOptionsTest(unittest.TestCase):
    def test_files_must_run_in_processes_of_their_own(self):
        for args in (["--test-isolation=none"], ["--test-isolation", "none"]):
            with self.subTest(args=args):
                problems = []
                JsAdapter().validate_options({"runner": "node", "args": args}, lambda k, m: problems.append((k, m)))
                self.assertEqual([k for k, _ in problems], ["args"])
        problems = []
        JsAdapter().validate_options({"runner": "node", "args": ["--test-isolation=process"]},
                                     lambda k, m: problems.append(k))
        self.assertEqual(problems, [])


class FragmentTest(unittest.TestCase):
    """The runner's fragment, run by sh in a project tree with stand-ins for npx and node, which record each argument
    on a line of its own and the environment they were given; the Playwright stand-in writes a JSON report naming
    attachments in test-results/ and in a configured output directory."""

    TOOL = """#!/bin/sh
{ printf 'call %s\\n' "$(basename "$0")"; for a in "$@"; do printf 'arg %s\\n' "$a"; done
  printf 'json %s\\nforce %s\\nnocolor %s\\ncache %s\\nrecords %s\\n' "${PLAYWRIGHT_JSON_OUTPUT_NAME:-}" \\
    "${FORCE_COLOR:-}" "${NO_COLOR:-}" "${npm_config_cache:-}" "${PROGON_NODE_RECORDS:-}"; } >> "$PROGON_TOOL_LOG"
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
            ("node", {"files": ["test/a b.test.js"], "pattern": "add s", "patterns": ["add s", "-x"]}, "node",
             ["--enable-source-maps", "--test", "--test-reporter=%(r)s/js_node_progress.mjs",
              "--test-reporter-destination=stdout", "--test-name-pattern=add s", "--test-name-pattern=-x", "--bail",
              "test/a b.test.js"]),
            # the files first: a --project (the profile's, here in its args, or the narrowing's) takes every argument
            # after it that is no flag
            ("playwright", {"files": ["tests/a.spec.js:3"], "pattern": "t i", "projects": ["chromium"]}, "npx",
             ["--no-install", "playwright", "test", "--reporter=list,json,%(r)s/js_playwright_progress.cjs",
              "--pass-with-no-tests", "tests/a.spec.js:3", "--bail", "--grep=t i", "--project", "chromium"]),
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
                    self.assertEqual(run.env["records"], "%s/node-records.jsonl" % run.report)
                if runner == "playwright":
                    self.assertEqual(run.env["json"], "%s/playwright.json" % run.report)
                    self.assertTrue((run.report / "js_playwright_progress.cjs").is_file())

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
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True,
                                env=dict(os.environ, PROGON_JS_RUNNER=runner))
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

    def test_jest_paths_with_spaces_and_what_jest_writes_after_a_path(self):
        # tests/samples/js-jest-paths: a slow file has its time after its path, and with --logHeapUsage every file its
        # memory, a slow one both; the suites are the report's
        for name in ("jest-paths", "jest-paths-heap"):
            with self.subTest(name):
                counts, failures = self.run_prefix(name)
                self.assertEqual(counts, {"src/my file.test.js": ["1", "1", "0"],
                                          "src/slow (old) file.test.js": ["1", "0", "0"]})
                self.assertEqual(failures, ["src/my file.test.js\tis wrong on purpose"])
                tests, _, _ = JsAdapter().collect(FIXTURES / name, {"runner": "jest"}, {})
                self.assertEqual({t["suite"][0] for t in tests}, set(counts))

    def run_prefix(self, fixture, until=None, nth=1):
        """The filter over a real console as far as the `nth` line holding `until`: what `progon status` shows
        then."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(JsAdapter()) + ["progon_progress"])
        lines = (FIXTURES / fixture / "stream.log").read_text().splitlines(True)
        if until is not None:
            lines = lines[:[i for i, l in enumerate(lines) if until in l][nth - 1] + 1]
        data = "".join(lines).encode()
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True,
                                env=dict(os.environ, PROGON_JS_RUNNER=fixture.split("-")[0]))
        self.assertEqual(result.stdout, data)
        counts = {l.split("\t")[0]: l.split("\t")[1:4] for l in (directory / "counts.tsv").read_text().splitlines()}
        failures_file = directory / "failures.tsv"
        return counts, sorted(failures_file.read_text().splitlines()) if failures_file.exists() else []

    def test_node_per_test_each_file_a_suite_the_describes_not_counted(self):
        counts, failures = self.run_prefix("node", until="PROGON-NODE fail test/calc.test.js\thelper fails")
        self.assertEqual(counts[C], ["6", "9", "2"])  # slow is still running
        counts, failures = self.run_prefix("node")
        self.assertEqual(counts, {C: ["7", "9", "2"], S: ["1", "1", "0"], W: ["0", "1", "0"]})
        self.assertEqual(failures, sorted("%s\t%s" % key for key in NODE_FAILURES))

    def test_node_selections_that_run_no_test_count_none(self):
        # the entries Node makes of files none of whose tests ran are no tests: nothing passed
        counts, failures = self.run_prefix("node-nomatch")
        self.assertEqual((counts, failures), ({}, []))
        counts, failures = self.run_prefix("node-skipped")
        self.assertEqual((counts, failures), ({C: ["0", "0", "1"]}, []))

    def test_node_files_that_did_not_load(self):
        counts, failures = self.run_prefix("node-broken")
        self.assertEqual((counts["broken/syntax.js"], counts["broken/missing.js"], counts[C]),
                         (["0", "1", "0"], ["0", "1", "0"], ["7", "9", "2"]))
        self.assertIn("broken/syntax.js\t(file)", failures)

    def test_playwright_per_test_and_project_a_retry_replacing_the_failure(self):
        counts, failures = self.run_prefix("playwright", until="[chromium]\tis flaky")
        self.assertIn(CH + "\tis flaky", failures)  # its first attempt failed
        counts, failures = self.run_prefix("playwright", until="[chromium]\tis flaky", nth=2)
        self.assertNotIn(CH + "\tis flaky", failures)  # its retry passed
        counts, failures = self.run_prefix("playwright", until="[narrow]\tfits wide", nth=2)
        self.assertIn(NA + "\tfits wide", failures)  # failed on both attempts
        self.assertNotIn(CH + "\tfits wide", failures)
        counts, failures = self.run_prefix("playwright")
        self.assertEqual(counts, {CH: ["6", "5", "2"], NA: ["5", "6", "2"]})
        # test.fail(): a failure as expected is a pass, a pass is a failure, as in the report
        for project in (CH, NA):
            self.assertIn(project + "\tpasses unexpectedly", failures)
            self.assertNotIn(project + "\tfails as expected", failures)

    def test_playwright_a_failure_skipped_on_retry_and_copies_of_different_outcomes(self):
        counts, failures = self.run_prefix("playwright-skipretry")
        sp = "tests/skipretry.spec.js"
        self.assertEqual(counts, {sp + " [chromium]": ["0", "1", "0"], sp + " [narrow]": ["0", "1", "0"]})
        counts, failures = self.run_prefix("playwright-repeathalf")
        hp = "tests/half.spec.js"
        self.assertEqual(counts, {hp + " [chromium]": ["1", "1", "0"], hp + " [narrow]": ["1", "1", "0"]})
        self.assertEqual(failures, [hp + " [chromium]\thalf", hp + " [narrow]\thalf"])

    def test_playwright_repeated_tests_are_tests_of_their_own(self):
        # --repeat-each=2: "shows the heading" twice in each project, each copy its own test id
        counts, failures = self.run_prefix("playwright-repeat")
        self.assertEqual((counts, failures), ({CH: ["2", "0", "0"], NA: ["2", "0", "0"]}, []))

    def run_lines(self, text, runner):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(JsAdapter()) + ["progon_progress"])
        subprocess.run(["sh", "-c", script], input=text.encode(), capture_output=True, check=True,
                       env=dict(os.environ, PROGON_JS_RUNNER=runner))
        counts = sorted(tuple(l.split("\t")) for l in (directory / "counts.tsv").read_text().splitlines())
        failures_file = directory / "failures.tsv"
        return counts, sorted(failures_file.read_text().splitlines()) if failures_file.exists() else []

    def test_a_jest_or_vitest_name_with_a_playwright_separator_stays_theirs(self):
        counts, _ = self.run_lines("PASS src/user.test.js\n  \u2713 user \u203a profile (1 ms)\n"
                                   "  \u2713 1 [c] \u203a tests/foo.spec.js:3:1 \u203a label (1 ms)\n"
                                   "PROGON-PW fail\tid\ttests/a.spec.js [c]\tx\n", "jest")
        self.assertEqual(counts, [("src/user.test.js", "2", "0", "0", "-")])

    def test_playwrights_own_list_lines_and_output_are_not_read(self):
        counts, failures = self.run_lines("  \u2718  1 [c] \u203a tests/a.spec.js:3:1 \u203a slow (1.0m)\n"
                                          "  \u2713 a test's own output\n", "playwright")
        self.assertEqual((counts, failures), ([], []))

    def live(self, failed_command=None, *, test_runner=None, framed=False):
        """A running filter, fed line by line (one runner's console, as in a run): feed(line) returns once the filter
        has passed the line through, so the line before it is published."""
        directory = Path(tempfile.mkdtemp(prefix="progon JS's "))
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(JsAdapter().progress_awk())
        env = os.environ.copy()
        if test_runner:
            env["PROGON_JS_RUNNER"] = test_runner
        if failed_command:
            real = shutil.which(failed_command)
            if real is None:
                self.skipTest(f"requires {failed_command}")
            stub = directory / failed_command
            extra = '  "$PROGON_TEST_REAL_IO" >/dev/null\n  printf partial\n' if failed_command == "cat" else ""
            stub.write_text('#!/bin/sh\nif [ -f "$PROGON_TEST_IO_FAILURE" ]; then\n'
                            + extra + '  exit 1\nfi\nexec "$PROGON_TEST_REAL_IO" "$@"\n')
            stub.chmod(0o755)
            env.update(PATH=str(directory) + os.pathsep + env.get("PATH", os.defpath),
                       PROGON_TEST_REAL_IO=real, PROGON_TEST_IO_FAILURE=str(directory / "io-failure"))
        # as the runner runs it: mawk reads its input line by line only with -W interactive
        version = subprocess.run(["awk", "-W", "version"], capture_output=True, text=True).stdout
        flags = ["-W", "interactive"] if "mawk" in version else []
        runner = subprocess.Popen(["awk"] + flags + ["-v", "P=%s" % directory, "-v", "SUFFIX=",
                                                      "-v", "FRAMED=%d" % framed, "-f", str(program)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.stdin.close)

        def feed(line, *, tick=False):
            runner.stdin.write(("T" if tick else "L" + line if framed else line) + "\n")
            runner.stdin.flush()
            if not tick:
                self.assertEqual(runner.stdout.readline(), line + "\n")
        def finish():
            runner.stdin.close()
            self.assertEqual(runner.wait(timeout=10), 0)
        return directory, feed, finish

    def test_node_files_are_written_before_the_end_of_the_console(self):
        directory, feed, _ = self.live()
        feed("PROGON-NODE fail test/a.test.js\tx")
        feed("noise")
        self.assertEqual((directory / "failures.tsv").read_text(), "test/a.test.js\tx\n")
        self.assertEqual((directory / "counts.tsv").read_text(), "test/a.test.js\t0\t1\t0\t-\n")

    def test_a_burst_publishes_complete_live_snapshots_and_flushes_at_eof(self):
        directory, feed, finish = self.live(test_runner="playwright")
        counts = directory / "counts.tsv"
        failures = directory / "failures.tsv"
        feed("PROGON-PW fail\tflaky\ta.spec.js [c]\tflaky test")
        for i in range(3):
            feed(f"PROGON-PW pass\tearly-{i}\ta.spec.js [c]\tearly")
        feed("output after the first results")
        with counts.open() as first_snapshot, failures.open() as first_failures:
            feed("PROGON-PW pass\tflaky\ta.spec.js [c]\tflaky test")
            for i in range(31):
                feed(f"PROGON-PW pass\tburst-{i}\tb.spec.js [c]\tburst")
            for i in range(5):
                feed(f"PROGON-PW skip\tlast-{i}\tb.spec.js [c]\tlast")
            feed("output after the burst")
            self.assertEqual(counts.read_text(), "a.spec.js [c]\t4\t0\t0\t-\nb.spec.js [c]\t31\t0\t0\t-\n")
            self.assertEqual(failures.read_text(), "")
            self.assertEqual(first_snapshot.read(), "a.spec.js [c]\t3\t1\t0\t-\n")
            self.assertEqual(first_failures.read(), "a.spec.js [c]\tflaky test\n")
        finish()
        self.assertEqual(counts.read_text(), "a.spec.js [c]\t4\t0\t0\t-\nb.spec.js [c]\t31\t0\t5\t-\n")

    def test_a_clock_tick_publishes_the_pending_counts_and_failures(self):
        directory, feed, _ = self.live(test_runner="node", framed=True)
        counts = directory / "counts.tsv"
        failures = directory / "failures.tsv"
        for i in range(4):
            feed(f"PROGON-NODE pass test/a.test.js\tpass-{i}")
        feed("PROGON-NODE fail test/b.test.js\tfailed during a burst")
        feed("T")  # a tool can print a literal T; only a framed tick flushes the burst
        self.assertEqual(counts.read_text(), "test/a.test.js\t4\t0\t0\t-\n")
        self.assertFalse(failures.exists())
        feed("", tick=True)
        feed("output when the tool resumes")
        self.assertEqual(counts.read_text(), "test/a.test.js\t4\t0\t0\t-\ntest/b.test.js\t0\t1\t0\t-\n")
        self.assertEqual(failures.read_text(), "test/b.test.js\tfailed during a burst\n")

    @unittest.skipUnless(shutil.which("node"), "the JavaScript progress clock requires Node")
    def test_the_clock_emits_ticks_during_a_pause_and_preserves_a_split_console_line(self):
        import selectors

        with tempfile.TemporaryDirectory() as work, selectors.DefaultSelector() as ready:
            name, code = JsAdapter().progress_input()
            clock = Path(work) / name
            clock.write_text(code)
            with subprocess.Popen(["node", str(clock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  bufsize=0) as program:
                try:
                    program.stdin.write(b"output \xff")
                    ready.register(program.stdout, selectors.EVENT_READ)
                    self.assertTrue(ready.select(10), "the clock did not forward the partial line")
                    self.assertEqual(program.stdout.read(len(b"Loutput \xff")), b"Loutput \xff")
                    program.stdin.write(b" continued\n")
                    output = bytearray()
                    while b"\nT\n" not in output:
                        self.assertTrue(ready.select(10), "the clock did not send a tick while stdin was open")
                        data = program.stdout.read(4096)
                        self.assertTrue(data, "the clock stopped before sending a tick")
                        output.extend(data)
                    self.assertTrue(output.startswith(b" continued\nT\n"))
                    program.stdin.close()
                    self.assertEqual(program.wait(timeout=10), 0)
                finally:
                    if program.poll() is None:
                        program.kill()

    def test_project_node_preloads_do_not_run_in_the_progress_clock(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            node = path / "node"
            started = path / "clock-started"
            node.write_text(
                '#!/bin/sh\n'
                ': > "$CLOCK_STARTED"\n'
                '[ -s "$1" ] && [ -z "${NODE_OPTIONS:-}" ] || exit 1\n'
                'case "$1" in *.mjs) ;; *) exit 2 ;; esac\n'
                'printf "T\\n"\n'
                'while IFS= read -r line; do printf "L%s\\n" "$line"; done\n')
            node.chmod(0o755)
            script = "\n".join(['set -u', 'P="$1"', 'W="$1"'] + _progress_function(JsAdapter()) + ["progon_progress"])
            line = "PROGON-NODE pass test/a.test.js\tx\n"
            run = subprocess.run(["sh", "-c", script + '\nprintf "%s\\n" "$NODE_OPTIONS"',
                                  "progress", work], input=line, text=True, capture_output=True,
                                 env=dict(os.environ, NODE_OPTIONS="--require ./project-preload.cjs",
                                          CLOCK_STARTED=str(started),
                                          PATH=work + os.pathsep + os.environ.get("PATH", os.defpath)),
                                 check=True, timeout=30)
            self.assertEqual(run.stdout, line + "--require ./project-preload.cjs\n")
            self.assertTrue(started.is_file())
            self.assertEqual((path / "counts.tsv").read_text(), "test/a.test.js\t1\t0\t0\t-\n")

    def test_javascript_failures_recover_after_a_failed_write(self):
        cases = (
            ("node", None, "PROGON-NODE fail test/a.test.js\tfirst", "PROGON-NODE fail test/a.test.js\tsecond",
             "PROGON-NODE pass test/a.test.js\tthird"),
            ("vitest", None, " × test/a.test.js > first 1ms", " × test/a.test.js > second 1ms",
             " ✓ test/a.test.js > third 1ms"),
            ("jest", "FAIL test/a.test.js", "  ✕ first (1 ms)", "  ✕ second (1 ms)", "  ✓ third (1 ms)"),
        )
        for runner, header, first, second, passed in cases:
            for at_eof in (False, True):
                with self.subTest(runner=runner, at_eof=at_eof):
                    directory, feed, finish = self.live(test_runner=runner)
                    failures = directory / "failures.tsv"
                    # Obstruct both direct writes and replacement of a complete snapshot.
                    failures.mkdir()
                    if header:
                        feed(header)
                    feed(first)
                    feed(second)
                    feed("output during the failure")
                    failures.rmdir()
                    if at_eof:
                        finish()
                    else:
                        feed(passed)
                        feed("output after recovery")
                    self.assertEqual(failures.read_text().splitlines(), ["test/a.test.js\tfirst", "test/a.test.js\tsecond"])

    def test_playwright_files_are_written_before_the_end_of_the_console(self):
        directory, feed, _ = self.live()
        failures = directory / "failures.tsv"
        feed("PROGON-PW fail\tid-1\ttests/a.spec.js [c]\ty")
        feed("PROGON-PW fail\tid-2\ttests/a.spec.js [c]\tz")
        feed("noise")
        with failures.open() as both:
            feed("PROGON-PW pass\tid-1\ttests/a.spec.js [c]\ty")
            feed("noise")
            with failures.open() as one:
                feed("PROGON-PW pass\tid-2\ttests/a.spec.js [c]\tz")
                feed("noise")
                self.assertEqual(one.read(), "tests/a.spec.js [c]\tz\n")
            self.assertEqual(both.read(), "tests/a.spec.js [c]\ty\ntests/a.spec.js [c]\tz\n")
        self.assertEqual((directory / "counts.tsv").read_text(), "tests/a.spec.js [c]\t2\t0\t0\t-\n")
        self.assertEqual(failures.read_text(), "")

    def test_playwright_retries_complete_failure_list_publication_after_io_failure(self):
        for failed_command, at_eof in (("mv", True), ("mv", False), ("cat", False)):
            with self.subTest(failed_command=failed_command, at_eof=at_eof):
                directory, feed, finish = self.live(failed_command)
                failures = directory / "failures.tsv"
                fault = directory / "io-failure"
                failure = "tests/a.spec.js [c]\tflaky\n"
                feed("PROGON-PW fail\tid-1\t" + failure.rstrip("\n"))
                feed("noise")
                with failures.open() as previous:
                    fault.touch()
                    feed("PROGON-PW pass\tid-1\t" + failure.rstrip("\n"))
                    feed("noise")
                    self.assertEqual(failures.read_text(), failure)
                    fault.unlink()
                    if at_eof:
                        finish()
                    else:
                        feed("PROGON-PW pass\tid-2\ttests/a.spec.js [c]\tother")
                        feed("noise")
                    self.assertEqual(failures.read_text(), "")
                    self.assertEqual(previous.read(), failure)

    def test_playwright_recovers_counts_after_an_io_failure_without_stopping_the_stream(self):
        for at_eof in (False, True):
            with self.subTest(at_eof=at_eof):
                directory, feed, finish = self.live()
                counts = directory / "counts.tsv"
                failures = directory / "failures.tsv"
                test = "id-1\ttests/a.spec.js [c]\tflaky"
                feed("PROGON-PW fail\t" + test)
                feed("counts and failures are now visible")
                self.assertEqual(counts.read_text(), "tests/a.spec.js [c]\t0\t1\t0\t-\n")

                counts.rename(directory / "saved-counts.tsv")
                counts.mkdir()  # an attempt to write to the counts path as a file fails
                feed("PROGON-PW pass\t" + test)
                feed("output during the failure")
                self.assertEqual(failures.read_text(), "")
                counts.rmdir()

                if at_eof:
                    finish()
                    expected = 1
                else:
                    feed("PROGON-PW pass\tid-2\ttests/a.spec.js [c]\tother")
                    feed("output after recovery")
                    expected = 2
                self.assertEqual(counts.read_text(), f"tests/a.spec.js [c]\t{expected}\t0\t0\t-\n")


if __name__ == "__main__":
    unittest.main()
