"""Stryker.NET's live channel in the runner: the generated fragment in sh, with stand-ins for `dotnet` and `curl`.

The stand-in `dotnet` answers `tool list --local` with $STUB_VERSION and, as `dotnet stryker`, records its arguments
and where `xdg-open` is found, writes the first HTML report of a real run (with the address of its events) where the
HTML reporter writes it, waits until the events were read and dies without its JSON report. The stand-in `curl` sends
the events of that real run and stays connected, as the report's server does.
"""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon import script
from progon.adapters import stryker_net
from progon.adapters.stryker_net import StrykerNetAdapter

CHANNEL = Path(__file__).parent / "fixtures" / "mutation" / "stryker-net-channel"

DOTNET = textwrap.dedent("""\
    #!/bin/sh
    if [ "$1" = tool ]; then
      printf 'Package Id          Version      Commands           Manifest\\n'
      printf 'dotnet-stryker      %s       dotnet-stryker     /work/repo/.config/dotnet-tools.json\\n' "$STUB_VERSION"
      exit 0
    fi
    printf '%s\\n' "$@" > "$STUB_SEEN/argv"
    command -v xdg-open > "$STUB_SEEN/xdg-open" || echo none > "$STUB_SEEN/xdg-open"
    out=
    prev=
    for a in "$@"; do [ "$prev" = --output ] && out=$a; prev=$a; done
    mkdir -p "$out/reports"
    cp "$STUB_HTML" "$out/reports/${STUB_HTML_NAME:-mutation-report}.html"
    case " $* " in *" --open-report:html "*) ;; *) exit 0 ;; esac
    i=0
    while [ ! -s "$STUB_EVENTS_READ" ] && [ "$i" -lt 100 ]; do sleep 0.1; i=$((i + 1)); done
    sleep 0.5
    kill -KILL $$
    """)

CURL = textwrap.dedent("""\
    #!/bin/sh
    cat "$STUB_EVENTS"
    exec sleep 60
    """)


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "the fragment runs in sh")
class ChannelRunnerTest(unittest.TestCase):
    def run_fragment(self, version="5.2.0", curl=True, config=None, html_name=None, outside=None):
        """`outside`: (how, text) of a config that is a file outside the snapshot, under its name in it as a symbolic
        link ("symlink") or a hard link ("hardlink")."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin", "seen"):
            (directory / name).mkdir(parents=True)
        if config is not None:
            # written by the profile's `prepare`, after the run was planned: the snapshot had none
            (directory / "repo" / "stryker-config.json").write_text(config)
        if outside is not None:
            how, text = outside
            (directory / "outside.json").write_text(text)
            if how == "symlink":
                (directory / "repo" / "stryker-config.json").symlink_to(directory / "outside.json")
            else:
                os.link(directory / "outside.json", directory / "repo" / "stryker-config.json")
        for name, text in (("dotnet", DOTNET), ("curl", CURL)) if curl else (("dotnet", DOTNET),):
            (directory / "bin" / name).write_text(text)
            (directory / "bin" / name).chmod(0o755)
        # the image's programs the runner uses, each by itself: a `curl` next to them would be found too
        (directory / "sys").mkdir()
        for program in ("sh", "awk", "sed", "grep", "head", "cat", "cp", "mkdir", "mv", "date", "sleep", "chmod",
                        "rm", "tr", "wc", "ls", "dirname"):
            found = shutil.which(program)
            if found:
                (directory / "sys" / program).symlink_to(found)
        tools = [str(directory / "bin"), str(directory / "sys")]
        options = StrykerNetAdapter().validate_options({}, lambda _key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048})()
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        ctx = script.test_context(profile, "stryker-net", paths)
        fragment = StrykerNetAdapter().test_fragment(profile, {"targets": []}, ctx)
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment,
                                                 'command -v xdg-open > "%s/xdg-open-after" || '
                                                 'echo none > "%s/xdg-open-after"' % (directory / "seen",
                                                                                      directory / "seen")])
        report = directory / "results" / "stryker-net"
        env = {"PATH": os.pathsep.join(tools), "HOME": str(directory), "STUB_VERSION": version,
               "STUB_SEEN": str(directory / "seen"), "STUB_HTML": str(CHANNEL / "initial.html"),
               "STUB_EVENTS": str(CHANNEL / "events.sse"),
               "STUB_EVENTS_READ": str(report / stryker_net.EVENTS)}
        if html_name:
            env["STUB_HTML_NAME"] = html_name
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=120)
        return directory, report

    def test_a_known_version_gets_the_html_reporter_the_stub_and_the_events_collect_reads(self):
        directory, report = self.run_fragment()
        argv = (directory / "seen" / "argv").read_text().splitlines()
        self.assertEqual(argv[argv.index("--reporter", argv.index("progress")) + 1], "html")
        self.assertIn("--open-report:html", argv)
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
        # the stub is on Stryker.NET's PATH only
        self.assertEqual((directory / "seen" / "xdg-open").read_text().strip(),
                         str(directory / "W" / "progon-bin" / "xdg-open"))
        self.assertEqual((directory / "seen" / "xdg-open-after").read_text().strip(), "none")
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        statuses = {m["status"] for m in mutation["mutants"]}
        self.assertNotIn("Pending", statuses)  # every event of the run was read
        self.assertEqual(mutation["source"], "per-mutant")

    def test_a_config_prepare_wrote_with_its_own_reporters_turns_the_channel_off(self):
        directory, report = self.run_fragment(config='{"stryker-config": {"reporters": ["cleartext"]}}')
        argv = (directory / "seen" / "argv").read_text().splitlines()
        self.assertNotIn("--open-report:html", argv)
        self.assertTrue((report / "progon-channel.txt").read_text().startswith("disabled: the config "))

    def test_a_report_file_name_prepare_wrote_names_the_html_report_read(self):
        directory, report = self.run_fragment(config='{"stryker-config": {"report-file-name": "custom"}}',
                                              html_name="custom")
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
        self.assertTrue((report / stryker_net.START_HTML).is_file())  # custom.html, found and kept

    def test_a_config_progon_cannot_read_turns_the_channel_off_and_the_run_is_as_before(self):
        cases = {"reporters, its colon on the next line": '{"stryker-config": {"reporters"\n  : ["cleartext"]}}',
                 "reporters in a comment": '{"stryker-config": {\n  // "reporters": ["cleartext"]\n}}'}
        for name, config in cases.items():
            with self.subTest(case=name):
                directory, report = self.run_fragment(config=config)
                argv = (directory / "seen" / "argv").read_text().splitlines()
                self.assertNotIn("--open-report:html", argv)
                self.assertTrue((report / "progon-channel.txt").read_text().startswith("disabled: the config "))

    def test_the_first_html_report_is_found_whatever_the_config_names_it(self):
        # the runner reads no name: the one HTML file of the output's reports is Stryker.NET's
        for config, html in (('{"stryker-config": {\n  // a comment\n  "report-file-name": "custom"\n}}', "custom"),
                             ('{"stryker-config": {"report\\u002dfile\\u002dname": "custom"}}', "custom"),
                             ('{"stryker-config": {"report-file-name": "a", "report-file-name": "b"}}', "b")):
            with self.subTest(config=config):
                _, report = self.run_fragment(config=config, html_name=html)
                self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
                self.assertTrue((report / stryker_net.START_HTML).is_file())
                mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
                self.assertNotIn("Pending", {m["status"] for m in mutation["mutants"]})  # its events were read

    CANARY = "progon-canary-7f3a"  # a value of another field of the config: never among what the client keeps

    def assert_no_canary(self, directory):
        for path in (directory / "results").rglob("*"):
            if path.is_file():
                self.assertNotIn(self.CANARY.encode(), path.read_bytes(), path)

    def test_the_runner_keeps_the_config_stryker_net_read_until_collect_reads_the_name(self):
        _, report = self.run_fragment()
        self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), "none\n")
        self.assertFalse((report / stryker_net.CONFIG_COPY).exists())
        for config in ('{"stryker-config": {"report\\u002dfile\\u002dname": "custom"}}',
                       '{"stryker-config": {"reporters": ["json"], "report-file-name": "custom"}}'):
            with self.subTest(config=config):
                _, report = self.run_fragment(config=config)
                self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), "copied stryker-config.json\n")
                self.assertEqual((report / stryker_net.CONFIG_COPY).read_text(), config)
                self.assertEqual(stryker_net.report_name_of_run(report), "custom")
                # read once: the copy is gone, the record holds the name
                self.assertFalse((report / stryker_net.CONFIG_COPY).exists())
                self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), 'named "custom"\n')
                self.assertEqual(stryker_net.report_name_of_run(report), "custom")
        big = '{"stryker-config": {"report-file-name": "custom"}, "x": "%s"}' % ("y" * stryker_net.CONFIG_COPY_LIMIT)
        _, report = self.run_fragment(config=big)
        self.assertTrue((report / stryker_net.CONFIG_RECORD).read_text().startswith("skipped: over "))
        self.assertFalse((report / stryker_net.CONFIG_COPY).exists())
        self.assertIsNone(stryker_net.report_name_of_run(report))

    def test_a_config_that_is_no_file_of_the_project_is_not_copied(self):
        text = '{"stryker-config": {"report-file-name": "custom"}, "x": "%s"}' % self.CANARY
        for how, why in (("symlink", "skipped: a symbolic link\n"), ("hardlink", "skipped: a file of several hard links\n")):
            with self.subTest(how):
                directory, report = self.run_fragment(outside=(how, text))
                self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), why)
                self.assertFalse((report / stryker_net.CONFIG_COPY).exists())
                self.assertIsNone(stryker_net.report_name_of_run(report))  # the one report of the schema then
                self.assert_no_canary(directory)

    def test_the_client_keeps_no_field_of_the_config(self):
        import json
        directory, report = self.run_fragment(config='{"stryker-config": {"reporters": ["json"], "report-file-name": '
                                                     '"custom"}, "metadata": {"token": "%s"}}' % self.CANARY)
        reports = report / "stryker" / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        for name, statuses in (("custom.json", {"1": "Killed", "2": "Survived"}),
                               ("mutation-report.json", {"1": "Survived", "2": "Killed"})):
            (reports / name).write_text(json.dumps({"files": {"/work/repo/A.cs": {"mutants": [
                {"id": key, "status": status, "location": {"start": {"line": 1, "column": 1}}}
                for key, status in statuses.items()]}}}))
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual({m["id"]: m["status"] for m in mutation["mutants"]}, {"1": "Killed", "2": "Survived"})
        self.assert_no_canary(directory)
        self.assertNotIn(self.CANARY, json.dumps(mutation))

    def test_a_hidden_html_report_is_found(self):
        # `.custom` names `.custom.html`; the run killed before its JSON report keeps the plan and the events
        _, plain = self.run_fragment()
        _, report = self.run_fragment(config='{"stryker-config": {"report-file-name": ".custom"}}', html_name=".custom")
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
        self.assertTrue((report / stryker_net.START_HTML).is_file())
        hidden = {m["id"]: m["status"] for m in StrykerNetAdapter().collect(report, {}, {"targets": []})[2]["mutants"]}
        self.assertEqual(hidden, {m["id"]: m["status"]
                                  for m in StrykerNetAdapter().collect(plain, {}, {"targets": []})[2]["mutants"]})
        self.assertIn("Killed", hidden.values())
        self.assertNotIn("Pending", hidden.values())

    def test_the_json_report_the_run_s_config_names_is_read_and_no_other(self):
        # the runner's copy of a config whose key is written with escapes, read as Stryker.NET reads it
        import json
        _, report = self.run_fragment(config='{"stryker-config": {"reporters": ["json"], '
                                      '"report\\u002dfile\\u002dname": "custom.json"}}')
        reports = report / "stryker" / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        for name, statuses in (("custom.json", {"1": "Killed", "2": "Survived"}),
                               ("mutation-report.json", {"1": "Survived", "2": "Killed"})):
            (reports / name).write_text(json.dumps({"files": {"/work/repo/A.cs": {"mutants": [
                {"id": key, "status": status, "location": {"start": {"line": 1, "column": 1}}}
                for key, status in statuses.items()]}}}))
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual({m["id"]: m["status"] for m in mutation["mutants"]}, {"1": "Killed", "2": "Survived"})

    def test_another_version_runs_as_before_and_says_so(self):
        directory, report = self.run_fragment(version="5.3.0")
        argv = (directory / "seen" / "argv").read_text().splitlines()
        self.assertNotIn("html", argv)
        self.assertNotIn("--open-report:html", argv)
        self.assertTrue((report / "progon-channel.txt").read_text().startswith("disabled: dotnet-stryker 5.3.0 "))
        self.assertFalse((report / stryker_net.START_HTML).exists())

    def test_without_curl_the_run_is_as_before_and_says_so(self):
        directory, report = self.run_fragment(curl=False)
        argv = (directory / "seen" / "argv").read_text().splitlines()
        self.assertNotIn("--open-report:html", argv)
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "disabled: curl is not in the image")


if __name__ == "__main__":
    unittest.main()
