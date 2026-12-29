"""The generated runner script, executed by the real sh in a temporary layout."""

import os
import shutil
import subprocess
import tempfile
import time
import re
import shlex
import signal
import unittest
from pathlib import Path
from unittest import mock

from progon.adapters.base import LOOP_LINES, LOOP_LOG_MAX, Adapter, loop_log, loop_output
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutation import tool_pipeline
from progon.profile import Fixture
from progon import errors, orchestrate, script
from progon.script import PROGON_BOUNDED, STAGE_FAILED_EXIT, STAGE_STOPPED, TOOL_OOM_SCORE_ADJ, Paths, generate
from progon.server import ServerError

# A stand-in for the docker CLI the broker provides; DOCKER_STUB_MODE picks the fixture's behaviour.
# With DOCKER_STUB_LOG each call writes `start <command>` and, when it ends of itself, `end <command>`: a call stopped
# by the runner (TERM, KILL) has no end, so a test sees what was stopped and how many attempts there were, whatever
# the machine's speed.
DOCKER_STUB = r"""#!/bin/sh
stub() {
case "$1" in
  inspect)
    case "$3" in
      *Networks*) if [ -n "${DOCKER_STUB_NET_HANG:-}" ]; then : > "$DOCKER_STUB_NET_HANG"; trap '' TERM; sleep 30; fi
                  echo "${DOCKER_STUB_NETWORKS-bridge net}" ;;
      *) if [ "${DOCKER_STUB_INSPECT:-}" = stubborn ]; then trap '' TERM; sleep 30; fi
         if [ "$DOCKER_STUB_MODE" = exited ]; then echo "exited 3"; else echo "running 0"; fi ;;
    esac ;;
  run) if [ -n "${DOCKER_STUB_RUN_LOG:-}" ]; then echo "$*" >> "$DOCKER_STUB_RUN_LOG"; fi; echo container-id ;;
  exec)
    if [ "$DOCKER_STUB_MODE" = ready ]; then return 0; fi
    if [ "$DOCKER_STUB_MODE" = slow ]; then sleep 3; fi
    if [ "$DOCKER_STUB_MODE" = hang ]; then sleep 30; fi
    if [ "$DOCKER_STUB_MODE" = stubborn ]; then trap '' TERM; sleep 30; fi
    if [ "$DOCKER_STUB_MODE" = late ]; then
      # The first attempt fails after 1.5 s; any later one would succeed at once.
      if [ -f "$DOCKER_STUB_TRIED" ]; then return 0; fi
      : > "$DOCKER_STUB_TRIED"; sleep 1.5
    fi
    echo "Error response from daemon: Docker API 409" >&2; return 1 ;;
  logs) echo "starting"; echo "FATAL: data directory has wrong ownership" ;;
  network) echo "$*" >> "${DOCKER_STUB_NET_LOG:-/dev/null}" ;;
  rm) if [ -n "${DOCKER_STUB_RM_LOG:-}" ]; then echo "$*" >> "$DOCKER_STUB_RM_LOG"; fi
      # the removal moves a fake cgroup's reading: DOCKER_STUB_RM_PEAK is `<file> <value>`
      if [ -n "${DOCKER_STUB_RM_PEAK:-}" ]; then printf '%s\n' "${DOCKER_STUB_RM_PEAK#* }" > "${DOCKER_STUB_RM_PEAK%% *}"; fi
      # the signals the removal was started with ignoring (SigIgn of /proc/<pid>/status)
      if [ -n "${DOCKER_STUB_RM_SIGIGN:-}" ]; then grep SigIgn "/proc/$$/status" >> "$DOCKER_STUB_RM_SIGIGN"; fi
      # the first removal marks DOCKER_STUB_RM_SLOW and takes a second
      if [ -n "${DOCKER_STUB_RM_SLOW:-}" ] && ! [ -e "$DOCKER_STUB_RM_SLOW" ]; then : > "$DOCKER_STUB_RM_SLOW"; sleep 1; fi
      if [ -n "${DOCKER_STUB_RM_HANG:-}" ]; then trap '' TERM; sleep 60; fi
      # A tool still at work while its fixture is removed: DOCKER_STUB_TOOL_PID names the file with its pid.
      if [ -n "${DOCKER_STUB_TOOL_PID:-}" ] && [ -s "$DOCKER_STUB_TOOL_PID" ]; then
        state=$(cut -d' ' -f3 "/proc/$(cat "$DOCKER_STUB_TOOL_PID")/stat" 2>/dev/null)
        if [ -n "$state" ] && [ "$state" != Z ]; then echo "tool alive" >> "$DOCKER_STUB_RM_LOG"; fi
      fi
      return 0 ;;
esac
}
if [ -n "${DOCKER_STUB_LOG:-}" ]; then echo "start $1" >> "$DOCKER_STUB_LOG"; fi
stub "$@"
rc=$?
if [ -n "${DOCKER_STUB_LOG:-}" ]; then echo "end $1" >> "$DOCKER_STUB_LOG"; fi
exit "$rc"
"""



# How long a run of the generated script may take before the test gives up on it: a guard against a hang, never what
# a test asserts (the script's own deadlines are seconds; a loaded VM may take many times longer to run it).
# Well under the bound of the whole suite (test_timeout_seconds of .progon/client.toml), so a hang fails its own test.
HANG_GUARD_SECONDS = 120


def kill_session(leader):
    """KILL to every process of the session `leader` leads (not reaped yet), whatever its process group."""
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            if stat.read_text().rsplit(")", 1)[1].split()[3] == str(leader):
                os.kill(int(stat.parent.name), signal.SIGKILL)
        except (OSError, IndexError):
            pass  # it ended meanwhile
    try:
        os.killpg(leader, signal.SIGKILL)  # without /proc, the group
    except ProcessLookupError:
        pass


def guarded_run(argv, timeout=HANG_GUARD_SECONDS, capture_output=False, text=False, check=False, env=None):
    """subprocess.run in a session of its own, killed whole when the guard is reached: subprocess.run kills only the
    child, then waits without a bound for whatever else still holds its output."""
    pipe = subprocess.PIPE if capture_output else None
    process = subprocess.Popen(argv, stdout=pipe, stderr=pipe, text=text, env=env, start_new_session=True)
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_session(process.pid)
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            pass  # a process outside the session holds the output: the test fails all the same
        raise AssertionError("the runner, or a process that holds its output, did not end within %s s"
                             % timeout) from None
    if check and process.returncode:
        raise subprocess.CalledProcessError(process.returncode, argv, out, err)
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def runner_signals():
    """In the runner's process before it starts: INT and QUIT at their defaults, as in a container's process. The
    test's own process may have them ignored (it has under mutmut), and a shell started with a signal ignored cannot
    trap it: the runner would never see a stop by INT, and the test would wait for it until its hang guard."""
    for sig in (signal.SIGINT, signal.SIGQUIT):
        signal.signal(sig, signal.SIG_DFL)
BASELINE = {"baseline": True}  # a full run with --baseline: the one kind of run that uses state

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


class DirectoryStateAdapter(FakeAdapter):
    """A tool whose state is a directory (cargo-mutants' `mutants.out/`): it reads a nested file and adds one."""

    def state_files(self, profile):
        return ["tool.out/"]

    def test_fragment(self, profile, selection, ctx):
        state = ctx.state_dir + "/tool.out"
        return "\n".join([
            'mkdir -p "%s" "%s/log"' % (ctx.report_dir, state),
            'if [ -f "%s/log/1.log" ]; then cat "%s/log/1.log" > "%s/seen.txt"; else printf missing > "%s/seen.txt"; fi'
            % (state, state, ctx.report_dir, ctx.report_dir),
            'printf new > "%s/log/2.log"' % state,
            "printf '0\\n' > \"%s\"" % ctx.exit_file,
        ])


class SleepingAdapter(FakeAdapter):
    """Tests that take long: a tool in a pipeline, as a test command is, writes its pid and sleeps."""

    def __init__(self, pid_file):
        super().__init__(0)
        self.pid_file = pid_file

    def test_fragment(self, profile, selection, ctx):
        tool = "echo $$ > %s; : > %s/began; exec sleep 20" % (shlex.quote(str(self.pid_file)), ctx.report_dir)
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          "{ sh -c %s; printf '0\\n' > \"%s\"; } | cat" % (shlex.quote(tool), ctx.exit_file)])


class StatusWritingAdapter(FakeAdapter):
    """Tests that leave `lines` in the tool's status file as progon_tool writes it, mark `began` and sleep until the
    runner is stopped."""

    def __init__(self, lines, hand_over=False):
        super().__init__(0)
        self.lines = lines
        self.hand_over = hand_over

    def test_fragment(self, profile, selection, ctx):
        # with hand_over, the sleeping process's pid is where progon_tool hands the tool's over
        pid = ' echo "$!" > %s;' % shlex.quote(ctx.exit_file + ".status.pid") if self.hand_over else ""
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          "printf %s > %s" % (shlex.quote(self.lines), shlex.quote(ctx.exit_file + ".status")),
                          "{ sleep 20 &%s : > \"%s/began\"; wait \"$!\"; printf '0\\n' > \"%s\"; } | cat"
                          % (pid, ctx.report_dir, ctx.exit_file)])


class CgroupAdapter(FakeAdapter):
    """Tests that move the readings of a fake cgroup: each of `peaks` is written to its memory.peak once the journal
    holds a `periodic` line with the one before (so the monitor saw every change), then `quiet` seconds pass without
    a change. With `marker`, the tests then mark it and sleep in a pipeline (their pid in `pid_file`) until stopped."""

    def __init__(self, cgroup, peaks, quiet=0, marker=None, pid_file=None):
        super().__init__(0)
        self.cgroup, self.peaks, self.quiet, self.marker, self.pid_file = cgroup, peaks, quiet, marker, pid_file

    def test_fragment(self, profile, selection, ctx):
        lines = ['mkdir -p "%s"' % ctx.report_dir]
        for peak in self.peaks:
            lines += [
                "printf '%s\\n' > %s" % (peak, shlex.quote(str(self.cgroup / "memory.peak"))),
                "n=0; until awk -F'\\t' -v p=%s '$1 == \"periodic\" && $3 == p { f = 1 } END { exit !f }'"
                ' "$P/memory.tsv"; do n=$((n + 1)); [ "$n" -lt 6000 ] || exit 7; sleep 0.1; done' % peak,
            ]
            if self.quiet:
                lines.append("sleep %d" % self.quiet)
        if self.marker is None:
            lines.append("printf '0\\n' > \"%s\"" % ctx.exit_file)
        else:
            tool = "echo $$ > %s; : > %s; exec sleep 300" % (shlex.quote(str(self.pid_file)),
                                                           shlex.quote(str(self.marker)))
            lines.append("{ sh -c %s; printf '0\\n' > \"%s\"; } | cat" % (shlex.quote(tool), ctx.exit_file))
        return "\n".join(lines)


class StatusAdapter(FakeAdapter):
    """A mutation tool run as the mutation adapters run theirs (tool_pipeline): `sh -c BODY`."""

    def __init__(self, body):
        super().__init__(0)
        self.body = body

    def test_fragment(self, profile, selection, ctx):
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          tool_pipeline(["sh", "-c", self.body], ctx, ctx.report_dir + "/stream.log")])


class EnvAdapter(FakeAdapter):
    """Records the runner's progress directory and a variable a prepare step exported."""

    def test_fragment(self, profile, selection, ctx):
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          'printf "%%s|%%s|%%s" "$P" "${KEEP-unset}" "${BUILDX_BUILDER-unset}" > "%s/env.txt"'
                          % ctx.report_dir,
                          "printf '0\\n' > \"%s\"" % ctx.exit_file])


class ScriptCase(unittest.TestCase):
    """The temporary layout a generated script runs in; no test of its own."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.paths = Paths(repo=str(self.root / "repo"), results=str(self.root / "results"),
                           scratch=str(self.root / "scratch"))
        (self.root / "repo" / "sub").mkdir(parents=True)

    def run_script(self, profile, adapter, selection=None, env=None):
        text = generate(profile, adapter, selection or {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        path = self.root / "run.sh"
        path.write_text(text)
        result = guarded_run(["sh", str(path)], capture_output=True, text=True, timeout=HANG_GUARD_SECONDS, env=env)
        self.stderr = result.stderr
        stages = [line.split("\t")[:3] for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return result.returncode, stages


class Ipv6Adapter(FakeAdapter):
    """Asks for words appended on a network with IPv6; records what a prepare step and the test stage see."""

    def ipv6_options(self, profile, ctx):
        return {"TOOL_OPTS": "-Dprefer=v6", "OTHER_OPTS": "-x 'y'"}

    def test_fragment(self, profile, selection, ctx):
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          'printf "%%s|%%s" "${TOOL_OPTS-unset}" "${OTHER_OPTS-unset}" > "%s/opts.txt"' % ctx.report_dir,
                          "printf '0\\n' > \"%s\"" % ctx.exit_file])


class Ipv6OptionsTest(ScriptCase):
    def seen(self, network_ipv6, profile_env=None):
        profile = Profile()
        profile.env = dict(profile.env, **(profile_env or {}))
        profile.prepare = ['printf "%s" "${TOOL_OPTS-unset}" > opts.txt']
        env = {k: v for k, v in os.environ.items() if k not in ("TOOL_OPTS", "OTHER_OPTS", "PROGON_NETWORK_IPV6")}
        if network_ipv6 is not None:
            env["PROGON_NETWORK_IPV6"] = network_ipv6
        code, _ = self.run_script(profile, Ipv6Adapter(0), env=env)
        self.assertEqual(code, 0, self.stderr)
        prepared = (self.root / "repo" / "sub" / "opts.txt").read_text()
        tested = (self.root / "results" / "fake" / "opts.txt").read_text()
        self.assertEqual(prepared, tested.split("|")[0])  # every stage, preparation too
        return tested

    def test_on_a_network_with_ipv6_the_words_are_set(self):
        self.assertEqual(self.seen("1"), "-Dprefer=v6|-x 'y'")

    def test_appended_to_the_profile_s_value_never_in_its_place(self):
        self.assertEqual(self.seen("1", {"TOOL_OPTS": "-Xmx1g -Da=b"}), "-Xmx1g -Da=b -Dprefer=v6|-x 'y'")

    def test_without_it_nothing_is_set_and_the_profile_s_value_stays(self):
        self.assertEqual(self.seen(None), "unset|unset")
        self.assertEqual(self.seen("0", {"TOOL_OPTS": "-Xmx1g"}), "-Xmx1g|unset")

    def test_a_value_a_prepare_step_gives_through_progon_env_keeps_the_words(self):
        for network, expected in (("1", "-Xmx2g -Dprefer=v6|-x 'y'"), (None, "-Xmx2g|unset")):
            with self.subTest(network=network):
                profile = Profile()
                profile.env = dict(profile.env, TOOL_OPTS="-Xmx1g")
                profile.prepare = ['printf "TOOL_OPTS=-Xmx2g\\n" >> "$PROGON_ENV"']
                env = {k: v for k, v in os.environ.items()
                       if k not in ("TOOL_OPTS", "OTHER_OPTS", "PROGON_NETWORK_IPV6")}
                if network is not None:
                    env["PROGON_NETWORK_IPV6"] = network
                code, _ = self.run_script(profile, Ipv6Adapter(0), env=env)
                self.assertEqual(code, 0, self.stderr)
                self.assertEqual((self.root / "results" / "fake" / "opts.txt").read_text(), expected)

    def test_an_adapter_without_options_adds_no_line(self):
        text = generate(Profile(), FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        self.assertNotIn("PROGON_NETWORK_IPV6", text)


class NarrowingAdapter(FakeAdapter):
    """Copies the file $PROGON_NARROWING names into its report directory (the main run's and the baseline's)."""

    def test_fragment(self, profile, selection, ctx):
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          'cp "$PROGON_NARROWING" "%s/narrowing.txt" || exit 1' % ctx.report_dir,
                          "printf '0\\n' > \"%s\"" % ctx.exit_file])


class NarrowingTest(ScriptCase):
    """PROGON_NARROWING (profiles.md, `prepare`): the absolute path of a file with the run's narrowing arguments as
    the adapter took them, one per line, empty without narrowing; the same file in preparation, test and baseline."""

    def run_narrowed(self, narrowing):
        (self.root / "repo" / "sub" / "dummy.txt").write_text("x\n")
        patch = self.root / "baseline.patch"
        patch.write_text("diff --git a/sub/dummy.txt b/sub/dummy.txt\nnew file mode 100644\n--- /dev/null\n"
                         "+++ b/sub/dummy.txt\n@@ -0,0 +1 @@\n+x\n")
        profile = Profile()
        profile.prepare = ['printf "%s" "$PROGON_NARROWING" > path.txt', 'cp "$PROGON_NARROWING" prepared.txt']
        text = generate(profile, NarrowingAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake",
                        baseline_patch=str(patch), paths=self.paths, narrowing=narrowing)
        (self.root / "run.sh").write_text(text, encoding="utf-8")
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, timeout=HANG_GUARD_SECONDS)
        self.assertEqual(result.returncode, 0, result.stderr)
        sub = self.root / "repo" / "sub"
        self.assertTrue(os.path.isabs((sub / "path.txt").read_text()))
        return {stage: path.read_bytes() for stage, path in (
            ("preparation", sub / "prepared.txt"), ("test", self.root / "results" / "fake" / "narrowing.txt"),
            ("baseline", self.root / "results" / "fake-baseline" / "narrowing.txt"))}

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "the baseline reverts its patch with git or patch")
    def test_each_argument_on_its_own_line_in_every_stage(self):
        seen = self.run_narrowed(["-run", "Test Billing$", "it's \"quoted\"", "$HOME", "./internal/платёж/..."])
        expected = "-run\nTest Billing$\nit's \"quoted\"\n$HOME\n./internal/платёж/...\n".encode("utf-8")
        self.assertEqual(seen, {"preparation": expected, "test": expected, "baseline": expected})

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "the baseline reverts its patch with git or patch")
    def test_without_narrowing_the_file_is_empty(self):
        self.assertEqual(self.run_narrowed([]), {"preparation": b"", "test": b"", "baseline": b""})


class BoundedTest(unittest.TestCase):
    @unittest.skipUnless(os.path.isdir("/proc/self"), "the watchdog's end is read from /proc")
    def test_a_command_that_ends_at_once_retires_its_watchdog_every_time(self):
        # The runner catches TERM, so a watchdog starts with that trap and clears it: a TERM sent then is lost. A
        # command that ends at once is cancelled at that moment; every cancel must still end the watchdog (a lost one
        # would hold the caller to the 120 s deadline) and none may write the stopped marker afterwards.
        with tempfile.TemporaryDirectory() as directory:
            script = "\n".join(["set -u", "W=%s" % shlex.quote(directory), "trap : TERM"] + PROGON_BOUNDED + [
                "i=0",
                "while [ \"$i\" -lt 100 ]; do",
                '  progon_bounded "$(( $(date +%s) + 120 ))" true || exit 3',
                '  if [ -f "$W/bounded-stopped" ]; then exit 4; fi',
                "  i=$((i + 1))",
                "done", ""])
            try:
                result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60)
            except subprocess.TimeoutExpired:
                self.fail("a cancelled watchdog was waited for until its deadline")
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertFalse(os.path.exists(os.path.join(directory, "bounded-stopped")))


class ImageProfile(Profile):
    image_build = "ci"


# What an image built from a project's folder must have in its PATH, as the requirements of such an image name them:
# the runner's utilities, git for --since, git or patch for a baseline.
RUNNER_UTILITIES = ("mkdir", "date", "cut", "mv", "rm", "cat", "tail", "wc", "sleep", "kill")


class ImageToolsTest(ScriptCase):
    """The runner of a kind with image_build first looks for the utilities it runs in the image's PATH; what lacks is
    named in the results and the run is refused at its start with the hint on such an image."""

    def setUp(self):
        super().setUp()
        (self.root / "results").mkdir()
        self.sh = shutil.which("sh")
        if self.sh is None:
            self.skipTest("sh is not installed in this environment")

    def bin_with(self, tools):
        """A directory for PATH with links to these tools of this machine, and nothing else."""
        directory = Path(tempfile.mkdtemp(dir=self.root))
        for tool in tools:
            found = shutil.which(tool)
            if found is None:
                self.skipTest("%s is not installed in this environment" % tool)
            os.symlink(found, directory / tool)
        return directory

    def builtin(self, tool):
        """Whether this sh has `tool` of its own: then no PATH lacks it."""
        empty = Path(tempfile.mkdtemp(dir=self.root))
        found = subprocess.run([self.sh, "-c", "command -v %s" % tool], capture_output=True, text=True,
                               env={"PATH": str(empty)})
        return found.returncode == 0 and "/" not in found.stdout

    def run_with(self, path, profile=None, selection=None, baseline_patch=None, adapter=None):
        text = generate(profile or ImageProfile(), adapter or FakeAdapter(), selection or {},
                        "demo-unit-20260101-000000-abcd", "fake", baseline_patch=baseline_patch, paths=self.paths)
        (self.root / "run.sh").write_text(text)
        return guarded_run([self.sh, str(self.root / "run.sh")], capture_output=True, text=True,
                           timeout=HANG_GUARD_SECONDS, env={"PATH": str(path), "HOME": str(self.root)})

    def missing(self):
        return script.missing_tools(self.root / "results")

    def test_each_runner_utility_the_image_lacks_is_named_and_nothing_else_runs(self):
        for tool in RUNNER_UTILITIES:
            with self.subTest(tool=tool):
                if self.builtin(tool):
                    self.skipTest("this sh has %s of its own" % tool)
                marker = self.root / "results" / script.MISSING_TOOLS
                if marker.exists():
                    marker.unlink()
                result = self.run_with(self.bin_with([t for t in RUNNER_UTILITIES if t != tool]))
                self.assertEqual(result.returncode, STAGE_FAILED_EXIT)
                self.assertEqual(self.missing(), [("runner", (tool,))])
                self.assertFalse((self.root / "results" / "progon").exists())  # stopped before its first stage
                reason = script.missing_tools_reason(self.missing())
                self.assertTrue(reason.startswith(errors.IMAGE_TOOLS_MISSING + ":"))
                self.assertIn(tool, reason)
                self.assertIn(errors.IMAGE_TOOLS_HINT, reason)

    def test_an_image_with_just_the_checked_utilities_runs_the_whole_runner(self):
        result = self.run_with(self.bin_with(RUNNER_UTILITIES))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("not found", result.stderr)
        stages = [line.split("\t")[:3] for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        self.assertIn(["test", "done", "0"], stages)
        self.assertEqual(self.missing(), [])

    def test_a_kind_without_image_build_gets_no_check(self):
        result = self.run_with(self.bin_with([t for t in RUNNER_UTILITIES if t != "wc"]), profile=Profile())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "results" / script.MISSING_TOOLS).exists())

    def test_since_without_git_is_refused_naming_git_and_since(self):
        tools = list(RUNNER_UTILITIES) + ["chmod", "env"]
        result = self.run_with(self.bin_with(tools), selection={"since": {"needs_patch": True}})
        self.assertEqual(result.returncode, STAGE_FAILED_EXIT)
        self.assertEqual(self.missing(), [("since", ("git",))])
        reason = script.missing_tools_reason(self.missing())
        self.assertTrue(reason.startswith(errors.IMAGE_TOOLS_MISSING + ":"))
        self.assertIn("git for --since", reason)

    def test_a_baseline_without_git_and_patch_is_refused_naming_both(self):
        result = self.run_with(self.bin_with(RUNNER_UTILITIES), baseline_patch=str(self.root / "base.patch"))
        self.assertEqual(result.returncode, STAGE_FAILED_EXIT)
        self.assertEqual(self.missing(), [("baseline", ("git", "patch"))])
        self.assertIn("git or patch for the baseline", script.missing_tools_reason(self.missing()))

    def test_the_checked_tools_follow_what_the_run_uses(self):
        # profiles.md, "The image and its Dockerfile": git, chmod and env for --since; awk, sort and head for a selection
        # of lines; cp for a tool's state; awk and chmod for netrc; git or patch for a baseline
        runner = [("runner", (tool,)) for tool in RUNNER_UTILITIES]
        since = [("since", ("git",)), ("since", ("chmod",)), ("since", ("env",))]
        lines = [("since", ("awk",)), ("since", ("sort",)), ("since", ("head",))]
        netrc_profile = ImageProfile()
        netrc_profile.netrc = True
        for name, profile, selection, state_files, baseline_patch, extra in (
                ("plain", ImageProfile(), {}, [], None, []),
                ("--since", ImageProfile(), {"since": {"needs_patch": True}}, [], None, since),
                ("a selection of lines", ImageProfile(), {"lines": {"a.go": [[1, 2]]}}, [], None, since + lines),
                ("state", ImageProfile(), {}, ["x"], None, [("state", ("cp",))]),
                ("netrc", netrc_profile, {}, [], None, [("netrc", ("awk",)), ("netrc", ("chmod",))]),
                ("baseline", ImageProfile(), {}, [], "base.patch", [("baseline", ("git", "patch"))])):
            with self.subTest(name):
                self.assertEqual(script.required_tools(profile, selection, state_files, baseline_patch),
                                 runner + extra)

    def test_a_run_with_state_or_netrc_lacking_their_tools_is_refused_naming_them(self):
        netrc_profile = ImageProfile()
        netrc_profile.netrc = True
        for name, profile, adapter, selection, missing in (
                ("state", ImageProfile(), StatefulAdapter(), BASELINE, [("state", ("cp",))]),
                ("netrc", netrc_profile, FakeAdapter(), {}, [("netrc", ("awk",)), ("netrc", ("chmod",))])):
            with self.subTest(name):
                for _, tools in missing:
                    if self.builtin(tools[0]):
                        self.skipTest("this sh has %s of its own" % tools[0])
                marker = self.root / "results" / script.MISSING_TOOLS
                if marker.exists():
                    marker.unlink()
                result = self.run_with(self.bin_with(RUNNER_UTILITIES), profile=profile, selection=selection,
                                       adapter=adapter)
                self.assertEqual(result.returncode, STAGE_FAILED_EXIT)
                self.assertEqual(self.missing(), missing)

    def test_several_lacks_are_named_in_one_list(self):
        self.assertEqual(script.missing_tools_reason([("runner", ("mkdir",)), ("since", ("git",))]),
                         "%s: the image lacks mkdir, git for --since; %s"
                         % (errors.IMAGE_TOOLS_MISSING, errors.IMAGE_TOOLS_HINT))

    def test_a_baseline_with_patch_and_without_git_uses_the_reverted_source(self):
        (self.root / "repo" / "sub" / "dummy.txt").write_text("after\n")
        patch = self.root / "base.patch"
        patch.write_text("--- a/sub/dummy.txt\n+++ b/sub/dummy.txt\n@@ -1 +1 @@\n-before\n+after\n")

        class ReadingSource(FakeAdapter):
            def test_fragment(self, profile, selection, ctx):
                return "\n".join([super().test_fragment(profile, selection, ctx),
                                  'cat "%s/sub/dummy.txt" > "%s/source.txt"' % (ctx.repo_dir, ctx.report_dir)])

        result = self.run_with(self.bin_with([*RUNNER_UTILITIES, "patch"]), baseline_patch=str(patch),
                               adapter=ReadingSource())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.missing(), [])
        results = self.root / "results"
        stages = [line.split("\t")[:3] for line in (results / "progon/stages.tsv").read_text().splitlines()]
        self.assertIn(["baseline", "done", "0"], stages)
        self.assertEqual((results / "fake/source.txt").read_bytes(), b"after\n")
        self.assertEqual((results / "fake-baseline/source.txt").read_bytes(), b"before\n")

    def test_the_servers_image_unusable_gets_the_same_hint(self):
        refusal = ServerError("vm1", "start", "image_unusable", "the image has no sh",
                              {"missing": ["sh"], "hint": "add sh"}, exit_code=4)
        error = orchestrate._server_error("image", refusal)
        self.assertEqual(error["stage"], "image")
        self.assertIn("image_unusable", error["reason"])
        self.assertIn(errors.IMAGE_TOOLS_HINT, error["reason"])


class PathAdapter(FakeAdapter):
    """Records the test stage's PATH, the docker it finds there and what `path-probe` found there prints."""

    def test_fragment(self, profile, selection, ctx):
        return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                          'printf "%%s\\n" "$PATH" > "%s/path.txt"' % ctx.report_dir,
                          'command -v docker > "%s/docker.txt"' % ctx.report_dir,
                          'path-probe > "%s/probe.txt" 2>/dev/null || printf "not found\\n" > "%s/probe.txt"'
                          % (ctx.report_dir, ctx.report_dir),
                          "printf '0\\n' > \"%s\"" % ctx.exit_file])


class BrokerPathTest(ScriptCase):
    """A kind with image_build and the broker has the broker's tools directory first in PATH once $PROGON_ENV is loaded,
    whether PATH came from the image, the profile's env or $PROGON_ENV, and the rest of PATH as it was given after it;
    a kind without image_build keeps the PATH it is given. The server starts the runner with the tools directory in
    front of the image's PATH; here a directory of the test stands for /work/.progon-tools."""

    def setUp(self):
        super().setUp()
        if shutil.which("sh") is None:
            self.skipTest("sh is not installed in this environment")
        self.base = os.environ["PATH"]
        self.tools = self.bin_dir("tools")  # the broker's
        self.declared = self.bin_dir("declared", probe=True)  # a directory a prepare step adds through $PROGON_ENV
        self.profile_dir = self.bin_dir("profile")  # a directory the profile's PATH names
        self.paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=self.paths.scratch,
                           tools=str(self.tools))

    def bin_dir(self, name, probe=False):
        """A directory with a docker of its own (the stand-in of the broker's CLI) and, with `probe`, `path-probe`."""
        directory = self.root / name
        directory.mkdir()
        (directory / "docker").write_text(DOCKER_STUB)
        (directory / "docker").chmod(0o755)
        if probe:
            (directory / "path-probe").write_text("#!/bin/sh\nprintf 'from declared\\n'\n")
            (directory / "path-probe").chmod(0o755)
        return directory

    def run_kind(self, profile, profile_path=None, env_path=None, fixture=False):
        """(PATH, docker, path-probe's output) the test stage of a broker kind sees; with `fixture`, one stub fixture
        (a run with fixtures and no prepare has no preparation stage)."""
        profile.broker = True
        if profile_path is not None:
            profile.env = dict(profile.env, PATH=profile_path)
        if env_path is not None:
            profile.prepare = [
                'command -v docker > %s' % shlex.quote(str(self.root / "prepare-docker.txt")),
                "printf 'PATH=%%s\\n' %s >> \"$PROGON_ENV\"" % shlex.quote(env_path)]
        if fixture:
            profile.fixture = [Fixture({"name": "tg", "image": "stub:1", "cpu": 1, "memory_mib": 64, "env": {},
                                        "command": [], "ready": [], "ready_timeout_seconds": 5, "init": [],
                                        "pull": False, "tmpfs": []})]
        text = generate(profile, PathAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (self.tools, self.base), HOSTNAME="runner",
                   DOCKER_STUB_NETWORKS="bridge net", DOCKER_STUB_MODE="ready",
                   DOCKER_STUB_LOG=str(self.root / "broker-calls.log"))
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = lambda name: (self.root / "results" / "fake" / name).read_text().rstrip("\n")
        return seen("path.txt"), seen("docker.txt"), seen("probe.txt")

    def test_an_image_build_kind_has_the_broker_s_tools_first_wherever_path_comes_from(self):
        tools, declared, profile_dir = str(self.tools), str(self.declared), str(self.profile_dir)
        for source, profile_path, env_path, path, probe in (
                ("image", None, None, [tools, self.base], "not found"),
                ("profile", profile_dir + ":" + self.base, None, [tools, profile_dir, self.base], "not found"),
                ("$PROGON_ENV", None, declared + ":" + self.base, [tools, declared, self.base], "from declared"),
                ("$PROGON_ENV over the profile", profile_dir + ":" + self.base, declared + ":" + self.base,
                 [tools, declared, self.base], "from declared")):
            with self.subTest(source=source):
                self.assertEqual(self.run_kind(ImageProfile(), profile_path, env_path),
                                 (":".join(path), tools + "/docker", probe))

    def test_with_a_fixture_and_no_prepare_the_broker_s_tools_come_before_the_profile_s_path(self):
        tools, profile_dir = str(self.tools), str(self.profile_dir)
        self.assertEqual(self.run_kind(ImageProfile(), profile_dir + ":" + self.base, fixture=True),
                         (":".join([tools, profile_dir, self.base]), tools + "/docker", "not found"))

    def test_fixture_start_and_preparation_both_use_the_broker_docker(self):
        (self.profile_dir / "docker").write_text("#!/bin/sh\nexit 77\n")
        tools, profile_dir, declared = str(self.tools), str(self.profile_dir), str(self.declared)
        path, docker, _ = self.run_kind(ImageProfile(), profile_dir + ":" + self.base, declared + ":" + self.base,
                                       fixture=True)
        self.assertIn("start run", (self.root / "broker-calls.log").read_text().splitlines())
        self.assertEqual((self.root / "prepare-docker.txt").read_text().strip(), tools + "/docker")
        self.assertEqual((path, docker), (":".join([tools, declared, self.base]), tools + "/docker"))

    def test_a_kind_without_image_build_keeps_the_path_it_is_given(self):
        declared, profile_dir = str(self.declared), str(self.profile_dir)
        for source, profile_path, env_path, path, docker, probe in (
                ("profile", profile_dir + ":" + self.base, None, profile_dir + ":" + self.base,
                 profile_dir + "/docker", "not found"),
                ("$PROGON_ENV", None, declared + ":" + self.base, declared + ":" + self.base,
                 declared + "/docker", "from declared")):
            with self.subTest(source=source):
                self.assertEqual(self.run_kind(Profile(), profile_path, env_path), (path, docker, probe))


class ProgressPassthroughTest(unittest.TestCase):
    def test_tool_output_passes_through_without_awk(self):
        sh, cat, head = (shutil.which(name) for name in ("sh", "cat", "head"))
        if not (sh and cat and head):
            self.skipTest("the runner needs sh, cat and head for this scenario")
        with tempfile.TemporaryDirectory() as directory:
            bin_dir = Path(directory) / "bin"
            bin_dir.mkdir()
            (bin_dir / "cat").symlink_to(cat)
            (bin_dir / "head").symlink_to(head)
            runner = "\n".join(["set -u", "P=$1", "W=$1", *script._progress_function(GomutantsAdapter()),
                                "progon_progress"])
            tool_output = b"Discovering mutants... 1 found\n\n  final tool output\twith no newline"

            result = subprocess.run([sh, "-c", runner, "progress", directory], input=tool_output,
                                    capture_output=True, env={"PATH": str(bin_dir)}, timeout=HANG_GUARD_SECONDS)

            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual(result.stdout, tool_output)


class ScriptTest(ScriptCase):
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

    def runtime_dir_seen(self, profile_env=None, outer=None, block=False):
        """What a prepare step and the test stage see of XDG_RUNTIME_DIR (`unset` without it), and the directory's mode
        (None when there is none), for a run whose environment has none unless `outer` gives one, with `profile_env` in
        the profile's env."""
        import os
        import stat

        class RuntimeAdapter(FakeAdapter):
            def test_fragment(self, profile, selection, ctx):
                return "\n".join(['mkdir -p "%s"' % ctx.report_dir,
                                  'printf "%%s" "${XDG_RUNTIME_DIR-unset}" > "%s/xdg.txt"' % ctx.report_dir,
                                  "printf '0\\n' > \"%s\"" % ctx.exit_file])
        profile = Profile()
        profile.env = dict(profile.env, **(profile_env or {}))
        profile.prepare = ['printf "%s" "${XDG_RUNTIME_DIR-unset}" > xdg.txt']
        env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
        env.update(outer or {})
        if block:
            Path(self.paths.scratch).mkdir(parents=True)
            (Path(self.paths.scratch) / "runtime").write_text("a file in its place")
        code, _ = self.run_script(profile, RuntimeAdapter(0), env=env)
        self.assertEqual(code, 0)
        prepared = (self.root / "repo" / "sub" / "xdg.txt").read_text()
        tested = (self.root / "results" / "fake" / "xdg.txt").read_text()
        self.assertEqual(prepared, tested)  # one directory for every stage
        mode = None
        if prepared not in ("unset", "") and Path(prepared).is_dir():
            mode = stat.S_IMODE(Path(prepared).stat().st_mode)
        return prepared, mode

    def fresh(self):
        shutil.rmtree(self.root / "repo" / "sub")
        (self.root / "repo" / "sub").mkdir()
        shutil.rmtree(self.paths.scratch, ignore_errors=True)
        shutil.rmtree(self.root / "results" / "fake", ignore_errors=True)

    def test_a_run_has_a_runtime_directory_of_its_own_unless_one_is_named(self):
        # the runner's uid has no passwd entry in most images: a tool that finds its runtime directory through it
        # (the .NET 8 SDK's named mutexes) gets this one, in every stage
        self.assertEqual(self.runtime_dir_seen(), ("%s/runtime" % self.paths.scratch, 0o700))
        cases = [({"profile_env": {"XDG_RUNTIME_DIR": "/profile/xdg"}}, "/profile/xdg"),
                 ({"outer": {"XDG_RUNTIME_DIR": "/image/xdg"}}, "/image/xdg"),  # the image's
                 # both: the profile's
                 ({"profile_env": {"XDG_RUNTIME_DIR": "/profile/xdg"}, "outer": {"XDG_RUNTIME_DIR": "/image/xdg"}},
                  "/profile/xdg"),
                 ({"profile_env": {"XDG_RUNTIME_DIR": ""}}, ""),  # empty: kept so, the runner sets none
                 # a session bus the environment names: systemd's user scope would read the variable first
                 ({"outer": {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/bus"}}, "unset")]
        for given, expected in cases:
            with self.subTest(given=given):
                self.fresh()
                self.assertEqual(self.runtime_dir_seen(**given)[0], expected)
                self.assertFalse((Path(self.paths.scratch) / "runtime").exists())

    def test_a_runtime_directory_that_cannot_be_made_is_none(self):
        self.assertEqual(self.runtime_dir_seen(block=True), ("unset", None))

    def run_with_fixture(self, mode, ready_timeout, prepare=(), networks=None, extra_env=None, ready=("pg_isready",)):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        profile = Profile()
        profile.fixture = [Fixture({"name": "pg", "image": "postgres:17-alpine", "cpu": 1, "memory_mib": 512, "env": {},
                                    "command": [], "ready": list(ready), "ready_timeout_seconds": ready_timeout,
                                    "init": [], "pull": False, "tmpfs": []})]
        profile.prepare = list(prepare)
        text = generate(profile, FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), DOCKER_STUB_MODE=mode, HOSTNAME="runner",
                   DOCKER_STUB_RM_LOG=str(self.root / "rm.log"), DOCKER_STUB_RUN_LOG=str(self.root / "run.log"),
                   DOCKER_STUB_TRIED=str(self.root / "tried"), DOCKER_STUB_LOG=str(self.root / "calls.log"))
        if networks is not None:
            env["DOCKER_STUB_NETWORKS"] = networks
        env.update(extra_env or {})
        started = time.monotonic()
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS, env=env)
        stages = [l.split("\t")[:3] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        log = (self.root / "results/progon/fixture.log").read_text().splitlines()
        return result.returncode, stages, log, time.monotonic() - started

    def calls(self, command):
        """(started, ended of themselves) calls of `docker <command>` the stub recorded."""
        lines = (self.root / "calls.log").read_text().splitlines() if (self.root / "calls.log").exists() else []
        return lines.count("start " + command), lines.count("end " + command)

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
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS, env=env)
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
        self.assertEqual(self.calls("exec"), (1, 1))  # at once: one attempt, not a wait for the 60 s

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
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS, env=env)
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
        guarded_run(["sh", str(self.root / "run.sh")], env=dict(os.environ, HOME=str(home)),
                    timeout=HANG_GUARD_SECONDS, check=True)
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
        guarded_run(["sh", str(self.root / "run.sh")], env=dict(base, HOME=str(home)),
                    timeout=HANG_GUARD_SECONDS, check=True)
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
        # one attempt: the time bounds it; counting attempts would make three (an attempt only takes longer on a loaded
        # machine, so this holds whatever its speed)
        self.assertEqual(self.calls("exec")[0], 1)

    def test_readiness_wait_reports_its_progress_and_the_last_attempt_line(self):
        # The first 3 s attempt ends within the 5 s: its last line is what the wait reports.
        self.run_with_fixture("slow", ready_timeout=5)
        activity = (self.root / "results/progon/activity.txt").read_text().strip()
        self.assertRegex(activity, r"^fixture pg: waiting for ready, \d+/5 s, last: "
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

    def test_a_failed_gomutants_baseline_is_not_reported_as_coverage(self):
        sample = (Path(__file__).parent / "fixtures/mutation/gomutants-baseline-shown/stream.log").read_text()
        # Stop just after a package result, when a live read can mistake it for coverage.
        console = sample.rsplit("\nFAIL\n", 1)[0] + "\n"
        seen = self.root / "seen.txt"

        class BaselineFailure(FakeAdapter):
            console_file = "stream.log"
            progress_awk = GomutantsAdapter.progress_awk

            def test_fragment(self, profile, selection, ctx):
                return "\n".join([
                    'mkdir -p "%s"' % ctx.report_dir,
                    'printf %%s %s | progon_progress > "%s/stream.log"' % (shlex.quote(console), ctx.report_dir),
                    'for attempt in 1 2 3 4 5; do [ -s "$P/activity.txt" ] && break; sleep 1; done',
                    'cp "$P/activity.txt" %s' % shlex.quote(str(seen)),
                    'printf "1\\n" > "%s"' % ctx.exit_file,
                ])

        with mock.patch("progon.script.ACTIVITY_SECONDS", 1):
            code, stages = self.run_script(Profile(), BaselineFailure())
        self.assertEqual((code, stages[-1]), (1, ["test", "done", "1"]))
        activity = seen.read_text().strip()
        self.assertTrue(activity.startswith("test: "))
        self.assertIsNone(GomutantsAdapter().quiet_phase(activity))
        self.assertEqual((self.root / "results/fake/stream.log").read_text(), console)

    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "the baseline reverts its patch with git or patch")
    def test_the_baseline_stage_reports_its_console_as_the_test_stage_does(self):
        # without a watcher a baseline that only writes its console would look quiet (live.Quiet, progon-122)
        (self.root / "repo" / "sub" / "dummy.txt").write_text("x\n")
        (self.root / "repo" / "sub" / "kept.txt").write_text("x\n")  # sub/ outlives the patch's revert
        patch = self.root / "baseline.patch"
        patch.write_text("diff --git a/sub/dummy.txt b/sub/dummy.txt\nnew file mode 100644\n--- /dev/null\n"
                         "+++ b/sub/dummy.txt\n@@ -0,0 +1 @@\n+x\n")

        class Writing(FakeAdapter):
            console_file = "console.log"

            def test_fragment(self, profile, selection, ctx):
                return "\n".join([
                    'mkdir -p "%s"' % ctx.report_dir,
                    "echo 'Running %s' > \"%s/console.log\"" % (os.path.basename(ctx.report_dir), ctx.report_dir),
                    "sleep 2.5",
                    "cp \"$P/activity.txt\" \"%s/seen.txt\"" % ctx.report_dir,
                    "cp \"$P/activity.size\" \"%s/size.txt\"" % ctx.report_dir,
                    "printf '0\\n' > \"%s\"" % ctx.exit_file,
                ])

        with mock.patch("progon.script.ACTIVITY_SECONDS", 1):
            text = generate(Profile(), Writing(), {}, "demo-unit-20260101-000000-abcd", "fake",
                            baseline_patch=str(patch), paths=self.paths)
        (self.root / "run.sh").write_text(text, encoding="utf-8")
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, timeout=HANG_GUARD_SECONDS)
        self.assertEqual(result.returncode, 0, result.stderr)
        baseline = self.root / "results" / "fake-baseline"
        self.assertEqual((baseline / "seen.txt").read_text(), "baseline: Running fake-baseline\n")
        self.assertEqual((baseline / "size.txt").read_text().strip(), str(len("Running fake-baseline\n")))

    def test_the_watcher_writes_the_size_of_the_log_a_line_that_never_ends_grows(self):
        # the client takes a change of activity.size as progress where the activity line stays the same (progon-122)
        seen = self.root / "seen.txt"

        class Growing(FakeAdapter):
            console_file = "console.log"

            def test_fragment(self, profile, selection, ctx):
                return "\n".join([
                    'mkdir -p "%s"' % ctx.report_dir,
                    "printf 'tick' > \"%s/console.log\"" % ctx.report_dir,
                    "sleep 2.5",
                    "cp \"$P/activity.size\" %s.1" % seen,
                    "printf ' tick' >> \"%s/console.log\"" % ctx.report_dir,
                    "sleep 2.5",
                    "cp \"$P/activity.size\" %s.2" % seen,
                    "printf '0\\n' > \"%s\"" % ctx.exit_file,
                ])

        with mock.patch("progon.script.ACTIVITY_SECONDS", 1):
            code, stages = self.run_script(Profile(), Growing())
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual([Path("%s.%d" % (seen, n)).read_text().strip() for n in (1, 2)], ["4", "9"])

    def test_no_activity_watcher_holds_the_runner_s_output_once_it_has_ended(self):
        # A watcher's `sleep` outlives the watcher it is stopped with: on the runner's output it held that open for
        # up to ACTIVITY_SECONDS after the runner ended, and whoever reads it to its end waited so long. Each watcher
        # alone: a step's (preparation) and the test stage's console. A `sleep` on PATH marks the watcher's own one
        # (its period, WATCH_SECONDS) once it runs and then blocks until the group is killed; the step or the tests
        # end only after that mark, so the watcher is stopped with its `sleep` already running.
        watch_seconds = 4711
        real_sleep = shutil.which("sleep")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "sleep").write_text("#!/bin/sh\n"
                                       'if [ "$1" = %d ]; then : > "$PROGON_TEST_MARK"; exec %s 600; fi\n'
                                       'exec %s "$@"\n' % (watch_seconds, real_sleep, real_sleep))
        (bin_dir / "sleep").chmod(0o755)
        wait_mark = 'i=0; until [ -e "$PROGON_TEST_MARK" ] || [ "$i" -ge 300 ]; do sleep 0.1; i=$((i + 1)); done'

        class Console(FakeAdapter):
            console_file = "console.log"

            def test_fragment(self, profile, selection, ctx):
                return "\n".join(['mkdir -p "%s"' % ctx.report_dir, ": > \"%s/console.log\"" % ctx.report_dir,
                                  wait_mark, "printf '0\\n' > \"%s\"" % ctx.exit_file])

        step = Profile()
        step.prepare = [wait_mark]
        for watcher, profile, adapter in (("a step's", step, FakeAdapter(0)), ("the console's", Profile(), Console(0))):
            with self.subTest(watcher=watcher):
                mark = self.root / ("sleeps-" + adapter.__class__.__name__)
                path = self.root / "run.sh"
                with mock.patch("progon.script.ACTIVITY_SECONDS", watch_seconds):
                    path.write_text(generate(profile, adapter, {}, "demo-unit-20260101-000000-abcd", "fake",
                                             paths=self.paths))
                env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), PROGON_TEST_MARK=str(mark))
                process = subprocess.Popen(["sh", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True, env=env, preexec_fn=runner_signals)
                self.addCleanup(self.kill_group, process)
                try:
                    # every writer is gone with the runner: the end of both streams is there as soon as it ends
                    process.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    self.fail("a process of the runner still holds its output")
                self.assertEqual(process.returncode, 0)
                self.assertTrue(mark.exists(), "the watcher's sleep never ran")
                stages = [line.split("\t")[:3]
                          for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
                self.assertEqual(stages[-1], ["test", "done", "0"])

    def test_a_watcher_that_misses_a_term_ends_with_its_stage(self):
        # A watcher starts with the runner's TERM trap and clears it: a TERM in between is lost (a step that ends at
        # once). Here each watcher ignores TERM once it runs, and the step and the tests end only after that. One left
        # running holds the runner's output, so the run would not end.
        class Console(FakeAdapter):
            console_file = "console.log"

            def test_fragment(self, profile, selection, ctx):
                return "\n".join(['mkdir -p "%s"' % ctx.report_dir, wait_for("test"),
                                  "printf '0\\n' > \"%s\"" % ctx.exit_file])

        def wait_for(stage):
            return "until [ -e %s/deaf-%s ]; do sleep 0.1; done" % (self.root, stage)
        profile = Profile()
        profile.prepare = [wait_for("preparation")]
        text = generate(profile, Console(0), {}, "demo-unit-20260101-000000-abcd", "fake", paths=self.paths)
        head = "activity_watch() {\n"
        self.assertEqual(text.count(head), 1)
        (self.root / "run.sh").write_text(
            text.replace(head, head + "trap '' TERM; : > \"%s/deaf-$1\"\n" % self.root))
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_the_hang_guard_ends_a_run_whose_child_holds_its_output(self):
        # the child is in a process group of its own, as a tool under `timeout` is
        started = time.monotonic()
        with self.assertRaisesRegex(AssertionError, "did not end within 1 s"):
            guarded_run(["sh", "-c", "set -m; sleep 300 & exit 0"], capture_output=True, timeout=1)
        self.assertLess(time.monotonic() - started, 100)

    def test_a_background_loops_errors_are_kept_in_the_run_and_off_the_runners_output(self):
        # a stand-in `sleep` complains as a broken tool of a loop would, on the watcher's and the memory monitor's period
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "sleep").write_text('#!/bin/sh\ncase "$1" in 0.25|0.35) echo "sleep $1 is broken" >&2 ;; esac\n'
                                       'exec %s "$@"\n' % shutil.which("sleep"))
        (bin_dir / "sleep").chmod(0o755)
        cgroup = self.root / "cgroup"
        cgroup.mkdir()
        for name, text in (("memory.peak", "1\n"), ("memory.max", "2\n"), ("memory.events", "oom 0\noom_kill 0\n")):
            (cgroup / name).write_text(text)
        (self.root / "self").write_text("0::/\n")
        self.paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=self.paths.scratch,
                           cgroup=str(cgroup), proc_cgroup=str(self.root / "self"))
        progon = self.root / "results" / "progon"
        profile = Profile()
        profile.prepare = ['i=0; until [ -s "%s/loop-activity.log" ] && [ -s "%s/loop-memory.log" ] || [ "$i" -ge 600 ];'
                           ' do sleep 0.1; i=$((i + 1)); done' % (progon, progon)]
        with mock.patch("progon.script.ACTIVITY_SECONDS", 1111):
            script_text = generate(profile, FakeAdapter(0), {}, "demo-unit-20260101-000000-abcd", "fake",
                                   paths=self.paths)
        script_text = script_text.replace("sleep 1111\n", "sleep 0.25\n").replace(
            "    sleep %d\n" % script.MEMORY_PERIOD_SECONDS, "    sleep 0.35\n")
        (self.root / "run.sh").write_text(script_text)
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS,
                             env=dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"])))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(set((progon / "loop-activity.log").read_text().splitlines()), {"sleep 0.25 is broken"})
        self.assertEqual(set((progon / "loop-memory.log").read_text().splitlines()), {"sleep 0.35 is broken"})

    def test_a_loops_error_file_is_bounded(self):
        turn = 10000
        text = "\n".join(["set -u", "P=%s" % shlex.quote(str(self.root))] + LOOP_LINES + [
            "( i=0; while [ \"$i\" -lt 40 ]; do", "    progon_loop_bound %s" % loop_log("x"),
            "    printf '%%%dd\\n' \"$i\" >&2; i=$((i + 1))" % (turn - 1), "  done",
            '  echo ended > "$P/end" ) %s &' % loop_output("x"), "wait $!"])
        result = guarded_run(["sh", "-c", text], capture_output=True, text=True, timeout=HANG_GUARD_SECONDS)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual((self.root / "end").read_text(), "ended\n")  # the loop itself goes on
        # the turn that passes the bound is the last one kept
        self.assertEqual((self.root / "loop-x.log").stat().st_size, (LOOP_LOG_MAX // turn + 1) * turn)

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
        code, _ = self.run_script(Profile(), StatefulAdapter(), BASELINE)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "from the last run")
        self.assertEqual((self.root / "results/progon/state/tool-state.txt").read_text(), "new")

    def test_a_kept_directory_reaches_the_tool_as_a_tree_and_its_rewrite_is_exported(self):
        kept = self.root / "repo" / ".progon-run" / "state" / "tool.out" / "log"
        kept.mkdir(parents=True)
        (kept / "1.log").write_text("from the last run")
        code, _ = self.run_script(Profile(), DirectoryStateAdapter(), BASELINE)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "from the last run")
        exported = self.root / "results/progon/state/tool.out/log"
        self.assertEqual(sorted((p.name, p.read_text()) for p in exported.iterdir()),
                         [("1.log", "from the last run"), ("2.log", "new")])

    def test_the_runner_lists_every_path_of_a_state_directory(self):
        class Linking(DirectoryStateAdapter):
            def test_fragment(self, profile, selection, ctx):
                return (super().test_fragment(profile, selection, ctx) + '\nln -s /etc/passwd "%s/tool.out/link"'
                        % ctx.state_dir + "\nprintf x > \"%s/tool.out/log/line\nbreak\"" % ctx.state_dir)
        code, _ = self.run_script(Profile(), Linking(), BASELINE)
        self.assertEqual(code, 0)
        manifest = self.root / "results/progon/state-manifest"
        self.assertEqual(sorted((manifest / "tool.out.txt").read_bytes().split(b"\0")),
                         [b"", b"tool.out", b"tool.out/link", b"tool.out/log", b"tool.out/log/2.log",
                          b"tool.out/log/line\nbreak"])
        self.assertEqual((manifest / "tool.out.err").read_text(), "")

    def test_the_runner_writes_no_manifest_through_a_link_the_tool_put_at_its_name(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()

        class Planting(StatefulAdapter):
            def test_fragment(self, profile, selection, ctx):
                return super().test_fragment(profile, selection, ctx) + '\nln -s "%s" "%s/../progon/state-manifest"' % (
                    elsewhere, ctx.report_dir)
        code, _ = self.run_script(Profile(), Planting(), BASELINE)
        self.assertEqual(code, 0)
        self.assertEqual(os.listdir(elsewhere), [])  # nothing written there through the link
        self.assertTrue((self.root / "results/progon/state-manifest").is_symlink())  # left as it was: no manifest

    def test_without_kept_state_the_tool_starts_empty(self):
        code, _ = self.run_script(Profile(), StatefulAdapter(), BASELINE)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "missing")
        self.assertEqual((self.root / "results/progon/state/tool-state.txt").read_text(), "new")

    def test_a_run_that_does_not_reuse_state_gives_the_tool_no_state_directory(self):
        # Only a full run with --baseline (selection["baseline"], set by the command line) uses state.
        code, _ = self.run_script(Profile(), StatefulAdapter(), {"targets": []})
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "results/fake/seen.txt").read_text(), "none")
        self.assertFalse((self.root / "results/progon/state").exists())

    # A TERM (`docker stop`) or INT stops the runner at once, mid-step: the step's processes end (TERM, then KILL),
    # the stage is recorded, then the fixtures are removed. The runner gets a session of its own here, as it is the
    # only process group of its container: the stop signals its whole group.

    def start(self, profile, adapter, marker, extra_env=None, selection=None):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        text = generate(profile, adapter, selection or {}, "demo-unit-20260101-000000-abcd", "fake",
                        paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), DOCKER_STUB_MODE="ready",
                   HOSTNAME="runner", DOCKER_STUB_NETWORKS="bridge net", DOCKER_STUB_RM_LOG=str(self.root / "rm.log"),
                   DOCKER_STUB_TOOL_PID=str(self.root / "tool.pid"), DOCKER_STUB_LOG=str(self.root / "calls.log"))
        env.update(extra_env or {})
        process = subprocess.Popen(["sh", str(self.root / "run.sh")], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                                   preexec_fn=runner_signals)
        self.addCleanup(self.kill_group, process)
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while not marker.exists():
            self.assertIsNone(process.poll(), "the runner ended before the step began")
            self.assertLess(time.monotonic(), deadline, "the step did not begin")
            time.sleep(0.05)
        return process

    def kill_group(self, process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def stop(self, process, sig):
        started = time.monotonic()
        process.send_signal(sig)
        code = process.wait(timeout=HANG_GUARD_SECONDS)
        stages = [line.split("\t")[:3] for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return code, stages, time.monotonic() - started

    def tool_alive(self):
        """Whether the tool the step started (its pid in tool.pid) still runs."""
        try:
            stat = Path("/proc/%s/stat" % (self.root / "tool.pid").read_text().strip()).read_text()
        except OSError:
            return False
        return stat.rpartition(")")[2].split()[0] != "Z"

    def fixture_profile(self):
        profile = Profile()
        profile.fixture = [Fixture({"name": "pg", "image": "postgres:17-alpine", "cpu": 1, "memory_mib": 512, "env": {},
                                    "command": [], "ready": [], "ready_timeout_seconds": 5, "init": [], "pull": False,
                                    "tmpfs": []})]
        return profile

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's process group from /proc")
    def test_a_stop_during_a_step_ends_its_tool_records_the_stage_then_removes_the_fixtures(self):
        # The tool is a grandchild of the runner that ignores TERM: it must be gone before the fixture is removed.
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            with self.subTest(signal=sig.name):
                self.setUp()
                marker = self.root / "began"
                profile = self.fixture_profile()
                tool = "echo $$ > %s; trap '' TERM; : > %s; while :; do sleep 1; done" % (
                    shlex.quote(str(self.root / "tool.pid")), shlex.quote(str(marker)))
                profile.prepare = ["sh -c %s" % shlex.quote(tool)]
                process = self.start(profile, FakeAdapter(0), marker)
                exit_code, stages, elapsed = self.stop(process, sig)
                self.assertEqual((exit_code, stages[-1]), (code, ["preparation", STAGE_STOPPED, str(code)]))
                # the grace ended the tool's endless loop: the runner is done (stop) and the tool is gone (below)
                self.assertEqual((self.root / "results/progon/phase.txt").read_text(), "preparation stopped\n")
                self.assertEqual((self.root / "rm.log").read_text().splitlines(), ["rm -f -v progon--000000-abcd-pg"])
                self.assertFalse(self.tool_alive())
                self.assertFalse((self.root / "results/fake").exists())

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's process group from /proc")
    def test_a_stop_while_the_grant_network_is_looked_up_acts_at_once(self):
        marker = self.root / "inspecting"
        process = self.start(self.fixture_profile(), FakeAdapter(0), marker,
                             {"DOCKER_STUB_NET_HANG": str(marker)})
        code, stages, elapsed = self.stop(process, signal.SIGTERM)
        self.assertEqual((code, stages[-1]), (143, ["fixture", STAGE_STOPPED, "143"]))
        started, ended = self.calls("inspect")
        self.assertEqual(ended, started - 1)  # the 30 s inspect that ignores TERM was stopped, not waited for

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's process group from /proc")
    def test_a_stop_during_the_tests_ends_the_tool_deep_in_its_pipeline(self):
        process = self.start(Profile(), SleepingAdapter(self.root / "tool.pid"), self.root / "results/fake/began")
        code, stages, elapsed = self.stop(process, signal.SIGTERM)
        self.assertEqual((code, stages[-1]), (143, ["test", STAGE_STOPPED, "143"]))
        self.assertFalse(self.tool_alive())  # the tool deep in its pipeline was ended, not waited for

    # A stop of the test stage (a cancel, the run's timeout, a broker refusal that fails the run: all `docker stop`)
    # still puts into the results what the adapter would have copied there at its end: the project's reports.

    def shell_run(self, script, junit=("out/*.xml",), profile=None, setup=None):
        """The shell adapter on `scripts/run.sh` with option junit (["out/*.xml"]), a report of an earlier run left in
        the snapshot at out/stale.xml; started, and waited for until the script wrote its marker `began`."""
        from progon.adapters.shell import ShellAdapter
        sub = self.root / "repo" / "sub"
        (sub / "scripts").mkdir()
        (sub / "out").mkdir()
        (sub / "out" / "stale.xml").write_text("<testsuite name='stale'/>")  # not this run's
        (sub / "scripts" / "run.sh").write_text(script)
        if setup:
            setup(sub)
        profile = profile or Profile()
        profile.options = {"shell": ["sh"], "script_timeout_seconds": None, "junit": list(junit)}
        profile.test_timeout_seconds = 300
        return self.start(profile, ShellAdapter(), sub / "began", selection={"targets": ["scripts/run.sh"]})

    REPORT_THEN_SLEEP = ("printf '<testsuite name=\"s\"><testcase name=\"before_the_stop\"/></testsuite>' > out/new.xml\n"
                         ": > began\nexec sleep 300\n")

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_a_stop_of_the_test_stage_still_puts_the_project_s_reports_into_the_results(self):
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            with self.subTest(signal=sig.name):
                self.setUp()
                process = self.shell_run(self.REPORT_THEN_SLEEP)
                exit_code, stages, _ = self.stop(process, sig)
                self.assertEqual((exit_code, stages[-1]), (code, ["test", STAGE_STOPPED, str(code)]))
                copied = self.root / "results" / "fake" / "stopped"
                self.assertEqual((copied / "junit.tsv").read_text(), "1\tout/new.xml\n")  # this run's only
                self.assertIn("before_the_stop", (copied / "junit" / "1.xml").read_text())
                self.assertEqual((copied / "junit-failed.txt").read_text(), "")
                self.assertTrue((copied / "done").exists())
                # the script the stop ended is in the table, as the runner noted it (its path, its log)
                rows = [r.split("\t") for r in (self.root / "results" / "fake" / "shell.tsv").read_text().splitlines()]
                self.assertEqual([(r[0], r[1], r[3]) for r in rows], [("scripts/run.sh", "stopped", "1")])

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_a_script_in_a_process_group_of_its_own_has_stopped_writing_before_the_copy(self):
        # `timeout` (the shell adapter runs each script under it) puts the script in a process group of its own: the
        # stop must end it too before it copies, else the copy reads a report still being written
        script = ("echo $$ > %s\n: > began\nn=0\nwhile :; do n=$((n + 1))\n"
                  "  printf '<testsuite name=\"s\"><testcase name=\"t%%s\"/></testsuite>' \"$n\" > out/new.xml.tmp\n"
                  "  mv out/new.xml.tmp out/new.xml; done\n" % shlex.quote(str(self.root / "tool.pid")))
        process = self.shell_run(script)
        exit_code, stages, _ = self.stop(process, signal.SIGTERM)
        self.assertEqual((exit_code, stages[-1]), (143, ["test", STAGE_STOPPED, "143"]))
        self.assertFalse(self.tool_alive())  # the writer is gone
        sub = self.root / "repo" / "sub" / "out"
        copied = self.root / "results" / "fake" / "stopped" / "junit" / "1.xml"
        self.assertEqual(copied.read_text(), (sub / "new.xml").read_text())  # nothing written after the copy

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    @unittest.skipIf(os.geteuid() == 0, "root removes what the snapshot's read-only directory holds")
    def test_a_snapshot_report_that_cannot_be_removed_takes_no_report_and_says_why(self):
        from progon.adapters.junit import parse_copied

        def read_only(sub):
            (sub / "old").mkdir()
            (sub / "old" / "stale.xml").write_text("<testsuite name='old'><testcase name='from_before'/></testsuite>")
            (sub / "old").chmod(0o555)
            self.addCleanup((sub / "old").chmod, 0o755)
        process = self.shell_run(self.REPORT_THEN_SLEEP, junit=("out/*.xml", "old/*.xml"), setup=read_only)
        self.stop(process, signal.SIGTERM)
        report = self.root / "results" / "fake"
        self.assertEqual((report / "junit-stale.txt").read_text(), "old/stale.xml\n")
        self.assertEqual(sorted(p.name for p in (report / "stopped" / "junit").iterdir()), [])  # nothing copied
        with self.assertRaises(ValueError) as caught:
            parse_copied(report)
        self.assertIn("old/stale.xml", str(caught.exception))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_a_stop_before_the_test_stage_takes_no_report(self):
        marker = self.root / "began"
        profile = Profile()
        profile.prepare = ["sh -c %s" % shlex.quote(": > %s; exec sleep 300" % shlex.quote(str(marker)))]
        from progon.adapters.shell import ShellAdapter
        profile.options = {"shell": ["sh"], "script_timeout_seconds": None, "junit": ["out/*.xml"]}
        profile.test_timeout_seconds = 300
        (self.root / "repo" / "sub" / "out").mkdir()
        (self.root / "repo" / "sub" / "out" / "stale.xml").write_text("<testsuite name='stale'/>")
        process = self.start(profile, ShellAdapter(), marker, selection={"targets": ["scripts/run.sh"]})
        exit_code, stages, _ = self.stop(process, signal.SIGTERM)
        self.assertEqual((exit_code, stages[-1]), (143, ["preparation", STAGE_STOPPED, "143"]))
        self.assertFalse((self.root / "results" / "fake" / "stopped").exists())

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    @unittest.skipUnless(shutil.which("git") or shutil.which("patch"), "the baseline reverts its patch with git or patch")
    def test_a_stop_during_the_baseline_leaves_the_run_s_own_reports(self):
        # the baseline runs the scripts again into a report directory of its own; a stop there must not collect into
        # the run's: its globs would take what the baseline's scripts wrote
        script = ("if [ ! -f dummy.txt ]; then  # the baseline reverted the patch that adds it\n"
                  "  printf '<testsuite name=\"b\"><testcase name=\"baseline\"/></testsuite>' > out/base.xml\n"
                  "  : > began; exec sleep 300\nfi\n"
                  "printf '<testsuite name=\"m\"><testcase name=\"main\"/></testsuite>' > out/main.xml\n")
        (self.root / "repo" / "sub" / "dummy.txt").write_text("x\n")
        patch = self.root / "baseline.patch"
        patch.write_text("diff --git a/sub/dummy.txt b/sub/dummy.txt\nnew file mode 100644\n--- /dev/null\n"
                         "+++ b/sub/dummy.txt\n@@ -0,0 +1 @@\n+x\n")
        from progon.adapters.shell import ShellAdapter
        sub = self.root / "repo" / "sub"
        (sub / "scripts").mkdir()
        (sub / "out").mkdir()
        (sub / "scripts" / "run.sh").write_text(script)
        profile = Profile()
        profile.options = {"shell": ["sh"], "script_timeout_seconds": None, "junit": ["out/*.xml"]}
        profile.test_timeout_seconds = 300
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "docker").write_text(DOCKER_STUB)
        (bin_dir / "docker").chmod(0o755)
        text = generate(profile, ShellAdapter(), {"targets": ["scripts/run.sh"]}, "demo-unit-20260101-000000-abcd",
                        "fake", baseline_patch=str(patch), paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]))
        process = subprocess.Popen(["sh", str(self.root / "run.sh")], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                                   preexec_fn=runner_signals)
        self.addCleanup(self.kill_group, process)
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while not (sub / "began").exists():
            self.assertIsNone(process.poll(), "the runner ended before the baseline began")
            self.assertLess(time.monotonic(), deadline, "the baseline did not begin")
            time.sleep(0.05)
        exit_code, stages, _ = self.stop(process, signal.SIGTERM)
        self.assertEqual((exit_code, stages[-1]), (143, ["baseline", STAGE_STOPPED, "143"]))
        report = self.root / "results" / "fake"
        self.assertEqual((report / "junit.tsv").read_text(), "1\tout/main.xml\n")  # the run's own, as its end copied
        self.assertFalse((report / "stopped").exists())

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_a_stop_ends_within_docker_stop_s_ten_seconds_even_when_everything_holds_it_up(self):
        # A tool that ignores TERM, a collection whose copy ignores TERM, a fixture whose removal hangs: docker stop
        # KILLs the runner 10 s after its TERM (its documented default), so the runner must have exited by then, and
        # nothing the collection started may be left.
        child_pid = self.root / "collector-child.pid"

        class Stubborn(SleepingAdapter):
            def test_fragment(self, profile, selection, ctx):
                tool = "echo $$ > %s; trap '' TERM; : > %s/began; while :; do sleep 1; done" % (
                    shlex.quote(str(self.pid_file)), ctx.report_dir)
                return "\n".join(['mkdir -p "%s"' % ctx.report_dir, "sh -c %s" % shlex.quote(tool)])

            def stop_fragment(self, profile, selection, ctx):
                return ["sh -c %s" % shlex.quote("echo $$ > %s; trap '' TERM; exec sleep 300" % shlex.quote(
                    str(child_pid)))]
        profile = self.fixture_profile()
        process = self.start(profile, Stubborn(self.root / "tool.pid"), self.root / "results/fake/began",
                             {"DOCKER_STUB_RM_HANG": "1"})
        exit_code, stages, elapsed = self.stop(process, signal.SIGTERM)
        self.assertEqual((exit_code, stages[-1]), (143, ["test", STAGE_STOPPED, "143"]))
        self.assertLess(elapsed, 10)
        self.assertFalse(self.tool_alive())
        state = Path("/proc/%s/stat" % child_pid.read_text().strip())
        self.assertFalse(state.exists() and state.read_text().rpartition(")")[2].split()[0] != "Z")

    # The memory journal (progon/memory.tsv) read from a cgroup of the test's own (Paths.cgroup).
    def fake_cgroup(self, peak=1000, limit="2000", oom_kill=0, files=("memory.peak", "memory.max", "memory.events")):
        cgroup = self.root / "cgroup"
        cgroup.mkdir(exist_ok=True)
        contents = {"memory.peak": "%s\n" % peak, "memory.max": "%s\n" % limit,
                    "memory.events": "low 0\nhigh 0\nmax 0\noom %d\noom_kill %d\noom_group_kill 0\n" % (oom_kill,
                                                                                                         oom_kill)}
        for name in files:
            (cgroup / name).write_text(contents[name])
        proc_cgroup = self.root / "proc-self-cgroup"  # a private cgroup namespace: the runner's cgroup is its root
        proc_cgroup.write_text("0::/\n")
        self.paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=self.paths.scratch,
                           cgroup=str(cgroup), proc_cgroup=str(proc_cgroup))
        return cgroup

    def journal(self):
        return [line.split("\t") for line in (self.root / "results/progon/memory.tsv").read_text().splitlines()]

    @staticmethod
    def label(line):
        return " ".join(line[:3]) if line[0] == "phase" else line[0]

    def test_the_memory_journal_records_changes_stage_boundaries_and_a_last_final_reading(self):
        cgroup = self.fake_cgroup()
        code, stages = self.run_script(Profile(), CgroupAdapter(cgroup, ["1500", "1700"], quiet=5))
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        journal = self.journal()
        self.assertEqual(journal[0], ["cgroup", "v2"])
        # one periodic line per change; the quiet seconds after each, with nothing changed, add none
        self.assertEqual([self.label(line) for line in journal[1:]],
                         ["phase test begin", "periodic", "periodic", "phase test end", "final"])
        self.assertEqual([line[2] for line in journal if line[0] == "periodic"], ["1500", "1700"])
        self.assertEqual(journal[1][4:], ["1000", "2000", "0", "0"])  # peak, max, oom_kill, oom when the tests began
        self.assertEqual(journal[-1][2:], ["1700", "2000", "0", "0"])
        self.assertTrue(all(len(line) == (8 if line[0] == "phase" else 6) for line in journal[1:]))

    def test_a_variable_of_the_profile_or_the_preparation_does_not_move_the_journal(self):
        # `C` (or any name the runner does not reserve) is the project's: the journal reads its own cgroup still.
        for name in ("env", "prepare"):
            with self.subTest(set_by=name):
                self.setUp()
                self.fake_cgroup()
                profile = Profile()
                if name == "env":
                    profile.env = dict(Profile.env, C=str(self.root / "elsewhere"))
                else:
                    profile.prepare = ["printf 'C=%s\\n' >> \"$PROGON_ENV\"" % (self.root / "elsewhere")]
                code, _ = self.run_script(profile, FakeAdapter(0))
                self.assertEqual(code, 0)
                labels = [self.label(line) for line in self.journal()]
                self.assertIn("phase test begin", labels)
                self.assertIn("phase test end", labels)
                self.assertEqual(labels[-1], "final")

    def test_an_oom_kill_in_the_preparation_is_recorded_within_its_stage(self):
        cgroup = self.fake_cgroup()
        profile = Profile()
        events = "low 0\\nhigh 0\\nmax 3\\noom 1\\noom_kill 1\\noom_group_kill 0\\n"
        profile.prepare = ["printf '%s' > %s" % (events, shlex.quote(str(cgroup / "memory.events")))]
        code, _ = self.run_script(profile, FakeAdapter(0))
        self.assertEqual(code, 0)
        phases = {(line[1], line[2]): line for line in self.journal() if line[0] == "phase"}
        self.assertEqual(phases[("preparation", "begin")][6:], ["0", "0"])
        self.assertEqual(phases[("preparation", "end")][6:], ["1", "1"])
        self.assertEqual(self.journal()[-1][0], "final")

    def test_without_cgroup_v2_memory_files_the_journal_says_none_and_the_run_goes_on(self):
        for name, files in {"no cgroup": None, "no memory.peak": ("memory.max", "memory.events")}.items():
            with self.subTest(case=name):
                self.setUp()
                if files is None:
                    self.paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=self.paths.scratch,
                                       cgroup=str(self.root / "no-such-cgroup"))
                else:
                    self.fake_cgroup(files=files)
                code, stages = self.run_script(Profile(), FakeAdapter(0))
                self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
                self.assertEqual((self.root / "results/progon/memory.tsv").read_text(), "cgroup\tnone\n")

    def test_a_runner_in_the_host_s_cgroup_namespace_keeps_no_journal(self):
        # /proc names another cgroup than the mount's root: the files there are not the runner's, whatever they say.
        self.fake_cgroup()
        (self.root / "proc-self-cgroup").write_text("0::/system.slice/docker-0123456789ab.scope\n")
        code, stages = self.run_script(Profile(), FakeAdapter(0))
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual((self.root / "results/progon/memory.tsv").read_text(), "cgroup\tnone\n")

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_a_stop_writes_the_final_reading_after_the_monitor_and_the_tools_were_stopped(self):
        cgroup = self.fake_cgroup()
        marker = self.root / "results/fake/began"
        process = self.start(Profile(), CgroupAdapter(cgroup, ["1500"], marker=marker,
                                                     pid_file=self.root / "tool.pid"), marker)
        (cgroup / "memory.peak").write_text("1900\n")  # a reading the stop's final line takes, the monitor maybe too
        exit_code, stages, _ = self.stop(process, signal.SIGTERM)
        self.assertEqual((exit_code, stages[-1]), (143, ["test", STAGE_STOPPED, "143"]))
        self.assertFalse(self.tool_alive())
        labels = [self.label(line) for line in self.journal()]
        self.assertEqual(labels.count("final"), 1)
        self.assertEqual(labels[-1], "final")  # after the last periodic line, and nothing after it
        self.assertEqual(self.journal()[-1][2], "1900")

    def test_the_final_reading_comes_after_the_fixtures_were_removed(self):
        # The fixture's removal moves the peak to 2500: the final line, the runner's last, has it.
        cgroup = self.fake_cgroup()
        marker = self.root / "results/fake/seen.txt"
        process = self.start(self.fixture_profile(), FakeAdapter(0), marker,
                             {"DOCKER_STUB_RM_PEAK": "%s 2500" % (cgroup / "memory.peak")})
        self.assertEqual(process.wait(timeout=HANG_GUARD_SECONDS), 0)
        journal = self.journal()
        self.assertEqual([self.label(line) for line in journal].count("final"), 1)
        self.assertEqual((journal[-1][0], journal[-1][2]), ("final", "2500"))

    def two_fixtures_profile(self):
        profile = self.fixture_profile()
        profile.fixture.append(Fixture({"name": "cache", "image": "redis:8-alpine", "cpu": 1, "memory_mib": 128,
                                        "env": {}, "command": [], "ready": [], "ready_timeout_seconds": 5, "init": [],
                                        "pull": False, "tmpfs": []}))
        return profile

    def runner_processes(self, session):
        """The live processes of the runner's session that run its script (the runner's subshells: its watchdogs)."""
        script = str(self.root / "run.sh").encode()
        found = []
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                stat = Path("/proc/%s/stat" % entry).read_text()
                cmdline = Path("/proc/%s/cmdline" % entry).read_bytes()
            except OSError:
                continue
            fields = stat.rsplit(")", 1)[1].split()
            if fields[0] != "Z" and fields[3] == str(session) and script in cmdline.split(b"\0"):
                # what it is, for the failure message: pid, state, parent, the command lines of it and its children
                try:
                    children = [Path("/proc/%s/cmdline" % child).read_bytes().replace(b"\0", b" ").decode()
                                for child in Path("/proc/%s/task/%s/children" % (entry, entry)).read_text().split()]
                except (OSError, UnicodeDecodeError):
                    children = ["?"]
                found.append((int(entry), fields[0], int(fields[1]), children))
        return found

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the stop reads the runner's session from /proc")
    def test_the_stop_first_writes_whether_the_tool_s_main_process_had_ended(self):
        # stop.txt: when, and the tool's process: `exited` with a `main` status line, `running` when its handed-over
        # pid is alive, else `unknown`; a `baseline` line alone is no end
        for lines, hand_over, expected in (("", False, "unknown"), ("baseline\texit\t0\t1700000001\n", False, "unknown"),
                                           ("baseline\texit\t0\t1700000001\n", True, "running"),
                                           ("baseline\texit\t0\t1700000001\nmain\tsignal\t9\t1700000002\n", False,
                                            "exited")):
            with self.subTest(lines=lines, hand_over=hand_over):
                self.setUp()
                process = self.start(Profile(), StatusWritingAdapter(lines, hand_over),
                                     self.root / "results/fake/began")
                process.send_signal(signal.SIGTERM)
                process.wait(timeout=HANG_GUARD_SECONDS)
                fields = (self.root / "results/progon/stop.txt").read_text().split()
                self.assertEqual(len(fields), 2)
                self.assertRegex(fields[0], r"^[0-9]+$")
                self.assertEqual(fields[1], expected)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the runner's processes are read from /proc")
    def test_each_fixture_removal_gets_term_at_its_default_and_leaves_no_watchdog(self):
        # A removal started by the EXIT trap does not inherit an ignored TERM (the bound's TERM must end it), and
        # each bound's watchdog is gone when the runner ends: none is left to write the marker or signal a pid later.
        marker = self.root / "results/fake/seen.txt"
        process = self.start(self.two_fixtures_profile(), FakeAdapter(0), marker,
                             {"DOCKER_STUB_RM_SIGIGN": str(self.root / "sigign")})
        self.assertEqual(process.wait(timeout=HANG_GUARD_SECONDS), 0)
        self.assertEqual(self.runner_processes(process.pid), [])
        self.assertEqual(len((self.root / "rm.log").read_text().splitlines()), 2)
        masks = [int(line.split()[1], 16) for line in (self.root / "sigign").read_text().splitlines()]
        self.assertEqual(len(masks), 2)
        for mask in masks:  # TERM, the bound's signal (INT is ignored by every background command of sh: POSIX)
            self.assertEqual(mask & (1 << (signal.SIGTERM - 1)), 0)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the runner's processes are read from /proc")
    def test_a_term_during_the_fixtures_removal_cuts_nothing_short(self):
        # TERM while the first of two fixtures is removed: both are removed, the final line is the journal's last and
        # only one, and no watchdog is left.
        self.fake_cgroup()
        marker = self.root / "results/fake/seen.txt"
        slow = self.root / "rm-began"
        process = self.start(self.two_fixtures_profile(), FakeAdapter(0), marker, {"DOCKER_STUB_RM_SLOW": str(slow)})
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while not slow.exists():
            self.assertLess(time.monotonic(), deadline, "the removal did not begin")
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=HANG_GUARD_SECONDS), 0)
        self.assertEqual(self.runner_processes(process.pid), [])
        self.assertEqual(len((self.root / "rm.log").read_text().splitlines()), 2)
        journal = self.journal()
        self.assertEqual([self.label(line) for line in journal].count("final"), 1)
        self.assertEqual(self.label(journal[-1]), "final")

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the status is read from /proc")
    def test_the_status_of_the_tool_s_process_tells_a_signal_from_an_exit_code(self):
        cases = {"killed by SIGKILL": ("kill -KILL $$", ["main", "signal", "9"], "137"),
                 "exit 137": ("exit 137", ["main", "exit", "137"], "137"),
                 "exit 3": ("echo out; exit 3", ["main", "exit", "3"], "3"),
                 "exit 0": ("exit 0", ["main", "exit", "0"], "0")}
        for name, (body, status, exit_code) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                self.run_script(Profile(), StatusAdapter(body))
                lines = (self.root / "results/progon/test-exit.status").read_text().splitlines()
                self.assertEqual([line.split("\t")[:3] for line in lines], [status])
                self.assertRegex(lines[0].split("\t")[3], r"^[0-9]+$")
                self.assertEqual((self.root / "results/progon/test-exit").read_text().strip(), exit_code)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the start through the holder needs /proc")
    def test_the_tool_and_what_it_starts_go_first_when_memory_runs_out(self):
        # The tool's process and its children have the highest oom_score_adj; its parent (the holder, as the runner)
        # keeps the runner's, so the kernel kills one of the tool's processes, never the runner.
        own = Path("/proc/self/oom_score_adj").read_text().strip()
        if own == str(TOOL_OOM_SCORE_ADJ):
            self.skipTest("this process already has the tool's oom_score_adj: the runner's would not differ")
        body = ('printf "tool %s\\n" "$(cat /proc/self/oom_score_adj)"; '
                'sh -c \'printf "child %s\\n" "$(cat /proc/self/oom_score_adj)"\'; '
                'printf "parent %s\\n" "$(cat /proc/$PPID/oom_score_adj)"; exit 0')
        self.run_script(Profile(), StatusAdapter(body))
        stream = (self.root / "results/fake/stream.log").read_text().splitlines()
        self.assertIn("tool %d" % TOOL_OOM_SCORE_ADJ, stream)
        self.assertIn("child %d" % TOOL_OOM_SCORE_ADJ, stream)
        self.assertIn("parent %s" % own, stream)

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the status is read from /proc")
    def test_a_start_whose_handover_fails_runs_the_tool_with_an_unknown_status(self):
        # The holder cannot write the pid (its file is a directory): no stopped process is left waiting, the tool runs
        # all the same and its exit code stays what it was; only the status is unknown.
        (self.root / "results/progon/test-exit.status.pid").mkdir(parents=True)
        code, _ = self.run_script(Profile(), StatusAdapter("echo out; exit 3"))
        self.assertEqual(code, 1)
        lines = (self.root / "results/progon/test-exit.status").read_text().splitlines()
        self.assertEqual([line.split("\t")[:3] for line in lines], [["main", "unknown", "-"]])
        self.assertEqual((self.root / "results/progon/test-exit").read_text().strip(), "3")
        self.assertIn("out", (self.root / "results/fake/stream.log").read_text())

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the start through the holder needs /proc")
    def test_a_holder_lost_before_the_handover_leaves_no_process_holding_the_pipeline(self):
        # The holder has handed the pid over but dies instead of becoming `sleep`: here no `sleep` is found (a PATH of
        # every command but it), so its `exec sleep` fails. Its child, not yet let through, must end, or the pipeline
        # the tool runs in never sees its end.
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for directory in os.environ["PATH"].split(os.pathsep):
            if not os.path.isdir(directory):
                continue
            for name in os.listdir(directory):
                target = os.path.join(directory, name)
                if name != "sleep" and not (bin_dir / name).exists() and os.access(target, os.X_OK):
                    (bin_dir / name).symlink_to(target)
        text = generate(Profile(), StatusAdapter("echo out; exit 3"), {}, "demo-unit-20260101-000000-abcd", "fake",
                        paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH=str(bin_dir))
        try:
            result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True, timeout=120,
                                 env=env)
        except subprocess.TimeoutExpired:
            self.fail("the runner did not end: a process of the failed start holds the tool's pipeline")
        self.assertEqual(result.returncode, 1)
        lines = (self.root / "results/progon/test-exit.status").read_text().splitlines()
        self.assertEqual([line.split("\t")[:3] for line in lines], [["main", "unknown", "-"]])
        self.assertEqual((self.root / "results/progon/test-exit").read_text().strip(), "3")
        self.assertEqual((self.root / "results/fake/stream.log").read_text().split().count("out"), 1)
        self.assertEqual(sorted(path.name for path in (self.root / "results/progon").glob("test-exit.status.*")), [])

    def test_a_prepare_step_cannot_redirect_the_runner_through_its_environment_file(self):
        profile = Profile()
        profile.buildkit = True  # progon-server sets BUILDX_BUILDER for the run's own BuildKit daemon
        profile.prepare = ["printf 'P=/tmp/elsewhere\\nPROGON_STAGE=x\\nHOSTNAME=other\\nprogon_child=1\\n"
                           "BUILDX_BUILDER=other\\nKEEP=yes\\n' >> \"$PROGON_ENV\""]
        code, stages = self.run_script(profile, EnvAdapter())
        self.assertEqual((code, stages[-1]), (0, ["test", "done", "0"]))
        self.assertEqual((self.root / "results/fake/env.txt").read_text(), "%s|yes|unset" % self.paths.progon)

    def test_a_ready_attempt_that_hangs_is_stopped_at_the_ready_timeout(self):
        # `hang` ends on TERM; `stubborn` ignores it and is killed.
        for mode in ("hang", "stubborn"):
            with self.subTest(mode=mode):
                self.setUp()
                code, stages, log, elapsed = self.run_with_fixture(mode, ready_timeout=3)
                self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
                self.assertEqual(log[-1], "fixture pg not ready after 3 s")
                # the 30 s attempt was stopped at the deadline, not waited for
                self.assertIn("ready attempt stopped at the ready timeout", log)
                self.assertEqual(self.calls("exec"), (1, 0))

    def test_a_fixture_without_ready_whose_state_cannot_be_read_in_time_fails_the_stage(self):
        with mock.patch("progon.script.FIXTURE_CHECK_SECONDS", 3):
            code, stages, _, elapsed = self.run_with_fixture("ready", ready_timeout=3, ready=(),
                                                             extra_env={"DOCKER_STUB_INSPECT": "stubborn"})
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
        self.assertNotIn("test", [name for name, _, _ in stages])  # never taken for a running fixture
        self.assertIn("fixture pg: its state could not be read within 3 s", (self.root / "results/progon/fixture.log")
                      .read_text())
        started, ended = self.calls("inspect")
        self.assertEqual(ended, started - 1)  # the state's inspect was stopped, not waited for

    def test_no_attempt_begins_after_the_ready_timeout(self):
        # The first attempt fails at 1.5 s, the pause ends past the 2 s: the next attempt, which would succeed, never runs.
        code, stages, log, _ = self.run_with_fixture("late", ready_timeout=2)
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
        self.assertEqual(log[-1], "fixture pg not ready after 2 s")

    def test_a_check_of_the_fixture_that_hangs_ends_at_the_ready_timeout_too(self):
        code, stages, log, elapsed = self.run_with_fixture("failing", ready_timeout=3,
                                                           extra_env={"DOCKER_STUB_INSPECT": "stubborn"})
        self.assertEqual((code, stages[-1]), (STAGE_FAILED_EXIT, ["fixture", "fail", "1"]))
        self.assertEqual(log[-1], "fixture pg not ready after 3 s")
        started, ended = self.calls("inspect")
        self.assertEqual(ended, started - 1)  # the 30 s inspect was stopped, not waited for


# A stand-in for Stryker.NET at the process boundary: what it sees of the git repository and the kept baseline, and a
# new baseline report it writes where Stryker.NET 5 saves it (`<--output>/baseline/<branch>/stryker-report.json`).
FAKE_STRYKER = r"""#!/bin/sh
out=; prev=
for a in "$@"; do [ "$prev" = --output ] && out=$a; prev=$a; done
seen="$out/../seen"; mkdir -p "$seen"
pwd > "$seen/cwd"
printf '%s\n' "$@" > "$seen/argv"
git rev-parse --abbrev-ref HEAD > "$seen/branch" 2>&1
(cd "$(git rev-parse --show-toplevel)" && git diff --name-only progon-baseline-root) > "$seen/diff" 2>&1
(cd "$(git rev-parse --show-toplevel)" && git ls-tree -r --name-only HEAD) > "$seen/tree" 2>&1
cat "$out/baseline/progon/stryker-report.json" > "$seen/kept" 2>/dev/null || printf none > "$seen/kept"
mkdir -p "$out/baseline/progon"
printf '{"files": {"new": {"mutants": []}}}' > "$out/baseline/progon/stryker-report.json"
"""


class NetProfile(Profile):
    memory_mib = 2048

    def __init__(self, tool):
        self.options = {"command": [str(tool)], "config_since": "keep", "args": [], "workers": 1,
                        "worker_memory_mib": 1024, "install": ""}


@unittest.skipUnless(shutil.which("git") and shutil.which("awk"), "needs git and awk")
class StrykerNetBaselineScriptTest(ScriptCase):
    """A `--full --baseline` Stryker.NET run: the generated script, run by sh, with git and a stand-in tool."""

    def setUp(self):
        super().setUp()
        from progon.adapters.stryker_net import StrykerNetAdapter
        self.adapter = StrykerNetAdapter()
        self.tool = self.root / "fake-stryker"
        self.tool.write_text(FAKE_STRYKER)
        self.tool.chmod(0o755)
        (self.root / "repo" / "sub" / "Changed.cs").write_text("class Changed {}\n")
        (self.root / "repo" / "sub" / "Unchanged.cs").write_text("class Unchanged {}\n")
        self.seen = self.root / "results" / "stryker-net" / "seen"

    def run_net(self, kept=None, env=None, baseline=True, prepare=()):
        state = self.root / "repo" / ".progon-run" / "state"
        if kept is not None:
            state.mkdir(parents=True)
            (state / "stryker-net-baseline.json").write_text(kept)
        profile = NetProfile(self.tool)
        profile.prepare = list(prepare)
        text = generate(profile, self.adapter, dict(BASELINE if baseline else {}, targets=[]),
                        "demo-mutation-20260101-000000-abcd", "stryker-net", paths=self.paths)
        path = self.root / "run.sh"
        path.write_text(text)
        return guarded_run(["sh", str(path)], capture_output=True, text=True, timeout=HANG_GUARD_SECONDS,
                           env=dict(os.environ, **(env or {})))

    def test_the_tool_sees_every_file_changed_since_the_base_and_the_kept_report_and_its_new_report_is_kept(self):
        result = self.run_net(kept='{"files": {"kept": {"mutants": []}}}',
                              prepare=["printf 'class Made {}\\n' > Made.cs"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.seen / "cwd").read_text().strip(), str(self.root / "repo" / "sub"))
        # The tree as `prepare` left it: a file it made is in HEAD and differs from the base like every other.
        self.assertIn("sub/Made.cs", (self.seen / "tree").read_text().split())
        self.assertIn("sub/Made.cs", (self.seen / "diff").read_text().split())
        argv = (self.seen / "argv").read_text().splitlines()
        self.assertIn("--with-baseline:progon-baseline-root", argv)
        self.assertEqual(argv[argv.index("--version") + 1], "progon")  # Stryker.NET refuses a baseline without it
        self.assertEqual((self.seen / "branch").read_text().strip(), "progon")
        # The base is an empty root: the unchanged file differs from it as much as the changed one, so Stryker.NET's
        # since filter, which runs before its baseline filter, ignores neither.
        diff = (self.seen / "diff").read_text().split()
        self.assertIn("sub/Changed.cs", diff)
        self.assertIn("sub/Unchanged.cs", diff)
        self.assertEqual((self.seen / "kept").read_text(), '{"files": {"kept": {"mutants": []}}}')
        exported = self.root / "results" / "progon" / "state" / "stryker-net-baseline.json"
        self.assertEqual(exported.read_text(), '{"files": {"new": {"mutants": []}}}')

    def test_without_a_kept_report_the_tool_finds_none_and_its_report_is_kept(self):
        self.run_net()
        self.assertEqual((self.seen / "kept").read_text(), "none")
        exported = self.root / "results" / "progon" / "state" / "stryker-net-baseline.json"
        self.assertEqual(exported.read_text(), '{"files": {"new": {"mutants": []}}}')

    def test_a_run_without_baseline_passes_none_and_keeps_nothing(self):
        result = self.run_net(baseline=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = (self.seen / "argv").read_text().splitlines()
        self.assertFalse([a for a in argv if a.startswith("--with-baseline")])
        self.assertNotIn("--version", argv)
        self.assertFalse((self.root / "results" / "progon" / "state").exists())

    def test_a_git_step_that_fails_ends_the_run_before_the_tool(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").write_text('#!/bin/sh\nfor a in "$@"; do [ "$a" = commit ] && exit 1; done\nexec %s "$@"\n'
                                     % shutil.which("git"))
        (bin_dir / "git").chmod(0o755)
        result = self.run_net(env={"PATH": "%s:%s" % (bin_dir, os.environ["PATH"])})
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.seen.exists())  # Stryker.NET never started
        self.assertEqual((self.root / "results" / "progon" / "test-exit").read_text().strip(), "1")
        stages = [line.split("\t")[:3] for line in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        self.assertEqual(stages[-1], ["test", "done", "1"])

    def test_without_git_in_the_image_the_run_fails_and_the_tool_does_not_start(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for directory in os.environ["PATH"].split(os.pathsep):
            if not os.path.isdir(directory):
                continue
            for name in os.listdir(directory):
                target = bin_dir / name
                if name != "git" and not target.exists() and os.access(os.path.join(directory, name), os.X_OK):
                    target.symlink_to(os.path.join(directory, name))
        self.run_net(env={"PATH": str(bin_dir)})
        self.assertFalse(self.seen.exists())
        self.assertEqual((self.root / "results" / "progon" / "test-exit").read_text().strip(), "1")
        stream = (self.root / "results" / "stryker-net" / "stream.log").read_text()
        self.assertIn("git", stream)  # names what is missing


    def test_a_part_whose_file_prepare_rewrote_stops_and_the_other_part_runs(self):
        from progon.adapters.stryker_net import posix_cksum
        sources = {"sub/A.cs": b"class A {}\n", "sub/B.cs": b"class B {}\n"}
        sums = {path: "%d %d" % posix_cksum(data) for path, data in sources.items()}
        prepare = ["printf '// a header\\n' | cat - B.cs > x && mv x B.cs"]  # rewrites B.cs only
        for path, started in (("sub/A.cs", True), ("sub/B.cs", False)):
            with self.subTest(part=path):
                shutil.rmtree(self.root / "results", ignore_errors=True)
                for name, data in sources.items():
                    (self.root / "repo" / name).write_bytes(data)
                selection = {"targets": [path + "{0..11}"], "mode": "diff",
                             "since": {"ref": "main", "base": "abc", "spans": {path + "{0..11}": 1}, "span_sums": sums,
                                       "passthrough": []}}
                profile = NetProfile(self.tool)
                profile.prepare = prepare
                text = generate(profile, self.adapter, selection, "demo-mutation-20260101-000000-abcd",
                                "stryker-net", paths=self.paths)
                (self.root / "run.sh").write_text(text)
                guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                            timeout=HANG_GUARD_SECONDS)
                self.assertEqual(self.seen.exists(), started)  # only the part of the rewritten file stops
                stages = [line.split("\t")[:3] for line in
                          (self.root / "results/progon/stages.tsv").read_text().splitlines()]
                if not started:
                    self.assertEqual(stages[-1], ["test", "done", "1"])
                    self.assertIn("sub/B.cs", (self.root / "results" / "stryker-net" / "stream.log").read_text())

    def test_a_part_checks_at_the_snapshot_only_the_files_of_its_own_spans(self):
        from progon.adapters.stryker_net import posix_cksum
        from progon.errors import UsageError
        (self.root / "repo" / "sub" / "A.cs").write_bytes(b"class A {}\n")
        (self.root / "repo" / "sub" / "B.cs").write_bytes(b"class B { int changed; }\n")
        sums = {"sub/A.cs": "%d %d" % posix_cksum(b"class A {}\n"), "sub/B.cs": "%d %d" % posix_cksum(b"class B {}\n")}
        part_a = {"targets": ["sub/A.cs{0..11}", "!sub/B.cs"], "mode": "diff", "since": {"span_sums": sums}}
        self.assertEqual(self.adapter.snapshot_extras(NetProfile(self.tool), part_a, self.root / "repo"), {})
        part_b = {"targets": ["sub/B.cs{0..11}"], "mode": "diff", "since": {"span_sums": sums}}
        with self.assertRaises(UsageError) as caught:
            self.adapter.snapshot_extras(NetProfile(self.tool), part_b, self.root / "repo")
        self.assertIn("sub/B.cs", str(caught.exception))

    def test_a_file_that_changed_after_the_spans_were_counted_is_refused_at_the_snapshot(self):
        from progon.adapters.stryker_net import posix_cksum
        from progon.errors import UsageError
        (self.root / "repo" / "sub" / "A.cs").write_bytes(b"class A { int x; }\n")
        selection = {"targets": ["sub/A.cs{0..11}"], "mode": "diff",
                     "since": {"span_sums": {"sub/A.cs": "%d %d" % posix_cksum(b"class A {}\n")}}}
        with self.assertRaises(UsageError):
            self.adapter.snapshot_extras(NetProfile(self.tool), selection, self.root / "repo")


# A stand-in for `npx stryker run`: the argv it got, whether the incremental file it is told about exists when it
# starts, and a report so the fragment has one to copy.
FAKE_NPX = r"""#!/bin/sh
out=$PROGON_FAKE_OUT; mkdir -p "$out"
printf '%s\n' "$@" > "$out/argv"
file=; prev=
for a in "$@"; do [ "$prev" = --incrementalFile ] && file=$a; prev=$a; done
if [ -n "$file" ] && [ -e "$file" ]; then printf present > "$out/file"; else printf absent > "$out/file"; fi
"""


@unittest.skipUnless(shutil.which("awk"), "needs awk")
class StrykerJsIncrementalScriptTest(ScriptCase):
    """StrykerJS outside --baseline is given an incremental file of its own that does not exist when it starts, so a
    project config with `incremental: true` reuses nothing; the project's own file is left as it was."""

    def setUp(self):
        super().setUp()
        from progon.adapters.stryker_js import StrykerJsAdapter
        self.adapter = StrykerJsAdapter()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "npx").write_text(FAKE_NPX)
        (bin_dir / "npx").chmod(0o755)
        self.env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]),
                        PROGON_FAKE_OUT=str(self.root / "seen"))
        self.projects_own = self.root / "repo" / "sub" / "reports" / "stryker-incremental.json"
        self.projects_own.parent.mkdir(parents=True)
        self.projects_own.write_text('{"files": {"old": {"mutants": [{"id": "1", "status": "Killed"}]}}}')

    def run_js(self, selection, scratch=None):
        options = self.adapter.validate_options({"install": ""}, lambda key, message: self.fail(message))
        profile = type("P", (Profile,), {"options": options, "memory_mib": 2048, "cpu": 2})()
        paths = Paths(repo=self.paths.repo, results=self.paths.results, scratch=scratch or self.paths.scratch)
        text = generate(profile, self.adapter, selection, "demo-mutation-20260101-000000-abcd", "stryker-js",
                        paths=paths)
        (self.root / "run.sh").write_text(text)
        result = guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                             timeout=HANG_GUARD_SECONDS,
                             env=self.env)
        argv = (self.root / "seen" / "argv").read_text().splitlines()
        return result, argv, (self.root / "seen" / "file").read_text()

    def test_no_run_but_a_baseline_one_is_given_a_file_with_results(self):
        before = self.projects_own.read_bytes()
        for label, selection, scratch in (
                ("diff", {"targets": ["src/a.js:1-2"], "mode": "diff", "since": {"ref": "main"}}, None),
                ("full", {"targets": [], "mode": "full"}, None),
                ("targets", {"targets": ["src/a.js"], "mode": "targets"}, None),
                ("scratch with a space", {"targets": [], "mode": "full"}, str(self.root / "scratch dir"))):
            with self.subTest(label):
                scratch_dir = Path(scratch or self.paths.scratch)
                scratch_dir.mkdir(parents=True, exist_ok=True)
                (scratch_dir / "stryker-incremental-unused.json").write_text('{"left": "by an earlier step"}')
                _, argv, seen = self.run_js(selection, scratch)
                self.assertNotIn("--incremental", argv)
                self.assertEqual(argv.count("--incrementalFile"), 1)
                given = argv[argv.index("--incrementalFile") + 1]
                self.assertTrue(given.startswith(str(scratch_dir) + "/"), given)
                self.assertEqual(seen, "absent")  # the left-over file was removed before StrykerJS started
                self.assertEqual(self.projects_own.read_bytes(), before)

    def test_a_baseline_run_is_given_the_kept_state(self):
        kept = self.root / "repo" / ".progon-run" / "state"
        kept.mkdir(parents=True)
        (kept / "stryker-incremental.json").write_text('{"files": {}}')
        _, argv, seen = self.run_js({"targets": [], "mode": "full", "baseline": True})
        self.assertIn("--incremental", argv)
        self.assertEqual(argv[argv.index("--incrementalFile") + 1],
                         self.paths.results + "/progon/state/stryker-incremental.json")
        self.assertEqual(seen, "present")


# A stand-in for the `mutmut` command with the output of a real mutmut 3.9.0 run (fixtures/mutation/mutmut): `run`
# leaves mutmut's per-file data where mutmut does, `results` prints the killed mutants only with `--all true` (as
# mutmut does), `show <name>` prints the diff. No `mutmut` module is importable.
FAKE_MUTMUT = """#!/bin/sh
case "$1" in
  run) mkdir -p mutants && cp -R "$PROGON_FAKE_MUTMUT/meta/." mutants/ ;;
  results) if [ "$2 $3" = "--all true" ]; then cat "$PROGON_FAKE_MUTMUT/results.txt";
           else grep -v ': killed$' "$PROGON_FAKE_MUTMUT/results.txt"; fi ;;
  show) cat "$PROGON_FAKE_MUTMUT/show/$2.diff" ;;
esac
"""


@unittest.skipUnless(shutil.which("python3"), "needs python3")
class MutmutLocationsScriptTest(ScriptCase):
    """The runner locates every measured mutant mutmut lists, whatever its status: killed, timed out and untested
    ones, methods of classes and nested functions, each at its line of its source file."""

    def test_every_measured_mutant_gets_its_file_and_line(self):
        from progon.adapters.mutmut import MutmutAdapter
        from tests.test_mutation_adapters import MUTMUT_PLACES
        fixture = Path(__file__).parent / "fixtures" / "mutation" / "mutmut"
        shutil.copytree(Path(__file__).parent / "samples" / "python-mutation", self.root / "repo" / "sub",
                        dirs_exist_ok=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        # mutmut's launcher names its interpreter, which says the version of its mutmut (3.9.0, as the fixtures')
        (bin_dir / "mutmut-python").write_text("#!/bin/sh\nif [ \"$1\" = -c ]; then printf '3.9.0\\n'; exit 0; fi\n"
                                        "exec /bin/sh \"$@\"\n")
        (bin_dir / "mutmut").write_text(FAKE_MUTMUT.replace("#!/bin/sh", "#!%s" % (bin_dir / "mutmut-python"), 1))
        for name in ("mutmut-python", "mutmut"):
            (bin_dir / name).chmod(0o755)
        adapter = MutmutAdapter()
        options = adapter.validate_options({"install": ""}, lambda key, message: self.fail(message))
        profile = type("P", (Profile,), {"options": options, "memory_mib": 2048, "cpu": 2})()
        text = generate(profile, adapter, {"targets": []}, "demo-mutation-20260101-000000-abcd", "mutmut",
                        paths=self.paths)
        (self.root / "run.sh").write_text(text)
        env = dict(os.environ, PATH="%s:%s" % (bin_dir, os.environ["PATH"]), PROGON_FAKE_MUTMUT=str(fixture))
        env.pop("PYTHONPATH", None)
        guarded_run(["sh", str(self.root / "run.sh")], capture_output=True, text=True,
                    timeout=HANG_GUARD_SECONDS, env=env)
        _, _, mutation = adapter.collect(self.root / "results" / "mutmut", options, {"targets": []})
        self.assertEqual({m["id"]: (m["status"], m["file"], m["location"]["start"]["line"])
                          for m in mutation["mutants"]},
                         {n: (status, "calc/core.py", line) for n, (status, line) in MUTMUT_PLACES.items()})
        self.assertNotIn("notes", mutation)  # every mutant has its place, and the channel was on
        # the helper in the runner diffs killed mutants too: the hook gives the killed x_sign__mutmut_3 a fingerprint
        from progon.adapters import place
        adapter.fingerprint(mutation, place.Snapshot(str(self.root / "repo"), "sub"))
        [killed] = [m for m in mutation["mutants"] if m["id"] == "calc.core.x_sign__mutmut_3"]
        self.assertEqual(killed["status"], "Killed")
        found = killed["fingerprint"]
        self.assertEqual((found["fragment"], found["replacement"], found["gaps"]),
                         ("        return 1", "        return 2", []))
        self.assertEqual((found["area"]["kind"], found["area"]["path"], found["position"]),
                         ("function", [], {"line": 2, "whole_lines": True}))

if __name__ == "__main__":
    unittest.main()
