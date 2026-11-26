""".NET adapter: real TRX and console output of tests/samples/dotnet-basic (.NET 10, xUnit 2.9, VSTest) and
tests/samples/dotnet-mtp (.NET 10, xUnit v3 3.2.2 on Microsoft.Testing.Platform through global.json).

`unit` is `dotnet test --filter Category!=Hang`; `hang` is `--filter Category=Hang`
with `--blame-hang-timeout 30s`. The `mtp-*` fixtures are MTP-mode runs: `mtp-unit` with
`--filter-not-trait Category=Hang`, `mtp-hang` with `--filter-trait Category=Hang` and the hang dump
extension at 30 s, `mtp-zero` with `--filter-class Nope.Missing`, `mtp-badarg` with an option the test
application does not know; `mtp-mstest` is an MSTest 4.0.2 project on MTP and `mtp-vstest-project` the same
project before it enabled the MSTest runner. Expected outcomes follow what each test is written to do.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.dotnet import DotnetAdapter, combine_filters, quote
from progon.errors import UsageError
from progon.script import _progress_function

FIXTURES = Path(__file__).parent / "fixtures" / "dotnet"
SUITE = "Sample.Tests.CalculatorTests"


def collect(name, selection=None):
    tests, _, _ = DotnetAdapter().collect(FIXTURES / name, {}, selection or {})
    return {(t["suite"][0], t["name"]): t for t in tests}


def mtp_selection(xunit=True, hang_dump=False, **extra):
    return dict({"runner": "mtp", "filter": None, "xunit_filters": [],
                 "mtp": {"xunit": xunit, "hang_dump": hang_dump, "target": [],
                         "hang_timeout_seconds": 30 if hang_dump else None}}, **extra)


class TrxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tests = collect("unit")

    def test_outcomes(self):
        statuses = {name: t["status"] for (suite, name), t in self.tests.items()}
        self.assertEqual(statuses, {
            "AddPasses": model.PASSED,
            "AddFails": model.FAILED,
            "Skipped": model.SKIPPED,
            "DivideTheory(a: 2, b: 1, expected: 2)": model.PASSED,
            "DivideTheory(a: 4, b: 2, expected: 3)": model.FAILED,
            "Throws": model.FAILED,
        })
        self.assertEqual({suite for suite, _ in self.tests}, {SUITE})

    def test_assertion_message_and_location(self):
        test = self.tests[(SUITE, "AddFails")]
        self.assertTrue(test["message"].startswith("Assert.Equal() Failure: Values differ"))
        self.assertIn("Expected: 5", test["message"])
        self.assertEqual((test["filePath"], test["line"]), ("Sample.Tests/CalculatorTests.cs", 18))

    def test_exception_location_is_the_throwing_frame(self):
        test = self.tests[(SUITE, "Throws")]
        self.assertEqual(test["message"], "System.DivideByZeroException : Attempted to divide by zero.")
        self.assertEqual((test["filePath"], test["line"]), ("Sample.Tests/CalculatorTests.cs", 9))
        self.assertIn("Calculator.Divide", test["trace"])

    def test_skip_reason(self):
        self.assertEqual(self.tests[(SUITE, "Skipped")]["message"], "not today")


class HangTest(unittest.TestCase):
    def test_hung_test_is_a_timeout_failure(self):
        tests = collect("hang")
        test = tests[("Sample.Tests.HangTests", "HangsForever")]
        self.assertEqual((test["status"], test["rawStatus"]), (model.FAILED, "timeout"))
        self.assertIn("inactivity time of 30 seconds", test["message"])

    def test_crash_without_blame_message_is_a_crash(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        text = (FIXTURES / "hang" / "console.log").read_text()
        text = "\n".join(l for l in text.splitlines() if "inactivity time" not in l)
        (directory / "console.log").write_text(text)
        tests, _, _ = DotnetAdapter().collect(directory, {}, {})
        self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("HangsForever", "crashed")])


class MtpReportTest(unittest.TestCase):
    def test_xunit_trx_outcomes_messages_and_places(self):
        tests = collect("mtp-unit", mtp_selection())
        suite = "Sample.Mtp.Tests.CalculatorTests"
        self.assertEqual({(s, n): t["status"] for (s, n), t in tests.items()}, {
            ("Sample.Mtp.Tests.GreeterTests", "Greets"): model.PASSED,
            (suite, "AddPasses"): model.PASSED,
            (suite, "AddFails"): model.FAILED,
            (suite, "Skipped"): model.SKIPPED,
            (suite, "DivideTheory(a: 2, b: 1, expected: 2)"): model.PASSED,
            (suite, "DivideTheory(a: 4, b: 2, expected: 3)"): model.FAILED,
            (suite, "Throws"): model.FAILED,
        })
        self.assertIn("Expected: 5", tests[(suite, "AddFails")]["message"])
        self.assertEqual((tests[(suite, "AddFails")]["filePath"], tests[(suite, "AddFails")]["line"]),
                         ("Sample.Mtp.Tests/CalculatorTests.cs", 18))
        self.assertEqual(tests[(suite, "Throws")]["message"], "System.DivideByZeroException : Attempted to divide by zero.")
        self.assertEqual(tests[(suite, "Skipped")]["message"], "not today")

    def test_the_place_is_the_test_frame_not_the_framework_assertion_frame(self):
        test = collect("mtp-mstest", mtp_selection(xunit=False))[("MsSample.Tests.MathTests", "AddFails")]
        self.assertEqual((test["status"], test["filePath"], test["line"]), (model.FAILED, "MsSample.Tests/MathTests.cs", 12))

    def test_a_test_in_the_hang_log_is_a_timeout_failure(self):
        tests = collect("mtp-hang", mtp_selection(hang_dump=True))
        self.assertEqual(list(tests), [("Sample.Mtp.Tests.HangTests", "HangsForever")])
        test = tests[("Sample.Mtp.Tests.HangTests", "HangsForever")]
        self.assertEqual((test["status"], test["rawStatus"]), (model.FAILED, "timeout"))
        self.assertIn("after 00:00:29", test["message"])
        self.assertIn("30 s", test["message"])

    def test_zero_tests_ran_is_an_empty_report_not_a_failed_stage(self):
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-zero", {}, mtp_selection())
        self.assertEqual((tests, stages), ([], []))

    def test_a_refused_command_line_names_what_progon_passed(self):
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-badarg", {"args": ["--no-such-option"]},
                                                   mtp_selection(hang_dump=True))
        self.assertEqual(tests, [])
        self.assertEqual([s["status"] for s in stages], ["fail"])
        self.assertIn("exit code 5", stages[0]["reason"])
        self.assertIn("--no-such-option", stages[0]["reason"])

    def test_report_trx_needs_its_package_when_refused(self):
        _, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-badarg", {}, mtp_selection(xunit=False))
        self.assertIn("Microsoft.Testing.Extensions.TrxReport", stages[0]["reason"])

    def test_a_vstest_project_under_an_mtp_global_json_is_named(self):
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-vstest-project", {}, mtp_selection(xunit=False))
        self.assertEqual(tests, [])
        self.assertIn("MsSample.Tests.csproj", stages[0]["reason"])


class MtpProfile:
    def __init__(self, workdir=".", runner="auto", project=None, filter=None):
        self.workdir = workdir
        self.test_timeout_seconds = 45
        self.options = {"runner": runner, "project": project, "restore": True, "configuration": None, "args": []}
        self.selection = {"filter": filter, "allow": ["filter"]}


XUNIT_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="xunit.v3.mtp-v2" Version="3.2.2" />%s</ItemGroup></Project>'
MSTEST_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="MSTest" Version="4.0.2" /></ItemGroup></Project>'
HANG_DUMP = '<PackageReference Include="Microsoft.Testing.Extensions.HangDump" Version="2.4.1" />'
MTP_GLOBAL_JSON = {"test": {"runner": "Microsoft.Testing.Platform"}}


class MtpModeTest(unittest.TestCase):
    def setUp(self):
        self.src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.src)

    def write(self, path, text):
        (self.src / path).parent.mkdir(parents=True, exist_ok=True)
        (self.src / path).write_text(text if isinstance(text, str) else json.dumps(text))

    def resolve(self, profile, narrowing=()):
        adapter = DotnetAdapter()
        selection = adapter.parse_narrowing(list(narrowing), profile)
        adapter.snapshot_extras(profile, selection, self.src)
        return selection

    def test_the_runner_comes_from_the_global_json_dotnet_finds_from_the_workdir(self):
        cases = [
            ("an MTP global.json at the root", {"global.json": MTP_GLOBAL_JSON}, "auto", "mtp"),
            ("no global.json", {}, "auto", "vstest"),
            ("a nearer global.json without a test runner", {"global.json": MTP_GLOBAL_JSON,
                                                            "tests/global.json": {"sdk": {"version": "10.0.100"}}},
             "auto", "vstest"),
            ("VSTest named explicitly", {"global.json": {"test": {"runner": "VSTest"}}}, "auto", "vstest"),
            ("the option forces MTP", {}, "mtp", "mtp"),
            ("the option forces VSTest", {"global.json": MTP_GLOBAL_JSON}, "vstest", "vstest"),
        ]
        for label, files, option, expected in cases:
            with self.subTest(label):
                self.setUp()
                self.write("tests/T/T.csproj", XUNIT_PROJECT % "")
                for path, text in files.items():
                    self.write(path, text)
                selection = self.resolve(MtpProfile(workdir="tests", runner=option, project="T/T.csproj"))
                self.assertEqual(selection["runner"], expected)

    def test_an_unreadable_global_json_asks_for_the_runner_option(self):
        self.write("global.json", "{ // a comment\n }")
        with self.assertRaises(UsageError) as caught:
            self.resolve(MtpProfile())
        self.assertIn("options.runner", str(caught.exception))

    def test_the_framework_picks_the_report_and_the_hang_dump_is_used_only_when_referenced(self):
        cases = [
            ("xUnit v3", XUNIT_PROJECT % "", "--report-xunit-trx", False),
            ("xUnit v3 with the hang dump extension", XUNIT_PROJECT % HANG_DUMP, "--report-xunit-trx", True),
            ("MSTest", MSTEST_PROJECT, "--report-trx", False),
        ]
        for label, project, report, hang_dump in cases:
            with self.subTest(label):
                self.setUp()
                self.write("global.json", MTP_GLOBAL_JSON)
                self.write("T/T.csproj", project)
                profile = MtpProfile(project="T/T.csproj")
                selection = self.resolve(profile)
                ctx = type("Ctx", (), {"report_dir": "/r/dotnet", "exit_file": "/r/exit"})()
                command = DotnetAdapter().test_fragment(profile, selection, ctx)
                self.assertIn(quote(["--project", "T/T.csproj"]), command)
                self.assertIn(report, command.split())
                self.assertIn(quote(["--ignore-exit-code", "8"]), command)
                self.assertEqual(quote(["--hangdump-timeout", "45s"]) in command, hang_dump)
                self.assertNotIn("--logger", command)

    def test_a_solution_is_named_with_the_solution_option(self):
        self.write("global.json", MTP_GLOBAL_JSON)
        self.write("App.slnx", "<Solution />")
        self.write("T/T.csproj", XUNIT_PROJECT % "")
        self.assertEqual(self.resolve(MtpProfile(project="App.slnx"))["mtp"]["target"], ["--solution", "App.slnx"])

    def test_narrowing_that_the_framework_does_not_take_is_a_usage_error(self):
        cases = [
            ("a VSTest expression for xUnit v3", XUNIT_PROJECT % "", "mtp", None, ["FullyQualifiedName~A|FullyQualifiedName~B"]),
            ("a profile VSTest filter for xUnit v3", XUNIT_PROJECT % "", "mtp", "Category!=Hang", []),
            ("an xUnit option for MSTest", MSTEST_PROJECT, "mtp", None, ["--filter-class", "A.B"]),
            ("an xUnit option on VSTest", XUNIT_PROJECT % "", "vstest", None, ["--filter-class", "A.B"]),
        ]
        for label, project, runner, profile_filter, narrowing in cases:
            with self.subTest(label):
                self.setUp()
                self.write("T/T.csproj", project)
                with self.assertRaises(UsageError):
                    self.resolve(MtpProfile(runner=runner, project="T/T.csproj", filter=profile_filter), narrowing)

    def test_xunit_and_mstest_projects_together_are_refused(self):
        self.write("global.json", MTP_GLOBAL_JSON)
        self.write("A/A.csproj", XUNIT_PROJECT % "")
        self.write("B/B.csproj", MSTEST_PROJECT)
        with self.assertRaises(UsageError) as caught:
            self.resolve(MtpProfile())
        self.assertIn("mstest", str(caught.exception))

    def test_xunit_filter_options_reach_the_command_and_vstest_filters_reach_mstest(self):
        self.write("global.json", MTP_GLOBAL_JSON)
        self.write("T/T.csproj", XUNIT_PROJECT % "")
        selection = self.resolve(MtpProfile(project="T/T.csproj"),
                                 ["--filter-class", "Ns.A", "Ns.B", "--filter-method=Ns.C.M"])
        self.assertEqual(selection["xunit_filters"], ["--filter-class", "Ns.A", "Ns.B", "--filter-method", "Ns.C.M"])
        self.setUp()
        self.write("global.json", MTP_GLOBAL_JSON)
        self.write("T/T.csproj", MSTEST_PROJECT)
        selection = self.resolve(MtpProfile(project="T/T.csproj"), ["FullyQualifiedName~OtherTests"])
        self.assertEqual(selection["filter"], "FullyQualifiedName~OtherTests")


class SelectionTest(unittest.TestCase):
    class Profile:
        selection = {"filter": "Category!=Integration", "allow": ["filter"]}

    def test_profile_filter_and_narrowing_are_combined(self):
        selection = DotnetAdapter().parse_narrowing(["FullyQualifiedName~Session"], self.Profile())
        self.assertEqual(selection["filter"], "(Category!=Integration)&(FullyQualifiedName~Session)")

    def test_no_filter(self):
        self.assertIsNone(combine_filters([None]))

    def test_narrowing_that_cannot_be_given_is_refused_before_the_snapshot(self):
        cases = [
            ("an unknown flag", ["--no-build"]),
            ("an xUnit option without a value", ["--filter-class"]),
            ("an expression and an xUnit option", ["FullyQualifiedName~A", "--filter-class", "A"]),
            ("a query and a simple xUnit filter", ["--filter-query", "/*/*/A", "--filter-class", "A"]),
        ]
        profile = self.Profile()
        profile.options = {"runner": "auto"}
        for label, args in cases:
            with self.subTest(label), self.assertRaises(UsageError):
                DotnetAdapter().parse_narrowing(args, profile)


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class DotnetProgressTest(unittest.TestCase):
    def test_console_lines_become_counts_and_failures(self):
        mtp_suite = "Sample.Mtp.Tests.CalculatorTests"
        cases = [
            ("VSTest", "unit", "%s\t2\t3\t1\t1\n" % SUITE, SUITE),
            ("MTP", "mtp-unit", "Sample.Mtp.Tests.GreeterTests\t1\t0\t0\t1\n%s\t2\t3\t1\t1\n" % mtp_suite, mtp_suite),
        ]
        for label, fixture, counts, suite in cases:
            with self.subTest(label):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                                   + _progress_function(DotnetAdapter()) + ["progon_progress"])
                data = (FIXTURES / fixture / "console.log").read_bytes()
                result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
                self.assertEqual(result.stdout, data)
                self.assertEqual((directory / "counts.tsv").read_text(), counts)
                self.assertEqual(sorted((directory / "failures.tsv").read_text().splitlines()), [
                    suite + "\tAddFails",
                    suite + "\tDivideTheory(a: 4, b: 2, expected: 3)",
                    suite + "\tThrows",
                ])


if __name__ == "__main__":
    unittest.main()
