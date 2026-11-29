"""The PHP adapter (PHPUnit, Pest) over real runs of tests/samples/php-phpunit, php-pest, php-broken and php-fatal.

The fixtures (tests/fixtures/php/<case>/) are the report directories of runs through progon (`results/php/` of kept
runs): PHP 8.6.0, Composer 2.11.3, PHPUnit 13.4.8, Pest 5.3.7, the image php:latest with ext-mbstring. Some come from
copies of the samples made for the run: in `php app/` (workdir with a space), with an attribute phpunit.xml does not
allow (a PHPUnit warning of the run), Pest's tests/Pest.php that does not parse, a bootstrap that stops PHP. The
expected results below are the samples' design, read off their sources; the failOn policy is PHPUnit 13.4.8's
(TextUI/Configuration/Merger.php, TextUI/ShellExitCodeCalculator.php).
"""

import collections
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import live
from progon.adapters.php import PhpAdapter, failing_policy, parse_events, pest_evaluable
from progon.errors import UsageError
from progon.script import Paths, test_context

FIXTURES = Path(__file__).parent / "fixtures" / "php"
SAMPLES = Path(__file__).parent / "samples"
CALC = "Sample.Tests.Unit.CalcTest"
U = "tests/Unit/CalcTest.php"
SRC = "src/Calc.php"
ASSERT_4_5 = "Failed asserting that 4 is identical to 5."

# (suite, name, status, rawStatus, file, line, message) of a whole PHPUnit run of the sample: its design. A passed
# test's line is its method's (PHPUnit's report gives it); a failure's the assertion's, or the test's line that called
# into src/ (an exception there), or the trait's assertion, or setUp()'s call, or setUpBeforeClass()'s.
PHPUNIT_FULL = [
    (CALC, "testAdds", "passed", "passed", U, 14, None),
    (CALC, "testAddsWrong", "failed", "failure", U, 21, ASSERT_4_5),
    (CALC, "testHalfOfANegativeThrows", "failed", "error", U, 26, "InvalidArgumentException: negative: -2"),
    (CALC, "testSkipped", "skipped", "skipped", U, 29, "not today"),
    (CALC, "testIncomplete", "other", "incomplete", U, 34, "half written"),
    (CALC, "testWithoutAssertion", "passed", "passed", U, 39, None),
    (CALC, "testDeprecated", "passed", "passed", U, 44, None),
    (CALC, 'testHalves with data set "four"', "passed", "passed", U, 50, None),
    (CALC, 'testHalves with data set "five"', "failed", "failure", U, 52, "Failed asserting that 2 is identical to 3."),
    (CALC, 'testHalves with data set "six"', "passed", "passed", U, 50, None),
    (CALC, "testSlowGroup", "passed", "passed", U, 61, None),
    (CALC, "testDoubles with data set #0", "passed", "passed", U, 67, None),
    (CALC, "testDoubles with data set #1", "failed", "failure", U, 72, ASSERT_4_5),
    (CALC, "testDoubles with data set #2", "skipped", "skipped", U, 67, "three is skipped"),
    (CALC, "testWarns", "passed", "passed", U, 80, None),
    (CALC, "testNotices", "passed", "passed", U, 85, None),
    ("Sample.Tests.Unit.SetUpTest", "testNeverRuns", "failed", "error", "tests/Unit/SetUpTest.php", 14,
     "InvalidArgumentException: negative: -1"),
    ("Sample.Tests.Unit.TraitTest", "testHalfInATrait", "failed", "failure", "tests/Support/AssertsHalves.php", 14,
     ASSERT_4_5),
    # setUpBeforeClass() throws: the class's test never runs; the report has no case for it, the hook fails
    ("Sample.Tests.Unit.HooksTest", "(setUpBeforeClass)", "failed", "error", "tests/Unit/HooksTest.php", 15,
     "InvalidArgumentException: negative: -3"),
    # setUpBeforeClass() skips the class: its reason
    ("Sample.Tests.Unit.SkippedClassTest", "(skipped class)", "skipped", None, None, None, "class not ready"),
    ("Sample.Tests.Other.WordsTest", "testShort", "passed", "passed", "tests/Other/WordsTest.php", 11, None),
    ("Sample.Tests.Other.WordsTest", "testLong", "passed", "passed", "tests/Other/WordsTest.php", 16, None),
]
# The issues the full run records, each on its own test, with where it was triggered and how.
PHPUNIT_ISSUES = {
    "testWithoutAssertion": [{"kind": "risky", "message": "This test did not perform any assertions"}],
    "testDeprecated": [{"kind": "deprecation", "message": "old() is deprecated", "file": SRC, "line": 24,
                        "trigger": "self"}],
    "testWarns": [{"kind": "warning", "message": "loud() is noisy", "file": SRC, "line": 30}],
    "testNotices": [{"kind": "notice", "message": "chatty() talks", "file": SRC, "line": 36}],
}
PCALC = "Tests.Unit.CalcTest"
PWORDS = "Tests.Unit.WordsTest"
P = "tests/Unit/CalcTest.php"
W = "tests/Unit/WordsTest.php"
# A whole Pest run: Pest's report has no line for a test; a failure's place is its `at` line in the tests' tree.
PEST_FULL = [
    (PCALC, "adds", "passed", "passed", P, None, None),
    (PCALC, "it adds wrong", "failed", "failure", P, 10, ASSERT_4_5),
    (PCALC, "it throws on a negative half", "failed", "error", P, 14, "InvalidArgumentException: negative: -2"),
    (PCALC, "skipped", "skipped", "skipped", P, None, "not today"),
    (PCALC, "todo", "skipped", "todo", P, None, "todo"),
    (PCALC, 'it halves with data set "dataset "four""', "passed", "passed", P, None, None),
    (PCALC, 'it halves with data set "dataset "five""', "failed", "failure", P, 24,
     "Failed asserting that 2 is identical to 3."),
    (PCALC, 'it halves with data set "dataset "six""', "passed", "passed", P, None, None),
    (PCALC, "slow group", "passed", "passed", P, None, None),
    (PCALC, 'it doubles with data set "(1, 2)"', "passed", "passed", P, None, None),
    (PCALC, 'it doubles with data set "(2, 5)"', "failed", "failure", P, 35, ASSERT_4_5),
    (PCALC, 'it doubles with data set "(3, 6)"', "skipped", "skipped", P, None, "three is skipped"),
    (PCALC, "half through a helper", "failed", "failure", "tests/Pest.php", 8, ASSERT_4_5),  # the helper's line
    (PWORDS, "a short word", "passed", "passed", W, None, None),
    (PWORDS, "it knows a long word", "failed", "failure", W, 8, "Failed asserting that 6 is less than 4."),
    # Pest's method names double `_` and keep bytes above 0x7f: the reasons are the tests' own
    (PWORDS, "has_cache", "skipped", "skipped", W, None, "cache unavailable"),
    (PWORDS, "🔑 key", "skipped", "skipped", W, None, "no key"),
    (PWORDS, "no assertion", "passed", "passed", W, None, None),
    (PWORDS, "later", "other", "incomplete", W, None, "not yet"),
]


class Profile:
    workdir = "."
    cpu = 2
    memory_mib = 4096

    def __init__(self, selection=None, workdir=".", **given):
        self.workdir = workdir
        self.options = PhpAdapter().validate_options(given, self.fail)
        self.selection = PhpAdapter().validate_selection(selection or {}, self.fail)

    @staticmethod
    def fail(key, message):
        raise AssertionError("%s: %s" % (key, message))


def records(tests):
    """The multiset of (suite, name, status, rawStatus, file, line, message) of the tests."""
    return collections.Counter((t["suite"][0], t["name"], t["status"], t.get("rawStatus"), t.get("filePath"),
                                t.get("line"), t.get("message")) for t in tests)


def collect(case, workdir=".", directory=None, **given):
    """The adapter's records of a kept run, with the selection its snapshot gives (workdir)."""
    profile = Profile(workdir=workdir, **given)
    selection = PhpAdapter().parse_narrowing([], profile)
    selection["workdir"] = workdir
    return PhpAdapter().collect(directory or FIXTURES / case, profile.options, selection)


def failed_stages(stages):
    return [s["name"] for s in stages if s["status"] == "fail"]


def with_failure(rows, name, category, text):
    """`rows` where the test `name` failed with its issue, keeping its place."""
    return [(s, n, "failed", category, f, ln, "%s: %s" % (category, text)) if n == name else (s, n, st, r, f, ln, m)
            for s, n, st, r, f, ln, m in rows]


def copy_of(test, case):
    directory = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, directory)
    shutil.copytree(FIXTURES / case, directory, dirs_exist_ok=True)
    return directory


class CollectPhpunitTest(unittest.TestCase):
    def test_a_whole_run_of_the_sample(self):
        tests, stages, mutation = collect("phpunit-full")
        self.assertEqual(records(tests), collections.Counter(PHPUNIT_FULL))
        self.assertEqual((stages, mutation), ([], None))
        issues = {t["name"]: t["extra"]["issues"] for t in tests if (t.get("extra") or {}).get("issues")}
        self.assertEqual(issues, PHPUNIT_ISSUES)

    def test_a_workdir_with_a_space(self):
        tests, _, _ = collect("phpunit-workdir-with-space", workdir="php app")
        self.assertEqual(records(tests), collections.Counter(
            (s, n, st, r, "php app/" + f if f else None, ln, m) for s, n, st, r, f, ln, m in PHPUNIT_FULL))
        deprecated = next(t for t in tests if t["name"] == "testDeprecated")
        self.assertEqual(deprecated["extra"]["issues"][0]["file"], "php app/src/Calc.php")

    def test_issues_beside_a_failure_do_not_fail_their_test(self):
        # strict flags, --fail-on-all-issues, strict.xml: PHPUnit exits 2 for the sample's errors, whatever its issues;
        # which issues it counted progon cannot tell, so they stay listed and the report is the tool's
        for case, args in (("phpunit-strict", ["--fail-on-risky", "--fail-on-deprecation", "--fail-on-warning",
                                               "--fail-on-notice"]),
                           ("phpunit-all", ["--fail-on-all-issues"]),
                           ("phpunit-configured", ["--configuration", "strict.xml"])):
            with self.subTest(case=case):
                tests, stages, _ = collect(case, args=args)
                self.assertEqual(records(tests), collections.Counter(PHPUNIT_FULL))
                self.assertEqual(stages, [])
        # the same with a failure of its own beside: the risky test stays passed, its issue listed
        tests, _, _ = collect("phpunit-strict-risky-and-failure", args=["--fail-on-risky"])
        by_name = {t["name"]: t for t in tests}
        self.assertEqual((by_name["testWithoutAssertion"]["status"], by_name["testAddsWrong"]["status"]),
                         ("passed", "failed"))

    def test_an_issue_that_is_all_a_failed_run_has_fails_its_test(self):
        by_name = {row[1]: row for row in PHPUNIT_FULL}
        cases = [("phpunit-strict-risky-alone", ["--fail-on-risky"], "testWithoutAssertion", "risky",
                  "This test did not perform any assertions"),
                 ("phpunit-strict-notice-alone", ["--fail-on-notice"], "testNotices", "notice",
                  "chatty() talks (src/Calc.php:36)")]
        for case, args, name, category, text in cases:
            with self.subTest(case=case):
                tests, stages, _ = collect(case, args=args)
                self.assertEqual(records(tests), collections.Counter(with_failure([by_name[name]], name, category,
                                                                                  text)))
                self.assertEqual(stages, [])
        # without the flag, PHPUnit passes it: the issue is listed
        tests, stages, _ = collect("phpunit-unit-risky-alone")
        self.assertEqual(([t["status"] for t in tests], stages), (["passed"], []))
        self.assertEqual(tests[0]["extra"]["issues"][0]["kind"], "risky")
        # a class skipped in setUpBeforeClass with --fail-on-all-issues: the skip explains the exit
        tests, _, _ = collect("phpunit-skipped-class", args=["--fail-on-all-issues"])
        self.assertEqual([(t["name"], t["status"], t["rawStatus"]) for t in tests],
                         [("(skipped class)", "failed", "skipped")])

    def test_an_exit_nothing_explains_is_a_failed_stage(self):
        # the risky run as PHPUnit passed it, its exit made 1: no failed test, no issue its settings fail on
        directory = copy_of(self, "phpunit-unit-risky-alone")
        (directory / "php-exit.txt").write_text("1\n")
        tests, stages, _ = collect(None, directory=directory)
        self.assertEqual(failed_stages(stages), ["php"])
        self.assertEqual([t["status"] for t in tests], ["passed"])

    def test_narrowed_runs(self):
        by_name = {row[1]: row for row in PHPUNIT_FULL}
        cases = {
            "phpunit-filter": ["testDoubles with data set #0", "testDoubles with data set #1",
                               "testDoubles with data set #2"],  # --filter testDoubles: a list's data sets
            "phpunit-dataset": ['testHalves with data set "five"'],  # --filter testHalves@five
            "phpunit-group": ["testSlowGroup"],
            "phpunit-exclude": [row[1] for row in PHPUNIT_FULL if row[1] != "testSlowGroup"],
            "phpunit-suite": ["testShort", "testLong"], "phpunit-path": ["testShort", "testLong"],
            "phpunit-hooks": ["(setUpBeforeClass)", "testShort", "testLong"],  # tests/Unit/HooksTest.php tests/Other
            "phpunit-skiponly": ["testSkipped"],  # skipped alone: no test executed, the reason kept
            "phpunit-none": [],
        }
        for case, names in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case)
                self.assertEqual(records(tests), collections.Counter(by_name[n] for n in names))
                self.assertEqual(stages, [])

    def test_a_file_that_does_not_parse_is_a_failure_at_its_place(self):
        tests, stages, _ = collect("phpunit-parse-error")
        self.assertEqual([(t["name"], t["status"], t["rawStatus"], t["filePath"], t["line"]) for t in tests],
                         [("(load)", "failed", "load", "tests/BrokenTest.php", 14)])
        self.assertIn("syntax error", tests[0]["message"])
        self.assertEqual(stages, [])

    def test_a_fatal_error(self):
        # in a test, after a failed and a skipped test: the console's TeamCity messages say what ran; ZLastTest never
        tests, stages, _ = collect("phpunit-fatal")
        self.assertEqual([(t["suite"][0], t["name"], t["status"], t.get("filePath"), t.get("line")) for t in tests],
                         [("Sample.Tests.AddsTest", "testAdds", "passed", "tests/AddsTest.php", None),
                          ("Sample.Tests.BeforeTest", "testFails", "failed", "tests/BeforeTest.php", 14),
                          ("Sample.Tests.BeforeTest", "testSkips", "skipped", "tests/BeforeTest.php", None),
                          ("Sample.Tests.FatalTest", "testDeclaresTheClassTwice", "failed", "tests/FatalTest.php",
                           15)])
        self.assertEqual(tests[2]["message"], "skipped before the fatal error")
        self.assertIn("Cannot redeclare class Sample\\Calc", tests[3]["message"])
        self.assertEqual(stages, [])
        # in the bootstrap, before any test: a failed test (fatal) where the error is
        tests, stages, _ = collect("phpunit-bootstrap-fatal")
        self.assertEqual([(t["name"], t["rawStatus"], t["filePath"], t["line"]) for t in tests],
                         [("(fatal)", "fatal", SRC, 7)])
        self.assertEqual(stages, [])

    def test_a_report_cut_by_a_fatal_error_and_one_that_is_not_xml(self):
        directory = copy_of(self, "phpunit-fatal")
        (directory / "junit.xml").write_text('<?xml version="1.0"?>\n<testsuites>\n  <testsuite name="fatal"')
        tests, stages, _ = collect(None, directory=directory)
        self.assertEqual(stages, [])
        self.assertEqual([t.get("rawStatus") for t in tests if t["status"] == "failed"][-1], "fatal")
        # the same cut report without a fatal error: the collection failed, not a run
        (directory / "console.log").write_text((FIXTURES / "phpunit-full" / "console.log").read_text())
        _, stages, _ = collect(None, directory=directory)
        self.assertEqual(failed_stages(stages), ["collection"])

    def test_a_phpunit_warning_of_the_run(self):
        # phpunit.xml with an attribute it does not allow: PHPUnit fails the run (exit 1), unless told not to
        tests, _, _ = collect("phpunit-runner-warning")
        failed = [t for t in tests if t["status"] == "failed"]
        self.assertEqual([(t["name"], t["rawStatus"]) for t in failed], [("(phpunit)", "phpunit-warning")])
        self.assertIn("noSuchAttribute", failed[0]["message"])  # the whole diagnostic, its line and attribute too
        tests, stages, _ = collect("phpunit-runner-warning-lenient", args=["--do-not-fail-on-phpunit-warning"])
        self.assertEqual([(t["name"], t["status"]) for t in tests], [("testAdds", "passed")])
        self.assertEqual([(s["name"], s["status"]) for s in stages], [("phpunit-issues", "ok")])
        self.assertIn("noSuchAttribute", stages[0]["reason"])  # listed though it fails nothing

    def test_no_runner_in_vendor_is_a_failed_stage(self):
        tests, stages, _ = collect("phpunit-bare", install="")
        self.assertEqual((tests, failed_stages(stages)), ([], ["php"]))
        self.assertTrue(stages[0]["log"].endswith("console.log"))


class CollectPestTest(unittest.TestCase):
    def test_a_whole_run_of_the_sample(self):
        tests, stages, _ = collect("pest-full", runner="pest")
        self.assertEqual(records(tests), collections.Counter(PEST_FULL))
        self.assertEqual(stages, [])
        risky = next(t for t in tests if t["name"] == "no assertion")
        self.assertEqual(risky["extra"]["issues"][0]["kind"], "risky")

    def test_a_workdir_with_a_space(self):
        tests, _, _ = collect("pest-workdir-with-space", workdir="php app", runner="pest")
        self.assertEqual(records(tests), collections.Counter(
            (s, n, st, r, "php app/" + f if f else None, ln, m) for s, n, st, r, f, ln, m in PEST_FULL))

    def test_narrowed_runs(self):
        by_name = {row[1]: row for row in PEST_FULL}
        cases = {"pest-filter": [r[1] for r in PEST_FULL if r[1].startswith("it doubles")],
                 "pest-group": ["slow group"], "pest-path": [r[1] for r in PEST_FULL if r[0] == PWORDS],
                 "pest-none": []}
        for case, names in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case, runner="pest")
                self.assertEqual(records(tests), collections.Counter(by_name[n] for n in names))
                self.assertEqual(stages, [])

    def test_a_bootstrap_that_does_not_parse(self):
        # tests/Pest.php: Pest loads it before PHPUnit runs; Collision says the error and `at tests/Pest.php:4`
        tests, stages, _ = collect("pest-bootstrap-parse-error", runner="pest")
        self.assertEqual([(t["name"], t["status"], t["rawStatus"], t["filePath"], t["line"]) for t in tests],
                         [("(load)", "failed", "load", "tests/Pest.php", 4)])
        self.assertTrue(tests[0]["message"].startswith("ParseError"))
        self.assertEqual(stages, [])

    def test_a_phpunit_warning_of_the_run(self):
        tests, _, _ = collect("pest-runner-warning", runner="pest")
        self.assertEqual(sorted((t["name"], t["status"]) for t in tests),
                         [("(phpunit)", "failed"), ("a short word", "passed")])

    def test_the_names_pest_gives_its_methods(self):
        # Pest 5's Str::evaluable: `_` doubled, a space `_`, bytes above 0x7f kept, any other byte `_`
        self.assertEqual(pest_evaluable("has_cache"), "__pest_evaluable_has__cache")
        self.assertEqual(pest_evaluable("🔑 key"), "__pest_evaluable_🔑_key")
        self.assertEqual(pest_evaluable("it adds wrong"), "__pest_evaluable_it_adds_wrong")
        self.assertEqual(pest_evaluable("it's (x)"), "__pest_evaluable_it_s__x_")


class PolicyTest(unittest.TestCase):
    """failOn settings as PHPUnit 13.4.8 computes them: the command line's --fail-on-X when given, else the XML's
    failOnX (false; failOnPhpunitWarning true); failOnAllIssues turns all on; --do-not-fail-on-X turns its own off,
    last, in either order on the command line; a deprecation by its trigger."""

    def on(self, config, args=()):
        return {k for k, v in failing_policy(config, list(args)).items() if v}

    def test_the_settings(self):
        every = {"deprecation", "self-deprecation", "direct-deprecation", "indirect-deprecation",
                 "phpunit-deprecation", "phpunit-notice", "phpunit-warning", "incomplete", "notice", "risky",
                 "skipped", "warning"}
        cases = [(None, (), {"phpunit-warning"}),
                 ('<phpunit failOnRisky="true"/>', (), {"phpunit-warning", "risky"}),
                 ('<phpunit failOnPhpunitWarning="false"/>', (), set()),
                 # an XML false does not turn failOnAllIssues' setting off: only the command line does
                 ('<phpunit failOnAllIssues="true" failOnRisky="false"/>', (), every),
                 ('<phpunit failOnAllIssues="true"/>', ("--do-not-fail-on-risky",), every - {"risky"}),
                 (None, ("--do-not-fail-on-risky", "--fail-on-all-issues"), every - {"risky"}),
                 (None, ("--fail-on-all-issues", "--do-not-fail-on-risky"), every - {"risky"}),
                 # deprecations: the general setting gives every trigger; each trigger its own
                 ('<phpunit failOnSelfDeprecation="true" failOnDirectDeprecation="true"/>', (),
                  {"phpunit-warning", "self-deprecation", "direct-deprecation"}),
                 (None, ("--fail-on-deprecation", "--do-not-fail-on-indirect-deprecation"),
                  {"phpunit-warning", "deprecation", "self-deprecation", "direct-deprecation"}),
                 (None, ("--fail-on-phpunit-notice", "--fail-on-notice"), {"phpunit-warning", "phpunit-notice",
                                                                           "notice"}),
                 ("<phpunit", (), {"phpunit-warning"})]  # PHPUnit says what is wrong with it
        for config, args, expected in cases:
            with self.subTest(config=config, args=args):
                self.assertEqual(self.on(config, args), expected)

    def test_the_issues_of_the_event_log(self):
        log = ("Test Triggered Deprecation (A\\T::a, issue triggered by test code calling into third-party code) in "
               "/work/repo/vendor/x/X.php:3\nold\nTest Passed (A\\T::a)\n"
               "Test Triggered Deprecation (A\\T::b, issue triggered by third-party code calling into third-party "
               "code, ignored by baseline) in /work/repo/vendor/x/X.php:4\nolder\nover two lines\n"
               "Test Triggered PHPUnit Notice (A\\T::c)\na notice of PHPUnit's\n"
               "Test Triggered Deprecation (A\\T::d, unknown if issue was triggered in first-party code or third-party "
               "code) in /work/repo/src/Y.php:5\nwho knows\n")
        events = parse_events(log)["tests"]
        self.assertEqual([(i["category"], i["trigger"], i["ignored"], i["message"]) for i in
                          events["A\\T::a"] + events["A\\T::b"] + events["A\\T::c"] + events["A\\T::d"]],
                         [("deprecation", "direct", None, "old"),
                          ("deprecation", "indirect", "ignored by baseline", "older\nover two lines"),
                          ("phpunit-notice", None, None, "a notice of PHPUnit's"),
                          ("deprecation", "unknown", None, "who knows")])
        runner = parse_events((FIXTURES / "phpunit-runner-warning" / "events.txt").read_text())["runner"]
        self.assertEqual(runner[0][0], "phpunit-warning")
        self.assertIn("Line 5:", runner[0][1])  # every line of the message, up to its closing parenthesis
        self.assertFalse(runner[0][1].endswith(")"))


class OptionsAndNarrowingTest(unittest.TestCase):
    @staticmethod
    def refused(call, given):
        failures = []
        call(given, lambda key, message: failures.append(key))
        return failures

    def test_options(self):
        options = Profile().options
        self.assertEqual((options["runner"], options["args"]), ("phpunit", []))
        for given, key in (({"runner": "codeception"}, "runner"), ({"args": ["--log-junit", "x"]}, "args"),
                           ({"args": ["--teamcity"]}, "args"), ({"args": "--stop-on-failure"}, "args"),
                           ({"install": 1}, "install"), ({"retries": 2}, "retries")):
            with self.subTest(given=given):
                self.assertIn(key, self.refused(PhpAdapter().validate_options, given))
        for given, key in (({"default": "--group slow"}, "default"), ({"allow": ["--colors"]}, "allow"),
                           ({"deny": []}, "deny")):
            with self.subTest(given=given):
                self.assertIn(key, self.refused(PhpAdapter().validate_selection, given))

    def test_narrowing(self):
        narrowing = PhpAdapter().parse_narrowing
        self.assertEqual(narrowing(["--filter", "test Adds", "--group=slow", "--exclude-group", "db", "--testsuite",
                                    "unit", "tests/My Dir"], Profile()),
                         {"flags": ["--filter", "test Adds", "--group", "slow", "--exclude-group", "db", "--testsuite",
                                    "unit"], "paths": ["tests/My Dir"]})
        self.assertEqual(narrowing(["--filter=-x"], Profile())["flags"], ["--filter", "-x"])  # a value with its `-`
        self.assertEqual(narrowing([], Profile(selection={"default": ["--group", "fast"]}))["flags"],
                         ["--group", "fast"])
        for args in (["--filter"], ["--filter", "--group", "slow"], ["--filter="], ["--colors"], ["/abs/path"],
                     ["../up"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                narrowing(args, Profile())
        with self.assertRaises(UsageError):
            narrowing(["tests/Unit"], Profile(selection={"allow": ["--filter"]}))
        self.assertEqual(PhpAdapter().describe_selection(narrowing(["--filter", "a", "tests/Unit"], Profile())),
                         "--filter a tests/Unit")

    def test_composers_directories_are_the_grants(self):
        ctx = test_context(Profile(), "php", Paths(repo="/work/repo", results="/work/results", scratch="/work/.progon"))
        env = PhpAdapter().environment(Profile(), ctx)
        self.assertEqual((env["COMPOSER_HOME"], env["COMPOSER_CACHE_DIR"]),
                         ("/work/.progon/composer", "/work/.progon/composer/cache"))


# A stand-in runner: records its argv (one argument per line) and exits as the case asks.
FAKE_RUNNER = r"""#!/bin/sh
for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_LOG"; done
echo "${FAKE_OUTPUT:-}"
exit "${FAKE_EXIT:-0}"
"""


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "needs sh and awk")
class FragmentTest(unittest.TestCase):
    def run_fragment(self, selection, profile=None, runner=True, configs=None, **env):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name in ("work/repo/vendor/bin", "results/progon", "W", "P"):
            (root / name).mkdir(parents=True)
        for name, text in (configs or {}).items():
            (root / "work" / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
            (root / "work" / "repo" / name).write_text(text)
        profile = profile or Profile()
        if runner:
            binary = root / "work" / "repo" / "vendor" / "bin" / profile.options["runner"]
            binary.write_text(FAKE_RUNNER)
            binary.chmod(0o755)
        adapter = PhpAdapter()
        paths = Paths(repo=str(root / "work" / "repo"), results=str(root / "results"), scratch=str(root / "W"))
        ctx = test_context(profile, "php", paths)
        program = root / "progress.awk"
        program.write_text(adapter.progress_awk())
        script = "\n".join(["set -u", "W=%s" % (root / "W"), "P=%s" % (root / "P"),
                            "progon_progress() { awk -v P=\"$P\" -v SUFFIX= -f %s; }" % program,
                            "cd %s" % (root / "work" / "repo"), adapter.test_fragment(profile, selection, ctx)])
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, FAKE_LOG=str(root / "calls"), **env))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else None
        return calls, Path(ctx.exit_file).read_text().strip(), Path(ctx.report_dir)

    def test_the_runner_gets_the_selection_as_given(self):
        selection = PhpAdapter().parse_narrowing(["--filter", "it's \"short\" $W", "--group=slow", "--exclude-group",
                                                  "db", "tests/My Dir"], Profile())
        calls, exit_code, report = self.run_fragment(selection, Profile(args=["--stop-on-defect"]),
                                                     FAKE_OUTPUT="the runner's own line")
        self.assertEqual(calls[:5], ["--log-junit", str(report / "junit.xml"), "--log-events-text",
                                     str(report / "events.txt"), "--teamcity"])
        self.assertEqual(calls[5:], ["--stop-on-defect", "--filter", "it's \"short\" $W", "--group", "slow",
                                     "--exclude-group", "db", "tests/My Dir"])
        self.assertEqual(exit_code, "0")
        self.assertIn("the runner's own line", (report / "console.log").read_text())
        calls, _, _ = self.run_fragment({"flags": [], "paths": []}, Profile(runner="pest"))
        self.assertEqual(calls[4], "--teamcity")  # vendor/bin/pest, the same way

    def test_the_exit_is_collects_to_judge(self):
        # the runner gets 0 for any exit of the tool (collect explains it or fails the php stage), 2 without a runner;
        # the tool's own exit is kept
        for code in ("0", "1", "2", "255"):
            with self.subTest(code=code):
                _, exit_code, report = self.run_fragment({"flags": [], "paths": []}, FAKE_EXIT=code)
                self.assertEqual(((report / "php-exit.txt").read_text().strip(), exit_code), (code, "0"))
        calls, exit_code, report = self.run_fragment({"flags": [], "paths": []}, runner=False)
        self.assertIsNone(calls)
        self.assertEqual((exit_code, (report / "php-exit.txt").read_text().strip()), ("2", "missing"))
        self.assertIn("vendor/bin/phpunit is not there", (report / "console.log").read_text())

    def test_the_configuration_the_run_reads_is_kept(self):
        # PHPUnit's XmlConfigurationFileFinder: phpunit.xml, phpunit.dist.xml, phpunit.xml.dist in that order; a
        # --configuration file or directory; --no-configuration none
        none = {"flags": [], "paths": []}
        cases = [({"phpunit.dist.xml": "<a/>", "phpunit.xml.dist": "<b/>"}, [], "<a/>"),
                 ({"phpunit.xml": "<x/>", "phpunit.dist.xml": "<a/>"}, [], "<x/>"),
                 ({"ci/strict.xml": "<s/>", "phpunit.xml": "<x/>"}, ["--configuration=ci/strict.xml"], "<s/>"),
                 ({"ci/phpunit.xml.dist": "<d/>"}, ["-c", "ci"], "<d/>"),
                 ({"phpunit.xml": "<x/>"}, ["--no-configuration"], None)]
        for configs, args, expected in cases:
            with self.subTest(configs=configs, args=args):
                _, _, report = self.run_fragment(none, Profile(args=args), configs=configs)
                copy = report / "phpunit-config.xml"
                self.assertEqual(copy.read_text() if copy.exists() else None, expected)


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class InstallTest(unittest.TestCase):
    def install(self, present, curl_exit="0", phar_runs=True):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        fake = "#!/bin/sh\necho \"$0 $*\" >> \"$FAKE_LOG\"\n"
        (root / "bin").mkdir()
        if present:
            (root / "bin" / "composer").write_text(fake)
            (root / "bin" / "composer").chmod(0o755)
        # curl -fsSL -o FILE URL: the fetched composer is the stand-in above, or an HTTP error (curl -f exits 22)
        (root / "bin" / "curl").write_text("#!/bin/sh\necho curl >> \"$FAKE_LOG\"\n[ %s = 0 ] || exit %s\n"
                                           "printf '%%s' '%s' > \"$3\"\n" % (curl_exit, curl_exit,
                                                                             fake.replace("'", "'\\''")))
        # php FILE --version: a PHAR that runs, or the body of an error page that does not
        (root / "bin" / "php").write_text("#!/bin/sh\nexit %d\n" % (0 if phar_runs else 255))
        for name in ("curl", "php"):
            (root / "bin" / name).chmod(0o755)
        command = PhpAdapter().preparation(Profile(), None)[0]
        env = dict(os.environ, PATH="%s:/usr/bin:/bin" % (root / "bin"), COMPOSER_HOME=str(root / "home"),
                   FAKE_LOG=str(root / "calls"))
        result = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30, env=env)
        calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
        return result.returncode, calls, root

    def test_composer_is_fetched_when_missing_and_installs(self):
        for present in (True, False):
            with self.subTest(present=present):
                code, calls, root = self.install(present)
                self.assertEqual(code, 0)
                self.assertEqual("curl" in calls, not present)
                installer = str(root / "bin" / "composer") if present else str(root / "home" / "bin" / "composer")
                self.assertIn("%s install --no-interaction --no-progress" % installer, calls)
        self.assertEqual(PhpAdapter().preparation(Profile(install=""), None), [])

    def test_a_download_that_fails_stops_the_preparation(self):
        for curl_exit, phar_runs in (("22", True), ("0", False)):  # an HTTP error; a file that is not Composer
            with self.subTest(curl_exit=curl_exit, phar_runs=phar_runs):
                code, calls, root = self.install(False, curl_exit, phar_runs)
                self.assertNotEqual(code, 0)
                self.assertFalse(any(" install " in c for c in calls))
                self.assertFalse((root / "home" / "bin" / "composer").exists())


@unittest.skipUnless(shutil.which("awk"), "needs awk")
class ProgressTest(unittest.TestCase):
    """The live progress filter over the real TeamCity consoles: each test once, by its first outcome, in its suite."""

    def run_filter(self, data):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(PhpAdapter().progress_awk())
        out = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=data,
                             capture_output=True, check=True)
        self.assertEqual(out.stdout, data)
        counts = live.parse_counts((directory / "counts.tsv").read_text())
        failures = live.parse_failures((directory / "failures.tsv").read_text()) \
            if (directory / "failures.tsv").exists() else []
        total = live.parse_total((directory / "total.tsv").read_text()) if (directory / "total.tsv").exists() else None
        return {"passed": sum(r[1] for r in counts), "failed": sum(r[2] for r in counts),
                "skipped": sum(r[3] for r in counts), "total": total}, failures, {r[0]: r for r in counts}

    def test_phpunit(self):
        data = (FIXTURES / "phpunit-full" / "console.log").read_bytes()
        counts, failures, suites = self.run_filter(data)
        # risky (a testFailed without details) passes; incomplete and a skipped class are testIgnored: skipped live;
        # a hook's error is a testFailed of its class
        # the total the tool announced, done when every test ended
        self.assertEqual(counts, {"passed": 11, "failed": 7, "skipped": 4, "total": 22})
        self.assertIn(("Sample\\Tests\\Unit\\TraitTest", "testHalfInATrait"), failures)
        self.assertIn(("Sample\\Tests\\Unit\\HooksTest", "Sample\\Tests\\Unit\\HooksTest"), failures)
        self.assertEqual(suites["Sample\\Tests\\Other\\WordsTest"][1:4], (2, 0, 0))  # its two tests
        self.assertTrue(suites["Sample\\Tests\\Other\\WordsTest"][4])  # its suite closed
        # mid-run: up to the data set five, the tests before it in the class's order; the class still open
        cut = data[:data.index(b"\n", data.index(b"testFinished name='testHalves with data set \"five\"'")) + 1]
        counts, _, suites = self.run_filter(cut)
        self.assertEqual(counts, {"passed": 4, "failed": 3, "skipped": 2, "total": 22})
        self.assertFalse(suites["Sample\\Tests\\Unit\\CalcTest"][4])  # still open

    def test_pest(self):
        counts, failures, _ = self.run_filter((FIXTURES / "pest-full" / "console.log").read_bytes())
        # Pest's risky test is a testIgnored with PHPUnit's risky message: it passes; todo and incomplete end as a plain
        # testFinished: they pass live, the report says what they are
        self.assertEqual(counts, {"passed": 9, "failed": 6, "skipped": 4, "total": 19})
        self.assertEqual(sorted(name for _, name in failures), sorted(r[1] for r in PEST_FULL if r[2] == "failed"))

    def test_a_quote_in_a_name(self):
        # TeamCity writes a quote as |': two names with the same start are two tests
        lines = ["##teamcity[testSuiteStarted name='T' locationHint='pest_qn://t.php' flowId='1']"]
        for name in ("handles users|' settings", "handles users|' permissions"):
            lines += ["##teamcity[testStarted name='%s' locationHint='pest_qn://t.php::%s' flowId='1']" % (name, name),
                      "##teamcity[testFinished name='%s' duration='0' flowId='1']" % name]
        counts, _, _ = self.run_filter(("\n".join(lines) + "\n").encode())
        self.assertEqual((counts["passed"], counts["total"]), (2, None))  # no testCount: no total

    def test_the_total_of_a_narrowed_run_and_of_one_php_stopped(self):
        for case, expected in (("phpunit-hooks", (2, 1, 0, 3)), ("phpunit-skipped-class", (0, 0, 1, 1)),
                               ("pest-filter", (1, 1, 1, 3)), ("phpunit-fatal", (1, 1, 1, 5))):
            with self.subTest(case=case):
                counts, _, _ = self.run_filter((FIXTURES / case / "console.log").read_bytes())
                self.assertEqual((counts["passed"], counts["failed"], counts["skipped"], counts["total"]), expected)


if __name__ == "__main__":
    unittest.main()
