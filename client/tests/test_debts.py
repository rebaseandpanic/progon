"""Release debts (progon.debts): a grant whose release failed is released by a later progon command on the same
machine, against fake progon-servers: one that answers by command, and one that keeps grants and releases a grant
only for its own host, root, id and token."""

import calendar
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from progon import debts, server
from progon.config import Config
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE

from tests.test_run_flow import ROOT, FakeServer, RunFlowCase, default_replies, fail, ok

SSH_DOWN = (255, b"", b"ssh: connect to host h1 port 22: Connection timed out")
LEASE = "2026-11-29T10:30:00Z"


def replies_with(**changes):
    replies = default_replies()
    replies["acquire"] = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1",
                            activation_deadline="2026-11-29T10:05:00Z")
    replies["start"] = ok(container_id="c-1", started_at="s", lease_deadline=LEASE)
    replies.update(changes)
    return replies


class VmModel:
    """progon-server's grants on VMs: {(host, grant id): {token, state, root}}; a release answers only for the grant's
    own host, root, id and token. `down` hosts do not answer; `timeouts` records each release's timeout."""

    def __init__(self, clock=None):
        self.grants = {}
        self.down = set()
        self.releases = []
        self.timeouts = []
        self.argvs = []
        self.before_stdin = set()  # hosts whose server predates token_stdin: --token-stdin is an unknown argument
        self.hello_features = {}  # host → `features` of its hello (absent: a server before them)
        self.clock = clock

    def add(self, host, gid, token, state="running", root=ROOT):
        self.grants[(host, gid)] = {"token": token, "state": state, "root": root}

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if host in self.down:
            return SSH_DOWN
        command = argv[2]
        if command == "hello":
            self.argvs.append(list(argv))
            features = self.hello_features.get(host)
            return ok(server_version="x", protocol=1, **({} if features is None else {"features": features}))
        if command != "release":
            return fail("unexpected", 2)
        if "--token-stdin" in argv and host in self.before_stdin:
            self.argvs.append(list(argv))
            return fail("invalid_arguments", 2)
        self.timeouts.append(timeout)
        if self.clock is not None:
            self.clock.spent(min(timeout, 5))
        self.argvs.append(list(argv))
        if "--token-stdin" in argv:
            token = (stdin or b"").split(b"\n", 1)[0].decode()
        else:
            token = argv[argv.index("--token") + 1]
        gid = argv[argv.index("--grant") + 1]
        self.releases.append((host, gid))
        grant = self.grants.get((host, gid))
        if grant is None or not argv[1].startswith(grant["root"] + "/"):
            return fail("unknown_grant", 4)
        if grant["token"] != token:
            return fail("invalid_credential", 3)
        if grant["state"] not in ("released", "expired"):
            grant["state"] = "released"
        return ok(state=grant["state"])


class Ticks:
    """A monotonic clock a call moves on."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def spent(self, seconds):
        self.now += seconds


class DebtCase(RunFlowCase):
    def debt_files(self):
        base = debts.directory(self.home)
        return sorted(p.name for p in base.iterdir()) if base.is_dir() else []

    def record(self, gid="g-1"):
        return json.loads((debts.directory(self.home) / ("%s.json" % gid)).read_text())

    def sweep(self, transport, **kwargs):
        return debts.sweep(self.home, lambda host, root, label: server.Server(transport, host, root, label), **kwargs)

    def owed_run(self, **changes):
        """A run whose release got no answer: its grant g-1 on vm1 (u@h1) is owed."""
        code, report = self.run_with(FakeServer(self.clock, replies_with(release=SSH_DOWN, **changes)))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        return report


class ReleaseDebtTest(DebtCase):
    def test_a_release_without_answer_is_a_debt_named_with_its_grant_and_latest_end(self):
        report = self.owed_run()
        stage = self.failed(report)
        self.assertEqual(stage["name"], "release")
        for part in ("g-1", "vm1", "ssh_failed", "2026-11-29 10:30 UTC", "next progon command"):
            self.assertIn(part, stage["reason"])
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])
        path = debts.directory(self.home) / "g-1.json"
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(debts.directory(self.home).stat().st_mode), 0o700)
        record = self.record()
        self.assertEqual((record["token"], record["label"], record["host"], record["root"]),
                         ("tok-SECRET-1", "vm1", "u@h1", ROOT))
        lease = calendar.timegm(time.strptime(LEASE, "%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(report["meta"]["release_debt"], {"grant_id": "g-1", "vm": "vm1", "kept": True,
                                                          "expires": lease, "lease_known": True})
        # the token is in the debt only: not in the report, the summary, the progress lines or the calls log
        for text in (json.dumps(report), (self.run_dir / "summary.txt").read_text(), "\n".join(self.lines),
                     (self.run_dir / "server" / "calls.log").read_text()):
            self.assertNotIn("tok-SECRET-1", text)

    def test_a_released_grant_leaves_no_debt(self):
        code, _ = self.run_with(FakeServer(self.clock, replies_with()))
        self.assertEqual((code, self.debt_files()), (EXIT_GREEN, []))

    def test_a_later_command_releases_that_grant_with_its_token_and_no_other(self):
        self.owed_run()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        vms.add("u@h1", "g-other", "tok-other")
        lines = self.sweep(vms)
        self.assertEqual(vms.releases, [("u@h1", "g-1")])
        self.assertEqual((vms.grants[("u@h1", "g-1")]["state"], vms.grants[("u@h1", "g-other")]["state"]),
                         ("released", "running"))
        self.assertEqual(self.debt_files(), [])
        self.assertEqual(len(lines), 1)
        self.assertIn("g-1", lines[0])
        again = VmModel()
        self.assertEqual((self.sweep(again), again.releases), ([], []))

    def test_a_server_that_takes_the_token_on_stdin_gets_it_there_from_the_debt_too(self):
        for features, on_stdin in (([server.TOKEN_STDIN], True), ([], False), (None, False)):
            with self.subTest(features=features):
                acquire = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1",
                             activation_deadline="2026-11-29T10:05:00Z",
                             **({} if features is None else {"features": features}))
                self.owed_run(acquire=acquire)
                vms = VmModel()
                vms.add("u@h1", "g-1", "tok-SECRET-1")
                self.sweep(vms)
                self.assertEqual(vms.grants[("u@h1", "g-1")]["state"], "released")
                (argv,) = vms.argvs
                self.assertEqual("tok-SECRET-1" in argv, not on_stdin)
                self.assertEqual("--token-stdin" in argv, on_stdin)

    def owed_with_stdin(self):
        acquire = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1",
                     activation_deadline="2026-11-29T10:05:00Z", features=[server.TOKEN_STDIN])
        self.owed_run(acquire=acquire)

    def test_a_debt_survives_a_server_rolled_back_to_one_before_token_stdin(self):
        # the server that named token_stdin was replaced by one before it: hello names no such feature, so the
        # release goes with --token, the way that server takes it, and the debt is gone
        self.owed_with_stdin()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        vms.before_stdin.add("u@h1")
        self.sweep(vms)
        self.assertEqual([argv[2] for argv in vms.argvs], ["release", "hello", "release"])
        self.assertIn("--token-stdin", vms.argvs[0])
        self.assertIn("tok-SECRET-1", vms.argvs[2])
        self.assertEqual(vms.grants[("u@h1", "g-1")]["state"], "released")
        self.assertEqual(self.debt_files(), [])

    def test_a_refusal_from_a_server_that_takes_the_token_on_stdin_never_puts_it_on_the_command_line(self):
        self.owed_with_stdin()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        vms.before_stdin.add("u@h1")  # refuses the call, while its hello still names the feature
        vms.hello_features["u@h1"] = ["export_paths", server.TOKEN_STDIN]
        lines = self.sweep(vms)
        self.assertEqual([argv[2] for argv in vms.argvs], ["release", "hello"])
        self.assertFalse(any("tok-SECRET-1" in argv for argv in vms.argvs))
        self.assertIn("invalid_arguments", lines[0])
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])

    def rolled_back(self, spend, interrupt_on=None):
        """A sweep (budget 60 s) of a token_stdin debt on a server rolled back to one before it; each call spends
        `spend[command]` seconds of the clock. Returns (lines, calls as (command, timeout, interrupt given))."""
        self.owed_with_stdin()
        ticks = Ticks()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        vms.before_stdin.add("u@h1")
        calls = []
        cancelled = []

        class Timed:
            def run(self, host, argv, **kwargs):
                calls.append((argv[2], kwargs.get("timeout"), kwargs.get("interrupt") is not None))
                ticks.spent(min(spend.get(argv[2], 0), kwargs.get("timeout")))  # a call ends by its timeout
                if argv[2] == interrupt_on:
                    cancelled.append(True)
                return vms.run(host, argv, **kwargs)
        lines = self.sweep(Timed(), budget=60, clock=ticks, interrupted=lambda: bool(cancelled))
        self.assertLessEqual(ticks.now, 60)  # never past the sweep's budget
        return lines, calls

    def test_each_call_of_a_rolled_back_release_gets_only_what_is_left_of_the_budget(self):
        lines, calls = self.rolled_back({"release": 30, "hello": 5})
        self.assertEqual(calls, [("release", 60, True), ("hello", 30, True), ("release", 25, True)])
        self.assertEqual(self.debt_files(), [])
        lines, calls = self.rolled_back({"release": 40, "hello": 10})
        # 10 s left after hello: below the least a release is given, so it waits for the next command
        self.assertEqual(calls, [("release", 60, True), ("hello", 20, True)])
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])
        self.assertIn("left for the next progon command", lines[-1])

    def test_a_cancel_during_the_hello_of_a_rolled_back_release_makes_no_further_call(self):
        lines, calls = self.rolled_back({}, interrupt_on="hello")
        self.assertEqual([c[0] for c in calls], ["release", "hello"])
        self.assertTrue(calls[1][2])  # hello is given the cancel
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])
        self.assertIn("(cancelled)", lines[-1])

    def test_a_debt_written_before_the_feature_is_released_with_its_token_as_before(self):
        self.owed_run()
        path = debts.directory(self.home) / "g-1.json"
        record = json.loads(path.read_text())
        record.pop("token_stdin", None)
        path.write_text(json.dumps(record))
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        self.sweep(vms)
        self.assertIn("--token", vms.argvs[0])
        self.assertEqual(self.debt_files(), [])

    def test_a_grant_whose_cleanup_the_vm_left_pending_is_released_not_dropped(self):
        # expired with its cleanup pending: no longer among the owner's grants, its objects still on the VM; the
        # release finishes the cleanup and answers expired
        self.owed_run()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1", state="expired")
        lines = self.sweep(vms)
        self.assertEqual(vms.releases, [("u@h1", "g-1")])
        self.assertEqual(self.debt_files(), [])
        self.assertIn("(expired)", lines[0])

    def test_a_release_refused_again_stays_owed_until_one_answers(self):
        self.owed_run()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        vms.down.add("u@h1")
        lines = self.sweep(vms)
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])
        self.assertIn("still to be released", lines[0])
        vms.down.clear()
        self.sweep(vms)
        self.assertEqual((self.debt_files(), vms.grants[("u@h1", "g-1")]["state"]), ([], "released"))

    def test_an_answer_that_the_vm_no_longer_has_it_settles_it(self):
        for code in ("grant_released", "grant_expired", "unknown_grant"):
            with self.subTest(code=code):
                self.owed_run()
                answered = FakeServer(self.clock, {"release": fail(code, 4)})
                lines = self.sweep(answered)
                self.assertEqual(self.debt_files(), [])
                self.assertIn(code, lines[0])

    def test_a_silent_vm_keeps_the_debt_whatever_the_time(self):
        self.owed_run()
        vms = VmModel()
        vms.down.add("u@h1")
        far = calendar.timegm(time.strptime(LEASE, "%Y-%m-%dT%H:%M:%SZ")) + 30 * 86400
        lines = self.sweep(vms, now=lambda: far)
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])
        self.assertIn("expired on the VM by 2026-11-29 10:30 UTC", lines[0])

    def test_a_debt_a_live_process_holds_is_left_to_it(self):
        self.owed_run()
        path = debts.directory(self.home) / "g-1.lock"
        holder = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1]); "
                                   "fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(60)",
                                   str(path)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        self.sweep(vms)
        self.assertEqual((vms.releases, self.debt_files()), ([], ["g-1.json", "g-1.lock"]))

    def test_a_run_holds_its_debt_from_its_acquire_and_a_sweep_meanwhile_sends_nothing(self):
        seen = {}
        case = self

        class Paused(FakeServer):
            def run(fake, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
                if argv[2] == "image" and not seen:  # the first command after the acquire: another command sweeps
                    vms = VmModel()
                    vms.add("u@h1", "g-1", "tok-SECRET-1")
                    seen["files"] = case.debt_files()
                    seen["lines"] = case.sweep(vms)
                    seen["releases"] = vms.releases
                return FakeServer.run(fake, host, argv, stdin, stdout, timeout, interrupt)
        code, _ = self.run_with(Paused(self.clock, replies_with()))
        self.assertEqual(seen["files"], ["g-1.json", "g-1.lock"])  # written before anything else is asked
        self.assertEqual((seen["lines"], seen["releases"]), ([], []))  # the run's own: not touched
        self.assertEqual((code, self.debt_files()), (EXIT_GREEN, []))

    def test_a_client_that_died_holding_a_grant_leaves_a_debt_a_later_command_releases(self):
        child = (
            "import sys; sys.path[:0] = sys.argv[3:]\n"
            "from progon import debts, server\n"
            "class S: label, host, root = 'vm1', 'u@h1', %r\n"
            "g = server.Grant(S, 'g-9', 'tok-9', {'activation_deadline': '2026-11-29T10:05:00Z'})\n"
            "debts.Hold.open(sys.argv[1], S, g, 'demo-unit-9', 'agent')\n"
            "print('acquired', flush=True)\n"
            "import time; time.sleep(60)\n" % ROOT)
        process = subprocess.Popen([sys.executable, "-c", child, str(self.home), "x", *sys.path],
                                   stdout=subprocess.PIPE, text=True)
        self.assertEqual(process.stdout.readline().strip(), "acquired")
        process.kill()
        process.wait()
        vms = VmModel()
        vms.add("u@h1", "g-9", "tok-9")
        lines = self.sweep(vms)
        self.assertEqual((vms.releases, self.debt_files()), ([("u@h1", "g-9")], []))
        self.assertIn("demo-unit-9", lines[0])

    def test_a_record_cut_short_while_it_was_rewritten_is_still_released_and_both_copies_go(self):
        self.owed_run()
        base = debts.directory(self.home)
        (base / "g-1.json.tmp").write_text(json.dumps(dict(self.record(), expires=1)))  # a rewrite that died
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        self.sweep(vms)
        self.assertEqual((vms.releases, self.debt_files()), ([("u@h1", "g-1")], []))
        # a first write that died before its rename: the temporary copy is the debt
        (base / "g-2.json.tmp").write_text(json.dumps(dict(self.record_template(), grant_id="g-2")))
        vms.add("u@h1", "g-2", "tok-SECRET-1")
        self.sweep(vms)
        self.assertEqual((vms.releases[-1], self.debt_files()), (("u@h1", "g-2"), []))

    def test_an_only_temporary_copy_that_cannot_be_renamed_or_read_now_is_kept(self):
        base = debts.directory(self.home)
        base.mkdir(parents=True)
        tmp = base / "g-t.json.tmp"
        tmp.write_text(json.dumps(dict(self.record_template(), grant_id="g-t")))
        real_read = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == tmp:
                raise OSError(5, "Input/output error")
            return real_read(path, *args, **kwargs)
        vms = VmModel()
        vms.add("u@h1", "g-t", "tok-SECRET-1")
        with mock.patch.object(Path, "read_text", unreadable):
            lines = self.sweep(vms)
        self.assertTrue(tmp.exists())  # not read now: kept for the next command
        self.assertEqual(vms.releases, [])
        self.assertIn("cannot be read now", lines[0])
        real_replace = os.replace

        def stuck(src, dst):
            if str(src) == str(tmp):
                raise OSError(13, "Permission denied")
            return real_replace(src, dst)
        with mock.patch.object(debts.os, "replace", stuck):
            self.sweep(vms)  # released from the copy as it is, removed only once the VM answered
        self.assertEqual((vms.releases, self.debt_files()), ([("u@h1", "g-t")], []))

    def test_a_record_with_a_time_out_of_range_is_no_debt_and_the_others_go_on(self):
        base = debts.directory(self.home)
        base.mkdir(parents=True)
        (base / "g-inf.json").write_text(json.dumps(dict(self.record_template(), grant_id="g-inf")).replace(
            '"expires": null', '"expires": 1e999'))
        (base / "g-ok.json").write_text(json.dumps(dict(self.record_template(), grant_id="g-ok")))
        vms = VmModel()
        vms.add("u@h1", "g-ok", "tok-SECRET-1")
        lines = self.sweep(vms)
        self.assertEqual(vms.releases, [("u@h1", "g-ok")])
        self.assertTrue(any("g-inf.json cannot be read" in line for line in lines), lines)

    def test_two_sweeps_settle_one_debt_once(self):
        self.owed_run()
        inside, go = threading.Event(), threading.Event()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")

        class Slow:
            def run(self, host, argv, **kwargs):
                inside.set()
                go.wait(10)
                return vms.run(host, argv, **kwargs)
        first = threading.Thread(target=self.sweep, args=(Slow(),))
        first.start()
        try:
            self.assertTrue(inside.wait(10))
            other = VmModel()
            other.add("u@h1", "g-1", "tok-SECRET-1")
            self.assertEqual((self.sweep(other), other.releases), ([], []))  # the first holds it through its call
        finally:
            go.set()
            first.join(10)
        self.assertEqual((vms.releases, self.debt_files()), ([("u@h1", "g-1")], []))

    def test_a_cancel_during_the_sweep_ends_the_run_without_a_grant(self):
        import signal
        self.owed_run()

        class Cancelling(FakeServer):
            def run(fake, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
                if argv[2] == "release" and "tok-SECRET-1" in argv:
                    fake.calls.append((host, "release"))
                    os.kill(os.getpid(), signal.SIGTERM)  # progon cancel, while the old grant's release is out
                    if interrupt is not None and interrupt():
                        raise server.Interrupted()
                return FakeServer.run(fake, host, argv, stdin, stdout, timeout, interrupt)
        fake = Cancelling(self.clock, replies_with())
        code, report = self.run_with(fake)
        self.assertNotIn("acquire", fake.commands())
        self.assertNotIn("status", fake.commands())
        self.assertEqual(json.loads((self.run_dir / "state.json").read_text())["status"], "finished")
        self.assertEqual(self.debt_files(), ["g-1.json", "g-1.lock"])  # left for the next command

    def record_template(self):
        return {"grant_id": "g-1", "token": "tok-SECRET-1", "label": "vm1", "host": "u@h1", "root": ROOT,
                "owner": "agent", "run_id": "r", "expires": None, "floor": None}

    def test_a_record_that_is_no_debt_is_left_and_the_others_are_released(self):
        base = debts.directory(self.home)
        base.mkdir(parents=True)
        (base / "g-bad.json").write_text(json.dumps(dict(self.record_template(), grant_id="g-bad", owner=["x"])))
        (base / "g-alias.json").write_text(json.dumps(dict(self.record_template(), grant_id="g-other")))
        (base / "g-text.json").write_text("{not json")
        (base / "g-ok.json").write_text(json.dumps(dict(self.record_template(), grant_id="g-ok")))
        vms = VmModel()
        vms.add("u@h1", "g-ok", "tok-SECRET-1")
        lines = self.sweep(vms)
        self.assertEqual(vms.releases, [("u@h1", "g-ok")])
        self.assertEqual(sorted(p.name for p in base.glob("*.json")), ["g-alias.json", "g-bad.json", "g-text.json"])
        self.assertEqual(sum("cannot be read" in line for line in lines), 3)

    def test_a_sweep_stops_within_its_budget_and_the_oldest_tried_go_first(self):
        base = debts.directory(self.home)
        base.mkdir(parents=True)
        for index in range(5):
            (base / ("g-%d.json" % index)).write_text(json.dumps(dict(self.record_template(), grant_id="g-%d" % index,
                                                                      host="u@h%d" % index)))
        ticks = Ticks()
        silent = VmModel(ticks)
        silent.down.update("u@h%d" % i for i in range(5))

        class Slow:
            def run(self, host, argv, **kwargs):
                ticks.spent(kwargs.get("timeout", 60))  # a call that takes all it is given
                return SSH_DOWN
        lines = self.sweep(Slow(), budget=60, clock=ticks)
        self.assertLessEqual(ticks.now, 60)  # never past the budget
        left = [line for line in lines if "left for the next progon command" in line]
        self.assertTrue(left)
        tried = sorted((json.loads(p.read_text()).get("tried") or 0, p.name) for p in base.glob("*.json"))
        untried_first = [name for t, name in tried if not t]
        # the next sweep starts with the debts this one did not try
        ticks2 = Ticks()
        order = []

        class Recording:
            def run(self, host, argv, **kwargs):
                order.append(argv[argv.index("--grant") + 1])
                ticks2.spent(kwargs.get("timeout", 60))
                return SSH_DOWN
        self.sweep(Recording(), budget=60, clock=ticks2)
        self.assertEqual(order[0] + ".json", untried_first[0])

    def test_a_cancel_stops_the_sweep(self):
        self.owed_run()
        vms = VmModel()
        vms.add("u@h1", "g-1", "tok-SECRET-1")
        lines = self.sweep(vms, interrupted=lambda: True)
        self.assertEqual((vms.releases, self.debt_files()), ([], ["g-1.json", "g-1.lock"]))
        self.assertIn("left for the next progon command", lines[0])

    def test_a_start_whose_answer_is_lost_keeps_the_latest_end_past_the_runs_timeout(self):
        for case, start in (("ssh", SSH_DOWN), ("timeout", "timeout")):
            with self.subTest(case=case):
                before = int(time.time())
                code, report = self.run_with(LosingServer(self.clock, replies_with(start=start, release=SSH_DOWN)))
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                end = report["meta"]["release_debt"]["expires"]
                self.assertGreaterEqual(end, before + 60)  # the run's timeout_seconds after the start was asked
                release = next(s for s in report["stages"] if s["name"] == "release")
                self.assertIn(debts.when(end), release["reason"])
                vms = VmModel()
                vms.add("u@h1", "g-1", "tok-SECRET-1")
                self.sweep(vms)
                self.assertEqual(self.debt_files(), [])

    def test_the_expiry_follows_the_vms_deadlines(self):
        now = [1000]
        srv = types.SimpleNamespace(label="vm1", host="u@h1", root=ROOT)
        grant = server.Grant(srv, "g-e", "tok-e", {"activation_deadline": "1970-01-01T00:21:40Z"})  # 1300
        hold = debts.Hold.open(self.home, srv, grant, "r", "agent", now=lambda: now[0])
        self.assertEqual(hold.record["expires"], 1300)
        now[0] = 1100
        hold.observe("upload", {})  # every call before start renews the activation deadline
        self.assertEqual(self.record("g-e")["expires"], 1400)
        hold.observe("start", {"lease_deadline": "1970-01-01T01:00:00Z"})
        self.assertEqual(self.record("g-e")["expires"], 3600)
        now[0] = 5000
        hold.observe("wait", {})  # a started grant keeps its lease
        self.assertEqual(self.record("g-e")["expires"], 3600)
        hold.owe()
        hold.observe("diagnostics", {})  # after the release: nothing is written back
        self.assertEqual(self.record("g-e")["expires"], 3600)

    def test_a_source_store_call_renews_the_expiry_from_its_sending(self):  # row 75
        now = [1000]

        def call(command, args, **keywords):  # an answer 50 s after the sending
            now[0] += 50
            return {"ok": True, "action": "none", "op": "0123456789abcdef"}
        srv = types.SimpleNamespace(label="vm1", host="u@h1", root=ROOT, call=call, clock=lambda: now[0])
        grant = server.Grant(srv, "g-s", "tok-s", {"activation_deadline": "1970-01-01T00:21:40Z"})  # 1300: span 300
        hold = debts.Hold.open(self.home, srv, grant, "r", "agent", now=lambda: now[0])
        self.addCleanup(hold.owe)
        for command, send in (("source-ask", lambda: grant.source_ask(b"m")),
                              ("source-put", lambda: grant.source_put("0123456789abcdef", io.BytesIO(b"")))):
            with self.subTest(command):
                sent = now[0]
                send()
                self.assertEqual(self.record("g-s")["expires"], sent + 300)  # not the answer's moment + 300
        now[0] = 2000
        hold.observe("upload", {})  # upload as before: from the answer
        self.assertEqual(self.record("g-s")["expires"], 2300)

    def test_an_owed_record_is_not_rewritten_by_the_calls_after_the_release(self):
        # start got no answer: no lease, so a later call would move the activation-based expiry
        ticks = iter(range(1_800_000_000, 1_800_000_000 + 10_000, 7))
        with mock.patch.object(debts.time, "time", lambda: next(ticks)):
            fake = FakeServer(self.clock, replies_with(start=SSH_DOWN, release=SSH_DOWN))
            self.run_with(fake)
            before = self.record()
        self.assertEqual(fake.commands()[-1], "diagnostics")
        self.assertEqual(self.record(), before)
        # the next run releases that debt first; its own grant, released, is not written back either
        with mock.patch.object(debts.time, "time", lambda: next(ticks)):
            self.run_with(FakeServer(self.clock, replies_with(start=SSH_DOWN)))
        self.assertEqual(self.debt_files(), [])

    def test_a_failed_update_keeps_the_earlier_record(self):
        real = debts._write
        calls = []

        def failing(path, record):
            calls.append(path.name)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            real(path, record)
        with mock.patch.object(debts, "_write", failing):
            self.owed_run()
        self.assertEqual(self.record()["token"], "tok-SECRET-1")  # the first write's, released later
        self.assertFalse((debts.directory(self.home) / "g-1.json.tmp").exists())

    def test_a_debt_that_cannot_be_kept_says_so_and_names_the_operators_way(self):
        self.home.joinpath(debts.DIR).write_text("not a directory")
        report = self.owed_run()
        reason = self.failed(report)["reason"]
        self.assertIn("no release debt could be kept", reason)
        self.assertIn("release --grant", reason)
        self.assertFalse(report["meta"]["release_debt"]["kept"])
        self.home.joinpath(debts.DIR).unlink()
        code, report = self.run_with(FakeServer(self.clock, replies_with()))
        self.assertEqual((code, report["meta"]["cleanup"]), (EXIT_GREEN, "released"))

    def test_a_debt_written_under_a_permissive_umask_is_still_the_users_alone(self):
        child = (
            "import os, sys; sys.path[:0] = sys.argv[2:]\n"
            "os.umask(0)\n"
            "from progon import debts, server\n"
            "class S: label, host, root = 'vm1', 'u@h1', '/r'\n"
            "g = server.Grant(S, 'g-u', 'tok-u', {'activation_deadline': '2026-11-29T10:05:00Z'})\n"
            "h = debts.Hold.open(sys.argv[1], S, g, 'r', 'agent')\n"
            "h.observe('upload', {})\n"
            "h.owe()\n")
        subprocess.run([sys.executable, "-c", child, str(self.home), *sys.path], check=True)
        base = debts.directory(self.home)
        self.assertEqual({p.name: stat.S_IMODE(p.stat().st_mode) for p in base.iterdir()},
                         {"g-u.json": 0o600, "g-u.lock": 0o600})
        self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o700)

    def test_the_run_settles_earlier_debts_before_it_asks_for_a_grant(self):
        self.owed_run()
        replies = replies_with()
        fake = FakeServer(self.clock, replies)
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands()[0], "release")  # the old grant, before the VMs are asked for room
        self.assertIn("tok-SECRET-1", fake.argv_of_release[0])
        self.assertIn("g-1", fake.argv_of_release[0])
        self.assertEqual(self.debt_files(), [])

    def test_status_list_and_wait_settle_debts_after_their_arguments_and_keep_their_output(self):
        from progon import cli
        for argv, code in ((["status", "--json", "demo-unit-1"], 0), (["list"], 0), (["wait", "demo-unit-1"], None)):
            with self.subTest(argv=argv):
                self.owed_run()
                vms = VmModel()
                vms.add("u@h1", "g-1", "tok-SECRET-1")
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(cli, "load_config", return_value=self.config), \
                        mock.patch.object(server, "local_transport", return_value=vms), \
                        mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                    result = cli.main(argv)
                if argv[0] == "status":
                    json.loads(out.getvalue())
                if code is not None:
                    self.assertEqual(result, code)
                self.assertIn("released grant g-1", err.getvalue())
                self.assertEqual((vms.releases, self.debt_files()), ([("u@h1", "g-1")], []))
        # wait --all with nothing going, and status of an unknown run: the debts are settled all the same
        for argv in (["wait", "--all"], ["status", "no-such-run"]):
            with self.subTest(argv=argv):
                self.owed_run()  # finished: nothing is going, and no run is called no-such-run
                vms = VmModel()
                vms.add("u@h1", "g-1", "tok-SECRET-1")
                with mock.patch.object(cli, "load_config", return_value=self.config), \
                        mock.patch.object(server, "local_transport", return_value=vms), \
                        mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    cli.main(argv)
                self.assertEqual(vms.releases, [("u@h1", "g-1")])
        # a usage error comes first, and no VM is asked
        self.owed_run()
        vms = VmModel()
        with mock.patch.object(cli, "load_config", return_value=self.config), \
                mock.patch.object(server, "local_transport", return_value=vms), \
                mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["list", "--limit", "0"]), 64)
        self.assertEqual(vms.releases, [])

    def test_a_reclaimed_grant_whose_release_failed_is_a_debt_a_later_command_releases(self):
        class Srv:
            label, host, root = "vm2", "u@h2", ROOT

            def acquire(self, request):
                return server.Grant(self, "g-r", "tok-r-new", {"activation_deadline": "2026-11-29T10:05:00Z"})

            def call(self, command, args=(), **kwargs):
                raise server.ServerError("vm2", command, server.SSH_FAILED, "down")
        srv = Srv()
        result = server.reclaim(srv, {}, hold=lambda grant: debts.Hold.open(self.home, srv, grant, "demo-unit-1", "agent"))
        self.assertEqual(result["outcome"], server.RECLAIM_FAILED)
        vms = VmModel()
        vms.add("u@h2", "g-r", "tok-r-new")  # the token of the latest acquire reply
        self.sweep(vms)
        self.assertEqual((vms.releases, vms.grants[("u@h2", "g-r")]["state"], self.debt_files()),
                         ([("u@h2", "g-r")], "released", []))

    def test_a_reclaim_the_vm_answers_ended_leaves_no_debt(self):
        class Srv:
            label, host, root = "vm2", "u@h2", ROOT

            def acquire(self, request):
                return server.Grant(self, "g-r", "tok-r", {})

            def call(self, command, args=(), **kwargs):
                raise server.ServerError("vm2", command, "grant_released", "released")
        srv = Srv()
        result = server.reclaim(srv, {}, hold=lambda grant: debts.Hold.open(self.home, srv, grant, "r", "agent"))
        self.assertEqual((result["outcome"], self.debt_files()), (server.RECLAIM_RELEASED, []))



class StdinVms(VmModel):
    """VmModel that keeps the stdin of each release, in order."""

    def __init__(self):
        super().__init__()
        self.stdins = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] == "release":
            self.stdins.append(stdin if stdin is None or isinstance(stdin, bytes) else stdin.read())
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


class DebtOfAnotherOwnerTest(DebtCase):
    """A debt is released by its grant's credential alone: whatever owner it was written with, with the run that owed
    it gone, from every command that settles debts; never with --owner, and on the channel its record names."""

    OLD = "old-owner"

    def setUp(self):
        super().setUp()
        # the owner of this client is worked out from the session; the debts were written with another one
        environment = mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "sessc"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("PROGON_OWNER", "CODEX_THREAD_ID", "GROK_SESSION_ID", "KIMI_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        self.config = Config(["u@h1", "u@h2"], ROOT, None, None, self.home, [], None, "environment",
                             run_owner="team")
        self.assertEqual(self.config.owner, "team/claude=sessc")
        # another run, finished, for `status` and `wait` to name
        other = self.home / "runs" / "demo-unit-9"
        other.mkdir(parents=True)
        (other / "plan.json").write_text(json.dumps({"run_id": "demo-unit-9", "project": "demo", "kind": "unit"}))
        (other / "state.json").write_text(json.dumps({"status": "finished", "exit": 0}))
        (other / "summary.txt").write_text("progon demo unit: summary of demo-unit-9\n")

    def owe(self):
        """Two debts of a run whose directory is gone, both with the owner OLD: g-a written by this client (its token
        on stdin), g-b by a client before the token on stdin (no `token_stdin`)."""
        base = debts.directory(self.home)
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        for gid, token, stdin in (("g-a", "tok-A", True), ("g-b", "tok-B", None)):
            record = {"grant_id": gid, "token": token, "label": "vm1", "host": "u@h1", "root": ROOT,
                      "owner": self.OLD, "run_id": "demo-unit-0", "acquired": 1000, "activation_span": None,
                      "expires": None, "lease": None, "floor": None, "tried": None}
            if stdin is not None:
                record["token_stdin"] = stdin
            path = base / ("%s.json" % gid)
            path.write_text(json.dumps(record))
            os.chmod(path, 0o600)
        self.assertFalse((self.home / "runs" / "demo-unit-0").exists())
        self.assertEqual(self.debt_files(), ["g-a.json", "g-b.json"])

    def assert_released(self, argvs, stdins):
        """g-a released with its token on stdin, g-b with --token, neither with --owner; no debt left."""
        by_grant = {argv[argv.index("--grant") + 1]: (argv, stdin) for argv, stdin in zip(argvs, stdins)}
        self.assertEqual(sorted(by_grant), ["g-a", "g-b"])
        argv, stdin = by_grant["g-a"]
        self.assertIn("--token-stdin", argv)
        self.assertNotIn("tok-A", " ".join(argv))
        self.assertEqual((stdin or b"").split(b"\n", 1)[0], b"tok-A")
        argv, stdin = by_grant["g-b"]
        self.assertEqual(argv[argv.index("--token") + 1], "tok-B")
        self.assertNotIn("--token-stdin", argv)
        for argv in argvs:
            self.assertNotIn("--owner", argv)
        self.assertEqual(self.debt_files(), [])

    def test_status_wait_and_list_release_the_debts_of_another_owner(self):
        from progon import cli
        for argv in (["status", "demo-unit-9"], ["wait", "demo-unit-9"], ["list"]):
            with self.subTest(argv=argv):
                self.owe()
                vms = StdinVms()
                vms.add("u@h1", "g-a", "tok-A")
                vms.add("u@h1", "g-b", "tok-B")
                with mock.patch.object(cli, "load_config", return_value=self.config), \
                        mock.patch.object(server, "local_transport", return_value=vms), \
                        mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(sorted(vms.releases), [("u@h1", "g-a"), ("u@h1", "g-b")])
                releases = [argv for argv in vms.argvs if argv[2] == "release"]
                self.assertEqual(len(releases), 2)
                self.assert_released(releases, vms.stdins)

    def test_a_new_run_releases_the_debts_of_another_owner_before_it_asks_for_a_grant(self):
        self.owe()
        fake = FakeServer(self.clock, replies_with())
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        commands = [command for _, command, _, _ in fake.records]
        first_ask = min(commands.index("status"), commands.index("acquire"))
        # every call before the run asks for a grant: the two releases of the debts, each one record
        before = fake.records[:first_ask]
        self.assertEqual(sorted((host, argv[argv.index("--grant") + 1]) for host, command, argv, _ in before
                                if command == "release"), [("u@h1", "g-a"), ("u@h1", "g-b")])
        self.assertEqual([command for _, command, _, _ in before], ["release", "release"])
        self.assert_released([argv for _, _, argv, _ in before], [stdin for _, _, _, stdin in before])


class LosingServer(FakeServer):
    """A reply "timeout" is a call that does not answer in time."""

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] in self.replies and self.replies[argv[2]] == ["timeout"]:
            self.calls.append((host, argv[2]))
            raise subprocess.TimeoutExpired(argv, timeout)
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


if __name__ == "__main__":
    unittest.main()
