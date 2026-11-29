"""JVM adapter: real runs of tests/samples/jvm-gradle (Gradle 9, JUnit Jupiter 6, Kotest 6, test-retry) and
tests/samples/jvm-maven (Maven 3, Surefire and Failsafe 3, JUnit Jupiter 6, Spock 2.5) through progon.

The expectations follow from what each sample test is written to do (the comments in the samples), not from the
reports: a test that fails does so at its assert, with a marker of its own; `flaky` fails on its first attempt and
passes on its retry; `addFails` fails on every attempt; the twin module has a test class of the same name as core's.
The scenarios the e2e profiles add (e2e/.progon/jvm-*.toml) are named in the fixtures: a test source that does not
compile (Java, Kotlin, Groovy), a filter of the project's own that matches nothing, a flaky test over the project's
limit, a test JVM that exits.
"""

import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path

from progon import model
from progon.adapters import jvm
from progon.adapters.jvm import JvmAdapter
from progon.errors import UsageError
from progon.summary import verdict

FIXTURES = Path(__file__).parent / "fixtures" / "jvm"
SAMPLES = Path(__file__).parent / "samples"


def selection_of(sample, build, workdir=".", root=None):
    selection = {"build": build}
    JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir=workdir), selection, root or SAMPLES / sample)
    return selection


def collect_all(fixture, build=None, sample=None):
    build = build or fixture.split("-")[0]
    return JvmAdapter().collect(FIXTURES / fixture, {}, selection_of(sample or "jvm-" + build, build))


def collect(fixture, build=None, sample=None):
    return collect_all(fixture, build, sample)[0]


def outcomes(tests):
    return sorted((t["suite"][0], t["name"], t["status"]) for t in tests)


def places(tests):
    return {(t["suite"][0], t["name"]): (t.get("filePath"), t.get("line")) for t in tests if t["status"] == model.FAILED}


def has_marker(text, marker):
    """The marker as a word of its own: `e2e-spock` is not in `e2e-spock-where`."""
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(marker), text or "") is not None


def report(tests, stages=()):
    data = model.new_report({"run_id": "r", "project": "p", "kind": "k", "vm": "vm1", "adapter": "jvm"})
    data["results"]["tests"] = tests
    data["stages"] = list(stages)
    return data


CORE = "core/src/test/java/sample/CalcTest.java"
TWIN = "twin/src/test/java/sample/CalcTest.java"
GRADLE_MARKERS = {
    ("sample.CalcTest", "addFails()"): "e2e-add", ("sample.CalcTest", "[2] 2"): "e2e-param",
    ("sample.CalcTest$Inner", "innerFails()"): "e2e-inner", ("sample.deep.DeepTest", "deepFails()"): "e2e-deep",
    ("sample.kt.CalcSpec", "add fails"): "e2e-kotest", ("sample.kt.CalcSpec", "nested fails"): "e2e-kotest-nested"}
GRADLE_TWIN = {"adds()": "e2e-twin-adds", "twinFails()": "e2e-twin"}
MAVEN_MARKERS = {
    ("sample.CalcTest", "addFails"): "e2e-add", ("sample.CalcTest", "positive(int)[2]"): "e2e-param",
    ("sample.CalcTest$Inner", "innerFails"): "e2e-inner", ("sample.spock.CalcSpec", "add fails"): "e2e-spock",
    ("sample.spock.CalcSpec", "doubles 3"): "e2e-spock-where"}
MAVEN_TWIN = {"adds": "e2e-twin-adds", "twinFails": "e2e-twin"}


def check_markers(case, tests, markers, twin):
    """Every failed test carries its own marker (the twin module's `sample.CalcTest` its own), and every marker is
    found: an empty list does not pass."""
    seen = set()
    for test in tests:
        if test["status"] != model.FAILED or test["name"] == "(build)":
            continue
        key = (test["suite"][0], test["name"])
        wanted = twin[test["name"]] if test.get("filePath") == TWIN else markers[key]
        with case.subTest(test=key, file=test.get("filePath")):
            case.assertTrue(has_marker(test["message"], wanted), test["message"])
        seen.add(wanted)
    case.assertEqual(seen, set(markers.values()) | set(twin.values()))


class GradleCollectTest(unittest.TestCase):
    """jvm-gradle, the whole build: core (JUnit, a retried flaky test, a parameterized test, a nested class, the
    project's own filter and system property), twin, libs/deep, kt (Kotest)."""

    def setUp(self):
        self.tests = collect("gradle-unit")

    def test_every_test_once_with_its_outcome(self):
        P, F, S = model.PASSED, model.FAILED, model.SKIPPED
        self.assertEqual(outcomes(self.tests), sorted([
            ("sample.CalcTest", "adds()", P), ("sample.CalcTest", "addFails()", F), ("sample.CalcTest", "skipped()", S),
            ("sample.CalcTest", "flaky()", P), ("sample.CalcTest", "[1] 1", P), ("sample.CalcTest", "[2] 2", F),
            ("sample.CalcTest", "modeFromTheBuild()", P), ("sample.CalcTest$Inner", "innerFails()", F),
            ("sample.SlowTest", "slow()", P),
            ("sample.CalcTest", "adds()", F), ("sample.CalcTest", "twinFails()", F),  # twin's
            ("sample.deep.DeepTest", "deepPasses()", P), ("sample.deep.DeepTest", "deepFails()", F),
            ("sample.kt.CalcSpec", "adds", P), ("sample.kt.CalcSpec", "add fails", F), ("sample.kt.CalcSpec", "skipped", S),
            ("sample.kt.CalcSpec", "nested fails", F)]))
        # the project's own filter is kept: ExcludedTest, which fails if it runs, is not there

    def test_each_failure_at_its_assert_in_its_own_module(self):
        self.assertEqual(places(self.tests), {
            ("sample.CalcTest", "addFails()"): (CORE, 21), ("sample.CalcTest", "[2] 2"): (CORE, 43),
            ("sample.CalcTest$Inner", "innerFails()"): (CORE, 55),
            ("sample.CalcTest", "adds()"): (TWIN, 12), ("sample.CalcTest", "twinFails()"): (TWIN, 17),
            ("sample.deep.DeepTest", "deepFails()"): ("libs/deep/src/test/java/sample/deep/DeepTest.java", 16),
            ("sample.kt.CalcSpec", "add fails"): ("kt/src/test/kotlin/sample/kt/CalcSpec.kt", 14),
            ("sample.kt.CalcSpec", "nested fails"): ("kt/src/test/kotlin/sample/kt/CalcSpec.kt", 24)})

    def test_each_failure_with_its_own_marker_on_its_first_message_line(self):
        check_markers(self, [dict(t, message="".join((t.get("message") or "").splitlines()[:1])) for t in self.tests],
                      GRADLE_MARKERS, GRADLE_TWIN)

    def test_a_retried_test_is_flaky_and_one_failing_every_time_a_failure_with_its_attempts(self):
        core = {t["name"]: t for t in self.tests if t["suite"] == ["sample.CalcTest"] and t.get("filePath") != TWIN}
        self.assertEqual((core["flaky()"]["rawStatus"], core["flaky()"]["extra"]["flaky"], core["flaky()"]["extra"]["attempts"]),
                         ("flaky", True, 2))
        self.assertEqual((core["addFails()"]["status"], core["addFails()"]["extra"]["attempts"]), (model.FAILED, 2))

    def test_skips_without_a_reason_where_gradle_writes_none(self):
        skipped = sorted((t["suite"][0], t["name"], t.get("message")) for t in self.tests if t["status"] == model.SKIPPED)
        self.assertEqual(skipped, [("sample.CalcTest", "skipped()", None), ("sample.kt.CalcSpec", "skipped", None)])


class MavenCollectTest(unittest.TestCase):
    """jvm-maven, the whole build: core (JUnit; Surefire reruns a failed test once), twin, spock (Spock 2)."""

    def setUp(self):
        self.tests = collect("maven-unit")

    def test_every_test_once_with_its_outcome(self):
        P, F, S = model.PASSED, model.FAILED, model.SKIPPED
        self.assertEqual(outcomes(self.tests), sorted([
            ("sample.CalcTest", "adds", P), ("sample.CalcTest", "addFails", F), ("sample.CalcTest", "skipped", S),
            ("sample.CalcTest", "flaky", P), ("sample.CalcTest", "positive(int)[1]", P),
            ("sample.CalcTest", "positive(int)[2]", F), ("sample.CalcTest$Inner", "innerFails", F),
            ("sample.SlowTest", "slow", P),
            ("sample.CalcTest", "adds", F), ("sample.CalcTest", "twinFails", F),  # twin's
            ("sample.spock.CalcSpec", "adds two numbers", P), ("sample.spock.CalcSpec", "add fails", F),
            ("sample.spock.CalcSpec", "skipped", S), ("sample.spock.CalcSpec", "doubles 2", P),
            ("sample.spock.CalcSpec", "doubles 3", F),
            # Surefire writes the data-driven feature itself as a case, once per run of the class (the rerun in a
            # report with a retried test): one result
            ("sample.spock.CalcSpec", "doubles #value", P)]))

    def test_each_failure_at_its_assert_in_its_own_module(self):
        spock = "spock/src/test/groovy/sample/spock/CalcSpec.groovy"
        self.assertEqual(places(self.tests), {
            ("sample.CalcTest", "addFails"): (CORE, 21), ("sample.CalcTest", "positive(int)[2]"): (CORE, 43),
            ("sample.CalcTest$Inner", "innerFails"): (CORE, 50),
            ("sample.CalcTest", "adds"): (TWIN, 12), ("sample.CalcTest", "twinFails"): (TWIN, 17),
            ("sample.spock.CalcSpec", "add fails"): (spock, 14), ("sample.spock.CalcSpec", "doubles 3"): (spock, 25)})

    def test_each_failure_with_its_own_marker(self):
        # JUnit's marker is on the first line; Spock's first line is its own ("Condition not satisfied:")
        junit_only = [dict(t, message="".join((t.get("message") or "").splitlines()[:1])) if t["suite"] != ["sample.spock.CalcSpec"]
                      else t for t in self.tests]
        check_markers(self, junit_only, MAVEN_MARKERS, MAVEN_TWIN)

    def test_skip_reasons_of_each_framework_in_their_own_class(self):
        skipped = sorted((t["suite"][0], t["name"], t.get("message")) for t in self.tests if t["status"] == model.SKIPPED)
        self.assertEqual(skipped, [("sample.CalcTest", "skipped", "not today"),
                                   ("sample.spock.CalcSpec", "skipped", "not this week")])

    def test_retries(self):
        core = {t["name"]: t for t in self.tests if t["suite"] == ["sample.CalcTest"] and t.get("filePath") != TWIN}
        self.assertEqual((core["flaky"]["rawStatus"], core["flaky"]["extra"]["flaky"], core["flaky"]["extra"]["attempts"]),
                         ("flaky", True, 2))
        self.assertEqual((core["addFails"]["status"], core["addFails"]["extra"]["attempts"]), (model.FAILED, 2))


def build_failure_of(case, tests, module, path, line):
    """The one `(build)` failure: its module, file, line and status from the compiler, and a message that names the
    place and says something (the wording is the compiler's)."""
    broken = [t for t in tests if t["name"] == "(build)"]
    case.assertEqual([(t["suite"], t["filePath"], t["line"], t["rawStatus"], t["status"]) for t in broken],
                     [([module], path, line, "build-failed", model.FAILED)])
    first = broken[0]["message"].splitlines()[0]
    case.assertTrue(first.startswith("%s:%d: " % (path, line)) and len(first) > len("%s:%d: " % (path, line)), first)


class OutcomesTest(unittest.TestCase):
    def test_integration_tests_join_the_unit_tests(self):
        tests = collect("maven-verify")
        it = sorted((t["name"], t["status"], t.get("filePath"), t.get("line")) for t in tests
                    if t["suite"] == ["sample.CalcIT"])
        self.assertEqual(it, [("integrates", model.PASSED, None, None),
                              ("integrationFails", model.FAILED, "core/src/test/java/sample/CalcIT.java", 16)])
        self.assertTrue(has_marker([t for t in tests if t["name"] == "integrationFails"][0]["message"], "e2e-it"))

    def test_a_build_failing_in_one_module_keeps_the_others_results(self):
        for fixture, build in (("gradle-partial", "gradle"), ("maven-partial", "maven")):
            with self.subTest(build=build):
                tests, stages, _ = collect_all(fixture)
                build_failure_of(self, tests, "twin", "twin/src/test/java/sample/Broken.java", 5)
                self.assertIn(("sample.CalcTest", "addFails" + ("()" if build == "gradle" else ""), model.FAILED),
                              outcomes(tests))
                self.assertFalse([t for t in tests if t.get("filePath") == TWIN])  # twin's tests did not run
                self.assertEqual(stages, [])  # the compilation is explained by its (build) failure
                self.assertEqual(verdict(report(tests, stages))[1], "FAILED")

    def test_a_kotlin_or_groovy_source_that_does_not_compile_is_the_runs_only_failure(self):
        for fixture, module, path, line in (
                ("gradle-ktbroken", "kt", "kt/src/test/kotlin/sample/kt/Broken.kt", 4),
                ("maven-groovybroken", "spock", "spock/src/test/groovy/sample/spock/Broken.groovy", 6)):
            with self.subTest(fixture=fixture):
                tests, stages, _ = collect_all(fixture)
                build_failure_of(self, tests, module, path, line)
                self.assertEqual(len(tests), 1)
                self.assertEqual(stages, [])
                self.assertEqual(verdict(report(tests, stages))[1], "FAILED")

    def test_a_step_failing_for_another_reason_is_a_failed_stage_next_to_the_other_results(self):
        for fixture, words in (("gradle-stalefilter", "No tests found for given includes"),
                               ("maven-flakes", "failOnFlakeCount is set to 1"),
                               ("maven-crash", "The forked VM terminated")):
            with self.subTest(fixture=fixture):
                tests, stages, _ = collect_all(fixture)
                self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
                self.assertIn(words, stages[0]["reason"])
                self.assertIn(("sample.CalcTest", "addFails" + ("()" if fixture.startswith("gradle") else ""),
                               model.FAILED), outcomes(tests))
                self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_narrowed_to_a_method_of_one_module(self):
        for fixture, name in (("gradle-narrow", "adds()"), ("maven-narrow", "adds"),
                              ("gradle-tasks", "adds()")):  # core's adds; twin narrowed to a method it lacks
            with self.subTest(fixture=fixture):
                tests = collect(fixture)
                self.assertEqual(outcomes(tests), [("sample.CalcTest", name, model.PASSED)])  # not twin's adds
                self.assertEqual([t.get("filePath") for t in tests], [None])
                self.assertEqual(verdict(report(tests))[1], "GREEN")

    def test_one_integration_test_selected(self):
        tests = collect("maven-it")
        self.assertEqual(outcomes(tests), [("sample.CalcIT", "integrationFails", model.FAILED)])

    def test_a_selection_that_matches_nothing_is_no_test_executed(self):
        # twin's method of a name only core has; two tasks narrowed to a method none has; the project's own filter
        # and progon's that together match nothing; a unit test that is not there, with Failsafe in the goals
        for fixture in ("gradle-nomatch", "gradle-tasks-nomatch", "gradle-stalenarrow", "maven-nomatch", "maven-absent"):
            with self.subTest(fixture=fixture):
                tests, stages, _ = collect_all(fixture)
                self.assertEqual((tests, stages), ([], []))
                self.assertEqual(verdict(report(tests))[1], "NOT GREEN (no test executed)")

    def test_a_build_that_fails_before_its_tests_has_no_result_of_its_own(self):
        # the runner then fails the test stage: the command exited 1 without a failing test (an infrastructure failure)
        for fixture in ("gradle-confbad", "maven-confbad"):
            with self.subTest(fixture=fixture):
                self.assertEqual(collect_all(fixture)[:2], ([], []))


class PlaceTest(unittest.TestCase):
    """Which module owns a report, and the file a frame names in it."""

    FRAME = types.SimpleNamespace(classname="sample.CalcTest", text="\tat sample.CalcTest.adds(CalcTest.java:12)")

    def test_the_root_project_and_a_module_with_one_class_name(self):
        sources = jvm.Sources(["src/test/java/sample/CalcTest.java", "twin/src/test/java/sample/CalcTest.java"], "app/")
        self.assertEqual(sources.module_of("./build/test-results/test/TEST-sample.CalcTest.xml"), "")
        self.assertEqual(sources.module_of("./twin/build/test-results/test/TEST-sample.CalcTest.xml"), "twin")
        self.assertEqual(sources.locate("")(self.FRAME), ("app/src/test/java/sample/CalcTest.java", 12))
        self.assertEqual(sources.locate("twin")(self.FRAME), ("app/twin/src/test/java/sample/CalcTest.java", 12))

    def test_a_nested_module_is_its_own_and_another_modules_file_never_taken(self):
        sources = jvm.Sources(["lib/src/test/java/sample/CalcTest.java", "lib/sub/src/test/java/sample/CalcTest.java",
                               "other/src/test/java/sample/OnlyHere.java"], "")
        self.assertEqual(sources.module_of("./lib/sub/target/surefire-reports/TEST-x.xml"), "lib/sub")
        self.assertEqual(sources.module_of("./lib/target/surefire-reports/TEST-x.xml"), "lib")
        self.assertEqual(sources.locate("lib/sub")(self.FRAME), ("lib/sub/src/test/java/sample/CalcTest.java", 12))
        only = types.SimpleNamespace(classname="sample.OnlyHere", text="\tat sample.OnlyHere.t(OnlyHere.java:3)")
        self.assertEqual(sources.locate("lib")(only), ("sample/OnlyHere.java", 3))  # not other's file
        # no module known: the one file of that package path, else the package path
        self.assertEqual(sources.locate(None)(only), ("other/src/test/java/sample/OnlyHere.java", 3))
        self.assertEqual(sources.locate(None)(self.FRAME), ("sample/CalcTest.java", 12))

    def test_a_kotlin_file_outside_its_package_directory(self):
        sources = jvm.Sources(["src/test/kotlin/CalcSpec.kt"], "")
        frame = types.SimpleNamespace(classname="sample.kt.CalcSpec", text="\tat sample.kt.CalcSpec.t(CalcSpec.kt:7)")
        self.assertEqual(sources.locate("")(frame), ("src/test/kotlin/CalcSpec.kt", 7))

    def test_a_report_of_the_root_project_through_the_snapshot_and_the_collection(self):
        # a copy of twin's real report as the root project's, in a workdir `app` whose twin module has the class too
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for path in ("app/src/test/java/sample/CalcTest.java", "app/twin/src/test/java/sample/CalcTest.java"):
            (root / path).parent.mkdir(parents=True)
            (root / path).write_text("class CalcTest {}\n")
        results = root / "results"
        (results / "junit").mkdir(parents=True)
        rows = (FIXTURES / "gradle-unit" / "junit.tsv").read_text().splitlines()
        number = next(r.split("\t")[0] for r in rows if r.split("\t")[1].startswith("./twin/"))
        shutil.copy(FIXTURES / "gradle-unit" / "junit" / (number + ".xml"), results / "junit" / "1.xml")
        (results / "junit.tsv").write_text("1\t./build/test-results/test/TEST-sample.CalcTest.xml\n")
        selection = selection_of(None, "gradle", workdir="app", root=root)
        tests, _, _ = JvmAdapter().collect(results, {}, selection)
        self.assertEqual(places(tests), {("sample.CalcTest", "adds()"): ("app/src/test/java/sample/CalcTest.java", 12),
                                         ("sample.CalcTest", "twinFails()"): ("app/src/test/java/sample/CalcTest.java", 17)})


class MergeTest(unittest.TestCase):
    def test_passed_cases_of_one_name_are_one_result_only_in_a_report_with_a_retry(self):
        retried = model.new_test("r", model.FAILED, ["C"], extra={"attempts": 2})
        passed = [model.new_test("[1] 1", model.PASSED, ["C"]), model.new_test("[1] 1", model.PASSED, ["C"])]
        mixed = [model.new_test("x", model.FAILED, ["C"]), model.new_test("x", model.PASSED, ["C"])]
        self.assertEqual(len(jvm.merge_passed_reruns(passed + [retried])), 2)
        self.assertEqual(len(jvm.merge_passed_reruns(passed)), 2)  # two dynamic tests of one display name
        self.assertEqual(len(jvm.merge_passed_reruns(mixed + [retried])), 3)  # a pass never hides a failure


class ConsoleTest(unittest.TestCase):
    def console(self, text):
        path = Path(tempfile.mkdtemp()) / "stream.log"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_text(text)
        return jvm.read_console(path)

    def test_failed_steps_and_what_explains_them(self):
        gradle = ("* What went wrong:\nExecution failed for task ':a:test'.\n> There were failing tests. See the report\n\n"
                  "* What went wrong:\nExecution failed for task ':b:compileTestJava'.\n> Compilation failed\n\n"
                  "* What went wrong:\nCould not resolve all files for configuration ':c:testRuntimeClasspath'.\n"
                  "> Could not find x:y:1.\n")
        tests, stages = self.console(gradle)
        self.assertEqual(tests, [])
        # without a compiler's error line the compilation is a failed step of its own
        self.assertEqual([s["reason"] for s in stages], [
            "Execution failed for task ':b:compileTestJava'. > Compilation failed",
            "Could not resolve all files for configuration ':c:testRuntimeClasspath'. > Could not find x:y:1."])
        tests, stages = self.console(gradle + "\n/work/repo/b/src/test/java/p/X.java:3: error: oops\n")
        self.assertEqual([t["filePath"] for t in tests], ["b/src/test/java/p/X.java"])
        self.assertEqual(len(stages), 1)
        maven = ("[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.1:test (default-test) "
                 "on project a: There are test failures.\n"
                 "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.1:test (default-test) "
                 "on project b: \n[ERROR] \n[ERROR] See /work/repo/b/target/surefire-reports for it.\n"
                 "[ERROR] There was a timeout in the fork\n[ERROR] -> [Help 1]\n")
        self.assertEqual([s["reason"].rsplit(": ", 1)[-1] for s in self.console(maven)[1]],
                         ["There was a timeout in the fork"])

    def test_a_failure_maven_only_logs_is_kept_without_a_failed_test(self):
        _, stages = self.console("[ERROR] There was a timeout in the fork\n")
        self.assertEqual(stages, [{"reason": "There was a timeout in the fork", "logged": True}])


class ProgressTest(unittest.TestCase):
    """The progress filter over the real consoles of the runs, as far as a given line: what `progon status` shows."""

    def run_filter(self, fixture, until=None):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(JvmAdapter().progress_awk())
        lines = (FIXTURES / fixture / "stream.log").read_text().splitlines(True)
        if until is not None:
            lines = lines[:next(i for i, l in enumerate(lines) if until in l) + 1]
        text = "".join(lines)
        out = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=text,
                             capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout, text)  # every line passes through unchanged
        counts = {l.split("\t")[0]: l.split("\t")[1:] for l in (directory / "counts.tsv").read_text().splitlines()}
        failures_file = directory / "failures.tsv"
        return counts, failures_file.read_text().splitlines() if failures_file.exists() else []

    def test_gradle_per_test_the_retry_outcome_last_and_modules_apart(self):
        counts, failures = self.run_filter("gradle-unit", until="PROGON-TEST FAILURE :core:test sample.CalcTest > flaky()")
        self.assertIn("sample.CalcTest (:core:test)\tflaky()", failures)  # failed, for now
        counts, failures = self.run_filter("gradle-unit")
        self.assertNotIn("sample.CalcTest (:core:test)\tflaky()", failures)  # its retry passed
        self.assertEqual(counts["sample.CalcTest (:core:test)"], ["4", "2", "1", "-"])
        self.assertEqual(counts["sample.CalcTest (:twin:test)"], ["0", "2", "0", "-"])
        self.assertEqual(sorted(failures), sorted([
            "sample.CalcTest (:core:test)\taddFails()", "sample.CalcTest (:core:test)\tpositive(int)[2]",
            "sample.CalcTest$Inner (:core:test)\tinnerFails()", "sample.CalcTest (:twin:test)\ttwinFails()",
            "sample.CalcTest (:twin:test)\tadds()", "sample.deep.DeepTest (:libs:deep:test)\tdeepFails()",
            "sample.kt.CalcSpec (:kt:test)\tadd fails", "sample.kt.CalcSpec (:kt:test)\tnested fails"]))

    def test_maven_per_class_of_each_module_the_rerun_moving_its_passes(self):
        core, twin, spock = "sample.CalcTest (core)", "sample.CalcTest (twin)", "sample.spock.CalcSpec (spock)"
        # core's class done: 2 passed, 4 failed (flaky's first attempt among them), 1 skipped
        counts, failures = self.run_filter("maven-unit", until="sample.CalcTest.innerFails -- Time elapsed: 0 s")
        self.assertEqual(counts[core], ["2", "4", "1", "1"])
        self.assertEqual(sorted(failures), sorted("%s\t%s" % (core, n) for n in
                                                  ("addFails", "flaky", "positive(int)[2]", "innerFails")))
        # its rerun passed flaky: 3 passed, 3 failed, and flaky is out of the failures
        counts, failures = self.run_filter("maven-unit", until="[INFO] --- surefire:3.6.1:test (default-test) @ twin")
        self.assertEqual(counts[core], ["3", "3", "1", "1"])
        self.assertNotIn("%s\tflaky" % core, failures)
        # twin's class of the same name is a suite of its own; core's stays as it was
        counts, failures = self.run_filter("maven-unit", until="[ERROR] Tests run: 2, Failures: 2, Errors: 0, Skipped: 0\n")
        self.assertEqual((counts[core], counts[twin]), (["3", "3", "1", "1"], ["0", "2", "0", "1"]))
        # the end: the summaries of each module's "Results:" are no class of their own
        counts, failures = self.run_filter("maven-unit")
        self.assertEqual(counts, {"sample.SlowTest (core)": ["1", "0", "0", "1"], core: ["3", "3", "1", "1"],
                                  twin: ["0", "2", "0", "1"], spock: ["3", "2", "1", "1"]})
        self.assertEqual(sorted(failures), sorted([
            core + "\taddFails", core + "\tpositive(int)[2]", core + "\tinnerFails", twin + "\ttwinFails",
            twin + "\tadds", spock + "\tadd fails", spock + "\tdoubles 3"]))


class OptionsTest(unittest.TestCase):
    def options(self, **given):
        failures = []
        result = JvmAdapter().validate_options(given, lambda key, message: failures.append(key))
        return result, failures

    def test_defaults_and_refusals(self):
        self.assertEqual(self.options()[0], {"build": None, "wrapper": "auto", "tasks": ["test"], "goals": ["test"],
                                             "args": []})
        for given, key in (({"build": "ant"}, "build"), ({"wrapper": "yes"}, "wrapper"), ({"tasks": []}, "tasks"),
                           ({"goals": "test"}, "goals"), ({"args": [""]}, "args"), ({"failsafe": True}, "failsafe"),
                           ({"other": 1}, "other")):
            with self.subTest(given=given):
                self.assertIn(key, self.options(**given)[1])

    def tree(self, files):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for name in files:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("")
        return root

    def profile(self, sources, workdir=".", allow=("tests", "modules"), **options):
        checked, _ = self.options(**options)
        return types.SimpleNamespace(options=checked, selection={"allow": list(allow)}, workdir=workdir,
                                     sources=sources)

    def build_of(self, sources, workdir=".", **options):
        return JvmAdapter().parse_narrowing([], self.profile(sources, workdir, **options))["build"]

    def test_the_build_from_the_snapshots_files(self):
        for files, build in ((["settings.gradle.kts"], "gradle"), (["build.gradle"], "gradle"), (["pom.xml"], "maven")):
            with self.subTest(files=files):
                root = self.tree(files)
                self.assertEqual(self.build_of([{"repo": root, "dest": ".", "exclude": []}]), build)
        root = self.tree(["pom.xml", "app/settings.gradle.kts", "both/settings.gradle", "both/pom.xml", "none/README"])
        source = [{"repo": root, "dest": ".", "exclude": []}]
        self.assertEqual(self.build_of(source, "app"), "gradle")  # the workdir's marker, not the one next to it
        self.assertEqual(self.build_of(source), "maven")
        for workdir in ("both", "none"):
            with self.subTest(workdir=workdir), self.assertRaises(UsageError):
                self.build_of(source, workdir)
        self.assertEqual(self.build_of(source, "both", build="maven"), "maven")

    def test_the_build_of_a_source_put_elsewhere_or_left_out(self):
        service = self.tree(["pom.xml", "src/main/java/A.java"])
        other = self.tree(["settings.gradle.kts"])
        # a source copied to app/: its pom.xml is the workdir's
        self.assertEqual(self.build_of([{"repo": service, "dest": "app", "exclude": []}], "app"), "maven")
        # two sources, the first's marker excluded from the snapshot: the second's counts
        sources = [{"repo": other, "dest": ".", "exclude": ["settings.gradle.kts"]},
                   {"repo": service, "dest": "lib", "exclude": []}]
        with self.assertRaises(UsageError):
            self.build_of(sources)
        self.assertEqual(self.build_of(sources, "lib"), "maven")

    def narrowing(self, args, build, allow=("tests", "modules")):
        return JvmAdapter().parse_narrowing(args, self.profile([], allow=allow, build=build))

    def test_gradle_patterns_narrow_the_tasks_written_before_them(self):
        adapter = JvmAdapter()
        cases = (
            (["--tests", "a.B.c", "--tests=a.D", "x.E#f"], [], ["a.B.c", "a.D", "x.E.f"], "--tests a.B.c --tests a.D --tests x.E.f"),
            ([":core:test", ":twin:test", "--tests", "X"], [[":core:test", ["X"]], [":twin:test", ["X"]]], [],
             ":core:test --tests X :twin:test --tests X"),
            ([":core:test", "--tests", "A", ":twin:test", "--tests", "B"], [[":core:test", ["A"]], [":twin:test", ["B"]]], [],
             ":core:test --tests A :twin:test --tests B"),
            ([":core:test", "--tests", "A", ":twin:test"], [[":core:test", ["A"]], [":twin:test", []]], [],
             ":core:test --tests A :twin:test"),
            (["--tests", "L", ":core:test", "--tests", "A"], [[":core:test", ["A"]]], ["L"], "--tests L :core:test --tests A"),
        )
        for args, tasks, leading, described in cases:
            with self.subTest(args=args):
                selection = self.narrowing(args, "gradle")
                self.assertEqual((selection["tasks"], selection["tests"]), (tasks, leading))
                self.assertEqual(adapter.describe_selection(selection), described)

    def test_maven_tests_integration_tests_and_modules(self):
        selection = self.narrowing(["-Dtest=A#b,C", "D", "-Dit.test=E", "-pl", "core,twin", "-am"], "maven")
        self.assertEqual((selection["tests"], selection["it_tests"], selection["modules"], selection["also_make"]),
                         (["A#b", "C", "D"], ["E"], ["core", "twin"], True))
        self.assertEqual(JvmAdapter().describe_selection(selection), "-Dtest=A#b,C,D -Dit.test=E -pl core,twin -am")

    def test_refusals(self):
        for args, build in ((["-Dtest=A"], "gradle"), (["--tests", "A"], "maven"), (["--tests"], "gradle"),
                            (["--tests="], "gradle"), ([""], "gradle"), ([":"], "gradle"), (["-x"], "maven"),
                            (["-Dtest="], "maven"), (["-Dtest=A,,B"], "maven"), (["-Dit.test="], "maven"),
                            (["-pl="], "maven"), (["-pl"], "maven"), (["-pl", ""], "maven"), (["-am"], "maven"),
                            (["-Dtest=A", "-am"], "maven")):
            with self.subTest(args=args, build=build), self.assertRaises(UsageError):
                self.narrowing(args, build)
        for args, build in (([":core:test"], "gradle"), (["-pl", "core"], "maven"), (["-am"], "maven")):
            with self.subTest(allow="tests", args=args), self.assertRaises(UsageError):
                self.narrowing(args, build, allow=("tests",))
        for args, build in ((["--tests", "A"], "gradle"), (["A"], "gradle"), (["-Dtest=A"], "maven"),
                            (["-Dit.test=A"], "maven"), (["A"], "maven")):
            with self.subTest(allow="modules", args=args), self.assertRaises(UsageError):
                self.narrowing(args, build, allow=("modules",))


class FragmentTest(unittest.TestCase):
    """The runner's fragment, run by sh in a project tree with stand-ins for gradle, mvn and their wrappers. A
    stand-in records each argument on a line of its own, the caches it was given and the narrowed tasks; it writes and
    reads a file in the cache it was given (as the tools do), and writes fresh reports where a module's build puts them
    and in a configured directory."""

    TOOL = """#!/bin/sh
log="$PROGON_TOOL_LOG"
{ printf 'call %%s\\n' "$0"; for a in "$@"; do printf 'arg %%s\\n' "$a"; done
  printf 'gradle-home %%s\\nmaven-home %%s\\nnarrowed %%s\\n' "${GRADLE_USER_HOME:-}" "${MAVEN_USER_HOME:-}" "${PROGON_NARROWED_TASKS:-}"; } >> "$log"
cache=
for a in "$@"; do case "$a" in -Dmaven.repo.local=*) cache="${a#-Dmaven.repo.local=}";; esac; done
[ -n "$cache" ] || cache="${GRADLE_USER_HOME:-$HOME/.gradle}"
if [ -e "$cache/seen" ]; then printf 'cache warm\\n' >> "$log"; else printf 'cache cold\\n' >> "$log"; fi
mkdir -p "$cache" && : > "$cache/seen"
mkdir -p core/%(reports)s libs/deep/%(reports)s core/target/failsafe-reports custom/reports core/src/test/resources
printf '<testsuite name="t"><testcase classname="a.T" name="fresh"/></testsuite>' > core/%(reports)s/TEST-a.T.xml
printf '<testsuite name="t"><testcase classname="b.T" name="deep"/></testsuite>' > libs/deep/%(reports)s/TEST-b.T.xml
printf '<testsuite name="t"><testcase classname="a.IT" name="it"/></testsuite>' > core/target/failsafe-reports/TEST-a.IT.xml
printf '<testsuite name="t"><testcase classname="c.T" name="custom"/></testsuite>' > custom/reports/TEST-c.T.xml
printf 'not a report' > core/src/test/resources/TEST-data.xml
exit "${PROGON_TOOL_EXIT:-0}"
"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())  # one HOME for every run of a test: what the runs leave there
        self.addCleanup(shutil.rmtree, self.home)

    def run_fragment(self, build, options=None, wrapper=None, selection=None, tool_exit=0):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        (work / "bin").mkdir()
        repo = work / "repo"
        repo.mkdir()
        reports = "build/test-results/test" if build == "gradle" else "target/surefire-reports"
        # reports of an earlier run in the snapshot, in both plugins' places and in a configured one
        for stale in (repo / "core" / reports, repo / "core" / "target" / "failsafe-reports", repo / "custom" / "reports"):
            stale.mkdir(parents=True)
            (stale / "TEST-a.Old.xml").write_text('<testsuite><testcase classname="a.Old" name="stale"><failure/></testcase></testsuite>')
        old = os.path.getmtime(repo / "custom" / "reports" / "TEST-a.Old.xml") - 60
        os.utime(repo / "custom" / "reports" / "TEST-a.Old.xml", (old, old))
        names = {"gradle": ("gradle", "gradlew"), "maven": ("mvn", "mvnw")}[build]
        for name, where in ((names[0], work / "bin"), (names[1], repo)):
            path = where / name
            path.write_text(self.TOOL % {"reports": reports})
            path.chmod(0o755 if (name != names[1] or wrapper == "exec") else 0o644)
        if wrapper is None:
            (repo / names[1]).unlink()
        adapter = JvmAdapter()
        checked = adapter.validate_options(dict(options or {}, build=build), lambda key, message: self.fail(message))
        profile = types.SimpleNamespace(options=checked, test_timeout_seconds=60)
        ctx = types.SimpleNamespace(report_dir=str(work / "r"), exit_file=str(work / "exit"), scratch_dir=str(work / "s"))
        base = {"build": build, "tests": []}
        base.update({"tasks": []} if build == "gradle" else {"it_tests": [], "modules": [], "also_make": False})
        selection = dict(base, **(selection or {}))
        script = "progon_progress() { cat; }\n" + adapter.test_fragment(profile, selection, ctx)
        env = dict(os.environ, PATH="%s:%s" % (work / "bin", os.environ["PATH"]), PROGON_TOOL_LOG=str(work / "tool.log"),
                   HOME=str(self.home), PROGON_TOOL_EXIT=str(tool_exit), **adapter.environment(profile, ctx))
        env.pop("PROGON_NARROWED_TASKS", None)
        subprocess.run(["sh", "-c", script], cwd=str(repo), env=env, check=True)
        log = (work / "tool.log").read_text().splitlines() if (work / "tool.log").exists() else []
        calls = [line[len("call "):] for line in log if line.startswith("call ")]
        argv = [line[len("arg "):] for line in log if line.startswith("arg ")]
        fields = {line.split(" ", 1)[0]: line.split(" ", 1)[1] if " " in line else "" for line in log
                  if not line.startswith(("call ", "arg "))}
        copied = [line.split("\t")[1] for line in (work / "r" / "junit.tsv").read_text().splitlines()]
        return types.SimpleNamespace(work=work, calls=calls, argv=argv, fields=fields, copied=copied,
                                     stream=(work / "r" / "stream.log").read_text(),
                                     exit=(work / "exit").read_text().strip(),
                                     failed=(work / "r" / "junit-failed.txt").read_text())

    FRESH = {"gradle": ["./core/build/test-results/test/TEST-a.T.xml", "./core/target/failsafe-reports/TEST-a.IT.xml",
                        "./custom/reports/TEST-c.T.xml", "./libs/deep/build/test-results/test/TEST-b.T.xml"],
             "maven": ["./core/target/failsafe-reports/TEST-a.IT.xml", "./core/target/surefire-reports/TEST-a.T.xml",
                       "./custom/reports/TEST-c.T.xml", "./libs/deep/target/surefire-reports/TEST-b.T.xml"]}

    def test_gradle_through_its_wrapper_each_task_with_its_own_patterns(self):
        run = self.run_fragment("gradle", {"args": ["-Pa b=c d"]}, wrapper="exec", selection={
            "tests": ["lead*"], "tasks": [[":core:test", ["a.B c"]], [":twin:test", []]]})
        self.assertEqual([Path(c).name for c in run.calls], ["gradlew"])
        self.assertEqual(run.argv, ["--no-daemon", "--console=plain", "--continue", "--init-script",
                                    "%s/r/jvm_init.gradle" % run.work, "-Pa b=c d", ":core:test", "--tests", "lead*",
                                    "--tests", "a.B c", ":twin:test", "--tests", "lead*"])
        self.assertEqual(run.fields["narrowed"], ":core:test,:twin:test")
        self.assertEqual(run.fields["gradle-home"], "%s/s/gradle-home" % run.work)  # this run's own
        self.assertTrue((run.work / "r" / "jvm_init.gradle").is_file())  # outside the project tree
        self.assertIn("progon: build tool ./gradlew", run.stream.splitlines())
        # every report the run wrote, wherever; none of an earlier run, no file that is not a report
        self.assertEqual(sorted(run.copied), self.FRESH["gradle"])

    def test_gradle_tasks_of_the_profile_and_no_narrowing(self):
        run = self.run_fragment("gradle", {"tasks": ["test", "integrationTest"]})
        self.assertEqual(run.argv[-2:], ["test", "integrationTest"])
        self.assertEqual(run.fields["narrowed"], "")  # every task keeps the project's own policy
        run = self.run_fragment("gradle", {"tasks": ["test", "integrationTest"]}, selection={"tests": ["A"]})
        self.assertEqual(run.argv[-6:], ["test", "--tests", "A", "integrationTest", "--tests", "A"])
        self.assertEqual(run.fields["narrowed"], "test,integrationTest")

    def test_the_wrapper_or_the_images_tool(self):
        for build, wrapper, options, tool in (
                ("gradle", None, {}, "gradle"), ("gradle", "exec", {"wrapper": False}, "gradle"),
                ("gradle", "exec", {}, "gradlew"), ("gradle", "plain", {}, "gradlew"),  # not executable: through sh
                ("gradle", "plain", {"wrapper": True}, "gradlew"), ("gradle", None, {"wrapper": True}, None),
                ("maven", None, {}, "mvn"), ("maven", "exec", {"wrapper": False}, "mvn"), ("maven", "exec", {}, "mvnw"),
                ("maven", "plain", {}, "mvnw"), ("maven", None, {"wrapper": True}, None)):
            with self.subTest(build=build, wrapper=wrapper, options=options):
                run = self.run_fragment(build, options, wrapper=wrapper)
                if tool is None:  # the wrapper wanted and not there to run: the command fails, nothing ran
                    self.assertEqual(run.calls, [])
                    self.assertNotEqual(run.exit, "0")
                else:
                    self.assertEqual([Path(c).name for c in run.calls], [tool])

    def test_maven_each_plugin_its_own_selection(self):
        run = self.run_fragment("maven", {"args": ["-Dx=a b"]}, wrapper="exec",
                                selection={"tests": ["A#b c"], "modules": ["core"], "also_make": True})
        self.assertEqual(run.argv, ["-B", "-fae", "-Dmaven.repo.local=%s/s/maven-repository" % run.work,
                                    "-Dsurefire.failIfNoSpecifiedTests=false", "-Dfailsafe.failIfNoSpecifiedTests=false",
                                    "-Dit.failIfNoSpecifiedTests=false", "-Dmaven.test.failure.ignore=true", "-Dx=a b",
                                    "-Dtest=A#b c", "-DskipITs=true", "-pl", "core", "-am", "test"])
        self.assertEqual(run.fields["maven-home"], "%s/s/maven-home" % run.work)
        run = self.run_fragment("maven", {"goals": ["verify"]}, selection={"it_tests": ["CalcIT"]})
        self.assertEqual(run.argv[-3:], ["-Dtest=!*", "-Dit.test=CalcIT", "verify"])
        run = self.run_fragment("maven", selection={"tests": ["A"], "it_tests": ["B"]})
        self.assertEqual(run.argv[-3:], ["-Dtest=A", "-Dit.test=B", "test"])
        self.assertEqual(sorted(run.copied), self.FRESH["maven"])  # Failsafe's and a configured directory's too

    def test_caches_of_each_run_its_own_and_none_in_home(self):
        for build in ("gradle", "maven"):
            with self.subTest(build=build):
                before = sorted(p.relative_to(self.home) for p in self.home.rglob("*"))
                first = self.run_fragment(build)
                second = self.run_fragment(build)
                self.assertEqual((first.fields["cache"], second.fields["cache"]), ("cold", "cold"))
                self.assertEqual(sorted(p.relative_to(self.home) for p in self.home.rglob("*")), before)

    def test_a_find_that_fails_fails_the_collection(self):
        from progon.adapters import junit
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        locked = work / "repo" / "locked"
        locked.mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        if os.access(locked, os.R_OK):
            self.skipTest("this user reads any directory (root)")
        (work / "r").mkdir()
        (work / "r" / jvm.START_MARK).write_text("")
        (work / "r" / jvm.BEFORE).write_text("")
        lines = junit.find_copy_fragment(jvm._report_files(), str(work / "r"), keep=jvm._written(str(work / "r")))
        subprocess.run(["sh", "-c", "\n".join(lines)], cwd=str(work / "repo"), check=True, capture_output=True)
        self.assertIn("find failed:", (work / "r" / "junit-failed.txt").read_text())
        with self.assertRaises(ValueError):
            junit.parse_copied(work / "r")


if __name__ == "__main__":
    unittest.main()
