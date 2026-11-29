"""scripts/e2e_check.py, the acceptance set's checker: how a finished run is compared with its expectation row, and
that the set refuses to run when it is not whole. The runs themselves are the e2e kind (e2e/README.md).

The references are the rules of the expectation format (the module's docstring and e2e/README.md) and the counting
rule of client/docs/model.md; the reports are written here as the model describes them.
"""

import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHECKOUT / "scripts"))

import e2e_check as check  # noqa: E402
from progon import model  # noqa: E402

SUMMARY = "progon demo unit: %s (vm1, 3s)\n  demo: 1 passed\n"


def report(tests=(), stages=(), mutants=None, project="demo", kind="unit", vm="vm1"):
    data = model.new_report({"run_id": "demo-unit-1", "project": project, "kind": kind, "vm": vm})
    data["results"]["tests"] = list(tests)
    data["stages"] = list(stages)
    if mutants is not None:
        data["mutation"] = {"tool": "t", "mutants": list(mutants)}
    return data


def test(name, status, suite=("s",), **fields):
    return model.new_test(name, status, list(suite), **fields)


def mutant(status, line, file="calc/calc.go"):
    return {"id": "%s:%d:%s" % (file, line, status), "file": file, "mutatorName": "m", "status": status,
            "location": {"start": {"line": line}}}


def row(**fields):
    base = {"kind": "unit", "verdict": "FAILED", "exit": 1, "versions": ["go"]}
    base.update(fields)
    return base


def compare(expected, data, exit_code=1, label="FAILED", versions=("go go1.26",)):
    return check.compare(expected, data, exit_code, SUMMARY % label, list(versions))


MIXED = [test("TestOk", model.PASSED), test("TestBad", model.FAILED, filePath="pkg/a_test.go", line=12,
                                                message="a_test.go:12: got 4, want 5\nmore"),
         test("TestSkip", model.SKIPPED, message="not today")]


class CountingTest(unittest.TestCase):
    def test_only_leaves_count_and_a_parent_that_failed_alone_keeps_its_failure(self):
        parent_ok = test("TestSub", model.FAILED, extra={"hasChildren": True, "descendantFailed": True})
        leaves = [test("TestSub/a", model.PASSED, extra={"parent": "TestSub"}),
                  test("TestSub/b", model.FAILED, extra={"parent": "TestSub"})]
        alone = test("TestMain", model.FAILED, extra={"hasChildren": True, "descendantFailed": False})
        child = test("TestMain/x", model.PASSED, extra={"parent": "TestMain"})
        self.assertEqual(check.counts(report([parent_ok, *leaves, alone, child])),
                         {model.PASSED: 2, model.FAILED: 2, model.SKIPPED: 0})


class CompareTest(unittest.TestCase):
    def test_a_run_that_matches_has_no_mismatch(self):
        expected = row(passed=1, failed=1, skipped=1,
                       failure=[{"name": "TestBad", "file": "a_test.go", "line": 12, "message": "want 5"}],
                       skip=[{"name": "TestSkip", "reason": "not today"}])
        self.assertEqual(compare(expected, report(MIXED)), [])

    def test_each_field_gives_its_own_mismatch(self):
        cases = {  # field changed in the expectation: the start of the mismatch it must give
            "verdict": (row(verdict="GREEN"), "verdict:"),
            "exit": (row(exit=0), "exit:"),
            "passed": (row(passed=2), "passed:"),
            "failed": (row(failed=0), "failed:"),
            "skipped": (row(skipped=0), "skipped:"),
            "min_passed": (row(min_passed=5), "passed: expected at least"),
            "file": (row(failure=[{"name": "TestBad", "file": "b_test.go"}]), "failure TestBad: file"),
            "line": (row(failure=[{"name": "TestBad", "line": 13}]), "failure TestBad: line"),
            "message": (row(failure=[{"name": "TestBad", "message": "want 6"}]), "failure TestBad: first message"),
            "skip reason": (row(skip=[{"name": "TestSkip", "reason": "some day"}]), "skip TestSkip: reason"),
            "skip missing": (row(skip=[{"name": "TestOk"}]), "skip TestOk: not among"),
            "versions": (row(versions=["go", "gomutants"]), "versions:"),
        }
        for field, (expected, start) in cases.items():
            with self.subTest(field=field):
                problems = compare(expected, report(MIXED))
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(start), problems)

    def test_the_verdict_is_the_summarys_and_the_exit_progons(self):
        self.assertEqual(compare(row(), report(MIXED), exit_code=1, label="FAILED"), [])
        self.assertTrue(compare(row(), report(MIXED), exit_code=1, label="GREEN")[0].startswith("verdict:"))
        self.assertTrue(compare(row(), report(MIXED), exit_code=2)[0].startswith("exit:"))
        problems = check.compare(row(), report(MIXED), 1, "", ["go x"])  # no summary at all
        self.assertTrue(problems[0].startswith("verdict:"))

    def test_a_verdict_with_parentheses_of_its_own_is_read_whole(self):
        summary = "progon demo unit: NOT GREEN (no test executed) (pkg/a_test.py, vm1, 3s)\n"
        self.assertEqual(check.summary_label(summary), "NOT GREEN (no test executed)")
        self.assertEqual(check.summary_label("progon demo unit: FAILED (vm2, 70s)\n"), "FAILED")
        self.assertEqual(check.summary_label("progon demo mutation: GREEN (--since HEAD: 1 range(s) in 1 file(s), vm1, 2s)"),
                         "GREEN")
        self.assertEqual(check.summary_label("progon demo mutation: NOT GREEN (no mutant measured) (a(s), vm1, 2s)"),
                         "NOT GREEN (no mutant measured)")

    def test_the_message_is_looked_for_on_its_first_line_only(self):
        expected = row(failure=[{"name": "TestBad", "message": "more"}])  # on the second line only
        self.assertTrue(compare(expected, report(MIXED))[0].startswith("failure TestBad: first message"))

    def test_a_failure_not_listed_or_of_another_suite_is_a_mismatch(self):
        twins = [test("TestBad", model.FAILED, suite=("a",)), test("TestBad", model.FAILED, suite=("b",))]
        problems = compare(row(failure=[{"name": "TestBad", "suite": "a"}]), report(twins))
        self.assertEqual(problems, ["failures not expected: TestBad (b)"])
        problems = compare(row(failure=[{"name": "TestGone"}]), report(MIXED))
        self.assertIn("failure TestGone: not among the failed tests", problems)
        self.assertIn("failures not expected: TestBad (s)", problems)

    def test_a_name_ending_with_a_star_is_a_prefix(self):
        theory = [test("DivideTheory(4, 2, 3)", model.FAILED)]
        self.assertEqual(compare(row(failure=[{"name": "DivideTheory*"}]), report(theory)), [])
        self.assertTrue(compare(row(failure=[{"name": "DivideTheory"}]), report(theory)))

    def test_a_failed_stage_is_a_mismatch_unless_it_is_the_expected_one(self):
        green_counts = [test("TestOk", model.PASSED)]
        for stage in ("collection", "release"):
            with self.subTest(stage=stage):
                failed = report(green_counts, stages=[{"name": "test", "status": "ok"},
                                                      {"name": stage, "status": "fail", "reason": "x"}])
                problems = compare(row(verdict="GREEN", exit=0, passed=1), failed, exit_code=0, label="GREEN")
                self.assertEqual(problems, ["infrastructure: expected no failed stage, got %s" % stage])
        broken = report([], stages=[{"name": "preparation", "status": "fail", "reason": "exit 3"}])
        expected = {"kind": "broken", "verdict": "INFRASTRUCTURE FAILURE", "exit": 2, "failed_stage": "preparation"}
        self.assertEqual(compare(expected, broken, exit_code=2, label="INFRASTRUCTURE FAILURE", versions=()), [])
        hidden = report([test("x.sh", model.FAILED)], stages=[{"name": "preparation", "status": "ok"}])
        problems = compare(expected, hidden, exit_code=1, label="FAILED", versions=())
        self.assertEqual([p.split(":")[0] for p in problems], ["verdict", "exit", "stage preparation"])

    def test_no_report_is_a_mismatch(self):
        self.assertEqual(check.compare(row(), None, None, "", []),
                         ["no report: the run left no report.json (exit None)"])

    def test_versions_must_name_each_tool_with_a_version(self):
        expected = row(versions=["node", "stryker", "vitest"])
        cases = {"all": (["node v22", "stryker 9.1", "vitest vitest/3.2"], []),
                 "one missing": (["node v22", "stryker 9.1"], ["vitest"]),
                 "an empty version": (["node v22", "stryker", "vitest vitest/3.2"], ["stryker"]),
                 "none": ([], ["node", "stryker", "vitest"])}
        for case, (found, missing) in cases.items():
            with self.subTest(case):
                problems = compare(expected, report(MIXED), versions=found)
                self.assertEqual(problems, ["versions: the run printed no version of %s" % t for t in missing])

    def test_versions_are_read_from_the_marked_lines(self):
        log = "noise\ne2e-version: go go1.26\ne2e-version: go go1.26\ne2e-version:\ne2e-version: pytest 9.2\n"
        self.assertEqual(check.versions(log), ["go go1.26", "pytest 9.2"])


class MutantsTest(unittest.TestCase):
    MUTANTS = [mutant("Killed", 5), mutant("Survived", 16), mutant("Survived", 19), mutant("Timeout", 8)]

    def expected(self, **fields):
        base = row(verdict="GREEN", exit=0, statuses={"Killed": {"min": 1}, "Survived": {"min": 1},
                                                        "CompileError": {"max": 0}})
        base.update(fields)
        return base

    def problems(self, expected, mutants=None):
        return compare(expected, report(mutants=self.MUTANTS if mutants is None else mutants), exit_code=0,
                       label="GREEN")

    def test_a_run_as_designed_matches(self):
        expected = self.expected(killed_lines=["calc.go:5", "calc.go:8"], survived_lines=["calc.go:16"],
                                 survived_allowed=["calc.go:16", "calc.go:19"], absent_lines=["calc.go:27"])
        self.assertEqual(self.problems(expected), [])

    def test_each_mutant_rule_gives_its_mismatch(self):
        cases = {
            "a status below its minimum": (self.expected(statuses={"Killed": {"min": 3}}), [],
                                           "mutants Killed: expected at least 3"),
            "an error status": (self.expected(), [mutant("CompileError", 9)], "mutants CompileError: expected at most 0"),
            "a required kill missing": (self.expected(killed_lines=["calc.go:16"]), [], "killed_lines: no killed"),
            "a required survivor missing": (self.expected(survived_lines=["calc.go:5"]), [],
                                            "survived_lines: no surviving"),
            "a survivor where the tests should kill": (self.expected(survived_allowed=["calc.go:16"]), [],
                                                       "survived_allowed: undetected mutants where"),
            "a mutant outside the selection": (self.expected(absent_lines=["calc.go:8"]), [], "absent_lines: a mutant"),
        }
        for case, (expected, more, start) in cases.items():
            with self.subTest(case):
                problems = self.problems(expected, self.MUTANTS + more)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(start), problems)

    def test_an_undetected_mutant_outside_the_allowed_lines_is_a_mismatch_survived_or_not_covered(self):
        expected = self.expected(survived_allowed=["calc.go:16", "calc.go:19"])
        problems = self.problems(expected, self.MUTANTS + [mutant("NoCoverage", 22)])
        self.assertEqual(problems, ["survived_allowed: undetected mutants where the tests should kill: calc/calc.go:22"])
        expected = self.expected(survived_allowed=["calc.go:16", "calc.go:19", "calc.go:22"])
        self.assertEqual(self.problems(expected, self.MUTANTS + [mutant("NoCoverage", 22)]), [])

    def test_a_mutant_the_tool_left_out_is_not_on_an_absent_line(self):
        expected = self.expected(absent_lines=["calc.go:7"])
        self.assertEqual(self.problems(expected, self.MUTANTS + [mutant("Ignored", 7)]), [])
        self.assertTrue(self.problems(expected, self.MUTANTS + [mutant("Survived", 7)]))

    def test_a_line_of_another_file_is_not_the_line(self):
        expected = self.expected(survived_lines=["calc.go:16"])
        self.assertTrue(self.problems(expected, [mutant("Killed", 5), mutant("Survived", 16, file="other.go")]))


class ExpectationsTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.expect = self.root / "expect"
        self.profiles = self.root / "profiles"
        self.expect.mkdir()
        self.profiles.mkdir()

    def project(self, name, adapter="go", rows='[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\n'):
        (self.expect / (name + ".toml")).write_text('project = "%s"\n%s' % (name, rows))
        (self.profiles / (name + ".toml")).write_text('schema = 1\n[defaults]\nadapter = "%s"\n' % adapter)

    def load(self, names=(), adapters=("go", "shell")):
        return check.load(list(names), self.expect, self.profiles, set(adapters))

    def test_the_whole_set_or_the_named_projects(self):
        self.project("a")
        self.project("b", adapter="shell")
        self.assertEqual([r[0] for r in self.load()], ["a", "b"])
        self.assertEqual([r[0] for r in self.load(["b"])], ["b"])
        self.assertEqual(self.load(["b"])[0][4], self.profiles / "b.toml")

    def test_a_set_that_is_not_whole_does_not_run(self):
        cases = {
            "an unknown name": (lambda: None, ["zzz"], "no project named: zzz"),
            "an expectation without a profile": (lambda: (self.profiles / "b.toml").unlink(), [], "one is missing"),
            "a profile without an expectation": (lambda: (self.expect / "b.toml").unlink(), [], "one is missing"),
            "an adapter without a project": (lambda: self.project("b", adapter="go"), [], "adapter(s) without a"),
        }
        for case, (change, names, start) in cases.items():
            with self.subTest(case):
                for directory in (self.expect, self.profiles):
                    for path in directory.iterdir():
                        path.unlink()
                self.project("a")
                self.project("b", adapter="shell")
                change()
                with self.assertRaises(check.SetError) as raised:
                    self.load(names)
                self.assertIn(start, str(raised.exception))

    def test_an_expectation_not_understood_does_not_run(self):
        cases = {
            "an unknown key": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\npased = 1\n',
            "no versions": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\n',
            "no exit": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nversions = ["go"]\n',
            "an unknown status": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\n'
                                 '[row.statuses]\nKiled = { min = 1 }\n',
            "no rows": '',
            "a known without its mismatches": '[[row]]\nkind = "unit"\nverdict = "GREEN"\nexit = 0\nversions = ["go"]\n'
                                             'known = { reason = "x" }\n',
        }
        for case, rows in cases.items():
            with self.subTest(case):
                self.project("a", rows=rows)
                self.project("b", adapter="shell")
                with self.assertRaises(check.SetError):
                    self.load()

    def test_the_project_is_the_file_it_is_in(self):
        self.project("a")
        self.project("b", adapter="shell")
        (self.expect / "b.toml").write_text((self.expect / "b.toml").read_text().replace('"b"', '"c"'))
        with self.assertRaises(check.SetError):
            self.load()


class RunSetTest(unittest.TestCase):
    """The whole flow with progon replaced at the edge (the `run` that starts, waits): what is started, and the exit."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.runs = self.root / "runs"
        self.runs.mkdir()
        self.config = types.SimpleNamespace(root="/srv/staging", runs_dir=self.runs, hosts=["u@h1", "u@h2"])
        self.calls = []

    def finished(self, run_id, data, label, code, versions=("go go1.26",)):
        run_dir = self.runs / run_id
        (run_dir / "results" / "progon").mkdir(parents=True)
        model.write_report(run_dir / "report.json", data)
        (run_dir / "summary.txt").write_text(SUMMARY % label)
        (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": code}))
        (run_dir / "results" / "progon" / "preparation.log").write_text(
            "".join("e2e-version: %s\n" % v for v in versions))

    def run_fake(self, outputs):
        def run(argv, **kwargs):
            self.calls.append(argv)
            if "wait" in argv:
                return types.SimpleNamespace(returncode=1, stdout="", stderr="")
            return types.SimpleNamespace(returncode=0, stdout=outputs.pop(0), stderr="")
        return run

    def run_set(self, rows, outputs, whole=True):
        lines = []
        code = check.run_set(rows, self.config, {}, self.run_fake(outputs), lines.append, whole, self.root)
        return code, lines

    def rows(self, *expectations):
        return [("demo", expected, None, None, self.root / "demo.toml") for expected in expectations]

    def test_rows_that_match_as_designed_give_0_even_when_they_are_red(self):
        self.finished("r1", report(MIXED, vm="vm1"), "FAILED", 1)
        self.finished("r2", report([test("TestOk", model.PASSED)], vm="vm2"), "GREEN", 0)
        code, lines = self.run_set(self.rows(row(failed=1), row(verdict="GREEN", exit=0, passed=1)),
                                   ["started r1 in the background\n", "started r2 in the background\n"])
        self.assertEqual(code, 0, lines)
        starts = [c for c in self.calls if "wait" not in c]
        self.assertTrue(all(c[c.index("--profile") + 1] == str(self.root / "demo.toml") for c in starts))
        self.assertEqual(sum(1 for c in self.calls if "wait" in c), 1)  # one wait for all
        self.assertEqual([c for c in self.calls if "wait" in c][0][-2:], ["r1", "r2"])

    def test_one_mismatch_among_several_rows_gives_1(self):
        self.finished("r1", report(MIXED, vm="vm1"), "FAILED", 1)
        self.finished("r2", report(MIXED, vm="vm2"), "FAILED", 1)
        code, lines = self.run_set(self.rows(row(failed=1), row(failed=2)),
                                   ["started r1 in the background\n", "started r2 in the background\n"])
        self.assertEqual(code, 1)
        self.assertEqual(sum(1 for line in lines if line.startswith("FAIL")), 1)

    def test_a_run_of_another_project_or_kind_is_a_mismatch(self):
        self.finished("r1", report(MIXED, kind="integ", vm="vm1"), "FAILED", 1)
        self.finished("r2", report(MIXED, vm="vm2"), "FAILED", 1)
        code, lines = self.run_set(self.rows(row(), row()),
                                   ["started r1 in the background\n", "started r2 in the background\n"])
        self.assertEqual(code, 1)
        self.assertTrue(any("run: expected demo unit, got demo integ" in line for line in lines))

    def test_the_whole_set_must_have_run_on_every_vm(self):
        self.finished("r1", report(MIXED, vm="vm1"), "FAILED", 1)
        code, lines = self.run_set(self.rows(row()), ["started r1 in the background\n"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL vm2 (u@h2): ran no row of the set", lines)
        self.calls.clear()
        code, _ = self.run_set(self.rows(row()), ["started r1 in the background\n"], whole=False)
        self.assertEqual(code, 0)

    def test_a_known_mismatch_is_shown_apart_and_fails_nothing_another_does(self):
        known = {"reason": "a filed defect", "mismatch": ["failure TestBad: line"]}
        self.finished("r1", report(MIXED, vm="vm1"), "FAILED", 1)
        self.finished("r2", report(MIXED, vm="vm2"), "FAILED", 1)
        explained = row(failure=[{"name": "TestBad", "line": 99}], known=known)
        code, lines = self.run_set(self.rows(explained, row()),
                                   ["started r1 in the background\n", "started r2 in the background\n"])
        self.assertEqual(code, 0, lines)
        self.assertTrue(lines[1].startswith("KNOWN demo"), lines)
        self.calls.clear()
        another = row(failure=[{"name": "TestBad", "line": 99}], failed=2, known=known)  # failed: not explained
        code, lines = self.run_set(self.rows(another, row()),
                                   ["started r1 in the background\n", "started r2 in the background\n"])
        self.assertEqual(code, 1)
        self.assertTrue(lines[1].startswith("FAIL demo"), lines)

    def test_each_vm_runs_the_whole_set_on_each_vm_alone(self):
        self.finished("r1", report(MIXED, vm="vm1"), "FAILED", 1)
        self.finished("r2", report(MIXED, vm="vm1"), "FAILED", 1)
        environments = []

        def run(argv, **kwargs):
            if "wait" not in argv:
                environments.append(kwargs["env"].get("PROGON_VM_HOSTS"))
            return self.run_fake(outputs)(argv, **kwargs)

        outputs = ["started r1 in the background\n", "started r2 in the background\n"]
        lines = []
        code = check.each_vm(self.rows(row()), self.config, {}, run, lines.append, self.root)
        self.assertEqual((code, environments), (0, ["u@h1", "u@h2"]))
        self.assertFalse(any("ran no row" in line for line in lines))

    def test_a_row_progon_does_not_start_stops_the_set(self):
        with self.assertRaises(check.SetError):
            self.run_set(self.rows(row()), ["progon: profile ... not found\n"])
        self.assertFalse(any("wait" in c for c in self.calls))


if __name__ == "__main__":
    unittest.main()
