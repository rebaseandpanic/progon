"""The generated runner script, executed by the real sh in a temporary layout."""

import os
import shutil
import subprocess
import tempfile
import time
import re
import shlex
import unittest
from pathlib import Path
from unittest import mock

from progon.adapters.base import Adapter
from progon.profile import Fixture
from progon.script import STAGE_FAILED_EXIT, Paths, generate

# A stand-in for the docker CLI the broker provides; DOCKER_STUB_MODE picks the fixture's behaviour.
DOCKER_STUB = r"""#!/bin/sh
case "$1" in
  inspect)
    case "$3" in
      *Networks*) echo "${DOCKER_STUB_NETWORKS-bridge net}" ;;
      *) if [ "$DOCKER_STUB_MODE" = exited ]; then echo "exited 3"; else echo "running 0"; fi ;;
    esac ;;
  run) if [ -n "${DOCKER_STUB_RUN_LOG:-}" ]; then echo "$*" >> "$DOCKER_STUB_RUN_LOG"; fi; echo container-id ;;
  exec)
    if [ "$DOCKER_STUB_MODE" = ready ]; then exit 0; fi
    if [ "$DOCKER_STUB_MODE" = slow ]; then sleep 3; fi
    echo "Error response from daemon: Docker API 409" >&2; exit 1 ;;
  logs) echo "starting"; echo "FATAL: data directory has wrong ownership" ;;
  network) echo "$*" >> "${DOCKER_STUB_NET_LOG:-/dev/null}" ;;
  rm) if [ -n "${DOCKER_STUB_RM_LOG:-}" ]; then echo "$*" >> "$DOCKER_STUB_RM_LOG"; fi; exit 0 ;;
esac
"""


class FakeAdapter(Adapter):
    name = "fake"

    def __init__(self, exit_code=0):
        self.exit_code = exit_code

    def environment(self, profile, ctx):
        return {"FAKE_HOME": ctx.scratch_dir + "/fake"}

    def test_fragment(self, profile, selection, ctx):
        return "\n".join([
            'mkdir -p "%s"' % ctx.report_dir,
            'printf "%%s|%%s|%%s\\n" "$FAKE_HOME" "$PROFILE_VALUE" "$(pwd)" > "%s/seen.txt"' % ctx.report_dir,
            "printf '%d\\n' > \"%s\"" % (self.exit_code, ctx.exit_file),
        ])


class NetworkAdapter(FakeAdapter):
    """Records the request network the test stage sees."""

    def test_fragment(self, profile, selection, ctx):
        return "\n".join([super().test_fragment(profile, selection, ctx),
                          'printf "%%s" "${PROGON_NETWORK:-unset}" > "%s/network.txt"' % ctx.report_dir])


class ChildAdapter(FakeAdapter):
    """Runs a child the way a test does: inherited environment with HOME and GOPATH overridden."""

    def __init__(self, go=True, git=False):
        super().__init__(0)
        self.go_modules = go
        self.git = git

    def test_fragment(self, profile, selection, ctx):
        out = ctx.report_dir + "/child.txt"
        child = ("printf '%s|%s|%s|%s|%s\\n' \"${NETRC-unset}\" \"${GIT_CONFIG_COUNT-unset}\" "
                 "\"${GIT_CONFIG_KEY_0-unset}\" \"${GIT_CONFIG_VALUE_0-unset}\" \"${GONOSUMDB-unset}\"")
        if self.git:
            ask = ("printf 'protocol=https\\nhost=git.example\\n\\n' | GIT_TERMINAL_PROMPT=0 "
                   "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git credential fill")
        else:
            ask = ('[ -n "${GIT_CONFIG_VALUE_0:-}" ] || exit 0; for h in git.example git.example:8443 other.example; '
                   "do echo \"$h:\"; printf 'protocol=https\\nhost=%s\\n\\n' \"$h\" | \"$GIT_CONFIG_VALUE_0\" get; done")
        return "\n".join([
            'mkdir -p "%s"' % ctx.report_dir,
            "env HOME=/nonexistent GOPATH=/tmp/gopath sh -c %s > %s" % (shlex.quote(child), shlex.quote(out)),
            "env HOME=/nonexistent GOPATH=/tmp/gopath sh -c %s >> %s" % (shlex.quote(ask), shlex.quote(out)),
            "printf '0\\n' > \"%s\"" % ctx.exit_file,
        ])


class Profile:
    workdir = "sub"
    cpu = 1
    env = {"PROFILE_VALUE": "it's quoted"}
    fixture = []
    prepare = []
    incremental = True


class StatefulAdapter(FakeAdapter):
    """A tool that reads its state file from the last run and rewrites it."""

    def state_files(self, profile):
        return ["tool-state.txt"]

    def test_fragment(self, profile, selection, ctx):
        if ctx.state_dir is None:
            return "\n".join(['mkdir -p "%s"' % ctx.report_dir, 'printf none > "%s/seen.txt"' % ctx.report_dir,
                              "printf '0\\n' > \"%s\"" % ctx.exit_file])
        state = ctx.state_dir + "/tool-state.txt"
        return "\n".join([
            'mkdir -p "%s"' % ctx.report_dir,
            'if [ -f "%s" ]; then cat "%s" > "%s/seen.txt"; else printf missing > "%s/seen.txt"; fi'
            % (state, state, ctx.report_dir, ctx.report_dir),
            'printf new > "%s"' % state,
            "printf '0\\n' > \"%s\"" % ctx.exit_file,
        ])


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.paths = Paths(repo=str(self.root / "repo"), results=str(self.root / "results"),
                           scratch=str(self.root / "scratch"))
        (self.root / "repo" / "sub").mkdir(parents=True)

    def run_script(self, profile, adapter):
        text = generate(profile, adapter, {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        path = self.root / "run.sh"
        path.write_text(text)
        result = subprocess.run(["sh", str(path)], capture_output=True, text=True, timeout=60)
        self.stderr = result.stderr
        stages = [line.split("\t")[:3] for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return result.returncode, stages

    def test_green_run_records_stages_and_environment(self):
        profile = Profile()
        profile.prepare = ["printf prepared > prepared.txt"]
        code, stages = self.run_script(profile, FakeAdapter(0))
        self.assertEqual(code, 0)
        self.assertEqual(stages, [["preparation", "start", ""], ["preparation", "ok", "0"],
                                  ["test", "start", ""], ["test", "done", "0"]])
        self.assertEqual((self.root / "repo/sub/prepared.txt").read_text(), "prepared")
        seen = (self.root / "results/fake/seen.txt").read_text().strip()
        self.assertEqual(seen, "%s/fake|it's quoted|%s/repo/sub" % (self.paths.scratch, self.root))
        self.assertEqual((self.root / "results/progon/phase.txt").read_text(), "done\n")

    def run_with_fixture(self, mode, ready_timeout, prepare=(), networks=None):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        profile = Profile()
        profile.fixture = [Fixture({"name": "pg", "image": "postgres:17-alpine", "cpu": 1, "memory_mib": 512, "env": {},
                                    "command": [], "ready": ["pg_isready"], "ready_timeout_seconds": ready_timeout,
                                    "init": [], "pull": False, "tmpfs": []})]
        profile.prepare = list(prepare)
        text = generate(profile, FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), DOCKER_STUB_MODE=mode, HOSTNAME="runner",
                   DOCKER_STUB_RM_LOG=str(self.root / "rm.log"), DOCKER_STUB_RUN_LOG=str(self.root / "run.log"))
        if networks is not None:
            env["DOCKER_STUB_NETWORKS"] = networks
        started = time.monotonic()
        result = subprocess.run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=60, env=env)
        stages = [l.split("\t")[:3] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        log = (self.root / "results/progon/fixture.log").read_text().splitlines()
        return result.returncode, stages, log, time.monotonic() - started

    def run_stubs(self, network, internal=True):
        """A fixture with aliases on the given network(s), the request's internal network created beside it."""
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        profile = Profile()
        profile.internal_network = internal
        profile.fixture = [Fixture({"name": "tg", "image": "stub:1", "cpu": 1, "memory_mib": 64, "env": {}, "command": [],
                                    "ready": [], "ready_timeout_seconds": 5, "init": [], "pull": False, "tmpfs": [],
                                    "aliases": ["api.telegram.org"], "network": network})]
        text = generate(profile, FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), DOCKER_STUB_MODE="ready", HOSTNAME="runner",
                   DOCKER_STUB_NETWORKS="bridge net", DOCKER_STUB_RUN_LOG=str(self.root / "run.log"),
                   DOCKER_STUB_NET_LOG=str(self.root / "net.log"), DOCKER_STUB_RM_LOG=str(self.root / "rm.log"))
        result = subprocess.run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=60, env=env)
        read = lambda name: (self.root / name).read_text().splitlines() if (self.root / name).exists() else []
        return result.returncode, read("run.log"), read("net.log")

    def test_a_stub_on_the_internal_network_only_has_its_aliases_there_and_the_network_is_created_internal(self):
        code, run, net = self.run_stubs("internal")
        self.assertEqual(code, 0)
        self.assertEqual(net, ["network create --internal progon--000000-abcd-internal"])
        words = run[0].split()
        self.assertEqual(words[words.index("--network") + 1], "progon--000000-abcd-internal")
        self.assertEqual([words[i + 1] for i, w in enumerate(words) if w == "--network-alias"], ["tg", "api.telegram.org"])

    def test_a_both_fixture_is_on_the_request_network_and_connected_to_the_internal_one_with_the_aliases(self):
        code, run, net = self.run_stubs("both")
        self.assertEqual(code, 0)
        words = run[0].split()
        self.assertEqual(words[words.index("--network") + 1], "net")
        self.assertEqual(net[1], "network connect --alias tg --alias api.telegram.org "
                                 "progon--000000-abcd-internal progon--000000-abcd-tg")

    def test_without_internal_network_nothing_is_created(self):
        code, run, net = self.run_stubs("request", internal=False)
        self.assertEqual((code, net), (0, []))

    def test_exited_fixture_fails_at_once_with_exit_code_and_log(self):
        code, stages, log, elapsed = self.run_with_fixture("exited", ready_timeout=60)
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
        self.assertIn("FATAL: data directory has wrong ownership", log)
        self.assertEqual(log[-1], "fixture pg is not running: exited, exit code 3; its log is in fixture.log")
        self.assertLess(elapsed, 30)

    def test_fixture_joins_the_grant_network_the_broker_shows_beside_bridge(self):
        # progon-server's broker shows the runner on its grant network (unprefixed name) and on `bridge`, the same network.
        code, stages, _, _ = self.run_with_fixture("ready", ready_timeout=10, networks="bridge net")
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        run = (self.root / "run.log").read_text().split()
        self.assertEqual(run[run.index("--network") + 1], "net")

    def test_fixture_stage_fails_without_a_grant_network(self):
        for networks, reason in (("bridge", "no grant network among: bridge"),
                                 ("bridge net other", "more than one grant network among: bridge net other")):
            with self.subTest(networks=networks):
                code, stages, log, _ = self.run_with_fixture("ready", ready_timeout=10, networks=networks)
                self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
                self.assertEqual(log[-1], reason)
                shutil.rmtree(self.root / "bin")
                shutil.rmtree(self.root / "results")

    def test_preparation_and_tests_get_the_request_network_with_fixtures(self):
        code, stages, _, _ = self.run_with_fixture(
            "ready", ready_timeout=10, networks="bridge net",
            prepare=['printf "%s|%s" "$PROGON_NETWORK" "$PROGON_FIXTURE_PG" > seen-network.txt'])
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual((self.root / "repo/sub/seen-network.txt").read_text(), "net|progon--000000-abcd-pg")

    def run_with_broker(self, networks, prepare=()):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        profile = Profile()
        profile.broker = True
        profile.prepare = list(prepare)
        (self.root / "run.sh").write_text(generate(profile, NetworkAdapter(0), {}, "demo-unit-20260101-000000-abcd",
                                                   "fake", paths=self.paths))
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), HOSTNAME="runner",
                   DOCKER_STUB_NETWORKS=networks)
        result = subprocess.run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=60, env=env)
        stages = [l.split("\t")[:3] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return result.returncode, stages

    def test_a_broker_run_without_fixtures_exports_the_request_network_to_preparation_and_tests(self):
        code, stages = self.run_with_broker("bridge net", prepare=['printf "%s" "$PROGON_NETWORK" > seen-network.txt'])
        self.assertEqual((code, stages), (0, [["preparation", "start", ""], ["preparation", "ok", "0"],
                                              ["test", "start", ""], ["test", "done", "0"]]))
        self.assertEqual((self.root / "repo/sub/seen-network.txt").read_text(), "net")
        self.assertEqual((self.root / "results/fake/network.txt").read_text(), "net")

    def test_a_broker_run_without_a_grant_network_fails_preparation_with_the_reason_in_its_log(self):
        code, stages = self.run_with_broker("bridge")
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["preparation", "fail", "1"]))
        self.assertEqual((self.root / "results/progon/preparation.log").read_text().splitlines()[-1],
                         "no grant network among: bridge")

    def test_netrc_credentials_reach_npm_as_its_user_config(self):
        if shutil.which("node") is None:
            self.skipTest("node is not installed")
        home = self.root / "home"
        home.mkdir()
        (home / ".netrc").write_text("machine npm.example login bot password p@ss w0rd\n"
                                     "machine git.example\n  login ci\n  password tok\ndefault login x password y\n")
        profile = Profile()
        profile.netrc = True
        (self.root / "run.sh").write_text(generate(profile, FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd",
                                                   "fake", paths=self.paths))
        subprocess.run(["sh", str(self.root / "run.sh")], env=dict(os.environ, HOME=str(home)), timeout=60, check=True)
        npmrc = home / ".npmrc"
        self.assertEqual(npmrc.read_text().splitlines(), [
            "//npm.example/:username=bot", "//npm.example/:_password=cEBzcw==",
            "//git.example/:username=ci", "//git.example/:_password=dG9r"])
        self.assertEqual(npmrc.stat().st_mode & 0o777, 0o600)

    NETRC = ("machine npm.example login bot password p@ss w0rd\n"
             "machine git.example\n  login ci\n  password S3cr3t-T0k\ndefault login x password y\n")

    def run_with_netrc(self, adapter, env=None, netrc=NETRC):
        """Run with netrc = true; the test stage records what a child with another HOME and GOPATH sees."""
        home = self.root / "home"
        home.mkdir()
        if netrc is not None:
            (home / ".netrc").write_text(netrc)
        profile = Profile()
        profile.netrc = True
        profile.env = dict(env or {})
        (self.root / "run.sh").write_text(generate(profile, adapter, {}, "demo-unit-20260101-000000-abcd", "fake",
                                                   paths=self.paths))
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("GIT_CONFIG", "GOPRIVATE", "GONOSUMDB", "NETRC"))}
        subprocess.run(["sh", str(self.root / "run.sh")], env=dict(base, HOME=str(home)), timeout=60, check=True)
        lines = (self.root / "results/fake/child.txt").read_text().splitlines()
        return lines[0].split("|"), lines[1:]

    def test_a_child_with_another_home_still_finds_the_netrc_and_the_git_credential_helper(self):
        seen, credentials = self.run_with_netrc(ChildAdapter())
        netrc = str(self.root / "home/.netrc")
        helper = str(self.root / "scratch/git-credential-netrc")
        self.assertEqual(seen, [netrc, "1", "credential.helper", helper, "npm.example,git.example"])
        self.assertEqual(credentials, ["git.example:", "username=ci", "password=S3cr3t-T0k",
                                       "git.example:8443:", "username=ci", "password=S3cr3t-T0k",
                                       "other.example:", "username=x", "password=y"])
        self.assertNotIn("S3cr3t", (self.root / "run.sh").read_text())
        self.assertNotIn("S3cr3t", Path(helper).read_text())

    def test_every_machine_entry_answers_in_any_order_and_layout(self):
        # Two hosts with different logins (a GitHub token and a GitLab oauth2 token): the entry is found by the host
        # of git's request wherever it stands, one entry per line or all words on one line, the other host never leaks.
        layouts = [
            "machine git.example login oauth2 password GL-T0k\nmachine github.example login x-access-token password GH-T0k\n",
            "machine github.example\n  login x-access-token\n  password GH-T0k\nmachine git.example\n  login oauth2\n  password GL-T0k\n",
            "machine github.example login x-access-token password GH-T0k machine git.example login oauth2 password GL-T0k\n",
        ]
        for netrc in layouts:
            with self.subTest(netrc=netrc):
                self.setUp()
                _, credentials = self.run_with_netrc(ChildAdapter(), netrc=netrc)
                self.assertEqual(credentials, ["git.example:", "username=oauth2", "password=GL-T0k",
                                               "git.example:8443:", "username=oauth2", "password=GL-T0k",
                                               "other.example:"])

    def test_git_itself_asks_the_helper_from_the_environment(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        _, credentials = self.run_with_netrc(ChildAdapter(git=True))
        self.assertIn("username=ci", credentials)
        self.assertIn("password=S3cr3t-T0k", credentials)

    def test_a_host_without_entry_and_no_default_gets_no_credentials(self):
        _, credentials = self.run_with_netrc(ChildAdapter(), netrc="machine git.example login ci password S3cr3t-T0k\n")
        self.assertEqual(credentials, ["git.example:", "username=ci", "password=S3cr3t-T0k", "git.example:8443:",
                                       "username=ci", "password=S3cr3t-T0k", "other.example:"])

    def test_the_profile_keeps_its_own_goprivate_and_git_config(self):
        seen, _ = self.run_with_netrc(ChildAdapter(), env={"GOPRIVATE": "git.example/acme/*", "GIT_CONFIG_COUNT": "0"})
        self.assertEqual(seen[1:], ["0", "unset", "unset", "unset"])

    def test_gonosumdb_only_for_go_kinds(self):
        seen, _ = self.run_with_netrc(ChildAdapter(go=False))
        self.assertEqual((seen[0], seen[1], seen[4]), (str(self.root / "home/.netrc"), "1", "unset"))

    def test_without_a_netrc_file_nothing_is_set(self):
        seen, _ = self.run_with_netrc(ChildAdapter(), netrc=None)
        self.assertEqual(seen, ["unset"] * 5)

    def test_readiness_is_bounded_by_elapsed_time_not_attempts(self):
        # Each attempt takes 3 s: a 3 s limit ends after the first attempt (about 3 s), where
        # counting attempts would wait for three of them plus pauses (about 12 s).
        code, stages, log, elapsed = self.run_with_fixture("slow", ready_timeout=3)
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
        self.assertEqual(log[-1], "fixture pg not ready after 3 s")
        self.assertLess(elapsed, 7)

    def test_readiness_wait_reports_its_progress_and_the_last_attempt_line(self):
        self.run_with_fixture("slow", ready_timeout=3)
        activity = (self.root / "results/progon/activity.txt").read_text().strip()
        self.assertRegex(activity, r"^fixture pg: waiting for ready, \d+/3 s, last: "
                                   + re.escape("Error response from daemon: Docker API 409") + "$")

    def test_a_running_step_reports_the_last_line_of_its_log_and_its_watcher_leaves_fixtures_alone(self):
        seen = self.root / "seen.txt"
        step = "echo downloading x; sleep 2.5; cp %s/activity.txt %s" % (self.paths.progon, seen)
        with mock.patch("progon.script.ACTIVITY_SECONDS", 1):
            code, stages, _, _ = self.run_with_fixture("ready", ready_timeout=10, prepare=[step])
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual(seen.read_text(), "preparation: downloading x\n")
        # Removing the fixture happens once, at the script's exit; a stopped watcher does not run the exit trap.
        self.assertEqual((self.root / "rm.log").read_text().splitlines(),
                         ["rm -f -v progon--000000-abcd-pg"])
        # A new stage starts with an empty activity.
        self.assertEqual((self.root / "results/progon/activity.txt").read_text(), "")

    def test_the_test_stage_reports_the_last_console_line_while_no_counts_exist(self):
        seen = self.root / "seen.txt"

        class Building(FakeAdapter):
            console_file = "console.log"

            def test_fragment(self, profile, selection, ctx):
                return "\n".join([
                    'mkdir -p "%s"' % ctx.report_dir,
                    "echo 'Build started' > \"%s/console.log\"" % ctx.report_dir,
                    "sleep 2.5",
                    "cp \"$P/activity.txt\" %s" % seen,
                    "printf '0\\n' > \"%s\"" % ctx.exit_file,
                ])

        with mock.patch("progon.script.ACTIVITY_SECONDS", 1):
            code, stages = self.run_script(Profile(), Building())
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual(seen.read_text(), "test: Build started\n")

    def test_preparation_without_the_broker_calls_no_broker_function(self):
        profile = Profile()
        profile.prepare = ["true"]
        code, stages = self.run_script(profile, FakeAdapter(0))
        self.assertEqual((code, stages), (0, [["preparation", "start", ""], ["preparation", "ok", "0"],
                                              ["test", "start", ""], ["test", "done", "0"]]))
        self.assertEqual(self.stderr, "")

    def test_failing_tests_exit_one(self):
        code, stages = self.run_script(Profile(), FakeAdapter(1))
        self.assertEqual(code, 1)
        self.assertEqual(stages[-1], ["test", "done", "1"])

    def test_failing_preparation_stops_before_tests(self):
        profile = Profile()
        profile.prepare = ["echo first; echo 'cannot download modules' >&2; exit 7"]
        code, stages = self.run_script(profile, FakeAdapter(0))
        self.assertEqual(code, STAGE_FAILED_EXIT)
        self.assertEqual(stages[-1], ["preparation", "fail", "7"])
        log = (self.root / "results/progon/preparation.log").read_text()
        self.assertIn("cannot download modules", log)
        self.assertFalse((self.root / "results/fake").exists())

    def test_missing_exit_file_is_not_green(self):
        class Silent(FakeAdapter):
            def test_fragment(self, profile, selection, ctx):
                return ":"
        code, stages = self.run_script(Profile(), Silent())
        self.assertEqual(code, STAGE_FAILED_EXIT)
        self.assertEqual(stages[-1], ["test", "done", "unknown"])


    def test_state_from_the_snapshot_reaches_the_tool_and_its_rewrite_is_exported(self):
        kept = self.root / "repo" / ".progon-run" / "state"
        kept.mkdir(parents=True)
        (kept / "tool-state.txt").write_text("from the last run")
        code, _ = self.run_script(Profile(), StatefulAdapter())
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "from the last run")
        self.assertEqual((self.root / "results/progon/state/tool-state.txt").read_text(), "new")

    def test_without_kept_state_the_tool_starts_empty(self):
        code, _ = self.run_script(Profile(), StatefulAdapter())
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "missing")
        self.assertEqual((self.root / "results/progon/state/tool-state.txt").read_text(), "new")

    def test_incremental_off_gives_the_tool_no_state_directory(self):
        profile = Profile()
        profile.incremental = False
        code, _ = self.run_script(profile, StatefulAdapter())
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "none")
        self.assertFalse((self.root / "results/progon/state").exists())


if __name__ == "__main__":
    unittest.main()
