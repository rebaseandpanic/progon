"""The shared JUnit layer (progon.adapters.junit) over real reports of the common dialects.

Every file under tests/fixtures/junit/ is the unmodified output of a real run through progon (shell adapter with
option `junit`, `--keep`) of the sample of the same name under tests/samples/junit-<tool>/; the expected outcomes
follow from what each sample test is written to do:

- maven-nested: Maven 3.9 + Surefire 3.5.2, JUnit 5.11.4, `rerunFailingTestsCount = 1`, with a `@Nested` class:
  Surefire writes the first run of CalcTest into `TEST-sample.CalcTest$Inner.xml` (here `first-run.xml`) and the
  reruns of the failed tests as cases of their own into `TEST-sample.CalcTest.xml` (`rerun.xml`);
- maven-narrow: the same project narrowed by `-Dtest='CalcTest#adds+addFails+flaky+disabled'`, where Surefire writes
  the reruns as `<rerunFailure>` and `<flakyFailure>` inside the cases;
- gradle: Gradle 8.14 (`testLogging` events passed, failed, skipped), no reruns;
- phpunit: PHPUnit 11.5 (`--log-junit`, `--teamcity`), PHP 8.3;
- nextest: cargo-nextest 0.9.152, profile with a JUnit path, `--retries 1`;
- ctest: CMake/CTest 3.31.6 `--output-junit`;
- node, node-load-failure: Node 22 test runner (`--test-reporter=junit`); the second is an earlier run whose only
  argument was a directory, which Node 22 cannot load.

Only `TimeTest` uses synthetic input (marked there).
"""

import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from progon.adapters import junit

FIXTURES = Path(__file__).parent / "fixtures" / "junit"


def by_name(tests):
    return {t["name"]: t for t in tests}


def outcomes(tests):
    return sorted((t["name"], t["status"]) for t in tests)


class SurefireTest(unittest.TestCase):
    def test_reruns_inside_a_case_make_attempts_and_a_flaky_pass(self):
        tests = by_name(junit.parse_file(FIXTURES / "maven-narrow" / "TEST-sample.CalcTest.xml",
                                         suite_from="classname"))
        self.assertEqual(outcomes(tests.values()), [("addFails", "failed"), ("adds", "passed"),
                                                    ("disabled", "skipped"), ("flaky", "passed")])
        self.assertEqual(tests["addFails"]["message"], "one plus two ==> expected: <4> but was: <3>")
        self.assertEqual(tests["addFails"]["extra"]["attempts"], 2)
        self.assertEqual((tests["flaky"]["extra"]["flaky"], tests["flaky"]["extra"]["attempts"]), (True, 2))
        self.assertEqual(tests["disabled"]["message"], "not today")
        self.assertEqual(tests["adds"]["suite"], ["sample.CalcTest"])

    def test_the_frame_of_the_test_class_is_the_location(self):
        sources = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sources)
        (sources / "src/test/java/sample").mkdir(parents=True)
        (sources / "src/test/java/sample/CalcTest.java").write_text("class CalcTest {}\n")
        tests = by_name(junit.parse_file(FIXTURES / "maven-narrow" / "TEST-sample.CalcTest.xml",
                                         locate=junit.java_frame(["src/main/java", "src/test/java"], sources)))
        # Line 21 of CalcTest.java is the assertEquals of addFails; the frames above it are JUnit's.
        self.assertEqual((tests["addFails"]["filePath"], tests["addFails"]["line"]),
                         ("src/test/java/sample/CalcTest.java", 21))
        tests = by_name(junit.parse_file(FIXTURES / "maven-narrow" / "TEST-sample.CalcTest.xml",
                                         locate=junit.java_frame()))
        self.assertEqual((tests["addFails"]["filePath"], tests["addFails"]["line"]), ("sample/CalcTest.java", 21))

    def test_reruns_written_as_cases_of_their_own_stay_separate_results(self):
        files = [FIXTURES / "maven-nested" / name for name in ("first-run.xml", "rerun.xml")]
        tests = junit.parse_files(files, suite_from="classname", locate=junit.java_frame())
        # 8 tests, 4 of them rerun once, written as separate cases: 12 results. The failed first attempt of the flaky
        # test stays a failure (Surefire itself counts it a flake); merging by name could hide an independent failure.
        self.assertEqual(len(tests), 12)
        self.assertEqual(sorted(t["status"] for t in tests if t["name"] == "flaky"), ["failed", "passed"])
        self.assertEqual(sorted(t["status"] for t in tests if t["name"] == "dividesByZero"), ["failed", "failed"])
        divides = next(t for t in tests if t["name"] == "dividesByZero")
        # The error is raised in Calc.divide; the location is the test's own frame that called it.
        self.assertEqual((divides["filePath"], divides["line"], divides["message"]), ("sample/CalcTest.java", 26, "/ by zero"))
        inner = next(t for t in tests if t["name"] == "innerPasses")
        self.assertEqual(inner["suite"], ["sample.CalcTest$Inner"])


class SameNameTest(unittest.TestCase):
    """Cases of one name are never merged."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def write(self, name, text):
        (self.directory / name).write_text(text)
        return self.directory / name

    def test_independent_cases_with_one_name_stay_separate_and_a_failure_stays(self):
        # Synthetic: two reports of one name, as two harness scripts writing the same suite would.
        case = '<testsuite name="it"><testcase classname="it" name="reads">%s</testcase></testsuite>'
        files = [self.write("a.xml", case % '<failure message="expected 2"/>'), self.write("b.xml", case % "")]
        self.assertEqual(outcomes(junit.parse_files(files)), [("reads", "failed"), ("reads", "passed")])

    def test_two_runs_of_one_surefire_class_stay_separate(self):
        # Synthetic, built from the real narrowed report: the same Surefire file twice (two executions of one class),
        # its cases in their own class's suite, so nothing shows a rerun.
        real = (FIXTURES / "maven-narrow" / "TEST-sample.CalcTest.xml").read_text()
        files = [self.write("one.xml", real), self.write("two.xml", real)]
        tests = junit.parse_files(files, suite_from="classname")
        self.assertEqual(len(tests), 8)
        self.assertEqual([t["status"] for t in tests if t["name"] == "addFails"], ["failed", "failed"])


class LocationTest(unittest.TestCase):
    def test_a_locate_hook_overrides_the_case_line_and_location_from_does_not(self):
        path = FIXTURES / "phpunit" / "junit.xml"
        elsewhere = lambda text: ("elsewhere.php", 1)
        old = by_name(junit.parse_file(path, location_from=elsewhere))["testAddFails"]
        self.assertEqual((old["filePath"], old["line"]), ("tests/CalcTest.php", 20))  # the case's own line wins
        new = by_name(junit.parse_file(path, locate=lambda failure: ("elsewhere.php", 1)))["testAddFails"]
        self.assertEqual((new["filePath"], new["line"]), ("elsewhere.php", 1))

    def test_the_output_gives_the_location_when_the_failure_has_none(self):
        failed = by_name(junit.parse_file(FIXTURES / "ctest" / "junit.xml", locate=junit.locate_path_line))["fails"]
        self.assertEqual((failed["filePath"], failed["line"], failed["message"]), ("check.c", 9, "Failed"))

    def test_java_frame_prefers_the_exact_nested_class_and_only_existing_roots(self):
        # Synthetic stack of a failure in a nested class, called through a helper of the outer class.
        text = ("org.opentest4j.AssertionFailedError: x\n\tat sample.CalcTest.helper(CalcTest.java:5)\n"
                "\tat sample.CalcTest$Inner.innerFails(CalcTest.java:60)\n")
        failure = junit.Failure("innerFails()", "sample.CalcTest$Inner", None, text, "")
        sources = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sources)
        self.assertEqual(junit.java_frame()(failure), ("sample/CalcTest.java", 60))
        self.assertEqual(junit.java_frame(["src/test/java"], sources)(failure), ("sample/CalcTest.java", 60))
        (sources / "src/it/java/sample").mkdir(parents=True)
        (sources / "src/it/java/sample/CalcTest.java").write_text("")
        self.assertEqual(junit.java_frame(["src/test/java", "src/it/java"], sources)(failure),
                         ("src/it/java/sample/CalcTest.java", 60))
        outer = junit.Failure("t", "sample.CalcTest", None, text, "")
        self.assertEqual(junit.java_frame()(outer), ("sample/CalcTest.java", 5))
        self.assertIsNone(junit.java_frame()(junit.Failure("t", "other.Test", None, text, "")))


class CopiedTableTest(unittest.TestCase):
    def test_only_rows_naming_a_copied_file_are_read(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / junit.JUNIT_DIR).mkdir()
        shutil.copy(FIXTURES / "ctest" / "junit.xml", directory / junit.JUNIT_DIR / "1.xml")
        (directory / junit.JUNIT_TABLE).write_text("1\treports/junit.xml\n")
        tests, paths = junit.parse_copied(directory)
        self.assertEqual((len(tests), paths), (6, ["reports/junit.xml"]))
        (directory / junit.JUNIT_DIR / "2.xml").symlink_to(FIXTURES / "ctest" / "junit.xml")
        for row in ("../../x\tr.xml", "01\tr.xml", "0\tr.xml", "3\tr.xml", "2\tr.xml", "1"):
            with self.subTest(row=row):
                (directory / junit.JUNIT_TABLE).write_text(row + "\n")
                with self.assertRaises(ValueError):
                    junit.parse_copied(directory)


class JavaFrameTest(unittest.TestCase):
    def test_a_method_named_by_a_sentence(self):
        # Spock names a feature method by its sentence: the frame has spaces before the file
        locate = junit.java_frame()
        failure = types.SimpleNamespace(classname="sample.spock.CalcSpec", text=(
            "Condition not satisfied:\n\tat sample.spock.CalcSpec.add fails(CalcSpec.groovy:14)\n"))
        self.assertEqual(locate(failure), ("sample/spock/CalcSpec.groovy", 14))


class GradleTest(unittest.TestCase):
    def test_classes_and_nested_classes_with_their_outcomes(self):
        tests = junit.parse_dir(FIXTURES / "gradle", "TEST-*.xml", suite_from="classname",
                                locate=junit.java_frame())
        named = by_name(tests)
        self.assertEqual(outcomes(tests), [
            ("[1] 1", "failed"), ("[2] 2", "passed"), ("addFails()", "failed"), ("adds()", "passed"),
            ("disabled()", "skipped"), ("dividesByZero()", "failed"), ("flaky()", "failed"),
            ("innerPasses()", "passed")])
        self.assertEqual(named["innerPasses()"]["suite"], ["sample.CalcTest$Inner"])
        self.assertEqual(named["dividesByZero()"]["message"], "java.lang.ArithmeticException: / by zero")
        self.assertEqual((named["addFails()"]["filePath"], named["addFails()"]["line"]), ("sample/CalcTest.java", 21))
        self.assertNotIn("message", named["disabled()"])  # Gradle writes a bare <skipped/>


class PhpunitTest(unittest.TestCase):
    def setUp(self):
        self.tests = by_name(junit.parse_file(FIXTURES / "phpunit" / "junit.xml", locate=junit.locate_path_line))

    def test_the_assertion_lines_are_the_message_not_the_test_id(self):
        self.assertEqual(self.tests["testAddFails"]["message"],
                         "one plus two\nFailed asserting that 3 is identical to 4.")
        self.assertEqual(self.tests["testDividesByZero"]["message"], "DivisionByZeroError: Division by zero")

    def test_the_failure_location_is_the_assertion_line_inside_the_snapshot(self):
        located = {name: (t.get("filePath"), t.get("line")) for name, t in self.tests.items()}
        self.assertEqual(located["testAddFails"], ("tests/CalcTest.php", 22))  # not the method's line 20
        self.assertEqual(located["testDividesByZero"], ("src/Calc.php", 16))
        self.assertEqual(located["testAdds"], ("tests/CalcTest.php", 15))  # a passed test keeps the case's own

    def test_outcomes_and_suites_with_a_data_provider(self):
        self.assertEqual(outcomes(self.tests.values()), [
            ("testAddFails", "failed"), ("testAdds", "passed"), ("testDividesByZero", "failed"),
            ("testIncomplete", "skipped"), ('testPositive with data set "one"', "failed"),
            ('testPositive with data set "two"', "passed"), ("testSkipped", "skipped")])
        self.assertEqual(self.tests["testAdds"]["suite"], ["Sample\\Tests\\CalcTest"])
        self.assertEqual(self.tests['testPositive with data set "two"']["suite"], ["Sample\\Tests\\CalcTest::testPositive"])


class NextestTest(unittest.TestCase):
    def setUp(self):
        self.tests = by_name(junit.parse_file(FIXTURES / "nextest" / "junit.xml", locate=junit.locate_path_line))

    def test_outcomes_retries_and_the_ignored_test_left_out(self):
        # The #[ignore] test is not in nextest's JUnit report at all.
        self.assertEqual(outcomes(self.tests.values()), [
            ("tests::add_fails", "failed"), ("tests::adds", "passed"), ("tests::divides_by_zero", "failed"),
            ("tests::flaky", "passed"), ("tests::panics_as_expected", "passed")])
        self.assertEqual(self.tests["tests::add_fails"]["extra"]["attempts"], 2)
        self.assertEqual(self.tests["tests::flaky"]["extra"]["flaky"], True)
        self.assertEqual(self.tests["tests::flaky"]["rawStatus"], "flaky")

    def test_the_assertion_follows_the_panic_header_and_the_panic_is_the_location(self):
        failed = self.tests["tests::add_fails"]
        self.assertEqual(failed["message"], "assertion `left == right` failed: one plus two\n  left: 3\n right: 4")
        self.assertEqual((failed["filePath"], failed["line"]), ("src/lib.rs", 20))
        self.assertEqual(self.tests["tests::divides_by_zero"]["message"], "attempt to divide by zero")


class CtestTest(unittest.TestCase):
    def test_disabled_and_skipped_tests_and_failures_with_their_output(self):
        tests = by_name(junit.parse_file(FIXTURES / "ctest" / "junit.xml"))
        self.assertEqual(outcomes(tests.values()), [("crashes", "failed"), ("disabled", "skipped"),
                                                   ("fails", "failed"), ("hangs", "failed"), ("passes", "passed"),
                                                   ("skips", "skipped")])
        # CTest marks a DISABLED test only with status="disabled", no <skipped> element.
        self.assertEqual((tests["disabled"]["rawStatus"], tests["disabled"]["message"]), ("disabled", "disabled"))
        self.assertEqual(tests["skips"]["message"], "SKIP_RETURN_CODE=77")
        self.assertEqual((tests["hangs"]["message"], tests["crashes"]["message"]), ("Timeout", "SEGFAULT"))
        self.assertEqual(tests["fails"]["extra"]["output"], "check.c:9: expected 4, got 3")


class NodeTest(unittest.TestCase):
    def test_todo_passes_and_nested_suites(self):
        tests = by_name(junit.parse_file(FIXTURES / "node" / "junit.xml", locate=junit.locate_path_line,
                                         default_suite="test/calc.test.js"))
        self.assertEqual(outcomes(tests.values()), [("add fails", "failed"), ("adds", "passed"),
                                                   ("inner passes", "passed"), ("skipped", "skipped"),
                                                   ("throws", "failed"), ("todo", "passed")])
        # A failing todo test does not fail a Node run ("fail 2" in its own count); it passes as a TAP TODO does.
        self.assertEqual((tests["todo"]["rawStatus"], tests["todo"]["message"]), ("todo", "later"))
        self.assertNotIn("trace", tests["todo"])
        self.assertEqual(tests["skipped"]["message"], "not today")
        self.assertEqual(tests["inner passes"]["suite"], ["outer"])
        self.assertEqual(tests["adds"]["suite"], ["test/calc.test.js"])
        self.assertEqual((tests["add fails"]["filePath"], tests["add fails"]["line"]), ("test/calc.test.js", 11))
        self.assertEqual((tests["throws"]["filePath"], tests["throws"]["line"]), ("test/calc.test.js", 15))

    def test_a_file_that_cannot_load_is_a_failed_test(self):
        tests = junit.parse_file(FIXTURES / "node-load-failure" / "junit.xml")
        self.assertEqual(outcomes(tests), [("test", "failed")])


class TimeTest(unittest.TestCase):
    def test_locale_formatted_times(self):
        # Synthetic: times as some Surefire versions wrote them under a non-English locale.
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "report.xml"
        path.write_text('<testsuite name="s"><testcase name="a" time="0,25"/><testcase name="b" time="1,234.5"/>'
                        '<testcase name="c" time="soon"/></testsuite>')
        self.assertEqual([t["duration"] for t in junit.parse_file(path)], [250, 1234500, 0])


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class ProgressProgramTest(unittest.TestCase):
    """The progress filter built from rules, over the real consoles of the samples. The rules are the input here."""

    def run_filter(self, rules, console, **kwargs):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(junit.progress_program(rules, **kwargs))
        text = console if isinstance(console, bytes) else (FIXTURES / console).read_bytes()
        out = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=text,
                             capture_output=True, check=True)
        self.assertEqual(out.stdout, text)  # every line passes through unchanged
        counts = [l.split("\t") for l in (directory / "counts.tsv").read_text().splitlines()]
        failures_file = directory / "failures.tsv"
        failures = failures_file.read_text().splitlines() if failures_file.exists() else []
        return counts, failures

    def test_nextest_lines_counted_once_without_the_retried_attempts_and_the_recap(self):
        counter = r"\[[^]]*\] \([0-9]+/[0-9]+\) "
        rules = [junit.ProgressRule(r"^ *(TRY [0-9]+ )?PASS " + counter, "pass", head=".*" + counter, separator=" "),
                 junit.ProgressRule(r"^ *(TRY [0-9]+ )?(FAIL|SIGSEGV|SIGABRT|TIMEOUT) " + counter, "fail",
                                    head=".*" + counter, separator=" ")]
        counts, failures = self.run_filter(rules, "nextest/console.log")
        self.assertEqual(counts, [["sample", "3", "2", "0", "-"]])
        self.assertEqual(failures, ["sample\ttests::add_fails", "sample\ttests::divides_by_zero"])

    def test_teamcity_messages_with_nested_suites(self):
        def rule(message, kind):
            return junit.ProgressRule(r"^##teamcity\[%s name='" % message, kind,
                                      head=r"##teamcity\[%s name='" % message, tail="'.*")
        rules = [rule("testSuiteStarted", "suite-start"), rule("testSuiteFinished", "suite-end"),
                 rule("testFailed", "fail"), rule("testIgnored", "skip"), rule("testFinished", "pass")]
        counts, failures = self.run_filter(rules, "phpunit/console.log")
        self.assertEqual(counts, [["CLI Arguments", "0", "0", "0", "1"],
                                  ["Sample\\Tests\\CalcTest", "1", "2", "2", "1"],
                                  ["testPositive", "1", "1", "0", "1"]])
        self.assertEqual(failures, ["Sample\\Tests\\CalcTest\ttestAddFails",
                                    "Sample\\Tests\\CalcTest\ttestDividesByZero",
                                    'testPositive\ttestPositive with data set "one"'])

    def test_gradle_test_logging_lines(self):
        rules = [junit.ProgressRule(r"^[^ ].* > .* %s$" % word, kind, tail=" " + word, separator=" > ")
                 for word, kind in (("PASSED", "pass"), ("FAILED", "fail"), ("SKIPPED", "skip"))]
        counts, failures = self.run_filter(rules, "gradle/console.log")
        self.assertEqual(counts, [["CalcTest", "3", "4", "1", "-"]])
        self.assertEqual(failures, ["CalcTest\taddFails()", "CalcTest\tflaky()", "CalcTest\tpositive(int) > [1] 1",
                                    "CalcTest\tdividesByZero()"])

    def test_ctest_lines_with_a_default_suite(self):
        head = r" *[0-9]+/[0-9]+ Test +#[0-9]+: "
        rules = [junit.ProgressRule("^" + head + r".* Passed ", "pass", head=head, tail=r" \.+.*"),
                 junit.ProgressRule("^" + head + r".*\*\*\*(Skipped|Not Run)", "skip", head=head, tail=r" \.+.*"),
                 junit.ProgressRule("^" + head + r".*\*\*\*", "fail", head=head, tail=r" \.+.*")]
        counts, failures = self.run_filter(rules, "ctest/console.log", default_suite="ctest")
        self.assertEqual(counts, [["ctest", "1", "3", "2", "-"]])
        self.assertEqual(failures, ["ctest\tfails", "ctest\tcrashes", "ctest\thangs"])

    def test_failed_tries_settle_in_the_order_they_first_failed(self):
        # `for (k in array)` has no order: the failures file must keep the run's, whatever the awk
        rules = [junit.ProgressRule(r"^TRY ", "attempt", head="TRY "), junit.ProgressRule(r"^PASS ", "pass", head="PASS "),
                 junit.ProgressRule(r"^SETTLE$", "settle")]
        names = ["zeta", "alpha", "mid", "b2", "b10", "omega", "kappa", "a", "delta", "y", "x", "beta"]
        lines = ["TRY %s" % n for n in names] + ["TRY zeta", "PASS mid", "SETTLE", "TRY late", "TRY early"]
        _, failures = self.run_filter(rules, ("\n".join(lines) + "\n").encode())  # late, early: settled at the end
        self.assertEqual(failures, ["tests\t%s" % n for n in names if n != "mid"] + ["tests\tlate", "tests\tearly"])

    def test_an_unknown_rule_kind_is_refused(self):
        with self.assertRaises(ValueError):
            junit.ProgressRule("^x", "maybe")


if __name__ == "__main__":
    unittest.main()
