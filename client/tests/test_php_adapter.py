"""The PHP adapter (PHPUnit, Pest) over real runs of tests/samples/php-phpunit, php-pest, php-broken and php-fatal.

The fixtures (tests/fixtures/php/<case>/) are the report directories of runs through progon (`results/php/` of kept
runs): PHP 8.6.0, Composer 2.11.3, PHPUnit 13.4.8, Pest 5.3.7, the image php:latest with ext-mbstring. Two come from
copies of the PHPUnit sample made for the run: in `php app/` (workdir with a space) and with an attribute its
phpunit.xml does not allow (a PHPUnit warning of the run). The expected results below are the samples' design, read off
their sources.
"""

import collections
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import live
from progon.adapters.php import PhpAdapter, fail_on
from progon.errors import UsageError
from progon.script import Paths, test_context

FIXTURES = Path(__file__).parent / "fixtures" / "php"
SAMPLES = Path(__file__).parent / "samples"
CALC = "Sample.Tests.Unit.CalcTest"
U = "tests/Unit/CalcTest.php"
PU_SRC = "src/Calc.php"


def risky(**more):
    return {"issues": [{"kind": "risky", "message": "This test did not perform any assertions"}], **more}


# (suite, name, status, rawStatus, file, line, message) of a whole PHPUnit run of the sample: its design. A passed
# test's line is its method's (PHPUnit's report gives it); a failure's the assertion's, or the test's line that called
# into src/ (an exception there), or the trait's assertion, or setUp()'s call.
PHPUNIT_FULL = [
    (CALC, "testAdds", "passed", "passed", U, 14, None),
    (CALC, "testAddsWrong", "failed", "failure", U, 21, "Failed asserting that 4 is identical to 5."),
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
    (CALC, "testDoubles with data set #1", "failed", "failure", U, 72, "Failed asserting that 4 is identical to 5."),
    (CALC, "testDoubles with data set #2", "skipped", "skipped", U, 67, "three is skipped"),
    (CALC, "testWarns", "passed", "passed", U, 80, None),
    ("Sample.Tests.Unit.SetUpTest", "testNeverRuns", "failed", "error", "tests/Unit/SetUpTest.php", 14,
     "InvalidArgumentException: negative: -1"),
    ("Sample.Tests.Unit.TraitTest", "testHalfInATrait", "failed", "failure", "tests/Support/AssertsHalves.php", 14,
     "Failed asserting that 4 is identical to 5."),
    ("Sample.Tests.Other.WordsTest", "testShort", "passed", "passed", "tests/Other/WordsTest.php", 11, None),
]
# The issues the full run records, each on its own test.
PHPUNIT_ISSUES = {
    "testWithoutAssertion": [{"kind": "risky", "message": "This test did not perform any assertions"}],
    "testDeprecated": [{"kind": "deprecation", "message": "old() is deprecated", "file": PU_SRC, "line": 24}],
    "testWarns": [{"kind": "warning", "message": "loud() is noisy", "file": PU_SRC, "line": 30}],
}
PCALC = "Tests.Unit.CalcTest"
P = "tests/Unit/CalcTest.php"
# A whole Pest run: Pest's report has no line for a test; a failure's place is its `at` line in the tests' tree.
PEST_FULL = [
    (PCALC, "adds", "passed", "passed", P, None, None),
    (PCALC, "it adds wrong", "failed", "failure", P, 10, "Failed asserting that 4 is identical to 5."),
    (PCALC, "it throws on a negative half", "failed", "error", P, 14, "InvalidArgumentException: negative: -2"),
    (PCALC, "skipped", "skipped", "skipped", P, None, "not today"),
    (PCALC, "todo", "skipped", "todo", P, None, "todo"),
    (PCALC, 'it halves with data set "dataset "four""', "passed", "passed", P, None, None),
    (PCALC, 'it halves with data set "dataset "five""', "failed", "failure", P, 24,
     "Failed asserting that 2 is identical to 3."),
    (PCALC, 'it halves with data set "dataset "six""', "passed", "passed", P, None, None),
    (PCALC, "slow group", "passed", "passed", P, None, None),
    (PCALC, 'it doubles with data set "(1, 2)"', "passed", "passed", P, None, None),
    (PCALC, 'it doubles with data set "(2, 5)"', "failed", "failure", P, 35, "Failed asserting that 4 is identical to 5."),
    (PCALC, 'it doubles with data set "(3, 6)"', "skipped", "skipped", P, None, "three is skipped"),
    (PCALC, "half through a helper", "failed", "failure", "tests/Pest.php", 8,
     "Failed asserting that 4 is identical to 5."),  # the helper's line in tests/Pest.php
    ("Tests.Unit.WordsTest", "a short word", "passed", "passed", "tests/Unit/WordsTest.php", None, None),
    ("Tests.Unit.WordsTest", "it knows a long word", "failed", "failure", "tests/Unit/WordsTest.php", 8,
     "Failed asserting that 6 is less than 4."),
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


def collect(case, sample="php-phpunit", workdir=".", directory=None, **given):
    """The adapter's records of a kept run, with the selection the snapshot of `sample` gives (its configuration's
    failOn settings, workdir) as in a run."""
    profile = Profile(workdir=workdir, **given)
    selection = PhpAdapter().parse_narrowing([], profile)
    src = SAMPLES / sample
    if workdir != ".":  # the sample as the run's copy had it: below workdir
        root = Path(tempfile.mkdtemp())
        shutil.copytree(src, root / workdir)
        src = root
    PhpAdapter().snapshot_extras(profile, selection, src)
    if workdir != ".":
        shutil.rmtree(src)
    return PhpAdapter().collect(directory or FIXTURES / case, profile.options, selection)


def failed_stages(stages):
    return [s["name"] for s in stages if s["status"] == "fail"]


def strict(rows, **reasons):
    """`rows` where the tests named in `reasons` failed with the issue (`category: message`), keeping their place."""
    out = []
    for suite, name, status, raw, path, line, message in rows:
        if name in reasons:
            category, text = reasons[name]
            out.append((suite, name, "failed", category, path, line, "%s: %s" % (category, text)))
        else:
            out.append((suite, name, status, raw, path, line, message))
    return out


RISKY = ("risky", "This test did not perform any assertions")
DEPRECATION = ("deprecation", "old() is deprecated (src/Calc.php:24)")
WARNING = ("warning", "loud() is noisy (src/Calc.php:30)")


class CollectPhpunitTest(unittest.TestCase):
    def test_a_whole_run_of_the_sample(self):
        tests, stages, mutation = collect("phpunit-full")
        self.assertEqual(records(tests), collections.Counter(PHPUNIT_FULL))
        self.assertEqual((stages, mutation), ([], None))
        issues = {t["name"]: (t.get("extra") or {}).get("issues") for t in tests if (t.get("extra") or {}).get("issues")}
        self.assertEqual(issues, PHPUNIT_ISSUES)

    def test_a_workdir_with_a_space(self):
        tests, _, _ = collect("phpunit-workdir-with-space", workdir="php app")
        self.assertEqual(records(tests), collections.Counter(
            (s, n, st, r, "php app/" + f, ln, m) for s, n, st, r, f, ln, m in PHPUNIT_FULL))
        deprecated = next(t for t in tests if t["name"] == "testDeprecated")
        self.assertEqual(deprecated["extra"]["issues"][0]["file"], "php app/src/Calc.php")

    def test_issues_fail_their_test_as_the_project_says(self):
        cases = {
            # --fail-on-risky --fail-on-deprecation --fail-on-warning
            ("phpunit-strict", "strict"): strict(PHPUNIT_FULL, testWithoutAssertion=RISKY, testDeprecated=DEPRECATION,
                                                 testWarns=WARNING),
            # --fail-on-all-issues: the skipped and incomplete tests too, with their reasons
            ("phpunit-all", "all"): strict(PHPUNIT_FULL, testWithoutAssertion=RISKY, testDeprecated=DEPRECATION,
                                           testWarns=WARNING, testSkipped=("skipped", "not today"),
                                           testIncomplete=("incomplete", "half written"),
                                           **{"testDoubles with data set #2": ("skipped", "three is skipped")}),
            # --configuration strict.xml: failOnRisky and failOnWarning in the file
            ("phpunit-configured", "configured"): strict(PHPUNIT_FULL, testWithoutAssertion=RISKY, testWarns=WARNING),
            # the same file, --do-not-fail-on-risky over it
            ("phpunit-configured-off", "configured-off"): strict(PHPUNIT_FULL, testWarns=WARNING),
        }
        args = {"strict": ["--fail-on-risky", "--fail-on-deprecation", "--fail-on-warning"],
                "all": ["--fail-on-all-issues"], "configured": ["--configuration", "strict.xml"],
                "configured-off": ["--configuration", "strict.xml", "--do-not-fail-on-risky"]}
        for (case, kind), expected in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case, args=args[kind])
                self.assertEqual(records(tests), collections.Counter(expected))
                self.assertEqual(stages, [])

    def test_narrowed_runs(self):
        by_name = {row[1]: row for row in PHPUNIT_FULL}
        cases = {
            "phpunit-filter": ["testDoubles with data set #0", "testDoubles with data set #1",
                               "testDoubles with data set #2"],  # --filter testDoubles: a list's data sets
            "phpunit-dataset": ['testHalves with data set "five"'],  # --filter testHalves@five
            "phpunit-group": ["testSlowGroup"],
            "phpunit-exclude": [row[1] for row in PHPUNIT_FULL if row[1] != "testSlowGroup"],
            "phpunit-suite": ["testShort"], "phpunit-path": ["testShort"],
            "phpunit-skiponly": ["testSkipped"],  # skipped alone: no test executed, the reason kept
            "phpunit-none": [],
        }
        for case, names in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case)
                self.assertEqual(records(tests), collections.Counter(by_name[n] for n in names))
                self.assertEqual(stages, [])

    def test_a_file_that_does_not_parse_is_a_failure_at_its_place(self):
        tests, stages, _ = collect("phpunit-parse-error", sample="php-broken")
        self.assertEqual(records(tests), collections.Counter(
            [("php", "(load)", "failed", "load", "tests/BrokenTest.php", 14, 'syntax error, unexpected token "}"')]))
        self.assertEqual(stages, [])

    def test_a_fatal_error_fails_the_test_php_stopped_in(self):
        # the report is empty: the console's TeamCity messages say what ran; ZLastTest never did
        tests, stages, _ = collect("phpunit-fatal", sample="php-fatal")
        self.assertEqual([(t["suite"][0], t["name"], t["status"], t.get("rawStatus"), t.get("filePath"), t.get("line"))
                          for t in tests],
                         [("Sample.Tests.AddsTest", "testAdds", "passed", None, "tests/AddsTest.php", None),
                          ("Sample.Tests.FatalTest", "testDeclaresTheClassTwice", "failed", "fatal",
                           "tests/FatalTest.php", 15)])
        self.assertTrue(tests[1]["message"].startswith("PHP Fatal error: Cannot redeclare class Sample\\Calc"))
        self.assertEqual(stages, [])

    def test_a_report_cut_by_a_fatal_error_and_one_that_is_not_xml(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(FIXTURES / "phpunit-fatal", directory, dirs_exist_ok=True)
        (directory / "junit.xml").write_text('<?xml version="1.0"?>\n<testsuites>\n  <testsuite name="fatal"')
        tests, stages, _ = collect(None, sample="php-fatal", directory=directory)
        self.assertEqual(stages, [])
        self.assertEqual([t.get("rawStatus") for t in tests if t["status"] == "failed"], ["fatal"])
        # the same cut report without a fatal error: the collection failed, not a run
        (directory / "console.log").write_text((FIXTURES / "phpunit-full" / "console.log").read_text())
        _, stages, _ = collect(None, sample="php-fatal", directory=directory)
        self.assertEqual(failed_stages(stages), ["collection"])

    def test_a_phpunit_warning_of_the_run(self):
        # phpunit.xml with an attribute it does not allow: PHPUnit fails the run (exit 1), unless told not to
        tests, _, _ = collect("phpunit-runner-warning")
        failed = [t for t in tests if t["status"] == "failed"]
        self.assertEqual([(t["name"], t["rawStatus"]) for t in failed], [("(phpunit)", "phpunit-warning")])
        self.assertIn("did not pass validation", failed[0]["message"])
        self.assertEqual([t["name"] for t in tests if t["status"] == "passed"], ["testAdds"])
        tests, _, _ = collect("phpunit-runner-warning-lenient", args=["--do-not-fail-on-phpunit-warning"])
        self.assertEqual([(t["name"], t["status"]) for t in tests], [("testAdds", "passed")])

    def test_the_tool_decides_whether_an_issue_fails(self):
        # the same reports with the tool's exit 0 (Pest passes a run PHPUnit's settings would fail): the issues are
        # listed, nothing fails for them
        for case, args in (("phpunit-strict", ["--fail-on-risky", "--fail-on-deprecation", "--fail-on-warning"]),
                           ("phpunit-runner-warning", [])):
            with self.subTest(case=case):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                shutil.copytree(FIXTURES / case, directory, dirs_exist_ok=True)
                (directory / "php-exit.txt").write_text("0\n")
                tests, _, _ = collect(None, directory=directory, args=args)
                self.assertFalse([t for t in tests if t.get("rawStatus") in ("risky", "deprecation", "warning",
                                                                               "phpunit-warning")])
        tests, _, _ = collect("phpunit-strict", args=["--fail-on-risky"])  # exit 1: the project's settings apply
        self.assertEqual([t["name"] for t in tests if t.get("rawStatus") == "risky"], ["testWithoutAssertion"])

    def test_no_runner_in_vendor_is_a_failed_stage(self):
        tests, stages, _ = collect("phpunit-bare", install="")
        self.assertEqual((tests, failed_stages(stages)), ([], ["php"]))
        self.assertIn("vendor/bin/phpunit is not there", stages[0]["reason"])


class CollectPestTest(unittest.TestCase):
    def test_a_whole_run_of_the_sample(self):
        tests, stages, _ = collect("pest-full", sample="php-pest", runner="pest")
        self.assertEqual(records(tests), collections.Counter(PEST_FULL))
        self.assertEqual(stages, [])

    def test_narrowed_runs(self):
        by_name = {row[1]: row for row in PEST_FULL}
        cases = {"pest-filter": [r[1] for r in PEST_FULL if r[1].startswith("it doubles")],
                 "pest-group": ["slow group"], "pest-path": ["a short word", "it knows a long word"], "pest-none": []}
        for case, names in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case, sample="php-pest", runner="pest")
                self.assertEqual(records(tests), collections.Counter(by_name[n] for n in names))
                self.assertEqual(stages, [])


class FailOnTest(unittest.TestCase):
    def categories(self, files, args=()):
        src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, src)
        for name, text in files.items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text)
        return fail_on(Profile(args=list(args)), src)

    def test_the_configuration_and_the_flags(self):
        def config(attributes):
            return "<phpunit %s/>" % attributes
        cases = [({}, (), {"phpunit-warning"}),  # PHPUnit's default
                 ({"phpunit.xml.dist": config('failOnRisky="true"')}, (), {"phpunit-warning", "risky"}),
                 # phpunit.xml before phpunit.xml.dist
                 ({"phpunit.xml": config('failOnWarning="true"'), "phpunit.xml.dist": config('failOnRisky="true"')}, (),
                  {"phpunit-warning", "warning"}),
                 ({"ci/strict.xml": config('failOnNotice="true"')}, ("--configuration", "ci/strict.xml"),
                  {"phpunit-warning", "notice"}),
                 ({"ci/phpunit.xml": config('failOnSkipped="true"')}, ("-c", "ci"), {"phpunit-warning", "skipped"}),
                 ({"phpunit.xml": config('failOnPhpunitWarning="false"')}, (), set()),
                 ({"phpunit.xml": config('failOnAllIssues="true"')}, ("--do-not-fail-on-skipped",),
                  {"deprecation", "phpunit-deprecation", "warning", "phpunit-warning", "notice", "risky",
                   "incomplete"}),
                 ({}, ("--fail-on-deprecation", "--do-not-fail-on-phpunit-warning"), {"deprecation"}),
                 ({"phpunit.xml": "<phpunit"}, (), {"phpunit-warning"})]  # PHPUnit says what is wrong with it
        for files, args, expected in cases:
            with self.subTest(files=files, args=args):
                self.assertEqual(self.categories(files, args), expected)


class OptionsAndNarrowingTest(unittest.TestCase):
    @staticmethod
    def refused(call, given):
        failures = []
        call(given, lambda key, message: failures.append(key))
        return failures

    def test_options(self):
        options = Profile().options
        self.assertEqual((options["runner"], options["args"]), ("phpunit", []))
        self.assertIn("composer install", options["install"])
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
        self.assertEqual(narrowing([], Profile(selection={"default": ["--group", "fast"]}))["flags"],
                         ["--group", "fast"])
        for args in (["--filter"], ["--colors"], ["/abs/path"], ["../up"]):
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


# A stand-in runner: records its argv (one argument per line), writes the report files and exits as the case asks.
FAKE_RUNNER = r"""#!/bin/sh
for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_LOG"; done
junit=; while [ $# -gt 0 ]; do case "$1" in --log-junit) junit=$2; shift ;; esac; shift; done
if [ -n "${FAKE_JUNIT+x}" ]; then printf '%s' "$FAKE_JUNIT" > "$junit"; fi
echo "##teamcity[testCount count='1' flowId='1']"
echo "${FAKE_OUTPUT:-}"
exit "${FAKE_EXIT:-0}"
"""


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "needs sh and awk")
class FragmentTest(unittest.TestCase):
    def run_fragment(self, selection, profile=None, runner=True, **env):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name in ("work/repo/vendor/bin", "results/progon", "W", "P"):
            (root / name).mkdir(parents=True)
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
        selection = PhpAdapter().parse_narrowing(["--filter", "it's \"short\" $W", "--group=slow", "tests/My Dir"],
                                                 Profile())
        calls, exit_code, report = self.run_fragment(selection, Profile(args=["--stop-on-defect"]),
                                                     FAKE_OUTPUT="the runner's own line")
        self.assertEqual(calls[:5], ["--log-junit", str(report / "junit.xml"), "--log-events-text",
                                     str(report / "events.txt"), "--teamcity"])
        self.assertEqual(calls[5:], ["--stop-on-defect", "--filter", "it's \"short\" $W", "--group", "slow",
                                     "tests/My Dir"])
        self.assertEqual(exit_code, "0")
        self.assertIn("the runner's own line", (report / "console.log").read_text())  # the console, through the filter
        calls, _, _ = self.run_fragment({"flags": [], "paths": []}, Profile(runner="pest"))
        self.assertEqual(calls[4], "--teamcity")  # vendor/bin/pest, the same way

    def test_exits(self):
        empty = '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites/>\n'
        cases = [({"FAKE_EXIT": "1", "FAKE_JUNIT": empty}, "0"),  # no test selected (PHPUnit, Pest): no test executed
                 ({"FAKE_EXIT": "0", "FAKE_JUNIT": empty}, "0"),
                 ({"FAKE_EXIT": "1", "FAKE_JUNIT": ""}, "1"),  # a crash leaves an empty file: not a selection
                 ({"FAKE_EXIT": "1"}, "1"),  # no report at all
                 ({"FAKE_EXIT": "1", "FAKE_JUNIT": "<testsuites><testsuite><testcase name='a'/>"}, "1"),
                 ({"FAKE_EXIT": "2"}, "2"), ({"FAKE_EXIT": "255", "FAKE_JUNIT": ""}, "255")]
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(self.run_fragment({"flags": [], "paths": []}, **env)[1], expected)
        calls, exit_code, report = self.run_fragment({"flags": [], "paths": []}, runner=False)
        self.assertIsNone(calls)
        self.assertEqual((exit_code, (report / "php-exit.txt").read_text().strip()), ("2", "missing"))
        self.assertIn("vendor/bin/phpunit is not there", (report / "console.log").read_text())


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class InstallTest(unittest.TestCase):
    def test_composer_is_fetched_when_missing_and_installs(self):
        for present in (True, False):
            with self.subTest(present=present):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root)
                fake = "#!/bin/sh\necho \"$0 $*\" >> \"$FAKE_LOG\"\n"
                (root / "bin").mkdir()
                if present:
                    (root / "bin" / "composer").write_text(fake)
                    (root / "bin" / "composer").chmod(0o755)
                # curl -sS -o FILE URL: the fetched composer is the stand-in above
                (root / "bin" / "curl").write_text("#!/bin/sh\necho curl >> \"$FAKE_LOG\"\nprintf '%%s' '%s' > \"$3\"\n"
                                                   % fake.replace("'", "'\\''"))
                (root / "bin" / "curl").chmod(0o755)
                command = PhpAdapter().preparation(Profile(), None)[0]
                env = dict(os.environ, PATH="%s:/usr/bin:/bin" % (root / "bin"), COMPOSER_HOME=str(root / "home"),
                           FAKE_LOG=str(root / "calls"))
                result = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = (root / "calls").read_text().splitlines()
                self.assertEqual("curl" in calls, not present)
                installer = str(root / "bin" / "composer") if present else str(root / "home" / "bin" / "composer")
                self.assertIn("%s install --no-interaction --no-progress" % installer, calls)
        self.assertEqual(PhpAdapter().preparation(Profile(install=""), None), [])


@unittest.skipUnless(shutil.which("awk"), "needs awk")
class ProgressTest(unittest.TestCase):
    """The live progress filter over the real TeamCity consoles: each test once, by its first outcome."""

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
        return {"passed": sum(r[1] for r in counts), "failed": sum(r[2] for r in counts),
                "skipped": sum(r[3] for r in counts)}, [name for _, name in failures]

    def test_phpunit(self):
        data = (FIXTURES / "phpunit-full" / "console.log").read_bytes()
        counts, failures = self.run_filter(data)
        # risky (a testFailed without details) passes; incomplete is a testIgnored: skipped live, `other` in the report
        self.assertEqual(counts, {"passed": 9, "failed": 6, "skipped": 3})
        self.assertEqual(sorted(failures), sorted(r[1] for r in PHPUNIT_FULL if r[2] == "failed"))
        # mid-run: up to the data set five, the tests before it in the class's order
        cut = data[:data.index(b"\n", data.index(b"testFinished name='testHalves with data set \"five\"'")) + 1]
        self.assertEqual(self.run_filter(cut)[0], {"passed": 4, "failed": 3, "skipped": 2})

    def test_pest(self):
        counts, failures = self.run_filter((FIXTURES / "pest-full" / "console.log").read_bytes())
        # todo ends as a plain testFinished: it passes live, the report says todo
        self.assertEqual(counts, {"passed": 7, "failed": 6, "skipped": 2})
        self.assertEqual(sorted(failures), sorted(r[1] for r in PEST_FULL if r[2] == "failed"))


if __name__ == "__main__":
    unittest.main()
