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


def collect_all(fixture, build=None, sample=None, **narrowing):
    """(tests, stages, mutation) of a fixture; `narrowing`: the selection's keys the run was narrowed with."""
    build = build or fixture.split("-")[0]
    return JvmAdapter().collect(FIXTURES / fixture, {}, dict(selection_of(sample or "jvm-" + build, build), **narrowing))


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
            # Surefire writes the data-driven feature itself as a passed case on each run of it (its first run, the
            # rerun of its failed iteration): each a result, as Surefire wrote them
            ("sample.spock.CalcSpec", "doubles #value", P), ("sample.spock.CalcSpec", "doubles #value", P),
            ("sample.app.AppTest", "usesCore", P)]))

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
                ("maven-groovybroken", "spock", "spock/src/test/groovy/sample/spock/Broken.groovy", 4)):
            with self.subTest(fixture=fixture):
                tests, stages, _ = collect_all(fixture)
                build_failure_of(self, tests, module, path, line)
                self.assertEqual(len(tests), 1)
                self.assertEqual(stages, [])
                self.assertEqual(verdict(report(tests, stages))[1], "FAILED")

    def test_a_step_failing_for_another_reason_is_a_failed_stage_next_to_the_other_results(self):
        # each stage names its step by what the scenario made fail: the task, the plugin and module, the goal and project
        for fixture, step in (("gradle-stalefilter", "task :libs:deep:test: "), ("maven-flakes", "Surefire on core: "),
                              ("maven-crash", "Maven goal test on project twin: ")):
            with self.subTest(fixture=fixture):
                tests, stages, _ = collect_all(fixture)
                self.assertEqual([(s["name"], s["status"]) for s in stages], [("test", "fail")])
                self.assertTrue(stages[0]["reason"].startswith(step), stages[0]["reason"])
                self.assertIn(("sample.CalcTest", "addFails" + ("()" if fixture.startswith("gradle") else ""),
                               model.FAILED), outcomes(tests))
                self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")
        # the crash came in twin's second class (alphabetical order): its first class's failures stay
        tests, _, _ = collect_all("maven-crash")
        self.assertEqual(sorted(t["name"] for t in tests if t.get("filePath") == TWIN), ["adds", "twinFails"])

    def test_a_report_maven_did_not_write_is_no_pass(self):
        # twin's Surefire writes no XML: its two failures are in no report; the reports alone hold a green twin
        tests, stages, _ = collect_all("maven-noxml")
        self.assertFalse([t for t in tests if t.get("filePath") == TWIN])
        reasons = [s["reason"] for s in stages]
        self.assertTrue(any("the JUnit reports hold" in r for r in reasons), reasons)
        self.assertTrue(any("module twin" in r for r in reasons), reasons)
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def copied(self, fixture, change=None, extra=None):
        """A copy of a fixture, its console changed by `change`, files of `extra` ({name: text}) added."""
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        shutil.copytree(FIXTURES / fixture, root / fixture)
        if change is not None:
            stream = root / fixture / "stream.log"
            stream.write_text(change(stream.read_text()))
        for name, text in (extra or {}).items():
            (root / fixture / name).write_text(text)
        return root / fixture

    def test_a_maven_console_quieted_or_sent_elsewhere_is_no_pass(self):
        # twin's Surefire writes no XML (its CalcTest#adds fails), core's passes: the console is what tells twin ran
        build = "maven"
        selection = dict(selection_of("jvm-maven", build), tests=["CalcTest#adds"])
        quiet = lambda text: "".join(l + "\n" for l in text.splitlines() if not l.startswith("[INFO]"))
        for case, change in (("-q", quiet), ("log file", lambda text: "")):
            with self.subTest(case=case):
                tests, stages, _ = JvmAdapter().collect(self.copied("maven-noxml-narrow", change), {}, selection)
                self.assertEqual(len(stages), 1)
                self.assertIn("does not show the end of its build", stages[0]["reason"])
                self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")
        tests, stages, _ = JvmAdapter().collect(FIXTURES / "maven-noxml-narrow", {}, selection)
        self.assertNotIn("does not show the end", " ".join(s["reason"] for s in stages))

    def test_a_compilation_of_a_project_with_a_directory_of_its_own(self):
        # :kt's projectDir modules/kt: its compiler's line is the (build) failure of its task's module
        moved = self.copied("gradle-ktbroken", lambda text: text.replace("/work/repo/kt/", "/work/repo/modules/kt/"),
                            {"jvm-projects.tsv": ":\t\n:kt\tmodules/kt\n"})
        tests, stages, _ = JvmAdapter().collect(moved, {}, selection_of("jvm-gradle", "gradle"))
        self.assertEqual([(t["suite"][0], t["filePath"]) for t in tests],
                         [("modules/kt", "modules/kt/src/test/kotlin/sample/kt/Broken.kt")])
        self.assertEqual(stages, [])
        self.assertEqual(verdict(report(tests, stages))[1], "FAILED")

    def test_a_task_the_build_ran_for_a_narrowed_one_does_not_answer_the_selection(self):
        # twin's test task depends on libs/deep's: deep's pass is no match of a pattern twin has not
        tests, stages, _ = collect_all("gradle-depends", tests=[], tasks=[[":twin:test", ["sample.CalcTest.absent"]]])
        self.assertEqual(outcomes(tests), [("sample.deep.DeepTest", "deepPasses()", model.PASSED)])
        self.assertEqual(len(stages), 1)
        self.assertIn("the narrowed task(s) :twin:test ran no test", stages[0]["reason"])
        self.assertIn(":libs:deep:test", stages[0]["reason"])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_tests_of_one_display_name_are_tests_of_their_own_and_a_retry_one_test(self):
        # two dynamic tests named "same" that pass, two named "pair", the first failing (e2e-pair, line 15); the retry
        # runs the whole factory again: four tests, two attempts each
        tests = collect("gradle-identity")
        self.assertEqual(sorted((t["name"], t["status"], t["extra"].get("attempts")) for t in tests), [
            ("pair", model.FAILED, 2), ("pair", model.PASSED, 2), ("same", model.PASSED, 2), ("same", model.PASSED, 2)])
        failed = [t for t in tests if t["status"] == model.FAILED]
        # the class is written by the scenario's prepare, not in the snapshot: its frame's package path
        self.assertEqual((failed[0]["filePath"], failed[0]["line"]), ("sample/SameNameTest.java", 15))
        self.assertTrue(has_marker(failed[0]["message"], "e2e-pair"))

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

    def test_a_unit_test_and_an_integration_test_selected(self):
        tests = collect("maven-both")
        self.assertEqual(outcomes(tests), [("sample.CalcIT", "integrationFails", model.FAILED),
                                           ("sample.CalcTest", "adds", model.FAILED),
                                           ("sample.CalcTest", "adds", model.PASSED)])
        self.assertEqual(sorted(t.get("filePath") or "" for t in tests if t["status"] == model.FAILED),
                         ["core/src/test/java/sample/CalcIT.java", TWIN])

    def test_a_module_with_the_module_it_needs(self):
        tests = collect("maven-am")
        self.assertEqual(outcomes(tests), [("sample.CalcTest", "adds", model.PASSED),
                                           ("sample.app.AppTest", "usesCore", model.PASSED)])
        self.assertEqual(verdict(report(tests))[1], "GREEN")

    def test_a_selection_that_matches_nothing_is_no_test_executed(self):
        # twin's method of a name only core has; two tasks narrowed to a method none has; the project's own filter
        # and progon's that together match nothing; a unit test that is not there, with Failsafe in the goals
        for fixture in ("gradle-nomatch", "gradle-tasks-nomatch", "gradle-stalenarrow", "maven-nomatch", "maven-absent",
                        "maven-it-absent"):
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
        # a directory of the project's own choosing: no module known, so no module's file, the package path as it is
        self.assertIsNone(sources.module_of("./reports/lib/TEST-x.xml"))
        self.assertEqual(sources.locate(None)(only), ("sample/OnlyHere.java", 3))
        self.assertEqual(sources.locate(None)(self.FRAME), ("sample/CalcTest.java", 12))

    def test_a_gradle_report_belongs_to_the_task_whose_directory_holds_it(self):
        tasks = [(":lib:test", "lib", False, "reports/lib"), (":lib:integrationTest", "lib", False, ""),
                 (":lib:other", "lib", False, ""), (":test", "", False, "build/test-results/test")]
        sources = jvm.Sources(["lib/src/test/java/sample/CalcTest.java", "src/test/java/sample/CalcTest.java"], "",
                              tasks)
        # the directory the task itself named: a shared one at the root is lib's, not the root project's
        self.assertEqual(sources.task_of("./reports/lib/TEST-x.xml"), ":lib:test")
        self.assertEqual(sources.module_of("./reports/lib/TEST-x.xml"), "lib")
        self.assertEqual(sources.locate("lib")(self.FRAME), ("lib/src/test/java/sample/CalcTest.java", 12))
        self.assertEqual(sources.task_of("./build/test-results/test/TEST-x.xml"), ":test")
        # without the task's directory: its project's build/, by the task's name; the root is never the whole tree
        self.assertEqual(sources.task_of("./lib/build/test-results/integrationTest/TEST-x.xml"), ":lib:integrationTest")
        self.assertIsNone(sources.task_of("./reports/other/TEST-x.xml"))
        self.assertIsNone(sources.module_of("./reports/other/TEST-x.xml"))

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


class AttemptsTest(unittest.TestCase):
    """Which cases of a Gradle report are attempts of one test: the listener's executions tell (round, name)."""

    def cases(self, *specs):
        return [model.new_test(name, status, ["C"]) for name, status in specs]

    P, F = model.PASSED, model.FAILED

    def test_two_tests_of_one_display_name_stay_two_next_to_a_retried_one(self):
        cases = self.cases(("[1] 1", self.P), ("[1] 1", self.P), ("r", self.F), ("r", self.P))
        runs = {"C": [("SUCCESS", "E1", "m()[1]"), ("SUCCESS", "E1", "n()[1]"), ("FAILURE", "E1", "r()"),
                      ("SUCCESS", "E2", "r()")]}
        tests = jvm.gradle_attempts(cases, runs)
        self.assertEqual([(t["name"], t["status"], t.get("rawStatus"), t.get("extra", {}).get("attempts")) for t in tests],
                         [("[1] 1", self.P, None, None), ("[1] 1", self.P, None, None), ("r", self.P, "flaky", 2)])

    def test_a_failure_and_a_pass_of_one_display_name_in_one_round_stay_apart(self):
        cases = self.cases(("x", self.F), ("x", self.P))
        tests = jvm.gradle_attempts(cases, {"C": [("FAILURE", "E1", "f()[1]"), ("SUCCESS", "E1", "f()[2]")]})
        self.assertEqual([t["status"] for t in tests], [self.F, self.P])

    def test_a_failure_then_a_skip_is_a_failure(self):
        cases = self.cases(("x", self.F), ("x", model.SKIPPED))
        tests = jvm.gradle_attempts(cases, {"C": [("FAILURE", "E1", "x()"), ("SKIPPED", "E2", "x()")]})
        self.assertEqual([(t["status"], t["extra"]["attempts"]) for t in tests], [(self.F, 2)])

    def test_merged_cases_answer_for_the_executions_only_as_attempts_of_one_test(self):
        retried = model.new_test("x", self.P, ["C"], extra={"attempts": 2, "flaky": True})
        self.assertTrue(jvm._merged_attempts([retried], [("FAILURE", "E1", "x()"), ("SUCCESS", "E2", "x()")]))
        # two tests of one display name merged: not attempts of one test
        self.assertFalse(jvm._merged_attempts([retried], [("FAILURE", "E1", "f()[1]"), ("SUCCESS", "E1", "f()[2]")]))
        self.assertFalse(jvm._merged_attempts([retried], [("FAILURE", "E1", "x()")]))

    def test_a_failure_on_every_attempt_is_one_failure(self):
        cases = self.cases(("x", self.F), ("x", self.F))
        tests = jvm.gradle_attempts(cases, {"C": [("FAILURE", "E1", "x()"), ("FAILURE", "E2", "x()")]})
        self.assertEqual([(t["status"], t["extra"]["attempts"]) for t in tests], [(self.F, 2)])

    def test_cases_that_do_not_line_up_with_the_executions_stay_as_written(self):
        cases = self.cases(("x", self.F), ("x", self.P))
        for runs in ({"C": [("FAILURE", "E1", "x()")]}, {"C": [("SUCCESS", "E1", "x()"), ("FAILURE", "E2", "x()")]},
                     {"C": [("FAILURE", "E1", "x()"), ("SUCCESS", "E1", "x()")]}, {}):
            with self.subTest(runs=runs):
                self.assertEqual([t["status"] for t in jvm.gradle_attempts(cases, runs)], [self.F, self.P])


class CompletenessTest(unittest.TestCase):
    """What the console says ran, against what the reports hold."""

    def test_gradle_tests_the_listener_saw_with_no_report(self):
        console = jvm.Console()
        console.maven_end = True  # the end of the build on the console
        console.gradle = {(":a:test", "p.A"): [("SUCCESS", "E1", "x()")], (":b:test", "p.B"): [("FAILURE", "E1", "y()")]}
        files = [("./a/build/test-results/test/TEST-p.A.xml", ":a:test", [model.new_test("x()", model.PASSED, ["p.A"])])]
        problems = jvm.gradle_completeness(files, console, [(":a:test", "a", False, ""), (":b:test", "b", False, "")],
                                           False)
        self.assertEqual(len(problems), 1)
        self.assertIn("task :b:test", problems[0])
        self.assertIn("p.B", problems[0])

    def test_gradle_a_container_skipped_as_a_whole_is_in_the_report_only(self):
        # JUnit Pioneer's @CartesianTest skipped at its container: a skipped case in the report, no execution seen
        console = jvm.Console()
        console.maven_end = True
        console.gradle = {(":test", "p.C"): [("SUCCESS", "E1", "f(int)[1]"), ("SUCCESS", "E1", "f(int)[2]")]}
        cases = [model.new_test("f(int)[1]", model.PASSED, ["p.C"]), model.new_test("f(int)[2]", model.PASSED, ["p.C"]),
                 model.new_test("g(String, double)", model.SKIPPED, ["p.C"])]
        tasks = [(":test", "", False, "")]
        self.assertEqual(jvm.gradle_completeness([("./build/TEST-p.C.xml", ":test", cases)], console, tasks, False), [])
        # it does not stand in for an execution whose case is missing
        console.gradle[(":test", "p.C")].append(("SUCCESS", "E1", "f(int)[3]"))
        problems = jvm.gradle_completeness([("./build/TEST-p.C.xml", ":test", cases)], console, tasks, False)
        self.assertEqual(len(problems), 1)
        self.assertIn("p.C", problems[0])
        # a skipped test the listener saw counts as one, also when the report names it by its display name
        console.gradle[(":test", "p.C")][-1] = ("SKIPPED", "E1", "g(String, double)")
        self.assertEqual(jvm.gradle_completeness([("./build/TEST-p.C.xml", ":test", cases)], console, tasks, False), [])
        named = [model.new_test("adds one", model.PASSED, ["p.D"]), model.new_test("is skipped twice", model.SKIPPED,
                                                                                    ["p.D"])]
        console.gradle = {(":test", "p.D"): [("SUCCESS", "E1", "addsOne()"), ("SKIPPED", "E1", "isSkippedTwice()")]}
        self.assertEqual(jvm.gradle_completeness([("./build/TEST-p.D.xml", ":test", named)], console, tasks, False), [])

    def test_maven_fewer_cases_or_failures_than_the_plugins_reported(self):
        console = jvm.Console()
        console.maven_end = True  # the end of the build on the console
        console.maven_classes = [("a", "p.A", 2, 0), ("b", "p.B", 1, 1)]
        console.maven_totals = (3, 1)
        tests = [model.new_test("x", model.PASSED, ["p.A"]), model.new_test("y", model.PASSED, ["p.A"])]
        problems = jvm.maven_completeness(tests, console)
        self.assertEqual(len(problems), 2)
        self.assertIn("p.B", problems[0])
        self.assertIn("2 test(s) and 0 failure(s), Maven reported 3 and 1", problems[1])
        # an execution that overwrote another's report of the same class: the class is there, the totals are not
        console.maven_classes = [("a", "p.A", 2, 0), ("a", "p.A", 2, 0)]
        console.maven_totals = (4, 0)
        self.assertEqual(len(jvm.maven_completeness(tests, console)), 1)
        console.maven_totals = (2, 0)
        self.assertEqual(jvm.maven_completeness(tests, console), [])


    def test_maven_a_class_in_the_reports_of_another_module_is_not_its_module_s(self):
        # one class name in two modules; twin's report missing: core's report does not answer for twin's class
        console = jvm.Console()
        console.maven_end = True  # the end of the build on the console
        console.maven_classes = [("core", "sample.CalcTest", 1, 0), ("twin", "sample.CalcTest", 1, 1)]
        console.maven_totals = (2, 1)
        files = [("core", [model.new_test("adds", model.PASSED, ["sample.CalcTest"])])]
        problems = jvm.maven_completeness([t for _, cases in files for t in cases], console, files,
                                          {"core": "core", "twin": "twin"})
        self.assertIn("sample.CalcTest (twin)", problems[0])
        self.assertIn("module twin hold 0 test(s), its executions ran 1", problems[1])
        # a report name with a suffix (reportNameSuffix) is its class's
        console.maven_classes = [("core", "sample.CalcTest", 1, 0)]
        console.maven_totals = (1, 0)
        files = [("core", [model.new_test("adds", model.PASSED, ["sample.CalcTest-unit"])])]
        self.assertEqual(jvm.maven_completeness(files[0][1], console, files, {"core": "core"}), [])

    def test_a_maven_run_without_its_reports_and_one_failure_is_no_pass(self):
        # twin's Surefire writes no XML, the selection passes in core and fails in twin: no green on core's pass
        tests, stages, _ = collect_all("maven-noxml-narrow")
        self.assertEqual(outcomes(tests), [("sample.CalcTest", "adds", model.PASSED)])
        self.assertTrue(any("sample.CalcTest (twin)" in s["reason"] for s in stages), stages)
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_reports_the_project_merged_by_display_name_are_no_verdict(self):
        # the identity scenario with the project's own mergeReruns and ignoreFailures: four tests, merged into fewer
        # cases, one failure among them hidden as a flaky pass
        tests, stages, _ = collect_all("gradle-mergeruns", tests=[], tasks=[[":core:test", ["sample.SameNameTest"]]])
        self.assertEqual(len(stages), 1)
        self.assertIn("task :core:test", stages[0]["reason"])
        self.assertIn("mergeReruns", stages[0]["reason"])
        self.assertEqual(verdict(report(tests, stages))[1], "INFRASTRUCTURE FAILURE")

    def test_a_failure_whose_retry_is_skipped_stays_a_failure(self):
        tests, stages, _ = collect_all("gradle-skipretry", tests=[], tasks=[[":core:test", ["sample.SkipOnRetryTest"]]])
        self.assertEqual([(t["name"], t["status"], t["extra"].get("attempts"), t.get("line")) for t in tests],
                         [("skippedOnRetry()", model.FAILED, 2, 19)])
        self.assertTrue(has_marker(tests[0]["message"], "e2e-skipretry"))
        self.assertEqual(stages, [])


class SharedReportsTest(unittest.TestCase):
    def test_a_report_in_a_directory_two_tasks_share_is_neither_s(self):
        tasks = [(":a:test", "a", False, "reports"), (":b:test", "b", False, "reports"),
                 (":c:test", "c", False, "c/build/test-results/test")]
        sources = jvm.Sources([], "", tasks)
        self.assertIsNone(sources.task_of("reports/TEST-sample.CalcTest.xml"))
        self.assertIsNone(sources.module_of("reports/TEST-sample.CalcTest.xml"))
        self.assertEqual(sources.task_of("c/build/test-results/test/TEST-x.xml"), ":c:test")


class ConsoleTest(unittest.TestCase):
    def console(self, text):
        path = Path(tempfile.mkdtemp()) / "stream.log"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_text(text)
        return jvm.read_console(path)

    GRADLE = ("* What went wrong:\nExecution failed for task ':a:test'.\n> There were failing tests. See the report\n\n"
              "* What went wrong:\nExecution failed for task ':b:compileTestJava'.\n> Compilation failed\n\n"
              "* What went wrong:\nExecution failed for task ':c:compileTestJava'.\n> Compilation failed\n\n"
              "* What went wrong:\nCould not resolve all files for configuration ':d:testRuntimeClasspath'.\n"
              "> Could not find x:y:1.\n\nPROGON-TEST FAILURE :a:test E1 p.A > x()\n")

    def test_a_compilation_is_explained_by_its_own_modules_build_failure_only(self):
        console = self.console(self.GRADLE + "/work/repo/b/src/test/java/p/X.java:3: error: oops\n")
        self.assertEqual([t["filePath"] for t in console.builds], ["b/src/test/java/p/X.java"])
        # b's compilation has its (build) failure; c's, without a compiler's line, and d's dependency stay steps
        self.assertEqual(console.stages(True), [
            "task :c:compileTestJava: Execution failed for task ':c:compileTestJava'. > Compilation failed",
            "Could not resolve all files for configuration ':d:testRuntimeClasspath'. > Could not find x:y:1."])
        # without a failed test the build's nonzero exit is the stage already
        self.assertEqual(self.console(self.GRADLE).stages(False), [])

    def test_a_step_is_explained_only_by_its_own_module_or_task(self):
        gradle = ("* What went wrong:\nExecution failed for task ':a:core:compileTestJava'.\n> Compilation failed\n\n"
                  "* What went wrong:\nExecution failed for task ':core:compileTestJava'.\n> Compilation failed\n\n"
                  "* What went wrong:\nExecution failed for task ':b:test'.\n> There were failing tests.\n\n"
                  "/work/repo/a/core/src/test/java/p/X.java:3: error: oops\n"
                  "PROGON-TEST FAILURE :a:test E1 p.A > x()\n")
        # a/core's (build) explains a/core's compilation only; :b:test's failing tests are none the listener saw
        self.assertEqual([r.split(":", 2)[1] for r in self.console(gradle).stages(True)], ["core", "b"])
        maven = ("[ERROR] Failed to execute goal org.apache.maven.plugins:maven-compiler-plugin:3.16.0:testCompile "
                 "(default-testCompile) on project twin-tests: Compilation failure\n"
                 "[ERROR] /work/repo/twin/src/test/java/p/X.java:[3,1] cannot find symbol\n")
        # an artifactId that is not its directory's name: told by the poms
        self.assertEqual(self.console(maven).stages(True, {"twin-tests": "twin"}), [])
        self.assertEqual(len(self.console(maven).stages(True, {})), 1)

    def test_maven_goals_and_what_surefire_only_logs(self):
        maven = ("[INFO] --- surefire:3.6.1:test (default-test) @ a ---\n"
                 "[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0 <<< FAILURE! -- in p.A\n"
                 "[INFO] --- surefire:3.6.1:test (default-test) @ b ---\n"
                 "[ERROR] There is 1 flake and failOnFlakeCount is set to 1.\n"
                 "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.1:test (default-test) "
                 "on project a: There are test failures.\n"
                 "[ERROR] Failed to execute goal org.apache.maven.plugins:maven-surefire-plugin:3.6.1:test (default-test) "
                 "on project b: \n[ERROR] \n[ERROR] See /work/repo/b/target/surefire-reports for it.\n"
                 "[ERROR] The forked VM terminated\n[ERROR] -> [Help 1]\n")
        console = self.console(maven)
        self.assertEqual(console.stages(True), ["Surefire on b: There is 1 flake and failOnFlakeCount is set to 1.",
                                                "Maven goal test on project b: Failed to execute goal "
                                                "org.apache.maven.plugins:maven-surefire-plugin:3.6.1:test (default-test) "
                                                "on project b: The forked VM terminated"])
        # what Maven only logged fails the run without a failed test too: its exit may be 0
        self.assertEqual(console.stages(False), ["Surefire on b: There is 1 flake and failOnFlakeCount is set to 1."])

    def test_the_listeners_lines_and_mavens_totals(self):
        console = self.console("PROGON-TEST FAILURE :a:test Gradle_Test_Executor_1 p.A > x()\n"
                               "PROGON-TEST SUCCESS :a:test Gradle_Test_Executor_2 p.A > x()\n"
                               "[INFO] --- surefire:3.6.1:test (default-test) @ m ---\n"
                               "[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0, Time elapsed: 0.1 s <<< FAILURE! -- in p.B\n"
                               "[INFO] Results:\n[ERROR] Tests run: 2, Failures: 1, Errors: 1, Skipped: 0, Flakes: 1\n")
        self.assertEqual(console.executions(":a:test"),
                         {"p.A": [("FAILURE", "Gradle_Test_Executor_1", "x()"), ("SUCCESS", "Gradle_Test_Executor_2", "x()")]})
        self.assertEqual((console.maven_classes, console.maven_totals), ([("m", "p.B", 2, 1)], (2, 2)))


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
        counts, failures = self.run_filter("gradle-unit", until="PROGON-TEST FAILURE :core:test Gradle_Test_Executor_1 sample.CalcTest > flaky()")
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
        counts, failures = self.run_filter("maven-unit", until="sample.CalcTest.innerFails -- Time elapsed")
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
                                  twin: ["0", "2", "0", "1"], spock: ["3", "2", "1", "1"],
                                  "sample.app.AppTest (app)": ["1", "0", "0", "1"]})
        self.assertEqual(sorted(failures), sorted([
            core + "\taddFails", core + "\tpositive(int)[2]", core + "\tinnerFails", twin + "\ttwinFails",
            twin + "\tadds", spock + "\tadd fails", spock + "\tdoubles 3"]))


    def test_maven_two_executions_of_one_class_each_with_its_own_rerun(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(JvmAdapter().progress_awk())
        text = ("[INFO] --- surefire:3.6.1:test (first) @ m ---\n"
                "[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0 <<< FAILURE! -- in p.A\n"
                "[ERROR] p.A.x -- Time elapsed: 0.1 s <<< FAILURE!\n"
                "[ERROR] Tests run: 1, Failures: 1, Errors: 0, Skipped: 0 <<< FAILURE! -- in p.A\n"
                "[ERROR] p.A.x -- Time elapsed: 0.1 s <<< FAILURE!\n"
                "[INFO] --- surefire:3.6.1:test (second) @ m ---\n"
                "[ERROR] Tests run: 2, Failures: 1, Errors: 0, Skipped: 0 <<< FAILURE! -- in p.A\n"
                "[ERROR] p.A.y -- Time elapsed: 0.1 s <<< FAILURE!\n"
                "[INFO] Tests run: 1, Failures: 0, Errors: 0, Skipped: 0 -- in p.A\n")
        subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=text,
                       capture_output=True, text=True, check=True)
        # the first execution's x failed on its rerun too; the second's y passed on its rerun: 3 passed, 1 failed
        self.assertEqual((directory / "counts.tsv").read_text(), "p.A (m)\t3\t1\t0\t1\n")
        self.assertEqual((directory / "failures.tsv").read_text(), "p.A (m)\tx\n")

    def test_gradle_two_tests_of_one_name_in_one_round_are_two(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(JvmAdapter().progress_awk())
        text = ("PROGON-TEST FAILURE :a:test E1 p.A > same\nPROGON-TEST SUCCESS :a:test E1 p.A > same\n"
                "PROGON-TEST FAILURE :a:test E1 p.A > x()\nPROGON-TEST SKIPPED :a:test E2 p.A > x()\n")
        subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=text,
                       capture_output=True, text=True, check=True)
        # the second "same" is a test of its own (it does not take back the first's failure); x()'s skipped retry
        # leaves its failure
        self.assertEqual((directory / "counts.tsv").read_text(), "p.A (:a:test)\t1\t2\t0\t-\n")
        self.assertEqual(sorted((directory / "failures.tsv").read_text().splitlines()),
                         ["p.A (:a:test)\tsame", "p.A (:a:test)\tx()"])

    def test_the_files_are_written_before_the_end_of_the_console(self):
        directory = Path(tempfile.mkdtemp(prefix="progon JVM's "))
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(JvmAdapter().progress_awk())
        # as the runner runs it: mawk reads its input line by line only with -W interactive
        version = subprocess.run(["awk", "-W", "version"], capture_output=True, text=True).stdout
        flags = ["-W", "interactive"] if "mawk" in version else []
        awk = subprocess.Popen(["awk"] + flags + ["-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(awk.wait)
        self.addCleanup(awk.stdin.close)

        def feed(line):
            awk.stdin.write(line + "\n")
            awk.stdin.flush()
            # AWK echoes each line before handling it, so the echo only confirms the preceding line was handled.
            self.assertEqual(awk.stdout.readline(), line + "\n")

        feed("PROGON-TEST FAILURE :a:test Gradle_Test_Executor_1 p.A > x()")
        feed("PROGON-TEST SUCCESS :a:test Gradle_Test_Executor_1 p.A > y()")
        feed("noise")
        failures = directory / "failures.tsv"
        self.assertEqual(failures.read_text(), "p.A (:a:test)\tx()\n")
        # A poll that has opened the previous list still reads it after the retry is published.
        with failures.open() as previous:
            feed("PROGON-TEST SUCCESS :a:test Gradle_Test_Executor_2 p.A > x()")
            feed("noise")
            self.assertEqual(previous.read(), "p.A (:a:test)\tx()\n")
        self.assertEqual((directory / "counts.tsv").read_text(), "p.A (:a:test)\t2\t0\t0\t-\n")
        self.assertEqual(failures.read_text(), "")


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
                           # what hides the console progon checks the reports against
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

    def test_a_quiet_maven_config_is_refused_and_the_modules_named_by_their_poms(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for path, artifact in (("pom.xml", "parent"), ("twin/pom.xml", "twin-tests")):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text('<project xmlns="http://maven.apache.org/POM/4.0.0"><parent><artifactId>p'
                                     '</artifactId></parent><artifactId>%s</artifactId></project>' % artifact)
        selection = {"build": "maven"}
        JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir="."), selection, root)
        self.assertEqual(selection["maven_modules"], {"parent": "", "twin-tests": "twin"})
        (root / ".mvn").mkdir()
        # a comment that names -q is a comment (Maven 3.9.3 and later)
        (root / ".mvn" / "maven.config").write_text("-B\n# -q is disabled for this project\n")
        JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir="."), {"build": "maven"}, root)
        (root / ".mvn" / "maven.config").write_text("-B\n--quiet\n")
        with self.assertRaises(UsageError):
            JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir="."), {"build": "maven"}, root)
        (root / ".mvn" / "maven.config").write_text("-B\n")

    def test_quiet_flags_are_maven_s_only(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "pom.xml").write_text("<project><artifactId>a</artifactId></project>")
        for options in ({"args": ["-q"]}, {"args": ["--quiet"]}, {"args": ["-l", "x"]}, {"args": ["--log-file=x"]},
                        {"goals": ["-q", "verify"]}):
            with self.subTest(options=options), self.assertRaises(UsageError):
                JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir=".", options=dict(
                    {"args": [], "goals": ["test"]}, **options)), {"build": "maven"}, root)
        # Gradle's --quiet keeps the listener's lines: accepted
        checked = JvmAdapter().validate_options({"build": "gradle", "args": ["--quiet"]}, lambda key, message: self.fail(message))
        self.assertEqual(checked["args"], ["--quiet"])
        JvmAdapter().snapshot_extras(types.SimpleNamespace(workdir=".", options=checked), {"build": "gradle"}, root)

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
  printf 'gradle-home %%s\\nmaven-home %%s\\ntasks %%s\\nmaven-args %%s\\n' "${GRADLE_USER_HOME:-}" "${MAVEN_USER_HOME:-}" \\
    "${PROGON_TASKS_FILE:-}" "${MAVEN_ARGS:-}"
  printf 'java-tool-options %%s\nmaven-opts %%s\n' "${JAVA_TOOL_OPTIONS-unset}" "${MAVEN_OPTS-unset}"; } >> "$log"
# a JVM that JAVA_TOOL_OPTIONS reaches notes it on stderr first
[ -z "${JAVA_TOOL_OPTIONS:-}" ] || printf 'Picked up JAVA_TOOL_OPTIONS: %%s\n' "$JAVA_TOOL_OPTIONS" >&2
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
# a report the project rewrites in place, its time kept as it was: told by its content
printf '<testsuite name="t"><testcase classname="d.T" name="rewritten"/></testsuite>' > custom/reports/TEST-d.T.xml
touch -t 200001010000 custom/reports/TEST-d.T.xml
if [ -n "${PROGON_TOOL_UNREADABLE:-}" ]; then
  printf '<testsuite/>' > custom/reports/TEST-u.T.xml && chmod 0 custom/reports/TEST-u.T.xml
fi
exit "${PROGON_TOOL_EXIT:-0}"
"""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())  # one HOME for every run of a test: what the runs leave there
        self.addCleanup(shutil.rmtree, self.home)

    def run_fragment(self, build, options=None, wrapper=None, selection=None, tool_exit=0, unreadable=False,
                     before=None, env_extra=None):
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
        (repo / "custom" / "reports" / "TEST-d.T.xml").write_text('<testsuite><testcase classname="d.T" name="stale"/></testsuite>')
        # an earlier report whose name awk would read escapes in: unchanged, so not this run's
        escaped = repo / "custom" / "reports" / "TEST-e\\tx.xml"
        escaped.write_text('<testsuite><testcase classname="e.T" name="stale"/></testsuite>')
        os.utime(escaped, (old, old))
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
        if unreadable:
            env["PROGON_TOOL_UNREADABLE"] = "1"
        for name in ("JAVA_TOOL_OPTIONS", "MAVEN_OPTS", "PROGON_NETWORK_IPV6"):
            env.pop(name, None)
        env.update(env_extra or {})
        if before:
            before(repo)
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
                                     failed=(work / "r" / "junit-failed.txt").read_text(),
                                     prepare_failed=(work / "r" / jvm.PREPARE_FAILED).read_text())

    FRESH = {"gradle": ["./core/build/test-results/test/TEST-a.T.xml", "./core/target/failsafe-reports/TEST-a.IT.xml",
                        "./custom/reports/TEST-c.T.xml", "./custom/reports/TEST-d.T.xml",
                        "./libs/deep/build/test-results/test/TEST-b.T.xml"],
             "maven": ["./core/target/failsafe-reports/TEST-a.IT.xml", "./core/target/surefire-reports/TEST-a.T.xml",
                       "./custom/reports/TEST-c.T.xml", "./custom/reports/TEST-d.T.xml",
                       "./libs/deep/target/surefire-reports/TEST-b.T.xml"]}

    def test_gradle_through_its_wrapper_each_task_with_its_own_patterns(self):
        run = self.run_fragment("gradle", {"args": ["-Pa b=c d"]}, wrapper="exec", selection={
            "tests": ["lead*"], "tasks": [[":core:test", ["a.B c"]], [":twin:test", []]]})
        self.assertEqual([Path(c).name for c in run.calls], ["gradlew"])
        self.assertEqual(run.argv, ["--no-daemon", "--console=plain", "--continue", "--init-script",
                                    "%s/r/jvm_init.gradle" % run.work, "-Pa b=c d", ":core:test", "--tests", "lead*",
                                    "--tests", "a.B c", ":twin:test", "--tests", "lead*"])
        self.assertEqual(run.fields["tasks"], "%s/r/%s" % (run.work, jvm.TASKS_FILE))  # where the init script writes them
        self.assertEqual(run.fields["gradle-home"], "%s/s/gradle-home" % run.work)  # this run's own
        self.assertTrue((run.work / "r" / "jvm_init.gradle").is_file())  # outside the project tree
        self.assertIn("progon: build tool ./gradlew", run.stream.splitlines())
        # every report the run wrote, wherever; none of an earlier run, no file that is not a report
        self.assertEqual(sorted(run.copied), self.FRESH["gradle"])

    def test_gradle_s_own_jvm_prefers_ipv6_on_such_a_network_only(self):
        # the adapter's real fragment: the build gets the word once after the profile's value; without the server's
        # variable (a network without IPv6, a server before it) the value is the profile's
        option = "-Djava.net.preferIPv6Addresses=true"
        for network, expected in (("1", "-Xss2m " + option), (None, "-Xss2m")):
            with self.subTest(network=network):
                env = {"JAVA_TOOL_OPTIONS": "-Xss2m"}
                if network:
                    env["PROGON_NETWORK_IPV6"] = network
                run = self.run_fragment("gradle", wrapper="exec", env_extra=env)
                self.assertEqual((run.fields["java-tool-options"], run.fields["maven-opts"]), (expected, "unset"))
                # the JVM's note in the stream changes neither the reports read nor the failed lines
                self.assertIn("Picked up JAVA_TOOL_OPTIONS: " + expected, run.stream)
                self.assertEqual((sorted(run.copied), run.failed), (self.FRESH["gradle"], ""))

    def test_gradle_tasks_of_the_profile_and_no_narrowing(self):
        run = self.run_fragment("gradle", {"tasks": ["test", "integrationTest"]})
        self.assertEqual(run.argv[-2:], ["test", "integrationTest"])
        run = self.run_fragment("gradle", {"tasks": ["test", "integrationTest"]}, selection={"tests": ["A"]})
        self.assertEqual(run.argv[-6:], ["test", "--tests", "A", "integrationTest", "--tests", "A"])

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
                                    "-Dmaven.test.failure.ignore=true", "-Dx=a b", "-Dsurefire.failIfNoSpecifiedTests=false",
                                    "-Dtest=A#b c", "-DskipITs=true", "-pl", "core", "-am", "test"])
        self.assertEqual(run.fields["maven-home"], "%s/s/maven-home" % run.work)
        # every mvn of the run, a prepare step's too, gets the run's repository
        self.assertEqual(run.fields["maven-args"], "-Dmaven.repo.local=%s/s/maven-repository" % run.work)
        run = self.run_fragment("maven", {"goals": ["verify"]}, selection={"it_tests": ["CalcIT"]})
        self.assertEqual(run.argv[-6:], ["-Dsurefire.failIfNoSpecifiedTests=false", "-Dfailsafe.failIfNoSpecifiedTests=false",
                                         "-Dit.failIfNoSpecifiedTests=false", "-Dtest=!*", "-Dit.test=CalcIT", "verify"])
        # without progon's narrowing the project's own selections keep its policy
        run = self.run_fragment("maven", {"args": ["-Dtest=Mine"]})
        self.assertFalse([a for a in run.argv if "failIfNoSpecifiedTests" in a])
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

    def test_a_report_the_runner_cannot_read_fails_the_collection(self):
        run = self.run_fragment("gradle", unreadable=True)
        if os.access(run.work / "repo" / "custom" / "reports" / "TEST-u.T.xml", os.R_OK):
            self.skipTest("this user reads any file (root)")
        self.assertIn("unreadable: ./custom/reports/TEST-u.T.xml", run.failed)
        with self.assertRaises(ValueError):
            JvmAdapter().collect(run.work / "r", {}, {"build": "gradle"})

    def test_reports_of_an_earlier_run_that_cannot_be_removed_fail_the_collection(self):
        def locked(repo):
            directory = repo / "core" / "build" / "test-results" / "test"
            directory.chmod(0o555)
            self.addCleanup(directory.chmod, 0o755)
        run = self.run_fragment("gradle", before=locked)
        if not (run.work / "repo" / "core" / "build" / "test-results" / "test" / "TEST-a.Old.xml").exists():
            self.skipTest("this user removes any file (root)")
        self.assertIn("cannot remove the reports of an earlier run", run.prepare_failed)
        with self.assertRaises(ValueError):
            JvmAdapter().collect(run.work / "r", {}, {"build": "gradle"})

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
        lines = [jvm._keep_function(str(work / "r"))] + junit.find_copy_fragment(
            jvm._report_files(), str(work / "r"), keep='progon_jvm_keep "$j"')
        subprocess.run(["sh", "-c", "\n".join(lines)], cwd=str(work / "repo"), check=True, capture_output=True)
        self.assertIn("find failed:", (work / "r" / "junit-failed.txt").read_text())
        with self.assertRaises(ValueError):
            junit.parse_copied(work / "r")


class StopTest(unittest.TestCase):
    """A stop of the test stage: the reports the build wrote before it are copied as at the fragment's end."""

    def test_the_reports_written_before_the_stop_are_copied_once_the_build_had_begun(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work)
        report = work / "r"
        report.mkdir()
        tree = work / "tree"
        (tree / "core" / "build" / "test-results" / "test").mkdir(parents=True)
        old = tree / "core" / "build" / "test-results" / "test" / "TEST-old.xml"
        old.write_text('<testsuite name="old"><testcase name="t"/></testsuite>\n')
        listed = subprocess.run(["cksum", "./core/build/test-results/test/TEST-old.xml"], cwd=tree,
                                capture_output=True, text=True, check=True).stdout
        (report / jvm.BEFORE).write_text(listed)  # the build had not begun: the earlier report is listed
        (report / jvm.START_MARK).write_text("")
        ctx = types.SimpleNamespace(report_dir=str(report))
        lines = "\n".join(JvmAdapter().stop_fragment(None, {}, ctx))
        subprocess.run(["sh", "-c", lines], cwd=tree, check=True)
        self.assertFalse((report / "stopped").exists())  # no stream yet: the build had not begun, nothing is taken
        (report / jvm.STREAM_FILE).write_text("")
        new = tree / "core" / "build" / "test-results" / "test" / "TEST-new.xml"
        new.write_text('<testsuite name="new"><testcase name="before_the_stop"/></testsuite>\n')
        subprocess.run(["sh", "-c", lines], cwd=tree, check=True)
        copied = report / "stopped"
        self.assertEqual((copied / "junit.tsv").read_text(), "1\t./core/build/test-results/test/TEST-new.xml\n")
        self.assertIn("before_the_stop", (copied / "junit" / "1.xml").read_text())
        self.assertTrue((copied / "done").exists())
        # what the collection reads is the stop's copy
        from progon.adapters import junit
        tests, paths = junit.parse_copied(report)
        self.assertEqual(([t["name"] for t in tests], paths),
                         (["before_the_stop"], ["./core/build/test-results/test/TEST-new.xml"]))


class TailNoiseTest(unittest.TestCase):
    def test_the_note_of_java_tool_options_is_not_in_a_failed_stage_s_tail(self):
        import tempfile
        from progon import orchestrate
        from progon.adapters import jvm
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "stream.log"
            log.write_text("> Task :twin:test\nPicked up JAVA_TOOL_OPTIONS: -Djava.net.preferIPv6Addresses=true\n"
                           "BUILD SUCCESSFUL in 18s\n")
            self.assertEqual(orchestrate._tail(log, noise=jvm.JvmAdapter.tail_noise),
                             ["> Task :twin:test", "BUILD SUCCESSFUL in 18s"])
            self.assertIn("Picked up", log.read_text())  # the log keeps it
            self.assertEqual(len(orchestrate._tail(log)), 3)  # other adapters: as before


class Ipv6OptionsTest(unittest.TestCase):
    """On a network with IPv6 the JVM that downloads prefers it: Maven's own, every JVM of a Gradle build (its forked
    daemon too)."""

    def options(self, build):
        from types import SimpleNamespace
        from progon.adapters import jvm
        return jvm.JvmAdapter().ipv6_options(SimpleNamespace(options={"build": build}), None)

    def test_maven(self):
        self.assertEqual(self.options("maven"), {"MAVEN_OPTS": "-Djava.net.preferIPv6Addresses=true"})

    def test_gradle_only_in_its_own_build(self):
        # not for the whole run: a prepare step's `java -version` would print the JVM's note first
        self.assertEqual(self.options("gradle"), {})

    def test_gradle_fragment(self):
        import subprocess
        from progon.adapters import jvm
        for network, profile_value, expected in (("1", None, "-Djava.net.preferIPv6Addresses=true"),
                                                 ("1", "-Xss2m", "-Xss2m -Djava.net.preferIPv6Addresses=true"),
                                                 ("", "-Xss2m", "-Xss2m"), ("", None, "unset")):
            with self.subTest(network=network, profile_value=profile_value):
                env = {"PATH": "/usr/bin:/bin", "PROGON_NETWORK_IPV6": network}
                if profile_value is not None:
                    env["JAVA_TOOL_OPTIONS"] = profile_value
                result = subprocess.run(["sh", "-c", jvm.GRADLE_IPV6 + '\nprintf %s "${JAVA_TOOL_OPTIONS-unset}"'],
                                        capture_output=True, text=True, env=env)
                self.assertEqual(result.stdout, expected)


if __name__ == "__main__":
    unittest.main()
