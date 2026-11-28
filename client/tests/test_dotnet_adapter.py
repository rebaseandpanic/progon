""".NET adapter: real TRX and console output of tests/samples/dotnet-basic (.NET 10, xUnit 2.9, VSTest) and
tests/samples/dotnet-mtp (.NET 10, xUnit v3 3.2.2 on Microsoft.Testing.Platform through global.json).

`unit` is `dotnet test --filter Category!=Hang`; `hang` is `--filter Category=Hang`
with `--blame-hang-timeout 30s`. The `mtp-*` fixtures are MTP-mode runs: `mtp-unit` with
`--filter-not-trait Category=Hang`, `mtp-hang` with `--filter-trait Category=Hang` and the hang dump
extension at 30 s, `mtp-zero` with `--filter-class Nope.Missing`, `mtp-badarg` with an option the test
application does not know; `mtp-mstest` is an MSTest 4.0.2 project on MTP and `mtp-vstest-project` the same
project before it enabled the MSTest runner. The `vstest-*`, `mtp-nunit`, `mtp-tunit*` and `bridge-*` fixtures are
real runs of tests/samples/dotnet-frameworks (VSTest: NUnit, MSTest, xUnit v3 3.2.2, Expecto, Reqnroll on xUnit v2),
dotnet-mtp-frameworks (TUnit, NUnit on MTP) and dotnet-mtp-sdk9 (TUnit and the MSTest runner under the .NET 9 SDK
without an MTP global.json); `vstest-mtp-project` is xUnit v3 4.0.3 (an MTP application) under the .NET 10 SDK's
VSTest mode. Expected outcomes follow what each test is written to do.
"""

import json
import os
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


def collect_dir(directory, selection=None):
    tests, _, _ = DotnetAdapter().collect(directory, {}, selection or {})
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

    def test_tunit_trx_outcomes_places_and_skip_reason(self):
        tests = collect("mtp-tunit", mtp_selection(xunit=False))
        suite = "TUnitSample.Tests.CalculatorTests"
        self.assertEqual({(s, n): t["status"] for (s, n), t in tests.items()}, {
            ("TUnitSample.Tests.GreeterTests", "Greets"): model.PASSED,
            (suite, "AddPasses"): model.PASSED,
            (suite, "AddFails"): model.FAILED,
            (suite, "Skipped"): model.SKIPPED,
            (suite, "DivideTheory(2, 1, 2)"): model.PASSED,
            (suite, "DivideTheory(4, 2, 3)"): model.FAILED,
            (suite, "Throws"): model.FAILED,
            (suite, "SlowPasses"): model.PASSED,
        })
        self.assertIn("Expected to be 5", tests[(suite, "AddFails")]["message"])
        self.assertEqual((tests[(suite, "AddFails")]["filePath"], tests[(suite, "AddFails")]["line"]),
                         ("TUnitSample.Tests/CalculatorTests.cs", 17))
        # TUnit writes the skip reason as the result's debug trace, `Skipped: <reason>`.
        self.assertEqual(tests[(suite, "Skipped")]["message"], "not today")

    def test_a_refusal_names_the_option_the_test_application_did_not_know(self):
        _, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-tunit-filter", {},
                                               mtp_selection(xunit=False, filter="FullyQualifiedName~CalculatorTests"))
        self.assertIn("unknown option --filter", stages[0]["reason"])

    def test_a_vstest_project_under_an_mtp_global_json_is_named(self):
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-vstest-project", {}, mtp_selection(xunit=False))
        self.assertEqual(tests, [])
        self.assertIn("MsSample.Tests.csproj", stages[0]["reason"])


CALC_NAMES = {"AddPasses": model.PASSED, "AddFails": model.FAILED, "Skipped": model.SKIPPED, "Throws": model.FAILED}


def calculator(namespace, theory, greeter=True):
    """The outcomes of the samples' CalculatorTests (and GreeterTests): what each test is written to do."""
    suite = namespace + ".CalculatorTests"
    expected = {(suite, name): status for name, status in CALC_NAMES.items()}
    expected[(suite, theory % (2, 1, 2))] = model.PASSED
    expected[(suite, theory % (4, 2, 3))] = model.FAILED
    if greeter:
        expected[(namespace + ".GreeterTests", "Greets")] = model.PASSED
    return expected


TUNIT = {**calculator("TUnitSample.Tests", "DivideTheory(%d, %d, %d)"),
         ("TUnitSample.Tests.CalculatorTests", "SlowPasses"): model.PASSED}
REQNROLL_SUITE = "ReqnrollSample.Tests.Features.CalculatorFeature"
DIVIDE = 'Divide(a: "%d", b: "%d", result: "%d", __pickleIndex: "%d", exampleTags: [])'
# fixture: (selection, outcomes, (suite, name) of a failure and its (file, line), skip reason)
FRAMEWORKS = {
    "vstest-nunit": ({}, calculator("NUnitSample.Tests", "DivideTheory(%d,%d,%d)"),
                     ("NUnitSample.Tests.CalculatorTests", "AddFails"), ("NUnitSample.Tests/CalculatorTests.cs", 17),
                     "not today"),
    "vstest-mstest": ({}, calculator("MsTestSample.Tests", "DivideTheory (%d,%d,%d)"),
                      ("MsTestSample.Tests.CalculatorTests", "AddFails"), ("MsTestSample.Tests/CalculatorTests.cs", 18),
                      "not today"),
    "vstest-xunit3": ({}, calculator("XunitV3Sample.Tests", "DivideTheory(a: %d, b: %d, expected: %d)"),
                      ("XunitV3Sample.Tests.CalculatorTests", "AddFails"),
                      ("XunitV3Sample.Tests/CalculatorTests.cs", 18), "not today"),
    "vstest-expecto": ({}, {("calculator", "add passes"): model.PASSED, ("calculator", "add fails"): model.FAILED,
                            ("calculator", "skipped"): model.SKIPPED, ("calculator", "throws"): model.FAILED,
                            ("calculator.divide", "2 by 1"): model.PASSED,
                            ("calculator.divide", "4 by 2"): model.FAILED, ("greeter", "greets"): model.PASSED},
                       ("calculator", "add fails"), ("ExpectoSample.Tests/CalculatorTests.fs", 12), "not today"),
    "vstest-reqnroll": ({}, {(REQNROLL_SUITE, "Add two numbers"): model.PASSED,
                             (REQNROLL_SUITE, "Add wrongly"): model.FAILED,
                             (REQNROLL_SUITE, "Not today"): model.SKIPPED,
                             (REQNROLL_SUITE, DIVIDE % (2, 1, 2, 3)): model.PASSED,
                             (REQNROLL_SUITE, DIVIDE % (4, 2, 3, 4)): model.FAILED,
                             (REQNROLL_SUITE, "A step nobody wrote"): model.FAILED},
                        (REQNROLL_SUITE, "Add wrongly"), ("ReqnrollSample.Tests/CalculatorSteps.cs", 23), "Ignored"),
    "mtp-nunit": (mtp_selection(xunit=False), calculator("NUnitMtpSample.Tests", "DivideTheory(%d,%d,%d)"),
                  ("NUnitMtpSample.Tests.CalculatorTests", "AddFails"), ("NUnitMtpSample.Tests/CalculatorTests.cs", 17),
                  "not today"),
    "bridge-tunit": (mtp_selection(xunit=False, runner="mtp-bridge"), TUNIT,
                     ("TUnitSample.Tests.CalculatorTests", "AddFails"), ("TUnitSample.Tests/CalculatorTests.cs", 17),
                     "not today"),
    "bridge-mstest": (mtp_selection(xunit=False, runner="mtp-bridge"),
                      calculator("MsTestRunnerSample.Tests", "DivideTheory (%d,%d,%d)"),
                      ("MsTestRunnerSample.Tests.CalculatorTests", "AddFails"),
                      ("MsTestRunnerSample.Tests/CalculatorTests.cs", 18), "not today"),
}


class FrameworkReportTest(unittest.TestCase):
    """Real reports of the framework samples (tests/samples/dotnet-frameworks, -mtp-frameworks, -mtp-sdk9)."""

    def test_outcomes_failure_places_and_skip_reasons(self):
        for fixture, (selection, outcomes, failed, place, reason) in FRAMEWORKS.items():
            with self.subTest(fixture):
                tests = collect(fixture, selection)
                self.assertEqual({key: t["status"] for key, t in tests.items()}, outcomes)
                self.assertEqual((tests[failed]["filePath"], tests[failed]["line"]), place)
                skipped = [t for t in tests.values() if t["status"] == model.SKIPPED]
                self.assertEqual([t["message"] for t in skipped], [reason])

    def test_an_mtp_application_under_the_vstest_target_of_the_net_10_sdk_asks_for_the_mtp_mode(self):
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "vstest-mtp-project", {}, {"runner": "vstest"})
        self.assertEqual(tests, [])
        self.assertEqual([s["status"] for s in stages], ["fail"])
        self.assertIn("global.json", stages[0]["reason"])
        self.assertIn("Microsoft.Testing.Platform", stages[0]["reason"])

    def test_a_narrowed_tunit_run_reports_what_the_filter_selected(self):
        # mtp-tunit-narrow: `--treenode-filter '/*/*/CalculatorTests/AddFails'`; mtp-tunit-none: '/*/*/Nope/*'.
        tests = collect("mtp-tunit-narrow", mtp_selection(xunit=False, treenode_filter="/*/*/CalculatorTests/AddFails"))
        self.assertEqual({key: t["status"] for key, t in tests.items()},
                         {("TUnitSample.Tests.CalculatorTests", "AddFails"): model.FAILED})
        tests, stages, _ = DotnetAdapter().collect(FIXTURES / "mtp-tunit-none", {},
                                                   mtp_selection(xunit=False, treenode_filter="/*/*/Nope/*"))
        self.assertEqual((tests, stages), ([], []))

    def test_the_sdk_10_hint_names_the_runner_option_a_profile_forces(self):
        for runner, expected in (("auto", "progon then switches"), ("mtp-bridge", 'options.runner to "auto" or "mtp"'),
                                 ("vstest", 'options.runner to "auto" or "mtp"')):
            with self.subTest(runner):
                selection = (mtp_selection(xunit=False, runner=runner) if runner == "mtp-bridge"
                             else {"runner": "vstest"})
                _, stages, _ = DotnetAdapter().collect(FIXTURES / "vstest-mtp-project", {"runner": runner}, selection)
                self.assertIn(expected, stages[0]["reason"])

    def test_a_place_with_spaces_and_a_snapshot_frame_of_the_message_before_a_foreign_trace(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        text = (FIXTURES / "vstest-expecto" / "unit.trx").read_text(encoding="utf-8-sig")
        text = text.replace("/work/repo/ExpectoSample.Tests/CalculatorTests.fs", "/work/repo/Test Cases/CalculatorTests.fs")
        text = text.replace("<ErrorInfo>\n          <Message>\nthe sum.",
                            "<ErrorInfo>\n          <StackTrace>   at Expecto.Impl.run() in /_/src/Expecto.fs:line 9</StackTrace>"
                            "\n          <Message>\nthe sum.")
        (directory / "unit.trx").write_text(text, encoding="utf-8")
        tests = collect_dir(directory)
        self.assertEqual((tests[("calculator", "add fails")]["filePath"], tests[("calculator", "add fails")]["line"]),
                         ("Test Cases/CalculatorTests.fs", 12))
        self.assertEqual((tests[("calculator", "throws")]["filePath"], tests[("calculator", "throws")]["line"]),
                         ("Test Cases/CalculatorTests.fs", 6))

    def test_a_refused_option_under_the_vstest_mode_sdk_is_named(self):
        _, stages, _ = DotnetAdapter().collect(FIXTURES / "bridge-badarg", {"args": ["--no-such-option"]},
                                               mtp_selection(xunit=False, runner="mtp-bridge"))
        self.assertIn("unknown option --no-such-option", stages[0]["reason"])


class MtpProfile:
    def __init__(self, workdir=".", runner="auto", project=None, filter=None):
        self.workdir = workdir
        self.test_timeout_seconds = 45
        self.options = {"runner": runner, "project": project, "restore": True, "configuration": None, "args": []}
        self.selection = {"filter": filter, "allow": ["filter"]}


XUNIT_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="xunit.v3.mtp-v2" Version="3.2.2" />%s</ItemGroup></Project>'
MSTEST_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="MSTest" Version="4.0.2" /></ItemGroup></Project>'
# An MSTest project on its MTP runner (still a VSTest-mode project for `dotnet test` without the bridge property).
MSTEST_RUNNER = ('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><EnableMSTestRunner>true</EnableMSTestRunner>'
                 '<OutputType>Exe</OutputType></PropertyGroup><ItemGroup><PackageReference Include="MSTest" '
                 'Version="4.0.2" /></ItemGroup></Project>')
XUNIT2_PROJECT = ('<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="Microsoft.NET.Test.Sdk" '
                  'Version="17.11.1" /><PackageReference Include="xunit" Version="2.9.2" /><PackageReference '
                  'Include="xunit.runner.visualstudio" Version="2.8.2" /></ItemGroup></Project>')
LIBRARY_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net9.0</TargetFramework></PropertyGroup></Project>'
TUNIT_PROJECT = '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="TUnit" Version="1.88.0" /></ItemGroup></Project>'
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
            ("a VSTest expression for TUnit", TUNIT_PROJECT, "mtp", None, ["FullyQualifiedName~CalculatorTests"]),
            ("a profile VSTest filter for TUnit", TUNIT_PROJECT, "mtp", "Category!=Slow", []),
            ("a tree-node filter for MSTest", MSTEST_PROJECT, "mtp", None, ["--treenode-filter", "/*/*/A/*"]),
            ("a tree-node filter for xUnit v3", XUNIT_PROJECT % "", "mtp", None, ["--treenode-filter", "/*/*/A/*"]),
            ("a tree-node filter on VSTest", TUNIT_PROJECT, "vstest", None, ["--treenode-filter", "/*/*/A/*"]),
            ("an xUnit option for TUnit", TUNIT_PROJECT, "mtp", None, ["--filter-class", "A.B"]),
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

    def test_mtp_applications_without_an_mtp_global_json_run_under_the_vstest_mode_sdk(self):
        bridge = '<Project><PropertyGroup><TestingPlatformDotnetTestSupport>true</TestingPlatformDotnetTestSupport></PropertyGroup></Project>'
        cases = [
            ("TUnit, whose package sets the property", {"T/T.csproj": TUNIT_PROJECT}, "mtp-bridge"),
            ("the property in Directory.Build.props", {"T/T.csproj": MSTEST_RUNNER, "Directory.Build.props": bridge},
             "mtp-bridge"),
            ("MSTest without the property", {"T/T.csproj": MSTEST_PROJECT}, "vstest"),
            ("TUnit under an MTP global.json", {"T/T.csproj": TUNIT_PROJECT, "global.json": MTP_GLOBAL_JSON}, "mtp"),
        ]
        for label, files, expected in cases:
            with self.subTest(label):
                self.setUp()
                for path, text in files.items():
                    self.write(path, text)
                self.assertEqual(self.resolve(MtpProfile(project="T/T.csproj"))["runner"], expected)

    def test_the_runner_follows_the_msbuild_files_of_the_projects_the_run_tests(self):
        bridge = '<Project><PropertyGroup><TestingPlatformDotnetTestSupport>true</TestingPlatformDotnetTestSupport></PropertyGroup></Project>'
        no_bridge = '<Project><PropertyGroup><TestingPlatformDotnetTestSupport>false</TestingPlatformDotnetTestSupport></PropertyGroup></Project>'
        mstest_sdk = '<Project Sdk="MSTest.Sdk/4.5.3"><PropertyGroup><TargetFramework>net9.0</TargetFramework></PropertyGroup></Project>'
        mstest_sdk_vstest = '<Project Sdk="MSTest.Sdk/4.5.3"><PropertyGroup><UseVSTest>true</UseVSTest></PropertyGroup></Project>'
        sln = ('Microsoft Visual Studio Solution File, Format Version 12.00\n'
               'Project("{9A19103F-16F7-4668-BE54-9A1E7A4F7556}") = "T", "T\\T.csproj", "{11111111-1111-1111-1111-111111111111}"\n'
               'EndProject\n')
        cases = [
            # (label, files, options.project, runner)
            ("the property next to the project", {"T/T.csproj": MSTEST_RUNNER, "T/Directory.Build.props": bridge},
             "T/T.csproj", "mtp-bridge"),
            ("the property next to a project at the root", {"T.csproj": MSTEST_RUNNER, "Directory.Build.props": bridge},
             "T.csproj", "mtp-bridge"),
            ("the nearest Directory.Build.props only", {"T/T.csproj": MSTEST_RUNNER, "T/Directory.Build.props": no_bridge,
                                                        "Directory.Build.props": bridge}, "T/T.csproj", "vstest"),
            ("a file a Directory.Build.props imports", {"T/T.csproj": MSTEST_RUNNER,
                                                        "Directory.Build.props": '<Project><Import Project="build/test.props" /></Project>',
                                                        "build/test.props": bridge}, "T/T.csproj", "mtp-bridge"),
            ("MSTest.Sdk", {"T/T.csproj": mstest_sdk}, "T/T.csproj", "mtp-bridge"),
            ("MSTest.Sdk with UseVSTest", {"T/T.csproj": mstest_sdk_vstest}, "T/T.csproj", "vstest"),
            ("a solution without the TUnit project next to it", {"App.sln": sln, "T/T.csproj": MSTEST_PROJECT,
                                                                 "sandbox/S.csproj": TUNIT_PROJECT}, "App.sln", "vstest"),
            ("a directory with one solution", {"App.sln": sln, "T/T.csproj": MSTEST_PROJECT,
                                               "sandbox/S.csproj": TUNIT_PROJECT}, None, "vstest"),
            ("a solution filter", {"App.sln": sln + sln.split("\n", 1)[1].replace("T\\T", "S\\S"),
                                   "App.slnf": {"solution": {"path": "App.sln", "projects": ["T\\T.csproj"]}},
                                   "T/T.csproj": MSTEST_PROJECT, "S/S.csproj": TUNIT_PROJECT}, "App.slnf", "vstest"),
            ("the project turns the property of Directory.Build.props off",
             {"T/T.csproj": MSTEST_RUNNER.replace("<ItemGroup>", "<PropertyGroup><TestingPlatformDotnetTestSupport>false"
                                                   "</TestingPlatformDotnetTestSupport></PropertyGroup><ItemGroup>"),
              "Directory.Build.props": bridge}, "T/T.csproj", "vstest"),
            ("the project turns TUnit's property off", {"T/T.csproj": TUNIT_PROJECT.replace(
                "<ItemGroup>", "<PropertyGroup><TestingPlatformDotnetTestSupport>false</TestingPlatformDotnetTestSupport>"
                "</PropertyGroup><ItemGroup>")}, "T/T.csproj", "vstest"),
            ("MSTest.Sdk turns UseVSTest of Directory.Build.props off",
             {"T/T.csproj": mstest_sdk.replace("<TargetFramework>", "<UseVSTest>false</UseVSTest><TargetFramework>"),
              "Directory.Build.props": '<Project><PropertyGroup><UseVSTest>true</UseVSTest></PropertyGroup></Project>'},
             "T/T.csproj", "mtp-bridge"),
            ("Directory.Build.targets has the last word", {"T/T.csproj": MSTEST_RUNNER.replace(
                "<ItemGroup>", "<PropertyGroup><TestingPlatformDotnetTestSupport>false</TestingPlatformDotnetTestSupport>"
                "</PropertyGroup><ItemGroup>"), "Directory.Build.targets": bridge}, "T/T.csproj", "mtp-bridge"),
            ("an .slnx", {"App.slnx": '<Solution><Folder Name="/t/"><Project Path="T/T.csproj" /></Folder></Solution>',
                          "T/T.csproj": TUNIT_PROJECT, "other/O.csproj": MSTEST_PROJECT}, "App.slnx", "mtp-bridge"),
        ]
        for label, files, project, expected in cases:
            with self.subTest(label):
                self.setUp()
                for path, text in files.items():
                    self.write(path, text)
                self.assertEqual(self.resolve(MtpProfile(project=project))["runner"], expected)

    def test_a_solution_project_outside_the_snapshot_is_not_read(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, outside)
        (outside / "O.csproj").write_text(TUNIT_PROJECT)
        snapshot = self.src / "snap"
        relative = os.path.relpath(outside / "O.csproj", snapshot).replace("/", "\\")
        self.write("snap/App.sln", 'Project("{9A19103F-16F7-4668-BE54-9A1E7A4F7556}") = "O", "%s", "{1}"\n'
                                   'EndProject\nProject("{9A19103F-16F7-4668-BE54-9A1E7A4F7556}") = "T", "T\\T.csproj", '
                                   '"{2}"\nEndProject\n' % relative)
        self.write("snap/T/T.csproj", MSTEST_PROJECT)
        adapter = DotnetAdapter()
        profile = MtpProfile(project="App.sln")
        selection = adapter.parse_narrowing([], profile)
        adapter.snapshot_extras(profile, selection, snapshot)
        self.assertEqual(selection["runner"], "vstest")

    def test_test_projects_of_one_run_on_different_runners_get_vstest_and_a_note(self):
        self.write("App.slnx", '<Solution><Project Path="A/A.csproj" /><Project Path="B/B.csproj" /></Solution>')
        self.write("A/A.csproj", TUNIT_PROJECT)
        self.write("B/B.csproj", XUNIT2_PROJECT)
        selection = self.resolve(MtpProfile(project="App.slnx"))
        self.assertEqual(selection["runner"], "vstest")
        self.assertIn("runner chosen: vstest (set options.runner to override)",
                      DotnetAdapter().describe_selection(selection))

    def test_only_test_projects_and_mtp_applications_decide_the_bridge(self):
        shared = '<Project><PropertyGroup><TestingPlatformDotnetTestSupport>true</TestingPlatformDotnetTestSupport></PropertyGroup></Project>'
        cases = [
            ("TUnit and a library in one solution", {"App.slnx": '<Solution><Project Path="T/T.csproj" /><Project Path="L/L.csproj" /></Solution>',
                                                     "T/T.csproj": TUNIT_PROJECT, "L/L.csproj": LIBRARY_PROJECT},
             "App.slnx", "mtp-bridge"),
            ("a shared property and a VSTest xUnit v2 project", {"T/T.csproj": XUNIT2_PROJECT, "Directory.Build.props": shared},
             "T/T.csproj", "vstest"),
            ("TUnit from a props file the project imports",
             {"T/T.csproj": '<Project Sdk="Microsoft.NET.Sdk"><Import Project="../build/Tests.props" /></Project>',
              "build/Tests.props": TUNIT_PROJECT.replace(' Sdk="Microsoft.NET.Sdk"', "")}, "T/T.csproj", "mtp-bridge"),
        ]
        for label, files, project, expected in cases:
            with self.subTest(label):
                self.setUp()
                for path, text in files.items():
                    self.write(path, text)
                self.assertEqual(self.resolve(MtpProfile(project=project))["runner"], expected)

    def test_tunit_from_an_imported_props_file_takes_its_tree_node_filter(self):
        self.write("T/T.csproj", '<Project Sdk="Microsoft.NET.Sdk"><Import Project="../build/Tests.props" /></Project>')
        self.write("build/Tests.props", TUNIT_PROJECT.replace(' Sdk="Microsoft.NET.Sdk"', ""))
        profile = MtpProfile(project="T/T.csproj")
        selection = self.resolve(profile, ["--treenode-filter:/*/*/A/*"])
        ctx = type("Ctx", (), {"report_dir": "/r/dotnet", "exit_file": "/r/exit"})()
        argv = DotnetAdapter()._mtp_argv(profile, selection, ctx)
        self.assertEqual(argv[argv.index("--treenode-filter"):][:2], ["--treenode-filter", "/*/*/A/*"])
        self.assertGreater(argv.index("--report-trx"), argv.index("--"))

    def test_a_foreign_unreadable_project_outside_the_solution_is_not_read(self):
        self.write("App.slnx", '<Solution><Project Path="T/T.csproj" /></Solution>')
        self.write("T/T.csproj", MSTEST_PROJECT)
        self.write("junk/J.csproj", "<Project")
        self.assertEqual(self.resolve(MtpProfile(project="App.slnx"))["runner"], "vstest")

    def test_a_fixed_tree_node_filter_needs_tunit_on_mtp(self):
        for label, files, runner in (("MSTest on MTP", {"global.json": MTP_GLOBAL_JSON, "T/T.csproj": MSTEST_PROJECT}, "auto"),
                                     ("TUnit forced to VSTest", {"T/T.csproj": TUNIT_PROJECT}, "vstest")):
            with self.subTest(label):
                self.setUp()
                for path, text in files.items():
                    self.write(path, text)
                profile = MtpProfile(project="T/T.csproj", runner=runner)
                profile.options["args"] = ["--treenode-filter", "/*/*/A/*"]
                with self.assertRaises(UsageError):
                    self.resolve(profile)

    def test_the_vstest_mode_sdk_gets_the_application_options_after_the_separator(self):
        self.write("T/T.csproj", TUNIT_PROJECT)
        profile = MtpProfile(project="T/T.csproj")
        selection = self.resolve(profile, ["--treenode-filter", "/*/*/A/*"])
        ctx = type("Ctx", (), {"report_dir": "/r/dotnet", "exit_file": "/r/exit"})()
        argv = DotnetAdapter()._mtp_argv(profile, selection, ctx)
        separator = argv.index("--")
        self.assertEqual(argv[:3], ["dotnet", "test", "T/T.csproj"])
        self.assertIn("-p:TestingPlatformCaptureOutput=false", argv[:separator])
        for option in ("--results-directory", "--report-trx", "--ignore-exit-code", "--treenode-filter"):
            self.assertGreater(argv.index(option), separator, option)
        self.assertNotIn("--project", argv)

    def test_tunit_and_another_framework_together_are_refused(self):
        for label, other in (("MSTest", MSTEST_PROJECT), ("xUnit v3", XUNIT_PROJECT % "")):
            with self.subTest(label):
                self.setUp()
                self.write("global.json", MTP_GLOBAL_JSON)
                self.write("A/A.csproj", TUNIT_PROJECT)
                self.write("B/B.csproj", other)
                with self.assertRaises(UsageError) as caught:
                    self.resolve(MtpProfile())
                self.assertIn("tunit", str(caught.exception).lower())

    def test_a_tree_node_filter_reaches_a_tunit_run_with_the_trx_report(self):
        for form in (["--treenode-filter", "/*/*/CalculatorTests/*"], ["--treenode-filter=/*/*/CalculatorTests/*"]):
            with self.subTest(form[0]):
                self.setUp()
                self.write("global.json", MTP_GLOBAL_JSON)
                self.write("T/T.csproj", TUNIT_PROJECT)
                profile = MtpProfile(project="T/T.csproj")
                selection = self.resolve(profile, form)
                ctx = type("Ctx", (), {"report_dir": "/r/dotnet", "exit_file": "/r/exit"})()
                command = DotnetAdapter().test_fragment(profile, selection, ctx)
                self.assertIn(quote(["--treenode-filter", "/*/*/CalculatorTests/*"]), command)
                self.assertIn("--report-trx", command.split())
                self.assertNotIn("--filter", command.split())

    def test_a_tree_node_filter_is_one_filter(self):
        cases = [
            ("two of them", [], ["--treenode-filter", "/*/*/A/*", "--treenode-filter", "/*/*/B/*"]),
            ("with an expression", [], ["--treenode-filter", "/*/*/A/*", "FullyQualifiedName~B"]),
            ("with an xUnit option", [], ["--treenode-filter", "/*/*/A/*", "--filter-class", "B"]),
            ("without a value", [], ["--treenode-filter"]),
            ("a flag in place of the value", [], ["--treenode-filter", "--filter-class", "A"]),
            ("next to one in options.args", ["--treenode-filter", "/*/*/*/*[Category!=Slow]"],
             ["--treenode-filter", "/*/*/A/*"]),
            ("next to one with a colon in options.args", ["--treenode-filter:/*/*/*/*[Category!=Slow]"],
             ["--treenode-filter", "/*/*/A/*"]),
        ]
        for label, args, narrowing in cases:
            with self.subTest(label):
                profile = MtpProfile()
                profile.options["args"] = args
                with self.assertRaises(UsageError):
                    DotnetAdapter().parse_narrowing(narrowing, profile)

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


class OptionsTest(unittest.TestCase):
    def test_options_args_take_one_tree_node_filter_with_a_value(self):
        for label, args in (("two", ["--treenode-filter", "/*/*/A/*", "--treenode-filter=/*/*/B/*"]),
                            ("no value", ["--treenode-filter"]),
                            ("two, one with a colon", ["--treenode-filter:/*/*/A/*", "--treenode-filter", "/*/*/B/*"]),
                            ("a flag in place of the value", ["--treenode-filter", "--no-ansi"])):
            with self.subTest(label):
                failures = []
                DotnetAdapter().validate_options({"args": args}, lambda key, message: failures.append(key))
                self.assertEqual(failures, ["args"])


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
        xunit_failures = ["AddFails", "DivideTheory(a: 4, b: 2, expected: 3)", "Throws"]
        cases = [
            ("VSTest", "unit", "%s\t2\t3\t1\t1\n" % SUITE, [SUITE + "\t" + n for n in xunit_failures]),
            ("MTP", "mtp-unit", "Sample.Mtp.Tests.GreeterTests\t1\t0\t0\t1\n%s\t2\t3\t1\t1\n" % mtp_suite,
             [mtp_suite + "\t" + n for n in xunit_failures]),
            # MSTest and TUnit print the test's own name without its class: the suite is the fallback.
            ("MSTest on MTP", "mtp-mstest", "tests\t2\t1\t0\t1\n", ["tests\tAddFails"]),
            ("TUnit on MTP", "mtp-tunit", "tests\t4\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory(4, 2, 3)", "tests\tThrows"]),
            ("NUnit on MTP", "mtp-nunit", "tests\t3\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory(4,2,3)", "tests\tThrows"]),
            # The VSTest-mode SDK indents the MTP lines.
            ("TUnit under the .NET 9 SDK", "bridge-tunit", "tests\t4\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory(4, 2, 3)", "tests\tThrows"]),
            ("MSTest under the .NET 9 SDK", "bridge-mstest", "tests\t3\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory (4,2,3)", "tests\tThrows"]),
            ("NUnit on VSTest", "vstest-nunit", "tests\t3\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory(4,2,3)", "tests\tThrows"]),
            # MSTest and Expecto leave the duration out of some result lines.
            ("MSTest on VSTest", "vstest-mstest", "tests\t3\t3\t1\t1\n",
             ["tests\tAddFails", "tests\tDivideTheory (4,2,3)", "tests\tThrows"]),
            ("Expecto", "vstest-expecto", "calculator\t1\t2\t1\t1\ncalculator.divide\t1\t1\t0\t1\ngreeter\t1\t0\t0\t1\n",
             ["calculator\tadd fails", "calculator\tthrows", "calculator.divide\t4 by 2"]),
            ("Reqnroll", "vstest-reqnroll", "tests\t2\t3\t1\t1\n",
             ["tests\tA step nobody wrote", "tests\tAdd wrongly", "tests\t" + DIVIDE % (4, 2, 3, 4)]),
            ("xUnit v3 on VSTest", "vstest-xunit3", "XunitV3Sample.Tests.CalculatorTests\t2\t3\t1\t1\n"
             "XunitV3Sample.Tests.GreeterTests\t1\t0\t0\t1\n",
             ["XunitV3Sample.Tests.CalculatorTests\t" + n for n in xunit_failures]),
        ]
        for label, fixture, counts, failures in cases:
            with self.subTest(label):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                                   + _progress_function(DotnetAdapter()) + ["progon_progress"])
                data = (FIXTURES / fixture / "console.log").read_bytes()
                result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
                self.assertEqual(result.stdout, data)
                self.assertEqual(sorted((directory / "counts.tsv").read_text().splitlines()), sorted(counts.splitlines()))
                self.assertEqual(sorted((directory / "failures.tsv").read_text().splitlines()), sorted(failures))

    def test_only_a_vstest_duration_is_cut_off_the_name(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(DotnetAdapter()) + ["progon_progress"])
        data = ("  Failed Ns.C.Edge [edge] [3 ms]\n  Failed Ns.C.Bare [edge]\n  Passed Ns.C.Slow [1 m 2 s]\n"
                "  Skipped Ns.C.Fast [< 1 ms]\n"
                # NuGet's line, not a result; a scenario title that starts with a preposition is one.
                "  Failed to restore /work/repo/T/T.csproj (in 2 s).\n  Failed with an empty input\n").encode()
        subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual((directory / "counts.tsv").read_text(), "Ns.C\t1\t2\t1\t1\ntests\t0\t1\t0\t1\n")
        self.assertEqual((directory / "failures.tsv").read_text().splitlines(),
                         ["Ns.C\tEdge [edge]", "Ns.C\tBare [edge]", "tests\twith an empty input"])


if __name__ == "__main__":
    unittest.main()
