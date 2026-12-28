"""scripts/rollout.sh: one VM drained at a time with the walk's owner token, the wait for its grants, the skip past
--wait, signals, and the stop on a failure.

`ssh` is a double on PATH that answers the server commands from a state file (drain owners as progon-server keeps
them); `sleep` is a double that records its argument and pid; `install.sh` is a double next to a copy of the script.
The pyz are small zip files the script reads its expected versions from.
"""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import progon_server
from tests.support import SERVER_TOML, force_remove
from tests.test_install import build_client_pyz, build_server_pyz

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rollout.sh"
ROOT = "/srv/progon"
GRANT = "0123456789abcdef0123456789abcdef"
OTHER = "kernel-operator"  # the owner of a drain another operator set
SSH_LATENCY_MS = 100       # the time each answer takes on the test's clock
TOKEN = "rollout-test"     # a walk's token, as --resume takes it

FAKE_SSH = r'''#!%(python)s -S
"""ssh [-o OPTION]... HOST COMMAND: answers progon-server commands from the state file, as progon-server would."""
import json, os, sys, time

path = os.environ["FAKE_STATE"]
with open(path) as handle:
    state = json.load(handle)
arguments = sys.argv[1:]
while arguments[0] == "-o":  # ssh options
    arguments = arguments[2:]
host, command = arguments[0], " ".join(arguments[1:])
vm = state["hosts"][host]
words = command.split()
name = words[2]
status = name == "drain" and "--status" in words
state["log"].append("%%s %%s" %% (host, name + (" --status" if status else "")))
with open(os.environ["FAKE_TIMELINE"], "a") as timeline:  # one line per call, with install.sh's, in the order made
    timeline.write(state["log"][-1] + "\n")
owner = words[words.index("--owner") + 1] if "--owner" in words else None
exit_code = 0


def advance(milliseconds):
    """Moves the test's clock (the script's `now`): time passes only as the doubles say, whatever the machine's load."""
    clock = os.environ["FAKE_CLOCK"]
    with open(clock) as handle:
        value = int(handle.read())
    with open(clock + ".ssh", "w") as handle:
        handle.write("%%d\n" %% (value + milliseconds))
    os.replace(clock + ".ssh", clock)


advance(%(latency)d)  # each answer takes this long


def hold(started):
    """Say the step started, and hold it until the test releases it (`release`): what the test does while the step
    runs is done before it ends, however slow the machine. A minute at most, should the test never release it."""
    open(started, "w").close()
    deadline = time.monotonic() + 60
    while not os.path.exists(started + ".release") and time.monotonic() < deadline:
        time.sleep(0.02)


def save():
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(state, handle)
    os.replace(temporary, path)  # the test reads the file while the script runs: never half written


def grant_rows(grants):
    """[grant id, state, deadline, task, lease_remaining_seconds] -> drain --status records."""
    rows = []
    for grant in grants:
        grant = list(grant) + [None] * (5 - len(grant))
        rows.append({"grant_id": grant[0], "state": grant[1], "deadline": grant[2], "task": grant[3] or "unit",
                     "cleanup_pending": False, "lease_remaining_seconds": grant[4]})
    return rows


def drain_answer(grants):
    answer = {"ok": True, "draining": vm["drained"], "reason": vm.get("reason") if vm["drained"] else None,
              "since": "2026-11-28T10:00:00Z" if vm["drained"] else None,
              "owner": vm.get("owner") if vm["drained"] else None,
              "empty": not grants, "live_grants": len(grants), "gc_pending": [], "grants": grant_rows(grants)}
    if vm.get("old_server"):
        del answer["owner"]
    return answer


def refused(code, message, details, exit_with=4):
    global exit_code
    exit_code = exit_with
    return {"ok": False, "error": {"code": code, "message": message, "details": details}}


def other_owner():
    vm.update(drained=True, owner="%(other)s", reason="kernel upgrade")


if status:
    count = state["calls"][host] = state["calls"].get(host, 0) + 1
    if vm.get("status_fails_at") == count:
        save()
        print("ssh: connect to host %%s: Connection timed out" %% host, file=sys.stderr)
        sys.exit(255)
    if vm.get("foreign_at_status") == count:
        other_owner()
    if vm["drained"]:
        polls = state["polls"][host] = state["polls"].get(host, 0) + 1
        if vm.get("foreign_at_poll") == polls:
            other_owner()
        if vm.get("lifted_at_poll") == polls:
            vm["drained"] = False
    if not vm["drained"]:
        grants = vm.get("before", [])
    elif "polls" in vm:
        grants = vm["polls"].pop(0) if vm["polls"] else []
        if not grants and vm.get("empty_delay"):
            advance(int(vm["empty_delay"] * 1000))  # the empty answer comes late
    elif vm.get("finished_grant"):
        grants = [["%(grant)s", "exited", "2026-11-28T10:00:00Z"]]
    elif vm.get("live_polls", 0) != 0:
        vm["live_polls"] -= 1
        grants = [["%(grant)s", "running", "2026-11-28T10:00:00Z", "unit", 60]]
    else:
        grants = []
    answer = drain_answer(grants)
elif name == "status":
    if vm.get("status_fails"):
        answer = refused("internal_error", "server configuration unreadable", {}, 12)
    elif vm.get("status_not_ok"):
        answer = {"ok": False}  # exit 0 all the same
    else:
        answer = {"ok": True, "draining": {"reason": vm.get("reason"), "since": "t"} if vm["drained"] else None}
elif name == "drain":
    if "--reason 'rolling update'" not in command:
        sys.exit("unquoted reason: " + command)
    if vm.get("foreign_on_drain"):
        other_owner()  # another operator drained it between the check and this drain
    if vm.get("drain_lost") == "before":  # the connection broke before the server got the request
        save()
        print("ssh: connection reset by peer", file=sys.stderr)
        sys.exit(255)
    if vm["drained"] and vm.get("owner") != owner:
        answer = refused("drain_owned", "drain refused", {"owner": vm.get("owner"), "requested_owner": owner})
    else:
        if any(other.get("drained") and other.get("owner") == owner
               for other_host, other in state["hosts"].items() if other_host != host):
            state["violations"].append("two VMs drained by one walk")
        vm.update(drained=True, owner=owner, reason="rolling update")
        answer = drain_answer([])
        if vm.get("drain_lost") == "after":  # written, but the answer never came back
            save()
            print("ssh: connection reset by peer", file=sys.stderr)
            sys.exit(255)
elif name == "undrain":
    if vm.get("undrain_hold"):
        hold(os.environ["FAKE_UNDRAIN_STARTED"])
    if vm.get("steal_on_undrain"):
        other_owner()  # replaced after the last poll, just before this undrain
    if vm.get("force_lifted_on_undrain"):
        vm["drained"] = False  # someone lifted it with --force meanwhile
    if vm.get("undrain_fails"):
        save()
        print("ssh: connection reset by peer", file=sys.stderr)
        sys.exit(255)
    if not vm["drained"]:
        answer = {"ok": True, "draining": False, "was_draining": False, "owner": None}
    elif vm.get("owner") != owner:
        answer = refused("drain_owned", "undrain refused", {"owner": vm.get("owner"), "requested_owner": owner})
    else:
        vm["drained"] = False
        answer = {"ok": True, "draining": False, "was_draining": True, "owner": owner}
elif name == "hello":
    if vm.get("hello_hold"):
        hold(os.environ["FAKE_HELLO_STARTED"])
    answer = {"ok": True, "protocol": 1, "server_version": vm.get("server_version", state["server_version"]),
              "client_version": state["client_version"]}
else:
    sys.exit("unexpected command: " + command)
save()
print(json.dumps(answer))
sys.exit(exit_code)
'''

# The wait's sleep takes no time and moves the test's clock by its seconds; with FAKE_SLEEP_REAL it sleeps, for the
# tests that signal a walk while it waits.
FAKE_SLEEP = '''#!/bin/sh
echo "$1" >> "$FAKE_SLEEPS"
if [ -n "${FAKE_SLEEP_REAL:-}" ]; then
    echo $$ > "$FAKE_SLEEP_PID.tmp" && mv "$FAKE_SLEEP_PID.tmp" "$FAKE_SLEEP_PID"
    exec %(sleep)s "$@"
fi
read -r now < "$FAKE_CLOCK"
echo $(( now + $1 * 1000 )) > "$FAKE_CLOCK.sleep" && mv "$FAKE_CLOCK.sleep" "$FAKE_CLOCK"
'''

# The script's clock (`now`, its own python3 command) reads the test's clock; every other python3 is python.
FAKE_PYTHON3 = '''#!/bin/sh
if [ "$#" -eq 2 ] && [ "$1" = -c ] && [ "$2" = "$FAKE_NOW_CODE" ]; then
    IFS= read -r now < "$FAKE_CLOCK" || exit 1
    printf '%%s\\n' "$now"
    exit 0
fi
exec %(python)s -S "$@"
'''

# With FAKE_INSTALL_HOLD the install says it started and holds until the test releases it (see `hold`).
FAKE_INSTALL = '''#!/bin/sh
if [ -n "${FAKE_INSTALL_HOLD:-}" ]; then
    : > "$FAKE_INSTALL_STARTED"
    n=0
    while [ ! -e "$FAKE_INSTALL_STARTED.release" ] && [ "$n" -lt 1200 ]; do
        "$FAKE_REAL_SLEEP" 0.05
        n=$((n + 1))
    done
fi
echo "install $*" >> "$FAKE_INSTALLS"
echo "$1 install" >> "$FAKE_TIMELINE"
[ "$1" != "${FAKE_INSTALL_FAILS:-}" ]
'''


def now_code():
    """The python3 code of the script's `now`, for the python3 double to tell it from the script's other python3."""
    match = re.search(r"^now\(\) \{\n    python3 -c '([^']+)'", SCRIPT.read_text(), re.MULTILINE)
    if match is None:
        raise AssertionError("rollout.sh has no `now() { python3 -c '...' }`: the test's clock cannot replace it")
    return match.group(1)


def release(started):
    """Let a double held at `started` (`hold`) go on: the test has sent what it sends while the step runs."""
    started.with_name(started.name + ".release").touch()


def row(grant_id, state, deadline, task="unit"):
    """A grant line of a waiting block as `waiting_blocks` reads it."""
    return grant_id, task, state, deadline


def alive(pid):
    """Whether process `pid` runs (a zombie does not)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


@unittest.skipUnless(shutil.which("sh") and shutil.which("sleep"), "needs sh and sleep")
class RolloutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = Path(tempfile.mkdtemp(prefix="progon-rollout-pyz-"))
        cls.addClassCleanup(force_remove, base)
        stage = base / "stage"
        stage.mkdir()
        cls.server_fixture = base / "progon-server.pyz"
        # Every walk starts the real server package. Zip imports can use sibling bytecode compiled once here.
        build_server_pyz(cls.server_fixture, stage, precompile=True)

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="progon-rollout-test-"))
        self.addCleanup(force_remove, self.base)
        scripts = self.base / "scripts"
        scripts.mkdir()
        shutil.copy(SCRIPT, scripts / "rollout.sh")
        (scripts / "install.sh").write_text(FAKE_INSTALL)
        (scripts / "install.sh").chmod(0o644)  # as downloaded from a release: not executable
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        (bin_dir / "ssh").write_text(FAKE_SSH % {"python": sys.executable, "grant": GRANT, "other": OTHER,
                                                 "latency": SSH_LATENCY_MS})
        (bin_dir / "sleep").write_text(FAKE_SLEEP % {"sleep": shutil.which("sleep")})
        (bin_dir / "python3").write_text(FAKE_PYTHON3 % {"python": sys.executable})
        for double in ("ssh", "sleep", "python3"):
            (bin_dir / double).chmod(0o755)
        self.clock = self.base / "clock"
        self.clock.write_text("1000000\n")  # ms; only the doubles move it
        self.server_pyz, self.client_pyz = self.base / "progon-server.pyz", self.base / "progon.pyz"
        shutil.copyfile(self.server_fixture, self.server_pyz)
        build_client_pyz(self.client_pyz)
        for name in ("vm1.toml", "vm2.toml"):
            (self.base / name).write_text(SERVER_TOML)
        self.state_path = self.base / "state.json"
        self.write_state({"vm1": {"drained": False}, "vm2": {"drained": False}})
        self.installs = self.base / "installs.log"
        self.sleeps = self.base / "sleeps.log"
        self.sleep_pid = self.base / "sleep.pid"
        self.undrain_started = self.base / "undrain.started"
        self.install_started = self.base / "install.started"
        self.hello_started = self.base / "hello.started"
        self.timeline = self.base / "timeline.log"
        self.env = dict(os.environ, PATH="%s%s%s" % (bin_dir, os.pathsep, os.environ.get("PATH", "")),
                        FAKE_STATE=str(self.state_path), FAKE_INSTALLS=str(self.installs),
                        FAKE_SLEEPS=str(self.sleeps), FAKE_SLEEP_PID=str(self.sleep_pid),
                        FAKE_UNDRAIN_STARTED=str(self.undrain_started), FAKE_INSTALL_STARTED=str(self.install_started),
                        FAKE_HELLO_STARTED=str(self.hello_started), FAKE_TIMELINE=str(self.timeline),
                        FAKE_CLOCK=str(self.clock), FAKE_NOW_CODE=now_code(), FAKE_REAL_SLEEP=shutil.which("sleep"))
        self.env.pop("FAKE_SLEEP_REAL", None)
        self.waiting_env = dict(self.env, FAKE_SLEEP_REAL="1")  # a walk signalled while it waits sleeps for real

    def write_state(self, hosts):
        for path in (self.base / "installs.log", self.base / "sleeps.log", self.base / "sleep.pid",
                     self.base / "undrain.started", self.base / "install.started", self.base / "hello.started",
                     self.base / "undrain.started.release", self.base / "install.started.release",
                     self.base / "hello.started.release", self.base / "timeline.log"):
            if path.exists():
                path.unlink()
        temporary = self.state_path.with_suffix(".new")
        temporary.write_text(json.dumps({"hosts": hosts, "log": [], "violations": [], "calls": {}, "polls": {},
                                         "server_version": progon_server.server_version(),
                                         "client_version": "9.9.9"}))
        os.replace(temporary, self.state_path)

    def state(self):
        return json.loads(self.state_path.read_text())

    def argv(self, *arguments, wait="60", poll="0", options=()):
        """The script's command line; without `arguments`, the walk over vm1 and vm2."""
        argv = ["sh", str(self.base / "scripts" / "rollout.sh"), "--wait", wait, "--poll", poll, *options,
                "--client-pyz", str(self.client_pyz), "--server-pyz", str(self.server_pyz), *arguments]
        if not arguments:
            argv += [ROOT, "vm1", str(self.base / "vm1.toml"), "vm2", str(self.base / "vm2.toml")]
        return argv

    def run_script(self, *arguments, wait="60", poll="0", options=(), **env):
        argv = self.argv(*arguments, wait=wait, poll=poll, options=options)
        process = subprocess.Popen(argv, env=dict(self.env, **env), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=120)
        except BaseException as exc:
            # A double can inherit a pipe from the shell. End the whole walk even when communication is interrupted.
            try:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired) as cleanup:
                exc.add_note(f"rollout process group cleanup failed: {cleanup}")
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            calls = self.timeline.read_text() if self.timeline.exists() else ""
            notes = "".join(f"{note}\n" for note in getattr(exc, "__notes__", ()))
            self.fail(f"rollout timed out after {exc.timeout}s\n{notes}calls:\n{calls}\n"
                      f"stdout: {exc.stdout!r}\nstderr: {exc.stderr!r}")
        finally:
            process.stdout.close()
            process.stderr.close()
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)

    def install_lines(self):
        return self.installs.read_text().splitlines() if self.installs.exists() else []

    def test_an_interrupted_communication_reaps_the_rollout_group(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1}, "vm2": {"drained": False}})
        processes = []

        def cleanup(process):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=10)

        def interrupt(process, *, timeout):
            processes.append(process)
            self.addCleanup(cleanup, process)
            self.wait_for(self.sleep_pid)
            raise KeyboardInterrupt

        with mock.patch.object(subprocess.Popen, "communicate", interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_script(wait="3600", poll="600", FAKE_SLEEP_REAL="1")
        [process] = processes
        self.assertIsNotNone(process.poll())
        sleeper = int(self.sleep_pid.read_text())
        deadline = time.monotonic() + 10
        while alive(sleeper) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(sleeper))

    def installed(self):
        return [line.split()[1] for line in self.install_lines()]

    def calls(self, host):
        return [line.split(" ", 1)[1] for line in self.state()["log"] if line.split(" ", 1)[0] == host]

    def waiting_blocks(self, stdout):
        """[(host, [(grant id, task, state, deadline)...] sorted)] of each `waiting for N grant(s)` block the script
        printed, in order; N must be the number of grant lines under it."""
        blocks, counts = [], []
        for line in stdout.splitlines():
            if ": waiting for " in line:
                blocks.append((line.split(":")[0], []))
                counts.append(int(line.split(": waiting for ")[1].split()[0]))
            elif line.startswith("  ") and blocks:
                grant_id, task, state, deadline = line.split()
                blocks[-1][1].append((grant_id, task.split("=")[1], state.split("=")[1], deadline.split("=")[1]))
        self.assertEqual(counts, [len(grants) for _, grants in blocks])
        return [(host, sorted(grants)) for host, grants in blocks]

    # -- the walk ------------------------------------------------------------------------------------------------

    def test_each_vm_is_drained_emptied_installed_checked_and_undrained_in_turn(self):
        self.write_state({"vm1": {"drained": False, "live_polls": 2}, "vm2": {"drained": False}})
        completed = self.run_script()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        state = self.state()
        timeline = self.timeline.read_text().splitlines()  # ssh calls and installs, in the order they were made
        # the order at the boundaries that matter: every VM checked before the first drain; on each VM the install
        # while its drain holds, after a look at its grants, then the version checks, then the undrain; the next VM
        # drained only after that
        self.assertEqual(timeline[:2], ["vm1 drain --status", "vm2 drain --status"])
        for host in ("vm1", "vm2"):
            calls = [line for line in timeline[2:] if line.startswith(host + " ")]
            order = [calls.index(host + " " + c) for c in ("drain", "install", "hello", "status", "undrain")]
            self.assertEqual(order, sorted(order), calls)
            self.assertIn(host + " drain --status", calls[order[0]:order[1]])
        self.assertLess(timeline.index("vm1 undrain"), timeline.index("vm2 drain"))
        self.assertEqual(state["violations"], [])
        self.assertEqual(self.install_lines(), [
            "install vm1 %s %s %s %s" % (ROOT, self.base / "vm1.toml", self.client_pyz, self.server_pyz),
            "install vm2 %s %s %s %s" % (ROOT, self.base / "vm2.toml", self.client_pyz, self.server_pyz)])
        self.assertIn(GRANT, completed.stdout)
        self.assertFalse(any(vm["drained"] for vm in state["hosts"].values()))

    def test_each_walk_drains_with_its_own_token(self):
        tokens = []
        for _ in range(2):
            self.write_state({"vm1": {"drained": False, "lifted_at_poll": 1}})  # stops with vm1 as it was drained
            self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"))
            tokens.append(self.state()["hosts"]["vm1"]["owner"])
        self.assertTrue(all(token.startswith("rollout-") for token in tokens), tokens)
        self.assertNotEqual(tokens[0], tokens[1])

    def test_a_failure_after_the_drain_stops_the_walk_and_leaves_that_vm_drained_by_the_walk(self):
        cases = {
            "install.sh fails": ({}, {"FAKE_INSTALL_FAILS": "vm1"}, ["vm1"]),
            "hello names another version": ({"server_version": "0.0.1"}, {}, ["vm1"]),
            "status refuses after the install": ({"status_fails": True}, {}, ["vm1"]),
            "status answers not ok after the install": ({"status_not_ok": True}, {}, ["vm1"]),
            "the undrain past --wait fails": ({"live_polls": -1, "undrain_fails": True}, {}, []),
            "the undrain after the install fails": ({"undrain_fails": True}, {}, ["vm1"]),
        }
        for case, (vm1, env, installed) in cases.items():
            with self.subTest(case):
                self.write_state({"vm1": dict({"drained": False}, **vm1), "vm2": {"drained": False}})
                completed = self.run_script(wait="0" if vm1.get("live_polls") else "60", **env)
                self.assertEqual(completed.returncode, 1, completed.stderr)
                vm = self.state()["hosts"]["vm1"]
                self.assertTrue(vm["drained"])
                self.assertTrue(vm["owner"].startswith("rollout-"))
                self.assertIn(vm["owner"], completed.stderr)  # the token to resume with, or to undrain
                self.assertEqual(self.calls("vm2"), ["drain --status"])
                self.assertEqual(self.installed(), installed)

    def test_a_drain_lifted_or_replaced_by_someone_else_stops_the_walk_and_is_left_as_it_is(self):
        cases = {  # vm1, (drained, owner) expected after, installed
            "lifted during the wait": ({"lifted_at_poll": 2, "live_polls": 3}, (False, None), []),
            "replaced during the wait": ({"foreign_at_poll": 2, "live_polls": 3}, (True, OTHER), []),
            "replaced before the undrain past --wait": ({"live_polls": -1, "steal_on_undrain": True}, (True, OTHER), []),
            "lifted before the undrain past --wait": ({"live_polls": -1, "force_lifted_on_undrain": True},
                                                      (False, None), []),
            "replaced before the undrain after the install": ({"steal_on_undrain": True}, (True, OTHER), ["vm1"]),
        }
        for case, (vm1, (drained, owner), installed) in cases.items():
            with self.subTest(case):
                self.write_state({"vm1": dict({"drained": False}, **vm1), "vm2": {"drained": False}})
                completed = self.run_script(wait="0" if vm1.get("live_polls") == -1 else "60")
                self.assertEqual(completed.returncode, 1, completed.stderr)
                vm = self.state()["hosts"]["vm1"]
                self.assertEqual(vm["drained"], drained)
                if drained:
                    self.assertEqual(vm["owner"], owner)
                self.assertEqual(self.calls("vm2"), ["drain --status"])
                self.assertEqual(self.installed(), installed)

    def test_a_finished_grant_is_not_waited_for(self):
        # Its run is over (`exited`, the results not fetched): no container runs, and the install touches no runs/.
        self.write_state({"vm1": {"drained": False, "finished_grant": True}, "vm2": {"drained": False}})
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.installed(), ["vm1", "vm2"])

    def test_the_wait_never_sleeps_past_its_deadline(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1}})
        completed = self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"), wait="3", poll="600")
        self.assertEqual(completed.returncode, 1, completed.stderr)
        sleeps = [int(line) for line in self.sleeps.read_text().split()] if self.sleeps.exists() else []
        self.assertTrue(sleeps and all(seconds <= 3 for seconds in sleeps), sleeps)

    def test_wait_and_poll_with_leading_zeros_are_decimal(self):
        # 010 is ten seconds (shell arithmetic reads it as octal 8), and 08 is eight (not a shell error).
        self.write_state({"vm1": {"drained": False, "live_polls": 1}})
        completed = self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"), wait="010", poll="600")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertGreaterEqual(int(self.sleeps.read_text().split()[0]), 8)  # octal 010 would give 7 at most
        self.write_state({"vm1": {"drained": False, "live_polls": 1}})
        completed = self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"), wait="60", poll="08")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.sleeps.read_text().split(), ["8"])

    def test_an_empty_answer_after_the_wait_does_not_count_except_the_first(self):
        A = "a" * 32
        cases = (  # (vm1, --wait, installed)
            ({"polls": [[[A, "running", "t"]]], "empty_delay": 3}, "1", False),  # empty, but 3 s after a 1 s wait
            ({"polls": [[[A, "running", "t"]]], "empty_delay": 3}, "30", True),
            ({"polls": [], "empty_delay": 3}, "1", False),  # the first answer too, with a --wait above 0
            ({"polls": [], "empty_delay": 1.5}, "1", False),  # less than a second late is late
            ({"polls": [], "empty_delay": 1.5}, "5", True),
            ({"polls": [[[A, "running", "t"]]], "empty_delay": 1.5}, "6", True),  # the second answer, in time
            ({"polls": [], "empty_delay": 2}, "0", True),  # --wait 0: the first answer is the check of an empty VM
        )
        for vm1, wait, installed in cases:
            with self.subTest(wait=wait, vm1=vm1):
                self.write_state({"vm1": dict({"drained": False}, **vm1)})
                completed = self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"), wait=wait)
                self.assertEqual(completed.returncode, 0 if installed else 1, completed.stderr)
                self.assertEqual(self.installed(), ["vm1"] if installed else [])
                self.assertFalse(self.state()["hosts"]["vm1"]["drained"])

    # -- the grants waited for --------------------------------------------------------------------------------

    def test_the_wait_names_the_grants_it_waits_for(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1}, "vm2": {"drained": False}})
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("%s task=unit state=running" % GRANT, completed.stdout)
        self.assertEqual(self.installed(), ["vm2"])  # vm1 skipped, not installed

    def test_the_grants_waited_for_are_printed_again_only_when_their_ids_or_states_change(self):
        A, B, C = "a" * 32, "b" * 32, "c" * 32
        t1, t2, t3 = "2026-11-28T10:00:00Z", "2026-11-28T10:05:00Z", "2026-11-28T10:10:00Z"
        cases = {
            # name: (polls of vm1, the blocks expected: [[(id, state, deadline[, task])...]...]; task "unit" if none)
            "equal answers in a row": ([[[A, "running", t1]]] * 3, [[(A, "running", t1)]]),
            "the state of the second grant only": (
                [[[A, "running", t1], [B, "offered", t1]]] * 2 + [[[A, "running", t1], [B, "running", t1]]],
                [[(A, "running", t1), (B, "offered", t1)], [(A, "running", t1), (B, "running", t1)]]),
            "another grant, the same count": (
                [[[A, "running", t1], [B, "running", t1]], [[A, "running", t1], [C, "running", t1]]],
                [[(A, "running", t1), (B, "running", t1)], [(A, "running", t1), (C, "running", t1)]]),
            "the same grants in another order": (
                [[[A, "running", t1], [B, "running", t1]], [[B, "running", t1], [A, "running", t1]]],
                [[(A, "running", t1), (B, "running", t1)]]),
            "a deadline extended, then the run started": (
                [[[A, "offered", t1]], [[A, "offered", t2]], [[A, "running", t3]]],
                [[(A, "offered", t1)], [(A, "running", t3)]]),
            "a finished grant appears beside the same awaited one": (
                [[[A, "running", t1]], [[A, "running", t1], [B, "exited", t1]]], [[(A, "running", t1)]]),
            "one grant of two ends": (
                [[[A, "running", t1, "unit"], [B, "running", t1, "integ"]], [[A, "running", t1, "unit"]]],
                [[(A, "running", t1, "unit"), (B, "running", t1, "integ")], [(A, "running", t1, "unit")]]),
            "a grant added, then one removed": (
                [[[A, "running", t1]], [[A, "running", t1], [B, "offered", t1, "e2e"]], [[B, "offered", t1, "e2e"]]],
                [[(A, "running", t1)], [(A, "running", t1), (B, "offered", t1, "e2e")], [(B, "offered", t1, "e2e")]]),
        }
        for case, (polls, expected) in cases.items():
            with self.subTest(case):
                self.write_state({"vm1": {"drained": False, "polls": polls}})
                completed = self.run_script(ROOT, "vm1", str(self.base / "vm1.toml"))
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(self.waiting_blocks(completed.stdout),
                                 [("vm1", sorted(row(*grant) for grant in block)) for block in expected])

    def test_each_vm_starts_its_own_wait_list(self):
        A, t1 = "a" * 32, "2026-11-28T10:00:00Z"
        for case, vm1_polls in (("vm1 empty at once", []), ("vm1 waits for the same grant", [[[A, "running", t1]]])):
            with self.subTest(case):
                self.write_state({"vm1": {"drained": False, "polls": list(vm1_polls)},
                                  "vm2": {"drained": False, "polls": [[[A, "running", t1]]] * 2}})
                completed = self.run_script()
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(self.waiting_blocks(completed.stdout),
                                 [("vm1", [row(A, "running", t1)])] * len(vm1_polls) + [("vm2", [row(A, "running", t1)])])
                self.assertEqual(self.installed(), ["vm1", "vm2"])

    # -- past --wait, signals, leases -------------------------------------------------------------------------

    def test_past_the_wait_its_own_drain_is_lifted_the_vm_skipped_and_the_walk_goes_on(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1}, "vm2": {"drained": False}})
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 1, completed.stderr)
        state = self.state()
        self.assertFalse(state["hosts"]["vm1"]["drained"])
        self.assertIn("undrain", self.calls("vm1"))
        self.assertEqual(self.installed(), ["vm2"])
        self.assertIn("vm1", completed.stderr)
        self.assertEqual(state["violations"], [])

    def start(self, vm1):
        """The walk over vm1 and vm2 waiting for vm1's grants (--poll 600), once its sleep double runs."""
        self.write_state({"vm1": dict({"drained": False, "live_polls": -1}, **vm1), "vm2": {"drained": False}})
        process = subprocess.Popen(self.argv(wait="3600", poll="600"), env=self.waiting_env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 60
        while not self.sleep_pid.exists():
            if time.monotonic() > deadline or process.poll() is not None:
                process.kill()
                self.fail("the walk did not reach its wait: %s" % (process.communicate(timeout=10),))
            time.sleep(0.05)
        sleeper = int(self.sleep_pid.read_text())
        self.addCleanup(lambda: alive(sleeper) and os.kill(sleeper, signal.SIGKILL))
        return process, sleeper

    def test_a_signal_while_it_waits_lifts_its_own_drain_and_ends_the_walk(self):
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signal_number.name):
                process, sleeper = self.start({})
                process.send_signal(signal_number)
                _, stderr = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 1, stderr)
                self.assertFalse(self.state()["hosts"]["vm1"]["drained"])
                self.assertEqual(self.calls("vm2"), ["drain --status"])
                self.assertEqual(self.installed(), [])
                self.assertFalse(alive(sleeper))  # the wait ended at once, its sleep with it

    def wait_for(self, path):
        deadline = time.monotonic() + 60
        while not path.exists():
            if time.monotonic() > deadline:
                self.fail("%s did not appear" % path.name)
            time.sleep(0.05)

    def test_a_signal_to_the_process_group_does_not_cut_the_undrain_short(self):
        # Ctrl+C reaches the whole group, the undrain's ssh with it.
        for phase, vm1, wait, poll in (("past --wait", {"live_polls": -1, "undrain_hold": True}, "0", "0"),
                                       ("interrupted wait", {"live_polls": -1, "undrain_hold": True}, "3600", "600")):
            for signal_number in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(phase=phase, signal=signal_number.name):
                    self.write_state({"vm1": dict({"drained": False}, **vm1), "vm2": {"drained": False}})
                    process = subprocess.Popen(self.argv(wait=wait, poll=poll), env=self.waiting_env,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                               start_new_session=True)
                    self.addCleanup(lambda p=process: p.poll() is None and p.kill())
                    if phase == "interrupted wait":
                        self.wait_for(self.sleep_pid)
                        os.killpg(process.pid, signal_number)
                    self.wait_for(self.undrain_started)
                    os.killpg(process.pid, signal_number)
                    release(self.undrain_started)
                    _, stderr = process.communicate(timeout=60)
                    self.assertEqual(process.returncode, 1, stderr)
                    self.assertFalse(self.state()["hosts"]["vm1"]["drained"])
                    self.assertEqual(self.calls("vm2"), ["drain --status"])  # the walk ended after the undrain
                    self.assertEqual(self.installed(), [])

    def test_a_signal_during_the_undrain_past_the_wait_ends_the_walk_after_it(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1, "undrain_hold": True}, "vm2": {"drained": False}})
        process = subprocess.Popen(self.argv(wait="0"), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.wait_for(self.undrain_started)
        process.send_signal(signal.SIGTERM)
        release(self.undrain_started)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        self.assertFalse(self.state()["hosts"]["vm1"]["drained"])
        self.assertEqual(self.calls("vm2"), ["drain --status"])

    def test_a_signal_during_the_install_lets_it_end_and_leaves_the_vm_drained(self):
        self.write_state({"vm1": {"drained": False}, "vm2": {"drained": False}})
        process = subprocess.Popen(self.argv(), env=dict(self.env, FAKE_INSTALL_HOLD="1"), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.wait_for(self.install_started)
        process.send_signal(signal.SIGTERM)
        release(self.install_started)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        vm = self.state()["hosts"]["vm1"]
        self.assertTrue(vm["drained"])
        self.assertIn(vm["owner"], stderr)  # the token to resume with
        self.assertEqual(self.installed(), ["vm1"])  # the install ran to its end
        self.assertNotIn("undrain", self.calls("vm1"))
        self.assertEqual(self.calls("vm2"), ["drain --status"])

    def test_a_signal_during_the_checks_after_the_install_stops_before_the_next_one(self):
        self.write_state({"vm1": {"drained": False, "hello_hold": True}, "vm2": {"drained": False}})
        process = subprocess.Popen(self.argv(), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        self.wait_for(self.hello_started)
        process.send_signal(signal.SIGTERM)
        release(self.hello_started)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        vm = self.state()["hosts"]["vm1"]
        self.assertTrue(vm["drained"])
        self.assertIn(vm["owner"], stderr)
        calls = self.calls("vm1")
        self.assertEqual(calls[-1], "hello")  # neither status nor the undrain after it
        self.assertEqual(self.calls("vm2"), ["drain --status"])

    def test_a_second_signal_does_not_cut_the_undrain_short(self):
        process, _ = self.start({"undrain_hold": True})
        process.send_signal(signal.SIGTERM)
        self.wait_for(self.undrain_started)
        process.send_signal(signal.SIGTERM)
        release(self.undrain_started)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        self.assertFalse(self.state()["hosts"]["vm1"]["drained"])

    def test_a_signal_leaves_a_drain_that_is_not_the_walks_any_more(self):
        process, _ = self.start({})
        state = self.state()
        state["hosts"]["vm1"].update(owner=OTHER, reason="kernel upgrade")  # replaced while the walk sleeps
        temporary = self.state_path.with_suffix(".new")
        temporary.write_text(json.dumps(state))
        os.replace(temporary, self.state_path)
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 1, stderr)
        vm = self.state()["hosts"]["vm1"]
        self.assertEqual((vm["drained"], vm["owner"]), (True, OTHER))

    def test_a_vm_whose_running_lease_outlasts_the_wait_is_skipped_without_a_drain(self):
        A, B = "a" * 32, "b" * 32
        cases = (  # (grants of vm1 before the drain, --wait, skipped)
            ([[A, "running", "t", "unit", 1800]], "600", True),
            ([[A, "running", "t", "unit", 600]], "600", False),  # ends within the wait: "more than" --wait skips
            ([[A, "running", "t", "unit", 601]], "600", True),
            ([[A, "exited", "t", "unit", 1800]], "600", False),  # its run is over, whatever its lease
            ([[A, "running", "t", "unit", None]], "600", False),  # no lease told: waited for as any grant
            ([[A, "running", "t", "unit", "1800"]], "600", False),
            ([[A, "running", "t", "unit", 1800]], "3600", False),  # the same lease ends within a longer wait
            ([[A, "running", "t", "unit", 10], [B, "running", "t", "unit", 1800]], "600", True),  # not only the first
            ([[A, "offered", "t", "unit", None]], "600", False),  # not started: no lease yet
            ([[A, "exited", "t", "unit", None]], "600", False),
        )
        for before, wait, skipped in cases:
            with self.subTest(before=before, wait=wait):
                self.write_state({"vm1": {"drained": False, "before": before}, "vm2": {"drained": False}})
                completed = self.run_script(wait=wait)
                self.assertEqual(completed.returncode, 1 if skipped else 0, completed.stderr)
                self.assertEqual("drain" in self.calls("vm1"), not skipped)
                self.assertEqual(self.installed(), ["vm2"] if skipped else ["vm1", "vm2"])
                self.assertFalse(any(vm["drained"] for vm in self.state()["hosts"].values()))

    # -- drains of others and resuming ----------------------------------------------------------------------------

    def test_a_vm_drained_by_someone_else_stops_the_walk_before_anything_changes(self):
        both, first = ["vm1 drain --status", "vm2 drain --status"], ["vm1 drain --status"]
        options = {"the first VM, by another walk with the same reason": ("--resume", TOKEN),
                   "the second VM, by the walk resumed": ("--resume", TOKEN),
                   "the first VM, by another token than --resume": ("--resume", "rollout-other")}
        cases = {  # hosts, the calls made: the check of each VM up to the first refused
            "the first VM, by another walk with the same reason": (
                {"vm1": {"drained": True, "owner": "rollout-else", "reason": "rolling update"},
                 "vm2": {"drained": False}}, first),
            "the second VM, by the walk resumed": ({"vm1": {"drained": False},
                                                    "vm2": {"drained": True, "owner": TOKEN}}, both),
            "the first VM, by another token than --resume": ({"vm1": {"drained": True, "owner": TOKEN},
                                                              "vm2": {"drained": False}}, first),
            "the second VM": ({"vm1": {"drained": False}, "vm2": {"drained": True, "owner": OTHER}}, both),
            "the first VM": ({"vm1": {"drained": True, "owner": OTHER, "reason": "kernel upgrade"},
                              "vm2": {"drained": False}}, first),
            "the first VM, by a walk not resumed": ({"vm1": {"drained": True, "owner": TOKEN},
                                                     "vm2": {"drained": False}}, first),
            "a server without drain owners": ({"vm1": {"drained": False}, "vm2": {"drained": False, "old_server": True}},
                                              both),
        }
        for case, (hosts, calls) in cases.items():
            with self.subTest(case):
                self.write_state(hosts)
                completed = self.run_script(options=options.get(case, ()))
                self.assertEqual(completed.returncode, 1, completed.stderr)
                state = self.state()
                self.assertEqual(state["log"], calls)
                self.assertEqual(state["hosts"], hosts)

    def test_a_drain_by_someone_else_that_appears_before_the_walks_own_is_left(self):
        cases = {
            "seen by the lease check": {"foreign_at_status": 2},
            "refused to the walk's drain": {"foreign_on_drain": True},
        }
        for case, vm1 in cases.items():
            with self.subTest(case):
                self.write_state({"vm1": dict({"drained": False}, **vm1), "vm2": {"drained": False}})
                completed = self.run_script()
                self.assertEqual(completed.returncode, 1, completed.stderr)
                vm = self.state()["hosts"]["vm1"]
                self.assertEqual((vm["drained"], vm["owner"]), (True, OTHER))
                self.assertNotIn("undrain", self.calls("vm1"))
                self.assertEqual(self.calls("vm2"), ["drain --status"])
                self.assertEqual(self.installed(), [])

    def test_a_failure_before_the_drain_changes_nothing_and_names_no_undrain(self):
        cases = {"the lease check fails": {"status_fails_at": 2}, "the drain gets no answer": {"drain_lost": "before"}}
        for case, vm1 in cases.items():
            with self.subTest(case):
                self.write_state({"vm1": dict({"drained": False}, **vm1), "vm2": {"drained": False}})
                completed = self.run_script()
                self.assertEqual(completed.returncode, 1, completed.stderr)
                self.assertFalse(self.state()["hosts"]["vm1"]["drained"])
                self.assertNotIn("undrain", self.calls("vm1"))
                self.assertEqual(self.calls("vm2"), ["drain --status"])
                self.assertEqual(self.installed(), [])
                if case == "the lease check fails":
                    self.assertNotIn("undrain", completed.stderr)  # nothing of the walk to lift
                else:  # what to do hangs on what `drain --status` shows: the walk's token
                    self.assertRegex(completed.stderr, r"drain --status.*owner rollout-[0-9a-f]{16}")

    def test_a_drain_written_but_unanswered_names_the_token_to_look_for(self):
        self.write_state({"vm1": {"drained": False, "drain_lost": "after"}, "vm2": {"drained": False}})
        completed = self.run_script()
        self.assertEqual(completed.returncode, 1, completed.stderr)
        vm = self.state()["hosts"]["vm1"]
        self.assertTrue(vm["drained"])
        self.assertRegex(completed.stderr, r"drain --status.*owner " + vm["owner"])
        self.assertEqual(self.calls("vm2"), ["drain --status"])
        self.assertEqual(self.installed(), [])

    def test_resume_takes_over_the_drain_of_the_walk_it_names_without_a_lease_check(self):
        long = [["a" * 32, "running", "t", "unit", 99999]]
        # the check before the walk reads the first answer; a lease check would read the second, and skip the VM
        self.write_state({"vm1": {"drained": True, "owner": TOKEN, "reason": "rolling update",
                                  "polls": [long, long, []]},
                          "vm2": {"drained": False}})
        completed = self.run_script(options=("--resume", TOKEN))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.installed(), ["vm1", "vm2"])

    def test_resume_takes_over_the_drain_of_the_walk_it_names(self):
        self.write_state({"vm1": {"drained": True, "owner": TOKEN, "reason": "rolling update"},
                          "vm2": {"drained": False}})
        completed = self.run_script(options=("--resume", TOKEN))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        state = self.state()
        self.assertEqual(self.installed(), ["vm1", "vm2"])
        self.assertEqual(state["violations"], [])
        self.assertFalse(any(vm["drained"] for vm in state["hosts"].values()))
        self.assertEqual(state["hosts"]["vm2"]["owner"], TOKEN)  # the whole walk goes on with that token

    # -- refusals before anything changes -------------------------------------------------------------------------

    def test_a_pyz_that_does_not_start_changes_nothing(self):
        for case, content in (("not a zip", b"not a zip at all"),
                              ("a version but no entry point", None)):
            with self.subTest(case):
                if content is None:
                    build_client_pyz(self.client_pyz, main=False)
                else:
                    self.client_pyz.write_bytes(content)
                completed = self.run_script()
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertIn(str(self.client_pyz), completed.stderr)
                self.assertEqual(self.state()["log"], [])

    def test_an_ipv6_host_in_brackets_reaches_ssh_bare_and_install_sh_as_given(self):
        self.write_state({"tester@2001:db8::10": {"drained": False}})
        completed = self.run_script(ROOT, "tester@[2001:db8::10]", str(self.base / "vm1.toml"))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("tester@2001:db8::10 undrain", self.state()["log"])
        self.assertEqual(self.install_lines(), ["install tester@[2001:db8::10] %s %s %s %s" % (
            ROOT, self.base / "vm1.toml", self.client_pyz, self.server_pyz)])

    def test_a_server_toml_the_server_refuses_stops_the_walk_before_any_drain(self):
        (self.base / "vm2.toml").write_text(SERVER_TOML.split("[reserve]")[0])  # the last VM's file is bad
        completed = self.run_script()
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("server configuration", completed.stderr)
        self.assertEqual(self.state()["log"], [])

    def test_bad_arguments_change_nothing(self):
        toml = str(self.base / "vm1.toml")
        for arguments, wait, poll in (((ROOT, "vm1"), "60", "0"), ((ROOT, "vm1", toml, "vm2"), "60", "0"),
                                      (("srv/progon", "vm1", toml), "60", "0"),
                                      (("/srv/pro gon", "vm1", toml), "60", "0"),
                                      ((ROOT, "-oProxyCommand=x", toml), "60", "0"),
                                      ((ROOT, "vm1", str(self.base / "missing.toml")), "60", "0"),
                                      ((ROOT, "vm1", toml), "x", "0"), ((ROOT, "vm1", toml), "60", "-1"),
                                      ((ROOT, "vm1", toml), "1234567890", "0")):
            with self.subTest(arguments=arguments, wait=wait, poll=poll):
                completed = self.run_script(*arguments, wait=wait, poll=poll)
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(self.state()["log"], [])
        for resume in ("a b", "x;y", ""):
            with self.subTest(resume=resume):
                completed = self.run_script(options=("--resume", resume) if resume else ("--resume",))
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(self.state()["log"], [])


if __name__ == "__main__":
    unittest.main()
