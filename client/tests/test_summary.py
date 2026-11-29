"""Verdict, exit codes and the summary contract."""

import unittest

from progon import model, summary
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT
from progon.summary import error_lines, infra_lines, skipped_lines, summary_lines, survivor_lines, timeout_lines, verdict


def report(tests=(), stages=(), mutation=None, baseline=None):
    data = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit", "selection": "./...",
                             "vm": "vm1", "seconds": 12})
    data["results"]["tests"] = list(tests)
    data["stages"] = list(stages)
    data["mutation"] = mutation
    data["baseline"] = baseline
    return data


def passing(n, suite="pkg/a"):
    return [model.new_test("Test%d" % i, model.PASSED, [suite]) for i in range(n)]


class VerdictTest(unittest.TestCase):
    def test_green(self):
        self.assertEqual(verdict(report(passing(3)))[0], EXIT_GREEN)

    def test_no_test_executed_is_not_green(self):
        skipped = [model.new_test("TestX", model.SKIPPED, ["p"])]
        self.assertEqual(verdict(report(skipped)), (EXIT_TESTS_FAILED, "NOT GREEN (no test executed)"))
        self.assertEqual(verdict(report())[0], EXIT_TESTS_FAILED)

    def test_failure(self):
        tests = passing(2) + [model.new_test("TestBad", model.FAILED, ["pkg/a"], message="x")]
        self.assertEqual(verdict(report(tests))[0], EXIT_TESTS_FAILED)

    def test_test_timeout_wins_over_failure(self):
        tests = [model.new_test("TestBad", model.FAILED, ["p"]),
                 model.new_test("TestHang", model.FAILED, ["p"], rawStatus="timeout")]
        self.assertEqual(verdict(report(tests))[0], EXIT_TIMEOUT)

    def test_infrastructure_wins(self):
        tests = [model.new_test("TestHang", model.FAILED, ["p"], rawStatus="timeout")]
        stages = [model.new_stage("fixture", "fail", "pg not ready")]
        self.assertEqual(verdict(report(tests, stages))[0], EXIT_INFRASTRUCTURE)

    def test_run_timeout_stage(self):
        stage = model.new_stage("test", "fail", "run exceeded timeout")
        stage["timeout"] = True
        self.assertEqual(verdict(report(passing(1), [stage]))[0], EXIT_TIMEOUT)

    def test_baseline_not_confirmed(self):
        baseline = {"holds": False, "line": "baseline: DOES NOT HOLD"}
        self.assertEqual(verdict(report(passing(1), baseline=baseline))[0], EXIT_TESTS_FAILED)


class KeptStateWarningTest(unittest.TestCase):
    def test_kept_state_not_saved_is_a_warning_with_why(self):
        data = report(passing(1))
        data["meta"]["state"] = {"refused": ["mutants.out/: /x/mutants.out/link is not a regular file or directory",
                                             "cache.json: not kept, the run timed out"]}
        warning = [l for l in summary_lines(data)[0] if l.startswith("WARNING: kept state")]
        self.assertEqual(warning, ["WARNING: kept state not saved: mutants.out/: /x/mutants.out/link is not a regular "
                                   "file or directory (and 1 more); the previous state stays"])
        self.assertEqual(verdict(data)[0], EXIT_GREEN)  # a warning, not a verdict
        data["meta"]["state"] = {"saved": ["cache.json"]}
        self.assertFalse([l for l in summary_lines(data)[0] if l.startswith("WARNING: kept state")])


class MutationVerdictTest(unittest.TestCase):
    def test_run_without_a_measured_mutant_is_not_green(self):
        mutants = [model.new_mutant(str(i), "a.py", "mutmut", "Pending", 0) for i in range(3)]
        data = report(mutation={"mutants": mutants})
        self.assertEqual(verdict(data), (EXIT_TESTS_FAILED, "NOT GREEN (no mutant measured)"))
        lines, _ = summary_lines(data)
        self.assertIn("mutation: score n/a, 0 killed, 0 survived, 0 timeout, 0 no coverage, 3 not measured", lines)

    def test_survivors_alone_do_not_fail_the_run(self):
        mutants = [model.new_mutant("1", "a.go", "X", "Survived", 3)]
        self.assertEqual(verdict(report(mutation={"mutants": mutants}))[0], EXIT_GREEN)


class SurvivorViewTest(unittest.TestCase):
    def mutants(self, shift=0):
        return [model.new_mutant("1", "a.go", "Boundary", "Survived", 7 + shift, replacement="<=", source_line="if v < lo {"),
                model.new_mutant("2", "a.go", "Negation", "Killed", 7 + shift),
                model.new_mutant("3", "pkg/b.go", "Remove", "Survived", 3, replacement="{}", source_line="return x")]

    def test_grouped_by_file_with_the_source_line(self):
        lines = survivor_lines(report(mutation={"mutants": self.mutants()}))
        self.assertEqual(lines, ["a.go: 1 survived", '  7 Boundary: if v < lo { -> "<="',
                                 "pkg/b.go: 1 survived", '  3 Remove: return x -> "{}"'])

    def test_file_filter(self):
        lines = survivor_lines(report(mutation={"mutants": self.mutants()}), file_filter="pkg/")
        self.assertEqual(lines[0], "pkg/b.go: 1 survived")
        self.assertEqual(len(lines), 2)

    def test_new_survivors_ignore_moved_lines(self):
        previous = report(mutation={"mutants": self.mutants()[:2]})
        current = report(mutation={"mutants": self.mutants(shift=4)})
        lines = survivor_lines(current, previous=previous, previous_id="demo-1")
        self.assertEqual(lines, ["1 new survivor(s) compared with demo-1 (2 in total)",
                                 "pkg/b.go: 1 survived", '  3 Remove: return x -> "{}"'])


class SummaryTest(unittest.TestCase):
    def test_green_summary_is_short_even_with_many_suites(self):
        tests = []
        for index in range(40):
            tests += passing(5, suite="pkg/s%d" % index)
        lines, code = summary_lines(report(tests))
        self.assertEqual(code, EXIT_GREEN)
        self.assertLessEqual(len(lines), 10)
        self.assertIn("total: 200 passed, 0 failed in 40 suite(s)", lines)

    def test_failed_summary_names_every_failure_without_raw_output(self):
        tests = passing(2) + [
            model.new_test("TestA", model.FAILED, ["pkg/a"], message="a_test.go:3: want 1\nsecond line",
                           extra={"output": "RAW OUTPUT LINE"}),
            model.new_test("TestB", model.FAILED, ["pkg/b"], message="b_test.go:9: boom"),
        ]
        lines, code = summary_lines(report(tests))
        text = "\n".join(lines)
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn("FAIL pkg/a TestA: a_test.go:3: want 1", lines)
        self.assertIn("FAIL pkg/b TestB: b_test.go:9: boom", lines)
        self.assertNotIn("RAW OUTPUT LINE", text)
        self.assertNotIn("second line", text)

    def test_build_failure_shows_the_compiler_output_once_per_distinct_output(self):
        output = "dep/d.go:3:27: cannot use x\ndep/d.go:4:1: missing return"
        tests = [model.new_test("(build)", model.FAILED, ["m/dep"], message=output, rawStatus="build-failed"),
                 model.new_test("(build)", model.FAILED, ["m/user"], message=output, rawStatus="build-failed")]
        lines, _ = summary_lines(report(tests))
        start = lines.index("FAIL m/dep (build) [build-failed]: dep/d.go:3:27: cannot use x")
        self.assertEqual(lines[start + 1:start + 4], [
            "  | dep/d.go:4:1: missing return",
            "FAIL m/user (build) [build-failed]: dep/d.go:3:27: cannot use x",
            "  | (the same build output as above)"])

    def test_skipped_warning(self):
        tests = passing(1) + [model.new_test("TestS", model.SKIPPED, ["pkg/a"])]
        lines, _ = summary_lines(report(tests))
        self.assertIn("WARNING: 1 test(s) skipped; details: progon show demo-unit-1 --skipped", lines)

    def test_green_summary_with_skips_in_many_suites_stays_short_and_names_the_top_skippers(self):
        tests = []
        for index in range(40):
            tests += passing(2, suite="pkg/s%d" % index)
            tests += [model.new_test("TestSkip%d" % i, model.SKIPPED, ["pkg/s%d" % index]) for i in range(index % 4)]
        lines, code = summary_lines(report(tests))
        self.assertEqual(code, EXIT_GREEN)
        self.assertLessEqual(len(lines), 10)
        warning = [l for l in lines if l.startswith("WARNING")][0]
        self.assertTrue(warning.startswith("WARNING: 60 test(s) skipped (most in pkg/s"), warning)

    def test_many_suites_show_only_the_failing_ones(self):
        tests = []
        for index in range(10):
            tests += passing(2, suite="pkg/s%d" % index)
        tests.append(model.new_test("TestBad", model.FAILED, ["pkg/s7"], message="x_test.go:1: bad"))
        lines, _ = summary_lines(report(tests))
        self.assertEqual([l for l in lines if l.startswith("  ")], ["  pkg/s7: 2 passed, 1 failed"])

    def test_infrastructure_line_names_stage_and_log(self):
        stages = [model.new_stage("fixture", "fail", "exit 1: pg not ready", "/runs/x/fixture.log")]
        lines, code = summary_lines(report(stages=stages))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("infrastructure failure: stage=fixture reason=exit 1: pg not ready log=/runs/x/fixture.log", lines)

    def test_infrastructure_failure_is_self_contained(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg is not running: exited, exit code 3",
                                "/runs/x/fixture.log")
        stage["tail"] = ["early line", "last lines of the pg log:", "FATAL: simulated startup failure",
                         "a", "b", "c", "fixture pg is not running: exited, exit code 3"]
        data = report(stages=[stage])
        data["meta"]["grant_id"] = "g-1"
        data["meta"]["broker"] = {"refused": 3, "by": [["docker_api_error", 409, 2], ["broker_error", 503, 1]],
                                  "dropped": False, "containers": []}
        lines, _ = summary_lines(data)
        start = lines.index("infrastructure failure: stage=fixture reason=exit 1: fixture pg is not running: exited, "
                            "exit code 3 log=/runs/x/fixture.log")
        self.assertEqual(lines[start + 1:], [
            "  | last lines of the pg log:", "  | FATAL: simulated startup failure", "  | a", "  | b", "  | c",
            "broker refused 3 request(s): docker_api_error 409 \u00d72, broker_error 503 \u00d71",
            "where: vm1, grant g-1",
            "details: progon show demo-unit-1 --infra",
        ])

    def test_repeated_log_lines_are_shown_once_with_a_count(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg not ready after 75 s", "/runs/x/fixture.log")
        stage["tail"] = ["container-id"] + ["waiting for the schema marker"] * 12 + ["fixture pg not ready after 75 s"]
        lines, _ = summary_lines(report(stages=[stage]))
        self.assertEqual([l for l in lines if l.startswith("  |")],
                         ["  | container-id", "  | waiting for the schema marker  \u00d712"])

    def test_failed_tests_and_infrastructure_point_to_both_views(self):
        tests = [model.new_test("TestA", model.FAILED, ["p"], message="boom")]
        lines, _ = summary_lines(report(tests, stages=[model.new_stage("collection", "fail", "x")]))
        self.assertEqual(lines[-1], "details: progon show demo-unit-1 --failed, progon show demo-unit-1 --infra")

    def test_cancelled_run_has_its_own_verdict(self):
        stage = model.new_stage("test", "fail", "cancelled after the tests had completed (stage test, 80s)")
        stage["cancelled"] = True
        lines, code = summary_lines(report(passing(3), stages=[stage]))
        self.assertEqual((code, lines[0].split(": ", 1)[1].split(" (")[0]), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertIn("cancelled: stage=test reason=cancelled after the tests had completed (stage test, 80s)", lines)

    def test_tail_keeps_the_error_line_before_the_most_recent_lines(self):
        stage = model.new_stage("fixture", "fail", "exit 1: fixture pg is not running: exited, exit code 1",
                                "/runs/x/fixture.log")
        stage["tail"] = ["last lines of the pg log:",
                         "Error: Database is uninitialized and superuser password is not specified.",
                         "       You must specify POSTGRES_PASSWORD to a non-empty value for the",
                         "       superuser. For example, \"-e POSTGRES_PASSWORD=password\" on \"docker run\".",
                         "       You may also use \"POSTGRES_HOST_AUTH_METHOD=trust\" to allow all",
                         "       connections without a password. This is *not* recommended.",
                         "       See PostgreSQL documentation about \"trust\":",
                         "       https://www.postgresql.org/docs/current/auth-trust.html",
                         "fixture pg is not running: exited, exit code 1"]
        lines, _ = summary_lines(report(stages=[stage]))
        tail = [l for l in lines if l.startswith("  | ")]
        self.assertEqual(tail[0], "  | Error: Database is uninitialized and superuser password is not specified.")
        self.assertEqual(len(tail), 5)
        self.assertEqual(tail[-1], "  |        https://www.postgresql.org/docs/current/auth-trust.html")

    def test_initial_test_run_failure_of_a_mutation_tool_is_a_test_failure(self):
        test = model.new_test("zone self-check", model.FAILED, ["initial test run"],
                              message="expected +0 to be 600 // Object.is equality", rawStatus="initial-run")
        lines, code = summary_lines(report([test]))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn("FAIL initial test run zone self-check [initial-run]: expected +0 to be 600 // Object.is "
                      "equality", lines)
        self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)

    def test_many_timeouts_warn_that_the_score_may_be_inflated(self):
        mutants = [model.new_mutant(str(n), "w.ts", "ConditionalBoundary", "Timeout", n) for n in range(24)]
        mutants += [model.new_mutant(str(100 + n), "w.ts", "BlockRemoval", "Killed", n) for n in range(6)]
        mutants += [model.new_mutant(str(200 + n), "w.ts", "BlockRemoval", "Survived", n) for n in range(5)]
        lines, _ = summary_lines(report(mutation={"mutants": mutants}))
        self.assertIn("WARNING: 24 of 35 mutants timed out; the score counts them as detected and may be inflated: "
                      "check the workers per CPU and the tool's timeout; list: progon show demo-unit-1 --timeouts", lines)
        few = mutants[22:]  # 2 of 13 time out: below the 20 % share
        self.assertFalse([l for l in summary_lines(report(mutation={"mutants": few}))[0] if "timed out" in l])
        self.assertEqual(timeout_lines(mutants[:2] + mutants[-1:]),
                         ["w.ts: 2 timed out", "  0 ConditionalBoundary", "  1 ConditionalBoundary"])

    def test_the_tool_adapters_notes_follow_the_mutation_line(self):
        mutants = [model.new_mutant("1", "Calc/Numbers.cs", "Equality", "Ignored", 7,
                                    status_reason="Removed by mutate filter")]
        note = "stryker-net: the --mutate patterns matched no source file"
        lines, code = summary_lines(report(mutation={"mutants": mutants, "notes": [note]}))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertEqual(lines[lines.index(note) - 1][:len("no mutant measured")], "no mutant measured")

    def test_initial_failure_with_no_mutant_measured_says_not_run(self):
        test = model.new_test("test_zone", model.FAILED, ["tests/test_core.py"], message="assert 0 == 600",
                              rawStatus="initial-run")
        mutants = [model.new_mutant("m1", "calc/core.py", "mutmut", "Pending", 3)]
        lines, _ = summary_lines(report([test], mutation={"mutants": mutants}))
        self.assertIn("mutation: not run, tests failed in the tool's initial test run", lines)
        self.assertFalse([l for l in lines if l.startswith("mutation: score")])

    def test_infra_view(self):
        stage = model.new_stage("fixture", "fail", "exit 1: not ready", "/runs/x/fixture.log")
        stage["tail"] = ["l%d" % n for n in range(60)]
        data = report(stages=[stage])
        data["meta"].update(grant_id="g-1", cleanup="released",
                            broker={"refused": 0, "by": [], "dropped": False,
                                    "containers": [{"name": "run", "image": "golang:1", "state": "exited",
                                                    "exit_code": 3, "oom_killed": False, "removed": True}]})
        lines = infra_lines(data)
        self.assertEqual(lines[:3], ["run demo-unit-1: vm1, grant g-1, cleanup released",
                                     "infrastructure failure: stage=fixture reason=exit 1: not ready",
                                     "log /runs/x/fixture.log, its last 60 line(s):"])
        self.assertEqual(lines[3], "  l10")
        self.assertEqual(lines[-3:], ["broker refused no request", "containers of the grant, last recorded state: 1",
                                      "  run (golang:1): exited 3, removed"])
        self.assertEqual(infra_lines(report(passing(1)))[1:],
                         ["no failed stage", "no grant diagnostics (the server keeps them only for a run that got a "
                                             "grant)"])

    def test_infra_view_names_the_latest_refusal_of_each_code(self):
        data = report(passing(1))
        message = "POST /build: Image build failed: The command '/bin/sh -c exit 3' returned a non-zero code: 3"
        data["meta"].update(grant_id="g-1", broker={
            "refused": 2, "by": [["image_build_failed", 503, 2]], "dropped": False, "containers": [],
            "latest": [{"code": "image_build_failed", "http_status": 503, "message": message, "at": None}]})
        self.assertEqual(infra_lines(data)[-2:], ["broker refused 2 request(s): image_build_failed 503 \u00d72",
                                                  "  image_build_failed 503, latest: " + message])

    def test_mutation_score_and_survivors(self):
        mutants = [model.new_mutant("1", "a.go", "ConditionalBoundary", "Killed", 3),
                   model.new_mutant("2", "a.go", "ConditionalBoundary", "Survived", 7, replacement="<"),
                   model.new_mutant("3", "b.go", "BlockRemoval", "NoCoverage", 2),
                   model.new_mutant("4", "b.go", "Negation", "Timeout", 5)]
        data = report(mutation={"mutants": mutants})
        lines, code = summary_lines(data)
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("mutation: score 50.0%, 1 killed, 1 survived, 1 timeout, 1 no coverage", lines)
        self.assertEqual(survivor_lines(data), ["a.go: 1 survived", '  7 ConditionalBoundary -> "<"',
                                                "b.go: 0 survived, 1 no coverage", "  2 BlockRemoval (no coverage)"])




class SinceCoverageTest(unittest.TestCase):
    def mutants(self, *files):
        return [model.new_mutant(str(i), f, "x", "Killed", 1) for i, f in enumerate(files)]

    def test_changed_files_without_a_mutant_are_named(self):
        text = summary.since_uncovered(["a.go", "b/c.go", "d.go"], self.mutants("a.go", "b/c.go"))
        self.assertIn("no mutant in 1 of 3 changed source file(s): d.go", text)
        self.assertTrue(text.startswith("WARNING: --since"))

    def test_nothing_is_said_when_every_changed_file_has_mutants_or_the_run_is_not_a_since_run(self):
        self.assertIsNone(summary.since_uncovered(["a.go"], self.mutants("sub/a.go")))  # module-relative paths match
        self.assertIsNone(summary.since_uncovered(None, self.mutants("a.go")))

    def test_a_long_list_is_cut(self):
        names = ["f%d.go" % i for i in range(12)]
        self.assertIn("(+4 more)", summary.since_uncovered(names, []))


class ErrorLinesTest(unittest.TestCase):
    def test_lists_the_tools_error_of_each_unmeasured_mutant(self):
        reason = "\n".join(["Error: Cannot convert object to primitive value"] + ["  at frame %d" % n for n in range(20)])
        mutants = [model.new_mutant("184", "a/B.tsx", "StringLiteral", "RuntimeError", 162, status_reason=reason),
                   model.new_mutant("185", "a/B.tsx", "BlockStatement", "CompileError", 170),
                   model.new_mutant("1", "a/B.tsx", "StringLiteral", "Killed", 5)]
        lines = error_lines(mutants)
        self.assertEqual(lines[0], "a/B.tsx: 2 with an error")
        self.assertIn("      Error: Cannot convert object to primitive value", lines)
        self.assertIn("      (the tool gave no reason)", lines)
        self.assertTrue(any("more line(s)" in l for l in lines))
        self.assertEqual(error_lines(mutants, "zzz"), ["no mutant ended with an error in files matching 'zzz'"])
        out, _ = summary_lines(report(mutation={"mutants": mutants}))
        self.assertTrue(any("2 not measured (the tool's errors: progon show demo-unit-1 --errors)" in l or
                            "2 not measured (the tool's errors: progon show <run> --errors)" in l for l in out))


def skipped(name, suite, message=None):
    return model.new_test(name, model.SKIPPED, [suite], message=message)


class SkippedLinesTest(unittest.TestCase):
    def test_one_line_per_test_grouped_by_suite_with_the_first_line_of_the_reason(self):
        tests = passing(1) + [
            skipped("TestMeasure", "cmd/api", "measure_test.go:84: set MEASURE=1 to run\nsecond line"),
            skipped("TestB", "pkg/b"),
            skipped("TestOther", "cmd/api", "x_test.go:3: later"),
        ]
        self.assertEqual(skipped_lines(report(tests)), [
            "3 skipped test(s) in 2 suite(s)",
            "cmd/api TestMeasure  measure_test.go:84: set MEASURE=1 to run",
            "cmd/api TestOther  x_test.go:3: later",
            "pkg/b TestB  no reason recorded",
        ])

    def test_container_of_skipped_subtests_is_not_listed(self):
        parent = model.new_test("TestParent", model.SKIPPED, ["p"], extra={"hasChildren": True})
        self.assertEqual(skipped_lines(report([parent, skipped("TestParent/a", "p", "s_test.go:6: no a")])),
                         ["1 skipped test(s) in 1 suite(s)", "p TestParent/a  s_test.go:6: no a"])

    def test_many_skips_are_grouped_by_reason_without_the_callers_line(self):
        tests = []
        for index in range(40):
            # A skipping helper with t.Helper reports a different caller line for each test.
            tests.append(skipped("TestDb%d" % index, "pkg/db" if index < 30 else "pkg/store",
                                 "db_test.go:%d: DATABASE_URL is not set" % (10 + index)))
        tests += [skipped("TestSlow%d" % i, "pkg/slow", "slow_test.go:5: slow") for i in range(3)]
        tests.append(skipped("TestJs", "src/a.test.js"))
        self.assertEqual(skipped_lines(report(tests)), [
            "44 skipped test(s) in 4 suite(s), 3 distinct reason(s); the tests of one suite: "
            "progon show demo-unit-1 --skipped <suite>",
            "DATABASE_URL is not set  \u00d740 (pkg/db 30, pkg/store 10)",
            "slow_test.go:5: slow  \u00d73 (pkg/slow 3)",
            "no reason recorded  \u00d71 (src/a.test.js 1)",
        ])

    def test_grouped_lines_are_bounded(self):
        tests = [skipped("T%d" % i, "s%d" % (i % 7), "reason %d" % (i // 2)) for i in range(200)]
        lines = skipped_lines(report(tests))
        self.assertEqual(len(lines), 32)
        self.assertEqual(lines[1], "reason 0  \u00d72 (s0 1, s1 1)")
        self.assertEqual(lines[-1], "... 70 more reason(s) of 140 test(s)")
        many = [skipped("T%d" % i, "s%02d" % i, "same") for i in range(40)]
        self.assertEqual(skipped_lines(report(many))[1],
                         "same  \u00d740 (s00 1, s01 1, s02 1, s03 1, s04 1, 35 more suite(s))")

    def test_suite_filter_lists_the_tests(self):
        tests = [skipped("TestDb%d" % i, "pkg/db", "db_test.go:%d: no db" % i) for i in range(40)]
        tests.append(skipped("TestX", "pkg/x", "x_test.go:1: no x"))
        lines = skipped_lines(report(tests), "db")
        self.assertEqual(lines[0], "40 skipped test(s) in 1 suite(s)")
        self.assertEqual(lines[1], "pkg/db TestDb0  db_test.go:0: no db")
        self.assertEqual(len(lines), 41)
        self.assertEqual(skipped_lines(report(tests), "nothing"), ["no skipped tests in suites matching 'nothing'"])
        self.assertEqual(skipped_lines(report(passing(2))), ["no skipped tests"])


if __name__ == "__main__":
    unittest.main()
