"""The tool a mutation adapter installs itself: the latest release by default, `options.version` pins one, and the
version the run used is recorded by the runner and reported in `meta.tool` and the summary's `tool:` line."""

import tempfile
import shutil
import unittest
from pathlib import Path

from progon import model
from progon.adapters.cosmic_ray import CosmicRayAdapter
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutation import recorded_version
from progon.adapters.mutmut import MutmutAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.summary import summary_lines
from tests.test_mutation_adapters import GomutantsChannelTest
from tests.test_run_flow import MutmutExportFlowTest, mutmut_died_results
from tests.test_stryker_js_channel import EventsRunnerTest


def checked(adapter, options):
    failures = []
    result = adapter.validate_options(options, lambda key, message: failures.append((key, message)))
    return result, failures


class DefaultInstallTest(unittest.TestCase):
    def test_python_tools_install_their_latest_release_unless_pinned(self):
        for adapter, package in ((MutmutAdapter(), "mutmut"), (CosmicRayAdapter(), "cosmic-ray")):
            with self.subTest(adapter=adapter.name):
                latest, failures = checked(adapter, {})
                self.assertEqual(failures, [])
                # --upgrade: an older release already in the image satisfies the bare name otherwise
                self.assertTrue(latest["install"].endswith("pip install --user --quiet --disable-pip-version-check "
                                                           "--upgrade " + package), latest["install"])
                self.assertIsNone(latest["version"])
                pinned, failures = checked(adapter, {"version": "3.10.0"})
                self.assertEqual(failures, [])
                self.assertTrue(pinned["install"].endswith(" %s==3.10.0" % package), pinned["install"])
                self.assertNotIn("--upgrade", pinned["install"])

    def test_gomutants_installs_latest_unless_pinned(self):
        latest, failures = checked(GomutantsAdapter(), {})
        self.assertEqual(failures, [])
        self.assertEqual(latest["version"], "latest")
        self.assertIn("github.com/gomutants/gomutants@latest", latest["install"])
        pinned, _ = checked(GomutantsAdapter(), {"version": "v0.7.4"})
        self.assertIn("github.com/gomutants/gomutants@v0.7.4", pinned["install"])

    def test_an_install_of_the_profile_wins_over_the_version(self):
        for adapter in (MutmutAdapter(), CosmicRayAdapter()):
            with self.subTest(adapter=adapter.name):
                result, failures = checked(adapter, {"install": "pip install own", "version": "1.0"})
                self.assertEqual((result["install"], failures), ("pip install own", []))

    def test_a_version_of_64_characters_is_taken(self):
        for adapter in (MutmutAdapter(), CosmicRayAdapter(), GomutantsAdapter()):
            with self.subTest(adapter=adapter.name):
                result, failures = checked(adapter, {"version": "1" * 64})
                self.assertEqual((result["version"], failures), ("1" * 64, []))

    def test_a_version_that_is_not_one_is_refused(self):
        for value in ("", "1.0; rm -rf /", "1.0 2.0", "$(id)", "../x", "-e", 3, None, "x" * 65, "3.10.0\n"):
            for adapter in (MutmutAdapter(), CosmicRayAdapter(), GomutantsAdapter()):
                with self.subTest(adapter=adapter.name, value=value):
                    _, failures = checked(adapter, {"version": value})
                    self.assertIn("version", [key for key, _ in failures])


class RecordedVersionTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def recorded(self, text, prefix=""):
        path = self.directory / "version.txt"
        path.write_bytes(text)
        return recorded_version(path, prefix)

    def test_the_first_line_without_its_prefix(self):
        self.assertEqual(self.recorded(b"3.10.0\n"), "3.10.0")
        self.assertEqual(self.recorded(b"gomutants v0.7.4 (commit: none)\nmore\n", "gomutants "),
                         "v0.7.4 (commit: none)")

    def test_nothing_usable_is_none(self):
        self.assertIsNone(recorded_version(self.directory / "absent.txt"))
        for text in (b"", b"\n", b"a\x1b[31mred\n", b"x" * 81 + b"\n"):
            with self.subTest(text=text):
                self.assertIsNone(self.recorded(text))

    def test_each_adapter_reads_its_own_file(self):
        files = ((MutmutAdapter(), "mutmut-version.txt", "3.10.0\n", "3.10.0"),
                 (CosmicRayAdapter(), "cosmic-ray-version.txt", "8.9.0\n", "8.9.0"),
                 (StrykerJsAdapter(), "stryker-js-version.txt", "9.6.1\n", "9.6.1"),
                 (GomutantsAdapter(), "gomutants-version.txt", "gomutants v0.7.4\n", "v0.7.4"))
        for adapter, name, text, expected in files:
            with self.subTest(adapter=adapter.name):
                (self.directory / name).write_text(text)
                self.assertEqual(adapter.tool_version(self.directory), expected)


class GomutantsVersionRecordTest(GomutantsChannelTest):
    """The runner writes the first line of `gomutants --version` whether or not the run reuses kept state."""

    def test_the_runner_records_the_version(self):
        for state in (None, "state"):
            with self.subTest(state=state):
                _, _, report = self.run_fragment("gomutants v0.8.0", state=state)
                self.assertEqual(GomutantsAdapter().tool_version(report), "v0.8.0")


class GomutantsVersionWordTest(unittest.TestCase):
    def test_the_version_is_the_word_after_the_name(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "gomutants-version.txt").write_text("gomutants v0.7.4 (commit: none, built: unknown)\n")
        self.assertEqual(GomutantsAdapter().tool_version(directory), "v0.7.4")


class StrykerJsVersionRecordTest(EventsRunnerTest):
    """The version of @stryker-mutator/core is recorded also when the event channel is off."""

    def test_the_runner_records_the_version_whatever_the_channel(self):
        from progon.adapters.base import DISABLED, ENABLED, channel_decision
        for refused, version, channel in ((None, "10.1.1", ENABLED),
                                          ("the config stryker.config.mjs is JavaScript", "10.2.0", DISABLED)):
            with self.subTest(refused=refused):
                self.run_fragment(version=version, refused=refused)
                report = self.repo.parent / "results" / "stryker-js"
                self.assertEqual(StrykerJsAdapter().tool_version(report), version)
                self.assertEqual(channel_decision(report)[0], channel)  # the two cases are the two channel states


class StrykerJsToolErrorTest(unittest.TestCase):
    """A StrykerJS that stops on an error of its own before any report: the error is the reason in the summary."""

    STREAM = ("\x1b[32m22:39:40 (111) INFO Instrumenter\x1b[39m Instrumented 1 source file(s) with 11 mutant(s)\n"
              "\x1b[91m22:39:40 (111) ERROR Stryker\x1b[39m Unexpected error occurred while running Stryker "
              "TypeError: ts.parseConfigFileTextToJson is not a function\n"
              "    at TSConfigPreprocessor.rewriteTSConfigFile (file:///work/repo/node_modules/x.js:46:39)\n")

    def collected(self, stream):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "stryker-js"
        report.mkdir()
        (report / "stream.log").write_text(stream)
        (report / "progon-channel.txt").write_text("disabled: the config stryker.config.mjs is JavaScript\n")
        return StrykerJsAdapter().collect(report, {}, {"targets": []})[2]

    def test_the_tool_s_error_is_the_reason(self):
        mutation = self.collected(self.STREAM)
        self.assertEqual(mutation["mutants"], [])
        self.assertIn("StrykerJS stopped with an error: TypeError: ts.parseConfigFileTextToJson is not a function",
                      mutation["incomplete_reason"])

    def test_the_error_is_the_reason_of_a_partial_result_too(self):
        # a --baseline run whose StrykerJS stopped after writing its incremental file: the mutants measured stay
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "results" / "stryker-js"
        report.mkdir(parents=True)
        (report / "stream.log").write_text(self.STREAM)
        (report / "progon-channel.txt").write_text("disabled: the config stryker.config.mjs is JavaScript\n")
        state = directory / "results" / "progon" / "state"
        state.mkdir(parents=True)
        fixture = Path(__file__).parent / "fixtures" / "mutation" / "stryker-js-events" / "cancel" / "incremental.json"
        shutil.copy(fixture, state / "stryker-incremental.json")
        mutation = StrykerJsAdapter().collect(report, {}, {"targets": [], "baseline": True})[2]
        self.assertTrue(mutation["mutants"])
        self.assertIn("StrykerJS stopped with an error: TypeError: ts.parseConfigFileTextToJson is not a function",
                      mutation["incomplete_reason"])
        self.assertIn("only its incremental file is left", mutation["incomplete_reason"])

    def test_a_long_error_is_shortened_and_none_is_no_reason(self):
        mutation = self.collected("ERROR Stryker Unexpected error occurred while running Stryker " + "x" * 500 + "\n")
        reason = mutation["incomplete_reason"]
        self.assertIn("x" * 297 + "...", reason)
        self.assertNotIn("x" * 298, reason)
        self.assertNotIn("stopped with an error", self.collected("INFO all fine\n")["incomplete_reason"])


class ToolInReportTest(MutmutExportFlowTest):
    def test_the_version_the_run_used_is_in_the_report_and_the_summary(self):
        report = self.run_mutmut(mutmut_died_results())
        self.assertEqual(report["meta"]["tool"], {"name": "mutmut", "version": "3.9.0"})
        self.assertIn("tool: mutmut 3.9.0", (self.run_dir / "summary.txt").read_text())


class ToolLineTest(unittest.TestCase):
    def report(self, tool=None):
        data = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation",
                                 "selection": "", "vm": "vm1", "seconds": 1})
        data["results"]["tests"] = [model.new_test("t", model.PASSED, ["s"])]
        if tool:
            data["meta"]["tool"] = tool
        return data

    def test_the_line_only_when_the_version_is_known(self):
        lines, _ = summary_lines(self.report({"name": "gomutants", "version": "v0.7.4"}))
        self.assertIn("tool: gomutants v0.7.4", lines)
        lines, _ = summary_lines(self.report())
        self.assertFalse([line for line in lines if line.startswith("tool:")])


del GomutantsChannelTest, MutmutExportFlowTest, EventsRunnerTest  # their own tests run in their modules


if __name__ == "__main__":
    unittest.main()
