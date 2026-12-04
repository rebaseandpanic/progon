"""Runner image setup, passwords from the netrc in the environment, the shell adapter, test policy."""

import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from progon import model, policy
from progon.adapters.go import GoAdapter
from progon.adapters.shell import ShellAdapter, parse_script, tap_points
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.errors import ProgonError, UsageError
from progon.profile import load_profile
from progon.script import NETRC_PASSWORD_AWK

PROFILE = """
schema = 1
[defaults]
adapter = "go"
image = "golang:1.27"
timeout_seconds = 900
test_timeout_seconds = 300
[kind.unit]
"""


def profile(extra, adapter_extra=""):
    directory = Path(tempfile.mkdtemp())
    path = directory / "demo.toml"
    path.write_text(textwrap.dedent(PROFILE).replace("[kind.unit]", "[kind.unit]\n" + extra + adapter_extra))
    try:
        return load_profile(path, "unit")
    finally:
        shutil.rmtree(directory)


class ProfileKeysTest(unittest.TestCase):
    def test_new_keys_are_validated(self):
        loaded = profile('image_setup = ["apt-get install -y qpdf"]\nnetrc = true\n'
                         'netrc_env = { NPM_TOKEN = "git.example.com" }\nskipped = "fail"\n'
                         'skipped_allow = ["*Slow*"]\nignore_tests = ["precondition*"]\n')
        self.assertEqual((loaded.image_setup, loaded.netrc_env, loaded.skipped, loaded.ignore_tests),
                         (["apt-get install -y qpdf"], {"NPM_TOKEN": "git.example.com"}, "fail", ["precondition*"]))

    def test_each_key_names_what_it_needs(self):
        for extra, fragment in (
                ('prepare_image = false\nimage_setup = ["x"]', "drop prepare_image = false"),
                ('netrc_env = { A = "h" }', "netrc = true"),
                ('netrc = true\nnetrc_env = { A = "bad host" }', "kind.unit.netrc_env.A"),
                ('netrc = true\nnetrc_env = { "1A" = "h" }', "invalid variable name"),
                ('skipped = "sometimes"', "kind.unit.skipped"),
                ('skipped_allow = ["a"]', "skipped = \"fail\""),
                ('env = { PROGON_GRANT_ID = "x" }', "kind.unit.env.PROGON_GRANT_ID"),
                ('netrc = true\nnetrc_env = { PROGON_SHARED_GID = "h" }', "kind.unit.netrc_env.PROGON_SHARED_GID")):
            with self.subTest(extra=extra), self.assertRaises(ProgonError) as caught:
                profile(extra)
            self.assertIn(fragment, caught.exception.reason)


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class PrepareEnvTest(unittest.TestCase):
    def test_values_written_by_prepare_reach_the_next_stage(self):
        from progon import script
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        steps = ["sh -c 'echo \"IMAGE=reg/x@sha256:ab\" >> \"$PROGON_ENV\"; echo \"A B=1\" >> \"$PROGON_ENV\"; echo no-equals >> \"$PROGON_ENV\"; "
                 "echo \"9X=1\" >> \"$PROGON_ENV\"; echo \"LAST=1\" | tr -d \"\\n\" >> \"$PROGON_ENV\"'"]
        text = "\n".join(["set -u", 'P=%s' % directory] + script.PREPARE_ENV_BEGIN + steps + script.prepare_env_load(object())
                         + ['printf "%s|%s|%s\\n" "$IMAGE" "${LAST:-}" "$(env | grep -c "^A B")"'])
        result = subprocess.run(["sh", "-c", text], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "reg/x@sha256:ab|LAST=1|0".replace("LAST=1", "1"))


class RelayKeysTest(unittest.TestCase):
    def test_relay_and_gateway_need_the_broker(self):
        loaded = profile("broker = true\nport_relay = true\nhost_gateway = true\n")
        self.assertTrue(loaded.port_relay and loaded.host_gateway)
        for key in ("port_relay", "host_gateway"):
            with self.subTest(key=key), self.assertRaises(ProgonError) as caught:
                profile("%s = true\n" % key)
            self.assertIn("broker = true", caught.exception.reason)


class RunnerAliasTest(unittest.TestCase):
    def test_the_alias_is_a_dns_label_in_the_request_network_and_reaches_the_runner_spec(self):
        from types import SimpleNamespace
        from progon.orchestrate import build_spec
        loaded = profile('network = "grant"\nrunner_alias = "itest-runner"\n')
        config = SimpleNamespace(owner="o", require_netrc=lambda: "/n")
        self.assertEqual(build_spec(config, loaded, "r1")["runner"]["network_alias"], "itest-runner")
        self.assertNotIn("network_alias", build_spec(config, profile('network = "grant"\n'), "r1")["runner"])
        for extra, fragment in (('network = "grant"\nrunner_alias = "Bad_Name"', "kind.unit.runner_alias"),
                                ('runner_alias = "itest-runner"', "request network")):
            with self.subTest(extra=extra), self.assertRaises(ProgonError) as caught:
                profile(extra)
            self.assertIn(fragment, caught.exception.reason)


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class NetrcPasswordTest(unittest.TestCase):
    def password(self, text, host):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "netrc").write_text(text)
        result = subprocess.run(["awk", "-v", "h=" + host, NETRC_PASSWORD_AWK, str(directory / "netrc")],
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()

    def test_the_machine_entry_answers_in_any_layout_and_order(self):
        text = ("default login anon password nope\nmachine other.example login a password OTHER\n"
                "machine git.example.com\n  login oauth2\n  password GL-T0k\nmachine more.example login b password MORE\n")
        self.assertEqual(self.password(text, "git.example.com"), "GL-T0k")
        self.assertEqual(self.password("machine git.example.com login u password one-line\n", "git.example.com"),
                         "one-line")
        self.assertEqual(self.password(text, "more.example"), "MORE")

    def test_a_machine_without_an_entry_gets_nothing_not_the_default(self):
        self.assertEqual(self.password("default login a password DEF\n", "git.example.com"), "")
        self.assertEqual(self.password("machine git.example.com.evil login a password X\n", "git.example.com"), "")


class RunnerImageTest(unittest.TestCase):
    def test_the_image_call_carries_the_setup_and_the_network(self):
        from progon import server
        calls = []

        class Recorder:
            def call(self, command, args, **kwargs):
                calls.append((command, list(args), kwargs.get("stdin")))
                return {"image_tag": "progon-image:built"}  # what a build's reply names

        grant = server.Grant(Recorder(), "g", "t")
        grant.image("node:22")
        grant.image("node:22", setup=["apt-get install -y qpdf"], network="grant")
        self.assertEqual(calls[0][:2], ("image", ["--grant", "g", "--token", "t", "--image", "node:22"]))
        self.assertEqual(calls[1][1][4:], ["--image", "node:22", "--setup", "--network", "grant"])
        self.assertEqual(json.loads(calls[1][2]), {"run": ["apt-get install -y qpdf"]})


class GoWrapperTest(unittest.TestCase):
    # how the wrapper runs go test: tests/test_go_adapter.py, FragmentTest

    def test_the_wrapper_must_be_a_command(self):
        failures = []
        GoAdapter().validate_options({"wrapper": []}, lambda key, msg: failures.append(key))
        self.assertEqual(failures, ["wrapper"])


class StrykerJsCommandTest(unittest.TestCase):
    def test_a_project_command_replaces_npx_stryker_run(self):
        adapter = StrykerJsAdapter()
        options = adapter.validate_options({"command": ["node", "scripts/mutation-diff.mjs"], "install": ""},
                                           lambda key, msg: self.fail(msg))
        fake = type("P", (), {"options": options, "workers": 2, "cpu": 2, "memory_mib": 4096})()
        ctx = type("C", (), {"report_dir": "/r", "exit_file": "/e", "state_dir": None, "scratch_dir": "/s"})()
        text = adapter.test_fragment(fake, {"targets": ["src/a.ts:1-9"]}, ctx)
        # the reporters as before; the event-recorder only through $progon_sjs_events, never set for a project command
        self.assertIn("node scripts/mutation-diff.mjs --concurrency 2 --reporters "
                      "\"json,progress-append-only$progon_sjs_events\""
                      " --incrementalFile /s/stryker-incremental-unused.json --mutate src/a.ts:1-9", text)
        self.assertNotIn("event-recorder", text)
        self.assertNotIn("npx", text)


class StrykerNetSinceConfigTest(unittest.TestCase):
    def adapter_and_profile(self, since, extra_options=None):
        from progon.adapters.stryker_net import StrykerNetAdapter
        adapter = StrykerNetAdapter()
        options = adapter.validate_options(dict({"config_since": since}, **(extra_options or {})),
                                           lambda key, msg: self.fail(msg))
        return adapter, type("P", (), {"options": options, "workdir": "Proj.Tests", "workers": 2, "cpu": 2,
                                       "memory_mib": 4096})()

    def test_since_is_turned_off_and_the_rest_of_the_config_stays(self):
        from progon.adapters.stryker_net import without_since
        text = json.dumps({"stryker-config": {"since": {"enabled": True, "target": "main"}, "mutate": ["!Events.cs"],
                                              "test-case-filter": "Category=Unit"}})
        out = json.loads(without_since(text, "c"))["stryker-config"]
        self.assertEqual(out, {"since": {"enabled": False, "target": "main"}, "mutate": ["!Events.cs"],
                               "test-case-filter": "Category=Unit"})
        self.assertEqual(json.loads(without_since('{"mutate": []}', "c")), {"mutate": [], "since": {"enabled": False}})
        # Comments are read as Stryker.NET reads them; what is not JSON then is refused.
        self.assertEqual(json.loads(without_since('{ // a comment\n "mutate": [] }', "c")),
                         {"mutate": [], "since": {"enabled": False}})
        with self.assertRaises(UsageError):
            without_since("{ not json", "c")

    def test_the_derived_config_turns_the_configs_since_off_and_reaches_stryker(self):
        adapter, profile_ = self.adapter_and_profile("off")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "Proj.Tests").mkdir()
        (root / "Proj.Tests" / "stryker-config.json").write_text('{"stryker-config": {"since": {"enabled": true}}}')
        selection = {"targets": [], "since": None}
        extras = adapter.snapshot_extras(profile_, selection, root)
        self.assertFalse(json.loads(extras["stryker-no-since.json"])["stryker-config"]["since"]["enabled"])
        ctx = type("C", (), {"report_dir": "/r", "exit_file": "/e", "scratch_dir": "/s", "state_dir": None,
                             "workdir": "/work/repo/Proj.Tests"})()
        text = adapter.test_fragment(profile_, selection, ctx)
        self.assertIn("--config-file /work/repo/.progon-run/stryker-no-since.json", text)
        # with --since progon decides the mutants: the config's own since is off then too
        with_since = adapter.snapshot_extras(profile_, {"targets": [], "since": {"ref": "main"}}, root)
        self.assertFalse(json.loads(with_since["stryker-no-since.json"])["stryker-config"]["since"]["enabled"])
        keep, profile_keep = self.adapter_and_profile("keep")
        # the default, keep: a run with --since turns the config's since off all the same (progon decides)
        with_since = keep.snapshot_extras(profile_keep, {"targets": ["X.cs"], "since": {"ref": "main"}}, root)
        self.assertFalse(json.loads(with_since["stryker-no-since.json"])["stryker-config"]["since"]["enabled"])
        self.assertEqual(keep.snapshot_extras(profile_keep, {"targets": [], "since": None}, root), {})
        self.assertNotIn("--config-file", keep.test_fragment(profile_keep, {"targets": [], "since": None}, ctx))

    def test_a_project_without_a_config_file_gets_no_config_argument(self):
        adapter, profile_ = self.adapter_and_profile("off")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        selection = {"targets": [], "since": None}
        self.assertEqual(adapter.snapshot_extras(profile_, selection, root), {})
        ctx = type("C", (), {"report_dir": "/r", "exit_file": "/e", "scratch_dir": "/s", "state_dir": None,
                             "workdir": "/work/repo/Proj.Tests"})()
        self.assertNotIn("--config-file", adapter.test_fragment(profile_, selection, ctx))


class ShellAdapterTest(unittest.TestCase):
    def test_tap_points_read_status_skip_todo_and_diagnostics(self):
        text = "1..4\nok 1 - first\nnot ok 2 - second\n# expected 1\n# got 2\nok 3 - third # SKIP no docker\nnot ok 4 - fourth # TODO later\n"
        self.assertEqual(tap_points(text), [("first", "passed", None), ("second", "failed", "expected 1\ngot 2"),
                                             ("third", "skipped", None), ("fourth", "passed", None)])

    def test_a_script_without_tap_is_one_test_named_after_it(self):
        ok = parse_script("tests/unit/nginx.sh", 0, 1200, "all good\n")
        self.assertEqual([(t["name"], t["status"], t["suite"]) for t in ok],
                         [("nginx.sh", "passed", ["tests/unit"])])
        bad = parse_script("tests/unit/nginx.sh", 3, 0, "x\ncurl failed\n")[0]
        self.assertEqual((bad["status"], bad["message"].splitlines()[:2]), ("failed", ["exit 3", "x"]))
        timeout = parse_script("a.sh", 124, 0, "", 30)[0]
        self.assertEqual((timeout["rawStatus"], "30 s" in timeout["message"]), ("timeout", True))

    def test_tap_points_become_the_tests_and_a_bad_exit_without_a_failed_point_is_kept(self):
        tests = parse_script("t.sh", 1, 0, "ok 1 - a\nok 2 - b\n")
        self.assertEqual([(t["name"], t["status"]) for t in tests], [("a", "passed"), ("b", "passed"), ("(exit 1)", "failed")])

    def test_selection_and_narrowing_take_script_paths_only(self):
        adapter = ShellAdapter()
        failures = []
        self.assertEqual(adapter.validate_selection({"default": ["tests/unit/*.sh"]}, lambda k, m: failures.append(k)),
                         {"default": ["tests/unit/*.sh"]})
        adapter.validate_selection({"default": ["a b"]}, lambda k, m: failures.append(k))
        self.assertEqual(failures, ["default"])
        fake = type("P", (), {"selection": {"default": ["t/*.sh"]}})()
        self.assertEqual(adapter.parse_narrowing([], fake), {"targets": ["t/*.sh"]})
        self.assertEqual(adapter.parse_narrowing(["t/a.sh"], fake), {"targets": ["t/a.sh"]})
        for bad in (["--x"], ["a;rm"], ["$HOME"]):
            with self.assertRaises(UsageError):
                adapter.parse_narrowing(bad, fake)

    @unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
    def test_the_fragment_runs_each_script_and_the_results_are_collected(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        (root / "tests").mkdir()
        (root / "tests" / "a.sh").write_text("echo ok 1 - one\n")
        (root / "tests" / "b.sh").write_text("echo broken >&2; exit 2\n")
        adapter = ShellAdapter()
        options = adapter.validate_options({}, lambda k, m: self.fail(m))
        fake = type("P", (), {"options": options, "test_timeout_seconds": 20})()
        ctx = type("C", (), {"report_dir": str(root / "report"), "exit_file": str(root / "exit")})()
        script = adapter.test_fragment(fake, {"targets": ["tests/*.sh", "tests/missing.sh"]}, ctx)
        (root / "progon").mkdir()
        done = subprocess.run(["sh", "-c", 'P="%s"; %s' % (root / "progon", script)], cwd=root, capture_output=True,
                              text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((root / "exit").read_text().strip(), "1")
        tests, stages, mutation = adapter.collect(root / "report", options, {})
        self.assertEqual(sorted((t["name"], t["status"]) for t in tests),
                         [("b.sh", "failed"), ("missing.sh", "failed"), ("one", "passed")])
        self.assertEqual(((root / "progon" / "counts.tsv").read_text().strip(), (stages, mutation)),
                         ("scripts\t1\t2\t0\t1", ([], None)))
        self.assertEqual(len((root / "progon" / "failures.tsv").read_text().splitlines()), 2)


JUNIT_REPORT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="Stand.Tests.dll" tests="3" skipped="1" failures="%s">
<testcase classname="Stand.Tests.Ledger" name="Writes" time="0.5"/>
<testcase classname="Stand.Tests.Ledger" name="Reads" time="0.1">%s</testcase>
<testcase classname="Stand.Tests.Ledger" name="Later" time="0"><skipped/></testcase>
</testsuite></testsuites>
"""


class ShellJunitTest(unittest.TestCase):
    """Option `junit`: the run's tests are the test cases of the JUnit files the scripts wrote."""

    def setUp(self):
        if not shutil.which("sh"):
            self.skipTest("sh is not installed in this environment")
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "tests").mkdir()
        (self.root / "progon").mkdir()
        self.adapter = ShellAdapter()
        self.options = self.adapter.validate_options({"junit": ["artifacts/test-results/*.xml"]},
                                                     lambda k, m: self.fail(m))

    def run_scripts(self, scripts):
        for name, body in scripts.items():
            (self.root / "tests" / name).write_text(body)
        fake = type("P", (), {"options": self.options, "test_timeout_seconds": 20})()
        ctx = type("C", (), {"report_dir": str(self.root / "report"), "exit_file": str(self.root / "exit")})()
        script = self.adapter.test_fragment(fake, {"targets": ["tests/*.sh"]}, ctx)
        done = subprocess.run(["sh", "-c", 'P="%s"; %s' % (self.root / "progon", script)], cwd=self.root,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        tests, stages, mutation = self.adapter.collect(self.root / "report", self.options, {})
        self.assertEqual((stages, mutation), ([], None))
        return sorted((t["name"], t["status"]) for t in tests), tests

    def writer(self, failure="", code=0):
        report = JUNIT_REPORT % ("1" if failure else "0", failure)
        return ("mkdir -p artifacts/test-results\ncat > artifacts/test-results/stand.xml <<'EOF'\n%sEOF\nexit %d\n"
                % (report, code))

    def test_the_test_cases_of_the_written_files_are_the_tests_not_the_scripts(self):
        names, tests = self.run_scripts({"it.sh": self.writer()})
        self.assertEqual(names, [("Later", "skipped"), ("Reads", "passed"), ("Writes", "passed")])
        self.assertEqual(model.totals(tests)[1]["passed"], 2)

    def test_a_failed_test_case_fails_and_the_scripts_exit_is_not_a_second_failure(self):
        names, tests = self.run_scripts({"it.sh": self.writer('<failure message="expected 2">at Ledger.cs</failure>', 1)})
        self.assertEqual(names, [("Later", "skipped"), ("Reads", "failed"), ("Writes", "passed")])
        self.assertEqual(next(t for t in tests if t["name"] == "Reads")["message"], "expected 2")

    def test_a_script_that_fails_without_a_failed_test_case_is_a_failed_test(self):
        names, tests = self.run_scripts({"it.sh": self.writer(code=3)})
        self.assertIn(("it.sh (exit 3)", "failed"), names)

    def test_a_timeout_and_a_missing_command_are_failures_even_beside_failed_test_cases(self):
        names, _ = self.run_scripts({"a.sh": self.writer('<failure message="x"/>'),
                                     "b.sh": "no-such-command-progon\n"})
        self.assertIn(("b.sh (exit 127)", "failed"), names)
        self.assertIn(("Reads", "failed"), names)

    def test_no_matching_file_is_a_failed_test_and_an_empty_file_executes_nothing(self):
        names, _ = self.run_scripts({"it.sh": "true\n"})
        self.assertEqual(names, [("(junit)", "failed")])
        names, tests = self.run_scripts({"it.sh": "mkdir -p artifacts/test-results\n"
                                                  "echo '<testsuites/>' > artifacts/test-results/empty.xml\n"})
        self.assertEqual(names, [])
        self.assertEqual(policy_free_verdict(tests), "NOT GREEN (no test executed)")

    def test_a_script_that_fails_before_writing_a_file_is_reported_beside_the_missing_file(self):
        names, _ = self.run_scripts({"it.sh": "echo cannot start the stand >&2; exit 4\n"})
        self.assertEqual(names, [("(junit)", "failed"), ("it.sh (exit 4)", "failed")])

    def stopped(self, table="", running="tests/it.sh\t1\t%d\n", log="stand up\nstep 3 of 5: the broker refused it\n",
                options=None):
        """The report directory of a stopped run as the fragment left it (its table, the script it ran, its log), then
        the stop fragment run in the workdir; the collected tests."""
        options = options or self.options
        fake = type("P", (), {"options": options, "test_timeout_seconds": 20})()
        ctx = type("C", (), {"report_dir": str(self.root / "report"), "exit_file": str(self.root / "exit")})()
        (self.root / "report" / "out").mkdir(parents=True, exist_ok=True)
        (self.root / "report" / "shell.tsv").write_text(table)  # the fragment began
        if running:
            (self.root / "report" / "running.tsv").write_text(running % (int(time.time()) - 5)
                                                              if "%d" in running else running)
        (self.root / "report" / "out" / "1.log").write_text(log)
        done = subprocess.run(["sh", "-c", "\n".join(self.adapter.stop_fragment(fake, {}, ctx))], cwd=self.root,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        tests, _, _ = self.adapter.collect(self.root / "report", options, {})
        return tests

    def test_a_stopped_run_s_reports_are_its_tests_and_its_script_a_failure_with_its_output(self):
        (self.root / "artifacts" / "test-results").mkdir(parents=True)
        (self.root / "artifacts" / "test-results" / "stand.xml").write_text(JUNIT_REPORT % ("0", ""))
        tests = self.stopped()
        self.assertEqual(sorted((t["name"], t["status"]) for t in tests),
                         [("Later", "skipped"), ("Reads", "passed"), ("Writes", "passed"), ("it.sh (stopped)", "failed")])
        stopped = next(t for t in tests if t["name"] == "it.sh (stopped)")
        self.assertIn("step 3 of 5: the broker refused it", stopped["message"])  # how far the script came
        self.assertEqual((stopped["filePath"], stopped["rawStatus"]), ("tests/it.sh", "stopped"))
        self.assertGreaterEqual(stopped["duration"], 5000)

    def test_before_the_fragment_cleared_the_snapshot_s_reports_nothing_is_taken(self):
        fake = type("P", (), {"options": self.options, "test_timeout_seconds": 20})()
        ctx = type("C", (), {"report_dir": str(self.root / "report"), "exit_file": str(self.root / "exit")})()
        (self.root / "artifacts" / "test-results").mkdir(parents=True)
        (self.root / "artifacts" / "test-results" / "old.xml").write_text(JUNIT_REPORT % ("0", ""))
        (self.root / "report").mkdir()  # no table yet
        subprocess.run(["sh", "-c", "\n".join(self.adapter.stop_fragment(fake, {}, ctx))], cwd=self.root, check=True)
        self.assertFalse((self.root / "report" / "stopped").exists())

    def test_a_report_the_stop_cut_off_is_named_and_the_others_are_kept(self):
        reports = self.root / "artifacts" / "test-results"
        reports.mkdir(parents=True)
        (reports / "a.xml").write_text(JUNIT_REPORT % ("0", ""))
        (reports / "b.xml").write_text(JUNIT_REPORT[:120])  # written when the stop came
        tests = self.stopped()
        names = sorted((t["name"], t["status"]) for t in tests)
        self.assertEqual(names, [("(report) artifacts/test-results/b.xml", "failed"), ("Later", "skipped"),
                                 ("Reads", "passed"), ("Writes", "passed"), ("it.sh (stopped)", "failed")])
        cut = next(t for t in tests if t["name"].startswith("(report)"))
        self.assertEqual(cut["rawStatus"], "stopped")

    def test_a_script_that_had_ended_is_not_taken_for_the_stopped_one(self):
        # the stop came after the script's row, before the next script began: no script ran any more
        (self.root / "artifacts" / "test-results").mkdir(parents=True)
        (self.root / "artifacts" / "test-results" / "stand.xml").write_text(JUNIT_REPORT % ("0", ""))
        tests = self.stopped(table="tests/it.sh\t0\t1\t1\n", running="tests/it.sh\t1\t0\n")
        self.assertNotIn("it.sh (stopped)", [t["name"] for t in tests])
        self.assertEqual(len((self.root / "report" / "shell.tsv").read_text().splitlines()), 1)

    def test_a_stopped_script_is_named_so_in_every_mode(self):
        plain = self.adapter.validate_options({}, lambda k, m: self.fail(m))
        for mode, log, expected in (
                ("plain", "step 3\n", [("it.sh (stopped)", "failed")]),
                ("tap", "ok 1 - first\nnot ok 2 - second\n# why\n", [("first", "passed"), ("it.sh (stopped)", "failed"),
                                                                       ("second", "failed")])):
            with self.subTest(mode=mode):
                shutil.rmtree(self.root / "report", ignore_errors=True)
                tests = self.stopped(log=log, options=plain)
                self.assertEqual(sorted((t["name"], t["status"]) for t in tests), expected)
                stopped = next(t for t in tests if t["name"] == "it.sh (stopped)")
                self.assertIn(log.splitlines()[0], stopped["message"])

    def test_a_copy_the_stop_cut_short_keeps_what_the_end_of_the_scripts_copied(self):
        # the scripts' end had copied its reports; the stop's own copy did not finish: the published pair stays
        from progon.adapters import junit
        report = self.root / "report"
        (report / "junit").mkdir(parents=True)
        (report / "junit" / "1.xml").write_text(JUNIT_REPORT % ("0", ""))
        (report / "junit.tsv").write_text("1\tartifacts/test-results/stand.xml\n")
        (report / "stopped" / "junit").mkdir(parents=True)
        (report / "stopped" / "junit.tsv").write_text("")  # cut short before its first file; no `done`
        tests, paths = junit.parse_copied(report)
        self.assertEqual((len(tests), paths), (3, ["artifacts/test-results/stand.xml"]))
        # a stop's copy that ran to its end is the one taken
        (report / "stopped" / "done").write_text("")
        self.assertEqual(junit.parse_copied(report), ([], []))

    def test_a_report_left_in_the_snapshot_is_not_counted(self):
        stale = self.root / "artifacts" / "test-results"
        stale.mkdir(parents=True)
        (stale / "old.xml").write_text(JUNIT_REPORT % ("0", ""))
        names, _ = self.run_scripts({"it.sh": "true\n"})
        self.assertEqual(names, [("(junit)", "failed")])

    def test_reruns_surefire_writes_as_separate_cases_are_separate_results(self):
        # The real reports of tests/samples/junit-maven (a @Nested class, one rerun): the first run of CalcTest is in
        # the nested class's file, the reruns of its four failed tests in CalcTest's own.
        fixtures = Path(__file__).parent / "fixtures" / "junit" / "maven-nested"
        names, tests = self.run_scripts({"it.sh": "mkdir -p artifacts/test-results\ncp '%s' '%s' artifacts/test-results/\n"
                                                  % (fixtures / "first-run.xml", fixtures / "rerun.xml")})
        # Every case is a result of its own: the first, failed attempt of the flaky test stays a failure (a false
        # red, never a pass that could hide an independent failure of the same name).
        self.assertEqual(len(tests), 12)
        self.assertEqual(model.totals(tests)[1], dict(model.totals(tests)[1], passed=4, failed=7, skipped=1))
        self.assertEqual(sorted(t["status"] for t in tests if t["name"] == "flaky"), ["failed", "passed"])

    def test_two_independent_cases_of_one_name_are_two_tests_and_the_failure_counts(self):
        # Two harness scripts that each write a report of the same suite and test: not attempts of one test.
        names, tests = self.run_scripts({
            "a.sh": self.writer('<failure message="expected 2">at Ledger.cs</failure>'),
            "b.sh": self.writer().replace("stand.xml", "stand-b.xml")})
        self.assertIn(("Reads", "failed"), names)
        self.assertIn(("Reads", "passed"), names)
        self.assertEqual(policy_free_verdict(tests), "FAILED")

    def test_ctest_and_node_reports_through_the_shell_adapter(self):
        fixtures = Path(__file__).parent / "fixtures" / "junit"
        names, _ = self.run_scripts({"it.sh": "mkdir -p artifacts/test-results\ncp '%s' artifacts/test-results/c.xml\n"
                                              "cp '%s' artifacts/test-results/n.xml\n"
                                              % (fixtures / "ctest" / "junit.xml", fixtures / "node" / "junit.xml")})
        self.assertIn(("disabled", "skipped"), names)  # CTest status="disabled"
        self.assertIn(("todo", "passed"), names)  # Node todo

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_a_report_the_runner_cannot_copy_fails_the_collection(self):
        script = ("mkdir -p artifacts/test-results\n" + self.writer().split("exit")[0]
                  + "cp artifacts/test-results/stand.xml artifacts/test-results/locked.xml\n"
                  "chmod 000 artifacts/test-results/locked.xml\n")
        self.addCleanup(lambda: os.chmod(self.root / "artifacts/test-results/locked.xml", 0o600))
        with self.assertRaisesRegex(ValueError, "could not copy: artifacts/test-results/locked.xml"):
            self.run_scripts({"it.sh": script})

    def test_invalid_xml_names_the_file(self):
        with self.assertRaisesRegex(ValueError, "artifacts/test-results/bad.xml"):
            self.run_scripts({"it.sh": "mkdir -p artifacts/test-results\necho '<testsuite' > "
                                       "artifacts/test-results/bad.xml\n"})

    def test_globs_must_be_relative_paths_inside_workdir(self):
        for bad in (["/abs/*.xml"], ["../x.xml"], ["a/../b.xml"], ["a b.xml"], [], "x.xml"):
            failures = []
            self.adapter.validate_options({"junit": bad}, lambda k, m: failures.append(k))
            self.assertEqual(failures[:1], ["junit"], bad)


def policy_free_verdict(tests):
    from progon.summary import verdict
    return verdict({"stages": [], "results": {"tests": tests}})[1]


class PolicyTest(unittest.TestCase):
    TESTS = [model.new_test("precondition marker", model.PASSED, ["it"]),
             model.new_test("a", model.PASSED, ["it"]),
             model.new_test("db needs env", model.SKIPPED, ["it", "Db"], message="set DB_URL\nmore"),
             model.new_test("slow", model.SKIPPED, ["unit"])]

    def test_ignored_tests_are_dropped_and_counted(self):
        kept, ignored = policy.apply(self.TESTS, {"ignore": ["precondition*"]})
        self.assertEqual((ignored, [t["name"] for t in kept]), (1, ["a", "db needs env", "slow"]))
        kept, ignored = policy.apply(self.TESTS, {"ignore": ["it/Db/*"]})
        self.assertEqual((ignored, len(kept)), (1, 3))

    def test_skipped_fail_turns_skips_into_failures_except_the_allowed(self):
        kept, _ = policy.apply(self.TESTS, {"skipped": "fail", "skipped_allow": ["slow"]})
        by_name = {t["name"]: t for t in kept}
        self.assertEqual(by_name["db needs env"]["status"], "failed")
        self.assertEqual(by_name["db needs env"]["message"], 'skipped (skipped = "fail"): set DB_URL')
        self.assertEqual(by_name["slow"]["status"], "skipped")

    def test_by_default_nothing_changes(self):
        kept, ignored = policy.apply(self.TESTS, {})
        self.assertEqual((kept, ignored), (self.TESTS, 0))


if __name__ == "__main__":
    unittest.main()
