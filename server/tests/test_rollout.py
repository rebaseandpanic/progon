"""scripts/rollout.sh: one VM drained at a time, the wait for its grants, and the stop on a failure.

`ssh` is a double on PATH that answers the server commands from a state file; `install.sh` is a double next to a
copy of the script. The pyz are small zip files the script reads its expected versions from.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import progon_server
from tests.support import SERVER_TOML, force_remove
from tests.test_install import build_client_pyz, build_server_pyz

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "rollout.sh"
ROOT = "/srv/progon"
GRANT = "0123456789abcdef0123456789abcdef"

FAKE_SSH = r'''#!%(python)s
"""ssh [-o OPTION]... HOST COMMAND: answers progon-server commands from the state file."""
import json, os, sys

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
state["log"].append("%%s %%s" %% (host, name + (" --status" if "--status" in words else "")))
if name == "status":
    answer = {"ok": True, "draining": {"reason": "x", "since": "t"} if vm["drained"] else None}
elif name == "drain" and "--status" in words and not vm["drained"]:
    # before the drain: the grants of "before", each [grant id, state, deadline]
    grants = vm.get("before", [])
    answer = {"ok": True, "draining": False, "reason": None, "empty": not grants, "live_grants": len(grants),
              "gc_pending": [], "grants": [{"grant_id": grant_id, "task": "unit", "state": grant_state,
                                            "cleanup_pending": False, "deadline": deadline}
                                           for grant_id, grant_state, deadline in grants]}
elif name == "drain" and "--status" in words and vm.get("foreign_from") is not None \
        and len([l for l in state["log"] if l == host + " drain --status"]) - 1 >= vm["foreign_from"]:
    # from the foreign_from-th poll of the drained VM on, another operator's drain holds it
    answer = {"ok": True, "draining": True, "reason": "kernel upgrade", "empty": False, "live_grants": 1,
              "gc_pending": [], "grants": [{"grant_id": "%(grant)s", "task": "unit", "state": "running",
                                            "cleanup_pending": False, "deadline": "2026-11-28T10:00:00Z"}]}
elif name == "drain" and "--status" in words and "polls" in vm:
    # one answer per poll, then an empty VM: each a list of [grant id, state, deadline] or [..., task]
    grants = vm["polls"].pop(0) if vm["polls"] else []
    answer = {"ok": True, "draining": True, "reason": "rolling update", "empty": not grants,
              "live_grants": len(grants), "gc_pending": [],
              "grants": [{"grant_id": grant[0], "task": grant[3] if len(grant) > 3 else "unit", "state": grant[1],
                          "cleanup_pending": False, "deadline": grant[2]} for grant in grants]}
elif name == "drain" and "--status" in words and vm.get("lifted"):
    answer = {"ok": True, "draining": False, "reason": None, "empty": True, "live_grants": 0, "grants": [],
              "gc_pending": []}
elif name == "drain" and "--status" in words and vm.get("finished_grant"):
    answer = {"ok": True, "draining": True, "reason": "rolling update", "empty": False, "live_grants": 1,
              "gc_pending": [], "grants": [{"grant_id": "%(grant)s", "task": "unit", "state": "exited",
                                            "cleanup_pending": False, "deadline": "2026-11-28T10:00:00Z"}]}
elif name == "drain" and "--status" in words:
    if vm["live_polls"] != 0:
        vm["live_polls"] -= 1
        answer = {"ok": True, "draining": True, "reason": "rolling update", "empty": False, "live_grants": 1,
                  "gc_pending": [],
                  "grants": [{"grant_id": "%(grant)s", "task": "unit", "state": "running", "cleanup_pending": False,
                              "deadline": "2026-11-28T10:00:00Z"}]}
    else:
        answer = {"ok": True, "draining": True, "reason": "rolling update", "empty": True, "live_grants": 0,
                  "grants": [], "gc_pending": []}
elif name == "drain":
    if "--reason 'rolling update'" not in command:
        sys.exit("unquoted reason: " + command)
    if any(other["drained"] for other_host, other in state["hosts"].items() if other_host != host):
        state["violations"].append("two VMs drained")
    vm["drained"] = True
    answer = {"ok": True, "draining": True, "empty": False}
elif name == "undrain":
    vm["drained"] = False
    answer = {"ok": True, "draining": False, "was_draining": True}
elif name == "hello":
    answer = {"ok": True, "protocol": 1, "server_version": vm.get("server_version", state["server_version"]),
              "client_version": state["client_version"]}
else:
    sys.exit("unexpected command: " + command)
with open(path, "w") as handle:
    json.dump(state, handle)
print(json.dumps(answer))
'''

FAKE_INSTALL = '''#!/bin/sh
echo "install $*" >> "$FAKE_INSTALLS"
[ "$1" != "${FAKE_INSTALL_FAILS:-}" ]
'''


def row(grant_id, state, deadline, task="unit"):
    """A grant line of a waiting block as `waiting_blocks` reads it."""
    return grant_id, task, state, deadline


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class RolloutTest(unittest.TestCase):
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
        (bin_dir / "ssh").write_text(FAKE_SSH % {"python": sys.executable, "grant": GRANT})
        (bin_dir / "ssh").chmod(0o755)
        self.server_pyz, self.client_pyz = self.base / "progon-server.pyz", self.base / "progon.pyz"
        (self.base / "stage").mkdir()
        build_server_pyz(self.server_pyz, self.base / "stage")
        build_client_pyz(self.client_pyz)
        for name in ("vm1.toml", "vm2.toml"):
            (self.base / name).write_text(SERVER_TOML)
        self.state_path = self.base / "state.json"
        self.write_state({"vm1": {"drained": False, "live_polls": 0}, "vm2": {"drained": False, "live_polls": 0}})
        self.installs = self.base / "installs.log"
        self.env = dict(os.environ, PATH="%s%s%s" % (bin_dir, os.pathsep, os.environ.get("PATH", "")),
                        FAKE_STATE=str(self.state_path), FAKE_INSTALLS=str(self.installs))

    def write_state(self, hosts):
        self.state_path.write_text(json.dumps({"hosts": hosts, "log": [], "violations": [],
                                               "server_version": progon_server.server_version(),
                                               "client_version": "9.9.9"}))

    def state(self):
        return json.loads(self.state_path.read_text())

    def run_script(self, *arguments, wait="60", **env):
        argv = ["sh", str(self.base / "scripts" / "rollout.sh"), "--wait", wait, "--poll", "0",
                "--client-pyz", str(self.client_pyz), "--server-pyz", str(self.server_pyz), *arguments]
        if not arguments:
            argv += [ROOT, "vm1", str(self.base / "vm1.toml"), "vm2", str(self.base / "vm2.toml")]
        return subprocess.run(argv, env=dict(self.env, **env), capture_output=True, text=True, timeout=120)

    def install_lines(self):
        return self.installs.read_text().splitlines() if self.installs.exists() else []

    def test_each_vm_is_drained_emptied_installed_checked_and_undrained_in_turn(self):
        hosts = self.state()["hosts"]
        hosts["vm1"]["live_polls"] = 2
        self.write_state(hosts)
        completed = self.run_script()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        state = self.state()
        self.assertEqual(state["log"], [
            "vm1 status", "vm2 status",
            "vm1 drain --status", "vm1 drain", "vm1 drain --status", "vm1 drain --status", "vm1 drain --status",
            "vm1 hello", "vm1 status", "vm1 drain --status", "vm1 undrain",
            "vm2 drain --status", "vm2 drain", "vm2 drain --status", "vm2 hello", "vm2 status", "vm2 drain --status",
            "vm2 undrain"])
        self.assertEqual(state["violations"], [])
        self.assertEqual(self.install_lines(), [
            "install vm1 %s %s %s %s" % (ROOT, self.base / "vm1.toml", self.client_pyz, self.server_pyz),
            "install vm2 %s %s %s %s" % (ROOT, self.base / "vm2.toml", self.client_pyz, self.server_pyz)])
        self.assertIn(GRANT, completed.stdout)
        self.assertFalse(any(vm["drained"] for vm in state["hosts"].values()))

    def test_a_failure_stops_the_walk_and_leaves_that_vm_drained(self):
        cases = {
            "install.sh fails": ({}, {"FAKE_INSTALL_FAILS": "vm1"}, "60"),
            "hello names another version": ({"vm1": {"server_version": "0.0.1"}}, {}, "60"),
            "the drain was lifted by someone else": ({"vm1": {"lifted": True}}, {}, "60"),
        }
        for case, (overrides, env, wait) in cases.items():
            with self.subTest(case):
                hosts = {"vm1": {"drained": False, "live_polls": 0}, "vm2": {"drained": False, "live_polls": 0}}
                for host, values in overrides.items():
                    hosts[host].update(values)
                self.write_state(hosts)
                if self.installs.exists():
                    self.installs.unlink()
                completed = self.run_script(wait=wait, **env)
                self.assertEqual(completed.returncode, 1, completed.stderr)
                state = self.state()
                self.assertTrue(state["hosts"]["vm1"]["drained"])
                self.assertEqual([line for line in state["log"] if line.startswith("vm2")], ["vm2 status"])
                self.assertNotIn("vm1 undrain", state["log"])
                self.assertIn("its drain state is left as it is" if "lifted" in case else "vm1 stays drained",
                              completed.stderr)
                self.assertTrue(all(" vm2 " not in " %s " % line for line in self.install_lines()))

    def test_a_finished_grant_is_not_waited_for(self):
        # Its run is over (`exited`, the results not fetched): no container runs, and the install touches no runs/.
        hosts = self.state()["hosts"]
        hosts["vm1"]["finished_grant"] = True
        self.write_state(hosts)
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("vm1: no run under way (1 finished grant(s) not waited for", completed.stdout)
        self.assertEqual(len(self.install_lines()), 2)

    def test_the_wait_never_sleeps_past_its_deadline(self):
        hosts = self.state()["hosts"]
        hosts["vm1"]["live_polls"] = -1
        self.write_state(hosts)
        argv = ["sh", str(self.base / "scripts" / "rollout.sh"), "--wait", "1", "--poll", "600",
                "--client-pyz", str(self.client_pyz), "--server-pyz", str(self.server_pyz),
                ROOT, "vm1", str(self.base / "vm1.toml")]
        completed = subprocess.run(argv, env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(completed.returncode, 1, completed.stderr)
        self.assertIn("grants with a run remain after 1 s", completed.stderr)

    def test_the_wait_names_the_grants_it_waits_for(self):
        hosts = self.state()["hosts"]
        hosts["vm1"]["live_polls"] = -1
        self.write_state(hosts)
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("%s task=unit state=running" % GRANT, completed.stdout)
        self.assertEqual([line.split()[1] for line in self.install_lines()], ["vm2"])  # vm1 skipped, not installed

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
                self.assertEqual(len(self.install_lines()), 2)
                self.installs.unlink()

    def test_past_the_wait_its_own_drain_is_lifted_the_vm_skipped_and_the_walk_goes_on(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1}, "vm2": {"drained": False, "live_polls": 0}})
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 1, completed.stderr)
        state = self.state()
        self.assertFalse(state["hosts"]["vm1"]["drained"])
        self.assertIn("vm1 undrain", state["log"])
        self.assertEqual(self.install_lines(), [
            "install vm2 %s %s %s %s" % (ROOT, self.base / "vm2.toml", self.client_pyz, self.server_pyz)])
        self.assertIn("vm1: skipped", completed.stderr)
        self.assertEqual(state["violations"], [])

    def test_past_the_wait_another_operators_drain_is_left_and_the_walk_stops(self):
        self.write_state({"vm1": {"drained": False, "live_polls": -1, "foreign_from": 2},
                          "vm2": {"drained": False, "live_polls": 0}})
        completed = self.run_script(wait="0")
        self.assertEqual(completed.returncode, 1, completed.stderr)
        state = self.state()
        self.assertTrue(state["hosts"]["vm1"]["drained"])
        self.assertNotIn("vm1 undrain", state["log"])
        self.assertEqual([line for line in state["log"] if line.startswith("vm2")], ["vm2 status"])
        self.assertEqual(self.install_lines(), [])

    def test_a_signal_while_it_waits_lifts_its_own_drain_and_ends_the_walk(self):
        for signal_number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signal_number.name):
                self.write_state({"vm1": {"drained": False, "live_polls": -1},
                                  "vm2": {"drained": False, "live_polls": 0}})
                argv = ["sh", str(self.base / "scripts" / "rollout.sh"), "--wait", "3600", "--poll", "600",
                        "--client-pyz", str(self.client_pyz), "--server-pyz", str(self.server_pyz),
                        ROOT, "vm1", str(self.base / "vm1.toml"), "vm2", str(self.base / "vm2.toml")]
                process = subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           text=True)
                self.addCleanup(process.kill)
                deadline = time.monotonic() + 60
                while "vm1 drain --status" not in self.state()["log"][3:] and time.monotonic() < deadline:
                    time.sleep(0.1)  # the first poll of the drained VM: the script now sleeps --poll 600 s
                time.sleep(0.5)
                process.send_signal(signal_number)
                _, stderr = process.communicate(timeout=60)
                self.assertEqual(process.returncode, 1, stderr)
                state = self.state()
                self.assertFalse(state["hosts"]["vm1"]["drained"])
                self.assertIn("vm1 undrain", state["log"])
                self.assertEqual([line for line in state["log"] if line.startswith("vm2")], ["vm2 status"])
                self.assertEqual(self.install_lines(), [])

    def test_a_vm_whose_running_lease_outlasts_the_wait_is_skipped_without_a_drain(self):
        A = "a" * 32
        soon = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
        cases = (  # (grants of vm1 before the drain, skipped)
            ([[A, "running", "2999-01-01T00:00:00Z"]], True),
            ([[A, "running", soon]], False),  # its lease ends within --wait 3600: waited for as ever
            ([[A, "offered", "2999-01-01T00:00:00Z"]], False),  # not started: no lease yet
            ([[A, "exited", "2999-01-01T00:00:00Z"]], False),
        )
        for before, skipped in cases:
            with self.subTest(before=before):
                self.write_state({"vm1": {"drained": False, "live_polls": 0, "before": before},
                                  "vm2": {"drained": False, "live_polls": 0}})
                if self.installs.exists():
                    self.installs.unlink()
                completed = self.run_script(wait="3600")
                state = self.state()
                self.assertEqual(completed.returncode, 1 if skipped else 0, completed.stderr)
                self.assertEqual("vm1 drain" in state["log"], not skipped)
                self.assertEqual([line.split()[1] for line in self.install_lines()],
                                 ["vm2"] if skipped else ["vm1", "vm2"])
                if skipped:
                    self.assertIn(A, completed.stderr)
                self.assertFalse(any(vm["drained"] for vm in state["hosts"].values()))

    def test_a_vm_drained_before_the_walk_is_accepted_only_first(self):
        self.write_state({"vm1": {"drained": False, "live_polls": 0}, "vm2": {"drained": True, "live_polls": 0}})
        completed = self.run_script()
        self.assertEqual(completed.returncode, 1)
        self.assertIn("vm2 is drained already", completed.stderr)
        self.assertEqual(self.state()["log"], ["vm1 status", "vm2 status"])
        completed = self.run_script(ROOT, "vm2", str(self.base / "vm2.toml"), "vm1", str(self.base / "vm1.toml"))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.state()["violations"], [])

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
        self.write_state({"tester@2001:db8::10": {"drained": False, "live_polls": 0}})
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
        for arguments in ((ROOT, "vm1"), (ROOT, "vm1", toml, "vm2"), ("srv/progon", "vm1", toml),
                          ("/srv/pro gon", "vm1", toml), (ROOT, "-oProxyCommand=x", toml),
                          (ROOT, "vm1", str(self.base / "missing.toml"))):
            with self.subTest(arguments):
                completed = self.run_script(*arguments)
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(self.state()["log"], [])
        completed = subprocess.run(["sh", str(self.base / "scripts" / "rollout.sh"), "--poll", "x", ROOT, "vm1", toml],
                                   env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 2)


if __name__ == "__main__":
    unittest.main()
