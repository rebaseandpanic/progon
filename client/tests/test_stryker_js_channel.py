"""StrykerJS's event channel in the runner: the generated fragment in sh, with stand-ins for `node` (which answers the
version of @stryker-mutator/core with $STUB_VERSION) and `npx` (which records the arguments it got)."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import script
from progon.adapters.stryker_js import StrykerJsAdapter


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk") and shutil.which("cksum"), "the fragment runs in sh")
class EventsRunnerTest(unittest.TestCase):
    def run_fragment(self, version="10.1.1", configs=None, prepared=None, made=None, args=(), refused=None):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True)
        (directory / "bin" / "node").write_text("#!/bin/sh\nprintf '%s\\n' \"$STUB_VERSION\"\n")
        (directory / "bin" / "npx").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$STUB_ARGS\"\necho stub-ran\n")
        for name in ("node", "npx"):
            (directory / "bin" / name).chmod(0o755)
        for name, text in (prepared or {}).items():  # what `prepare` left in workdir
            (directory / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / "repo" / name).write_text(text)
        if made:
            made(directory / "repo")
        self.repo = directory / "repo"
        options = StrykerJsAdapter().validate_options({"args": list(args)}, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        selection = {"targets": [], "events": {"refused": refused, "dir": "reports/mutation/events",
                                               "configs": configs or {"stryker.config.json": "absent"}}}
        fragment = StrykerJsAdapter().test_fragment(profile, selection, script.test_context(profile, "stryker-js",
                                                                                            paths))
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), HOME=str(directory),
                   STUB_VERSION=version, STUB_ARGS=str(directory / "args"))
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        report = directory / "results" / "stryker-js"
        self.stream = (report / "stream.log").read_text() if (report / "stream.log").is_file() else ""
        argv = (directory / "args").read_text().splitlines()
        return argv[argv.index("--reporters") + 1], (report / "progon-channel.txt").read_text().strip()

    def test_reporters_of_the_profile_run_the_tool_without_the_recorder_and_say_why(self):
        reporters, channel = self.run_fragment(args=["--reporters=clear-text"],
                                               refused="the profile's command line sets --reporters")
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertEqual(channel, "disabled: the profile's command line sets --reporters")
        self.assertIn("stub-ran", self.stream)  # the tool's output reaches the stream the progress reads

    def test_a_known_version_adds_the_event_recorder(self):
        self.assertEqual(self.run_fragment(), ("json,progress-append-only,event-recorder", "enabled"))

    def test_another_version_runs_as_before_and_says_so(self):
        reporters, channel = self.run_fragment(version="11.0.0")
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertTrue(channel.startswith("disabled: @stryker-mutator/core 11.0.0 "))

    def test_anything_at_the_events_directory_after_prepare_turns_the_channel_off(self):
        # StrykerJS cleans eventReporter.baseDir when its recorder starts: progon makes it itself, so whatever prepare
        # left there (a directory with files, an empty one, a file, a link) is never given to it
        for name, made in (("files", lambda r: (r / "reports/mutation/events").mkdir(parents=True) or
                            (r / "reports/mutation/events/keep.txt").write_text("the project's")),
                           ("empty", lambda r: (r / "reports/mutation/events").mkdir(parents=True)),
                           ("a file", lambda r: (r / "reports/mutation").mkdir(parents=True) or
                            (r / "reports/mutation/events").write_text("x")),
                           ("a link", lambda r: (r / "reports/mutation").mkdir(parents=True) or
                            (r / "reports/mutation/events").symlink_to(r / "elsewhere"))):
            with self.subTest(case=name):
                reporters, channel = self.run_fragment(made=made)
                self.assertEqual(reporters, "json,progress-append-only")
                self.assertTrue(channel.startswith("disabled: eventReporter.baseDir reports/mutation/events exists"))

    def test_the_events_directory_is_made_fresh_when_the_channel_is_on(self):
        reporters, channel = self.run_fragment()
        self.assertEqual(channel, "enabled")
        self.assertTrue(self.repo.joinpath("reports/mutation/events").is_dir())

    def test_a_config_prepare_wrote_or_changed_turns_the_channel_off(self):
        reporters, channel = self.run_fragment(prepared={"stryker.config.json": '{"eventReporter": {"baseDir": "x"}}'})
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertTrue(channel.startswith("disabled: the config stryker.config.json changed in prepare"))


if __name__ == "__main__":
    unittest.main()
