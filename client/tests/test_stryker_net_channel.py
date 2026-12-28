"""Stryker.NET's live channel in the runner: the generated fragment in sh, with stand-ins for `dotnet` and `curl`.

The stand-in `dotnet` answers `tool list --local` with $STUB_VERSION and, as `dotnet stryker`, records its arguments
and where `xdg-open` is found, writes the first HTML report of a real run (with the address of its events) where the
HTML reporter writes it, waits until the events were read and dies without its JSON report. The stand-in `curl` sends
the events of that real run and stays connected, as the report's server does.
"""

import os
import shutil
import signal
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon import script
from progon.adapters import stryker_net
from progon.adapters.base import LOOP_LINES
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
    cp "$STUB_HTML" "$out/reports/${STUB_HTML_NAME-mutation-report}.html"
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

# How long a run of the fragment may take before the test gives up on it: a guard against a hang, never what a test
# asserts (the fragment's own waits are seconds; a loaded VM may take many times longer to run it).
HANG_GUARD_SECONDS = 120


def kill_session(process):
    """Kill the fragment's session (it was started as its leader) after its hang guard: a process of it still
    running would outlive the test. Only while the leader is not reaped yet (communicate gave up on it): its number
    is then still the group's, never another process's."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.communicate()


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "the fragment runs in sh")
class ChannelRunnerTest(unittest.TestCase):
    def run_fragment(self, version="5.2.0", curl=True, config=None, html_name=None, outside=None, selection=None,
                     curl_text=CURL, config_name="stryker-config.json", dotnet_text=DOTNET, sleep_text=None):
        """`outside`: (how, text) of a config that is a file outside the snapshot, under its name in it as a symbolic
        link ("symlink") or a hard link ("hardlink"). `selection`: what snapshot_extras left in it. `curl_text`,
        `dotnet_text`, `sleep_text`: the stand-ins of curl, dotnet and (when given) sleep, which `$STUB_SLEEP` names
        the real one to. The fragment runs in a session of its own, killed whole once the test ends; it must have
        ended, and every process that holds its output with it, within the hang guard."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin", "seen"):
            (directory / name).mkdir(parents=True)
        if config is not None:
            # written by the profile's `prepare`, after the run was planned: the snapshot had none
            (directory / "repo" / config_name).write_text(config)
        if outside is not None:
            how, text = outside
            (directory / "outside.json").write_text(text)
            if how == "symlink":
                (directory / "repo" / "stryker-config.json").symlink_to(directory / "outside.json")
            else:
                os.link(directory / "outside.json", directory / "repo" / "stryker-config.json")
        stand_ins = [("dotnet", dotnet_text)] + ([("curl", curl_text)] if curl else [])
        if sleep_text is not None:
            stand_ins.append(("sleep", sleep_text))
        for name, text in stand_ins:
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
        fragment = StrykerNetAdapter().test_fragment(profile, dict({"targets": []}, **(selection or {})), ctx)
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + LOOP_LINES + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment,
                                                 'command -v xdg-open > "%s/xdg-open-after" || '
                                                 'echo none > "%s/xdg-open-after"' % (directory / "seen",
                                                                                      directory / "seen")])
        report = directory / "results" / "stryker-net"
        env = {"PATH": os.pathsep.join(tools), "HOME": str(directory), "STUB_VERSION": version,
               "STUB_SEEN": str(directory / "seen"), "STUB_HTML": str(CHANNEL / "initial.html"),
               "STUB_EVENTS": str(CHANNEL / "events.sse"),
               "STUB_EVENTS_READ": str(report / stryker_net.EVENTS)}
        if html_name is not None:
            env["STUB_HTML_NAME"] = html_name
        if sleep_text is not None:
            real_sleep = shutil.which("sleep")
            if real_sleep is None:
                self.skipTest("the stand-in sleep hands over to the real one, and there is none")
            env["STUB_SLEEP"] = real_sleep
        process = subprocess.Popen(["sh", "-c", text], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   start_new_session=True)
        try:
            process.communicate(timeout=HANG_GUARD_SECONDS)
        except subprocess.TimeoutExpired:
            kill_session(process)
            self.fail("the fragment, or a process that holds its output, did not end within %d s"
                      % HANG_GUARD_SECONDS)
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

    def test_the_runner_keeps_the_config_stryker_net_read(self):
        # a file of the project in the results like any other: collect reads the name of the reports in it
        _, report = self.run_fragment()
        self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), "none\n")
        self.assertFalse((report / stryker_net.CONFIG_COPY).exists())
        for config in ('{"stryker-config": {"report\\u002dfile\\u002dname": "custom"}}',
                       '{"stryker-config": {"reporters": ["json"], "report-file-name": "custom"}}'):
            with self.subTest(config=config):
                _, report = self.run_fragment(config=config)
                self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), "copied stryker-config.json\n")
                for _ in range(2):  # read again, the same: nothing is removed or rewritten
                    self.assertEqual(stryker_net.report_name_of_run(report), "custom")
                    self.assertEqual((report / stryker_net.CONFIG_COPY).read_text(), config)
                    self.assertEqual((report / stryker_net.CONFIG_RECORD).read_text(), "copied stryker-config.json\n")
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

    def test_a_hidden_html_report_is_found(self):
        # `.custom` names `.custom.html`, `.json` (an empty name) `.html`, `..json` `..html`; the run killed before
        # its JSON report keeps the plan and the events
        _, plain = self.run_fragment()
        expected = {m["id"]: m["status"] for m in StrykerNetAdapter().collect(plain, {}, {"targets": []})[2]["mutants"]}
        self.assertIn("Killed", expected.values())
        for value, html in ((".custom", ".custom"), (".json", ""), (".html", ""), ("..json", ".")):
            with self.subTest(value=value):
                _, report = self.run_fragment(config='{"stryker-config": {"report-file-name": "%s"}}' % value,
                                              html_name=html)
                self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
                self.assertTrue((report / stryker_net.START_HTML).is_file())
                self.assertFalse(list((report / "stryker" / "reports").glob("*.json")))  # no final JSON report
                found = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]["mutants"]
                self.assertEqual({m["id"]: m["status"] for m in found}, expected)
                self.assertNotIn("Pending", {m["status"] for m in found})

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

    def test_only_the_first_connection_writes_the_headers(self):
        # curl empties its -D file as a transfer starts: a reconnection would erase what the first one was answered
        curl = textwrap.dedent("""\
            #!/bin/sh
            prev=
            for a in "$@"; do
              if [ "$prev" = -D ]; then
                printf '%s\\n' "$a" >> "$STUB_SEEN/headers-args"
                : > "$a"
                if [ ! -f "$STUB_SEEN/answered" ]; then printf 'HTTP/1.1 200 OK\\r\\n' > "$a"; : > "$STUB_SEEN/answered"; fi
              fi
              prev=$a
            done
            exit 7
            """)
        # this curl sends no events: the stand-in dotnet ends once curl connected again, not waiting for them
        events_read = '[ ! -s "$STUB_EVENTS_READ" ]'
        self.assertIn(events_read, DOTNET)
        connected_again = '[ "$(wc -l < "$STUB_SEEN/headers-args" 2>/dev/null || echo 0)" -lt 2 ]'
        dotnet = DOTNET.replace(events_read, connected_again, 1)
        directory, report = self.run_fragment(curl_text=curl, dotnet_text=dotnet)
        seen = (directory / "seen" / "headers-args").read_text().splitlines()
        self.assertGreaterEqual(len(seen), 2)  # it connected again
        self.assertEqual(seen[0], str(report / stryker_net.CHANNEL_HEADERS))
        self.assertEqual(set(seen[1:]), {"/dev/null"})
        self.assertTrue((report / stryker_net.CHANNEL_HEADERS).read_text().startswith("HTTP/1.1 200"))

    def test_no_loop_of_the_fragment_holds_its_output_once_it_has_ended(self):
        # The monitor of the logs and the channel each run a loop in the background whose `sleep` outlives the loop
        # it is stopped with: on the runner's output it held that open for up to its period after the runner ended,
        # and whoever reads it to its end waited so long. The stand-in `sleep` marks the monitor's period (5) and the
        # channel's pause before it connects again (1, once the events were read) and then blocks until the session
        # is killed; the stand-in `dotnet` ends only after both marks, so both loops are stopped with their `sleep`
        # already running. The stand-in `curl` sends the events and ends, as the report's server does at the end.
        sleep = textwrap.dedent("""\
            #!/bin/sh
            case "$1" in 1|5) echo "sleep $1 complains" >&2 ;; esac
            case "$1" in
              5) : > "$STUB_SEEN/monitor-sleeps"; exec "$STUB_SLEEP" 600 ;;
              1) if [ -s "$STUB_EVENTS_READ" ]; then : > "$STUB_SEEN/channel-sleeps"; exec "$STUB_SLEEP" 600; fi ;;
            esac
            exec "$STUB_SLEEP" "$@"
            """)
        # no deadline of its own: the hang guard of run_fragment bounds the wait
        wait_marks = ('until [ -e "$STUB_SEEN/monitor-sleeps" ] && [ -e "$STUB_SEEN/channel-sleeps" ];'
                      ' do sleep 0.1; done\n')
        self.assertIn("sleep 0.5\n", DOTNET)
        dotnet = DOTNET.replace("sleep 0.5\n", wait_marks + "sleep 0.5\n", 1)
        curl = '#!/bin/sh\ncat "$STUB_EVENTS"\n'
        directory, report = self.run_fragment(dotnet_text=dotnet, curl_text=curl, sleep_text=sleep)
        self.assertTrue((directory / "seen" / "monitor-sleeps").exists(), "the monitor's sleep never ran")
        self.assertTrue((directory / "seen" / "channel-sleeps").exists(), "the channel's sleep never ran")
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "enabled")
        # what the loops say on stderr is kept in the run
        for name, period in (("mutants", 5), ("channel", 1)):
            self.assertIn("sleep %d complains" % period,
                          (directory / "results" / "progon" / ("loop-%s.log" % name)).read_text().splitlines())

    def test_without_curl_the_run_is_as_before_and_says_so(self):
        directory, report = self.run_fragment(curl=False)
        argv = (directory / "seen" / "argv").read_text().splitlines()
        self.assertNotIn("--open-report:html", argv)
        self.assertEqual((report / "progon-channel.txt").read_text().strip(), "disabled: curl is not in the image")


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "the fragment runs in sh")
class TestRunnerTest(unittest.TestCase):
    """An xUnit v3 test project's run (snapshot_extras chose `test_runner = mtp`): Stryker.NET gets --test-runner mtp
    unless the config as `prepare` left it chooses; a dotnet-stryker without that option does not start."""

    MTP = {"test_runner": "mtp"}
    run_fragment = ChannelRunnerTest.run_fragment

    def argv(self, directory):
        path = directory / "seen" / "argv"
        return path.read_text().splitlines() if path.is_file() else None

    def test_the_run_gets_the_mtp_runner_and_says_so(self):
        for version in ("5.2.0", "4.13.0", "4.16.0"):
            with self.subTest(version=version):
                directory, report = self.run_fragment(version=version, selection=self.MTP)
                argv = self.argv(directory)
                self.assertEqual(argv[argv.index("--test-runner") + 1], "mtp")
                self.assertEqual((report / stryker_net.RUNNER_RECORD).read_text().strip(), "mtp")
                # a run with no data says it only when it was stopped (else the tool's error line does)
                (report.parent / "progon").mkdir(exist_ok=True)
                (report.parent / "progon" / "stop.txt").write_text("20\trunning\n")
                notes = [n for n in StrykerNetAdapter().collect(report, {}, {"targets": []})[2]["notes"]
                         if "test runner mtp" in n]
                self.assertEqual(len(notes), 1)
                self.assertIn("xUnit v3", notes[0])

    def test_a_run_stopped_before_any_report_still_names_the_runner(self):
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base)
        report = base / "stryker-net"
        report.mkdir()
        (report / stryker_net.RUNNER_RECORD).write_text("mtp\n")
        (base / "progon").mkdir()
        (base / "progon" / "stop.txt").write_text("20\trunning\n")
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        self.assertEqual(len([n for n in mutation["notes"] if "test runner mtp" in n]), 1)
        # one that ended by itself has no result: the summary gives the tool's own error line
        (base / "progon" / "stop.txt").unlink()
        self.assertIsNone(StrykerNetAdapter().collect(report, {}, {"targets": []})[2])

    def test_without_the_choice_the_command_line_has_no_runner(self):
        directory, report = self.run_fragment()
        self.assertNotIn("--test-runner", self.argv(directory))
        self.assertFalse((report / stryker_net.RUNNER_RECORD).exists())

    def test_a_test_runner_of_the_config_prepare_wrote_stays_its_own(self):
        directory, report = self.run_fragment(config='{"stryker-config": {"test-runner": "vstest"}}',
                                              selection=self.MTP)
        self.assertNotIn("--test-runner", self.argv(directory))
        self.assertEqual((report / stryker_net.RUNNER_RECORD).read_text().strip(), "config")
        mutation = StrykerNetAdapter().collect(report, {}, {"targets": []})[2]
        self.assertNotIn(stryker_net.RUNNER_NOTE, mutation.get("notes") or [])

    def test_a_null_or_commented_test_runner_of_the_config_chooses_none(self):
        # These cases exercise config parsing. The enabled live channel is exercised by the runner matrix above.
        for config in ('{"stryker-config": {"test-runner": null}}',
                       '{"stryker-config": {\n  // "test-runner": "vstest",\n  "thresholds": {"break": 0}}}',
                       '{"stryker-config": {\n  "thresholds": {"break": 0} // "test-runner": "vstest"\n}}',
                       '{"stryker-config": {\n  /* "test-runner":\n "vstest", */ "thresholds": {"break": 0}}}',
                       # `//` and `/*` within a string are no comment
                       '{"stryker-config": {"project": "a//b/*c", "thresholds": {"break": 0}}}',
                       # out of the stryker-config object, or of another case: Stryker.NET does not read it
                       '{"test-runner": "vstest", "stryker-config": {}}',
                       '{"stryker-config": {"thresholds": {"test-runner": "vstest"}}}',
                       '{"stryker-config": {"Test-Runner": "vstest"}}',
                       # the last of a repeated property counts, a repeated stryker-config too
                       '{"stryker-config": {"test-runner": "vstest", "test-runner": null}}',
                       '{"stryker-config": {"test-runner": "vstest"}, "stryker-config": {}}',
                       # not JSON: Stryker.NET says so itself, the runner does not wait on it
                       '{"stryker-config": {/}}'):
            with self.subTest(config=config):
                directory, report = self.run_fragment(config=config, selection=self.MTP, curl=False)
                argv = self.argv(directory)
                self.assertEqual(argv[argv.index("--test-runner") + 1], "mtp")
                self.assertEqual((report / stryker_net.RUNNER_RECORD).read_text().strip(), "mtp")

    def test_a_test_runner_after_a_string_with_comment_marks_stays_its_own(self):
        for config in ('{"stryker-config": {"project": "http://x/*y", "test-runner": "vstest"}}',
                       # a name with an escape, as Stryker.NET decodes it
                       '{"stryker-config": {"test\\u002drunner": "vstest"}}',
                       '{"stryker-config": {"a": "q\\"uote", "test-runner": "vstest"}}',
                       # a byte order mark, which Stryker.NET's reader skips
                       '\ufeff{"stryker-config": {"test-runner": "vstest"}}'):
            with self.subTest(config=config):
                directory, report = self.run_fragment(config=config, selection=self.MTP, curl=False)
                self.assertNotIn("--test-runner", self.argv(directory))
                self.assertEqual((report / stryker_net.RUNNER_RECORD).read_text().strip(), "config")

    def test_a_yaml_config_prepare_wrote_keeps_its_test_runner(self):
        # only `prepare` can write one: the snapshot's YAML config is refused
        for text, runner in (("stryker-config:\n  test-runner: vstest\n", None),
                             ("stryker-config:\n  test-runner: null  # none\n", "mtp"),
                             ("stryker-config:\n  # test-runner: vstest\n  concurrency: 2\n", "mtp")):
            with self.subTest(text=text):
                directory, report = self.run_fragment(config=text, config_name="stryker-config.yaml",
                                                      selection=self.MTP, curl=False)
                argv = self.argv(directory)
                self.assertEqual(argv[argv.index("--test-runner") + 1] if "--test-runner" in argv else None, runner)

    def test_a_version_without_the_option_does_not_start_and_says_what_to_install(self):
        for version in ("4.12.0", "4.9.2", "3.13.1"):
            with self.subTest(version=version):
                directory, report = self.run_fragment(version=version, selection=self.MTP)
                self.assertIsNone(self.argv(directory))  # Stryker.NET never ran
                self.assertEqual((directory / "results" / "progon" / "test-exit").read_text().strip(), "1")
                line = (report / stryker_net.STREAM).read_text()
                self.assertIn("dotnet-stryker %s has no --test-runner" % version, line)
                self.assertIn("install dotnet-stryker 4.13.0 or later", line)
                # no record of a runner Stryker.NET never had, and no result: the summary gives that line
                self.assertFalse((report / stryker_net.RUNNER_RECORD).exists())
                self.assertIsNone(StrykerNetAdapter().collect(report, {}, {"targets": []})[2])


if __name__ == "__main__":
    unittest.main()
