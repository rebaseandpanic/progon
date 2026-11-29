"""Release debts (progon.debts): a grant whose release failed is released by a later progon command on the same
machine, against a fake progon-server that refuses the release first and takes it later."""

import calendar
import io
import json
import stat
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest import mock

from progon import debts, server
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE

from tests.test_run_flow import FakeServer, RunFlowCase, default_replies, fail, ok

SSH_DOWN = (255, b"", b"ssh: connect to host h1 port 22: Connection timed out")
LEASE = "2026-11-29T10:30:00Z"


def replies_with(**changes):
    replies = default_replies()
    replies["acquire"] = ok(grant_id="g-1", token="tok-SECRET-1", workdir="/srv/progon/runs/g-1",
                            activation_deadline="2026-11-29T10:05:00Z")
    replies["start"] = ok(container_id="c-1", started_at="s", lease_deadline=LEASE)
    replies.update(changes)
    return replies


class DebtCase(RunFlowCase):
    def debt_files(self):
        return sorted(p.name for p in debts.directory(self.home).glob("*.json"))

    def settle(self, fake, now=None):
        lines = []
        kwargs = {}
        if now is not None:
            kwargs["now"] = lambda: now
        made = debts.sweep(self.home, self.config.owner,
                           lambda host, root, label: server.Server(fake, host, root, label), **kwargs)
        lines += made
        return lines

    def own(self, *ids):
        return ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}, active_grants=len(ids),
                  own=[{"grant_id": gid, "state": "running"} for gid in ids])


class ReleaseDebtTest(DebtCase):
    def test_a_release_without_answer_is_a_debt_named_with_its_grant_and_expiry(self):
        fake = FakeServer(self.clock, replies_with(release=SSH_DOWN))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "release")
        for part in ("g-1", "vm1", "ssh_failed", "10:30 UTC", "next progon command"):
            self.assertIn(part, stage["reason"])
        self.assertEqual(self.debt_files(), ["g-1.json"])
        path = debts.directory(self.home) / "g-1.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        record = json.loads(path.read_text())
        self.assertEqual((record["token"], record["label"], record["expires"]),
                         ("tok-SECRET-1", "vm1", calendar.timegm(time.strptime(LEASE, "%Y-%m-%dT%H:%M:%SZ"))))
        self.assertNotIn("tok-SECRET-1", json.dumps(report))
        self.assertEqual(report["meta"]["release_debt"]["grant_id"], "g-1")

    def test_a_released_grant_leaves_no_debt(self):
        code, _ = self.run_with(FakeServer(self.clock, replies_with()))
        self.assertEqual((code, self.debt_files()), (EXIT_GREEN, []))

    def test_a_call_after_the_release_writes_no_debt_back(self):
        # the final diagnostics follow the release: a settled debt stays gone, lock file and record; here start got
        # no answer, so the grant has no lease and a later call would move its activation-based expiry
        fake = FakeServer(self.clock, replies_with(start=SSH_DOWN))
        ticks = iter(range(1_800_000_000, 1_800_000_000 + 10_000, 7))  # each reading a few seconds on
        with mock.patch.object(debts.time, "time", lambda: next(ticks)):
            code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])
        self.assertEqual(sorted(p.name for p in debts.directory(self.home).iterdir()), [])
        # and an owed one is not rewritten either
        fake = FakeServer(self.clock, replies_with(release=SSH_DOWN))
        self.run_with(fake)
        self.assertEqual(sorted(p.name for p in debts.directory(self.home).iterdir()), ["g-1.json", "g-1.lock"])

    def test_a_later_command_releases_it_with_the_stored_token(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        later = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        lines = self.settle(later)
        self.assertEqual(self.debt_files(), [])
        self.assertEqual(later.commands(), ["status", "release"])
        self.assertTrue(any("released grant g-1 on vm1" in line for line in lines), lines)
        # the next sweep has nothing to do
        again = FakeServer(self.clock, {"status": self.own()})
        self.assertEqual((self.settle(again), again.commands()), ([], []))

    def test_a_release_refused_again_stays_owed_until_one_answers(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        refusing = FakeServer(self.clock, {"status": self.own("g-1"), "release": SSH_DOWN})
        lines = self.settle(refusing)
        self.assertEqual(self.debt_files(), ["g-1.json"])
        self.assertTrue(any("still to be released" in line and "10:30 UTC" in line for line in lines), lines)
        taking = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        self.settle(taking)
        self.assertEqual(self.debt_files(), [])

    def test_a_grant_the_vm_no_longer_has_is_settled_without_a_release(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        gone = FakeServer(self.clock, {"status": self.own()})
        self.assertEqual(self.settle(gone), [])
        self.assertEqual((self.debt_files(), gone.commands()), ([], ["status"]))

    def test_a_release_the_vm_already_did_settles_it(self):
        for code in ("grant_released", "grant_expired", "unknown_grant"):
            with self.subTest(code=code):
                self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
                answered = FakeServer(self.clock, {"status": self.own("g-1"), "release": fail(code, 4)})
                self.settle(answered)
                self.assertEqual(self.debt_files(), [])

    def test_a_silent_vm_keeps_the_debt_until_its_grant_has_surely_expired(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        expires = json.loads((debts.directory(self.home) / "g-1.json").read_text())["expires"]
        silent = FakeServer(self.clock, {"status": SSH_DOWN})
        self.settle(silent, now=expires + 60)
        self.assertEqual(self.debt_files(), ["g-1.json"])
        lines = self.settle(silent, now=expires + debts.EXPIRY_MARGIN_SECONDS + 60)
        self.assertEqual(self.debt_files(), [])
        self.assertTrue(any("expired" in line for line in lines), lines)

    def test_a_debt_a_live_process_holds_is_left_to_it(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        path = debts.directory(self.home) / "g-1.lock"
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1]); "
                                   "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)",
                                   str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        later = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        self.settle(later)
        self.assertEqual((self.debt_files(), later.commands()), (["g-1.json"], []))

    def test_a_client_that_died_holding_a_grant_leaves_a_debt_a_later_command_releases(self):
        # a process acquires, writes and locks its debt, and is killed before its release
        child = (
            "import sys; sys.path[:0] = sys.argv[3:]\n"
            "from progon import debts, server\n"
            "class S: label, host, root = 'vm1', 'u@h1', '/srv/progon'\n"
            "g = server.Grant(S, 'g-9', 'tok-9', {'activation_deadline': '2026-11-29T10:05:00Z'})\n"
            "debts.Hold.open(sys.argv[1], S, g, 'demo-unit-9', 'agent')\n"
            "print('acquired', flush=True)\n"
            "import time; time.sleep(60)\n")
        process = subprocess.Popen([sys.executable, "-c", child, str(self.home), "x", *sys.path],
                                   stdout=subprocess.PIPE, text=True)
        self.assertEqual(process.stdout.readline().strip(), "acquired")
        process.kill()
        process.wait()
        later = FakeServer(self.clock, {"status": self.own("g-9"), "release": ok(state="released")})
        lines = self.settle(later)
        self.assertEqual(self.debt_files(), [])
        self.assertTrue(any("released grant g-9" in line and "demo-unit-9" in line for line in lines), lines)
        self.assertIn(("u@h1", "release"), later.calls)

    def test_a_debt_that_cannot_be_read_is_left_as_it_is(self):
        debts.directory(self.home).mkdir(parents=True)
        (debts.directory(self.home) / "g-x.json").write_text("{not json")
        lines = self.settle(FakeServer(self.clock, {}))
        self.assertEqual(self.debt_files(), ["g-x.json"])
        self.assertTrue(any("cannot be read" in line for line in lines), lines)

    def test_a_debt_that_cannot_be_written_does_not_stop_the_run(self):
        self.home.joinpath(debts.DIR).write_text("not a directory")
        code, report = self.run_with(FakeServer(self.clock, replies_with()))
        self.assertEqual((code, report["meta"]["cleanup"]), (EXIT_GREEN, "released"))

    def test_the_run_settles_earlier_debts_before_it_asks_for_a_grant(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        replies = replies_with()
        replies["status"] = [self.own("g-1"), ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000},
                                                active_grants=0, own=[])]
        fake = FakeServer(self.clock, replies)
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands()[:3], ["status", "release", "status"])
        self.assertEqual(self.debt_files(), [])

    def test_a_start_whose_answer_is_lost_keeps_the_debt_past_the_runs_timeout(self):
        for case, start in (("ssh", SSH_DOWN), ("timeout", "timeout")):
            with self.subTest(case=case):
                fake = LosingServer(self.clock, replies_with(start=start, release=SSH_DOWN))
                before = int(time.time())
                code, report = self.run_with(fake)
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                record = json.loads((debts.directory(self.home) / "g-1.json").read_text())
                self.assertGreaterEqual(record["floor"], before + 60)  # the run's timeout_seconds
                self.assertGreater(debts.expiry(record), before + 60 + debts.EXPIRY_MARGIN_SECONDS - 1)
                later = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
                self.settle(later)
                self.assertEqual(self.debt_files(), [])

    def test_the_expiry_follows_the_vms_deadlines(self):
        now = [1000]
        srv = types.SimpleNamespace(label="vm1", host="u@h1", root="/srv/progon")
        grant = server.Grant(srv, "g-e", "tok-e", {"activation_deadline": "1970-01-01T00:21:40Z"})  # 1300
        hold = debts.Hold.open(self.home, srv, grant, "r", "agent", now=lambda: now[0])
        self.assertEqual(hold.record["expires"], 1300)
        now[0] = 1100
        hold.observe("upload", {})  # every call before start renews the activation deadline
        self.assertEqual(json.loads(hold.path.read_text())["expires"], 1400)
        hold.observe("start", {"lease_deadline": "1970-01-01T01:00:00Z"})
        self.assertEqual(json.loads(hold.path.read_text())["expires"], 3600)
        now[0] = 5000
        hold.observe("wait", {})  # a started grant keeps its lease
        self.assertEqual(json.loads(hold.path.read_text())["expires"], 3600)
        record = hold.owe()
        silent = FakeServer(self.clock, {"status": SSH_DOWN})
        self.settle(silent, now=3600 + debts.EXPIRY_MARGIN_SECONDS - 1)
        self.assertEqual(self.debt_files(), ["g-e.json"])
        self.settle(silent, now=3600 + debts.EXPIRY_MARGIN_SECONDS + 1)
        self.assertEqual(self.debt_files(), [])
        self.assertEqual(stat.S_IMODE(debts.directory(self.home).stat().st_mode), 0o700)
        self.assertEqual(record["grant_id"], "g-e")

    def test_a_debt_is_asked_for_its_own_owner(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        later = OwnerServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        debts.sweep(self.home, "someone-else", lambda host, root, label: server.Server(later, host, root, label))
        self.assertEqual(later.owners, ["agent"])
        self.assertEqual(self.debt_files(), [])

    def test_two_sweeps_settle_one_debt_once(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        inside, go = threading.Event(), threading.Event()
        slow = BlockingServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")}, inside, go)
        first = threading.Thread(target=self.settle, args=(slow,))
        first.start()
        self.assertTrue(inside.wait(10))
        other = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        self.assertEqual(self.settle(other), [])  # the first holds the debt: nothing for this one
        go.set()
        first.join(10)
        self.assertEqual((slow.commands().count("release"), other.commands()), (1, []))
        self.assertEqual(self.debt_files(), [])

    def test_a_sweep_past_its_budget_leaves_the_rest(self):
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        ticks = iter([0, 100, 100, 100])
        later = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        lines = debts.sweep(self.home, "agent", lambda host, root, label: server.Server(later, host, root, label),
                            budget=60, clock=lambda: next(ticks))
        self.assertEqual(self.debt_files(), ["g-1.json"])
        self.assertTrue(any("left for the next progon command" in line for line in lines), lines)

    def test_status_settles_debts_and_keeps_its_json(self):
        from progon import cli
        self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN)))
        later = FakeServer(self.clock, {"status": self.own("g-1"), "release": ok(state="released")})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "load_config", return_value=self.config), \
                mock.patch.object(server, "local_transport", return_value=later), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            cli.main(["status", "--json", "demo-unit-1"])
        json.loads(out.getvalue())
        self.assertIn("released grant g-1", err.getvalue())
        self.assertEqual(self.debt_files(), [])

    def test_a_reclaimed_grant_whose_release_failed_is_a_debt_too(self):
        class Srv:
            label, host, root = "vm2", "u@h2", "/srv/progon"

            def acquire(self, request):
                return server.Grant(self, "g-r", "tok-r", {"activation_deadline": "2026-11-29T10:05:00Z"})

            def call(self, command, args=(), **kwargs):
                raise server.ServerError("vm2", command, server.SSH_FAILED, "down")
        srv = Srv()
        result = server.reclaim(srv, {}, hold=lambda grant: debts.Hold.open(self.home, srv, grant, "demo-unit-1", "agent"))
        self.assertEqual(result["outcome"], server.RECLAIM_FAILED)
        self.assertEqual(self.debt_files(), ["g-r.json"])


class LosingServer(FakeServer):
    """A reply "timeout" is a call that does not answer in time."""

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] in self.replies and self.replies[argv[2]] == ["timeout"]:
            self.calls.append((host, argv[2]))
            raise subprocess.TimeoutExpired(argv, timeout)
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


class OwnerServer(FakeServer):
    def __init__(self, clock, replies):
        super().__init__(clock, replies)
        self.owners = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] == "status":
            self.owners.append(argv[argv.index("--owner") + 1])
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


class BlockingServer(FakeServer):
    """Stops in its first call until `go`, having said it is `inside`."""

    def __init__(self, clock, replies, inside, go):
        super().__init__(clock, replies)
        self.inside, self.go = inside, go

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        self.inside.set()
        self.go.wait(10)
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


if __name__ == "__main__":
    unittest.main()
