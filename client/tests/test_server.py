"""The progon-server protocol client (protocol §3) against a fake transport that answers as the protocol says."""

import base64
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

from progon import archive, server
from progon.errors import EXIT_USAGE, ProgonError
from progon.server import (ClientOutdated, Grant, Refused, Server, ServerError, SshTransport, acquire,
                           load_environment)

ROOT = "/srv/progon"
REQUEST = {"owner": "agent", "request_key": "run-1", "project": "demo", "task": "progon unit run-1",
           "cpu": 2, "memory_mib": 2048, "disk_mib": 4096}


def ok(**payload):
    return (0, json.dumps(dict(payload, ok=True)).encode(), b"")


def fail(code, exit_code, details=None, stream=False):
    body = json.dumps({"ok": False, "error": {"code": code, "message": "m", "details": details or {}}}).encode()
    return (exit_code, b"", body) if stream else (exit_code, body, b"")


def status(cpu, memory_mib, disk_mib=100000, capacity=None, draining=None, **more):
    return ok(room={"cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib}, active_grants=0, own=[],
              capacity=capacity or {"cpu": 14, "memory_mib": 61440, "disk_mib": 400000}, draining=draining, **more)


def builder(state, reason=None, hint=None, evictable_mib=0):
    """`status.image_build` of protocol §3."""
    return {"state": state, "reason": reason, "hint": hint, "evictable_mib": evictable_mib,
            "measured_at": "2026-12-09T10:00:00Z" if evictable_mib else None}


def drained(reason="docker upgrade"):
    return {"reason": reason, "since": "2026-11-22T10:00:00Z"}


class FakeTransport:
    """Answers each (host, command) with its scripted replies in turn; the last one repeats."""

    def __init__(self, replies):
        self.replies = {key: list(value) if isinstance(value, list) else [value] for key, value in replies.items()}
        self.calls = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        command = argv[2]
        data = stdin if isinstance(stdin, bytes) else stdin.read() if stdin is not None else None
        self.calls.append((host, argv, data))
        queue = self.replies[(host, command)]
        code, out, err = queue.pop(0) if len(queue) > 1 else queue[0]
        if stdout is not None:
            stdout.write(out)
            out = b""
        return code, out, err

    def commands(self, host=None):
        return [(h, argv[2]) for h, argv, _ in self.calls if host is None or h == host]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def servers(transport, count=2):
    return [Server(transport, "h%d" % n, ROOT, "vm%d" % n) for n in range(1, count + 1)]


RESET = (255, b"", b"kex_exchange_identification: read: Connection reset by peer\n")


class CallTest(unittest.TestCase):
    def test_command_line_is_the_server_pyz_with_the_protocol(self):
        transport = FakeTransport({("h1", "status"): status(4, 8192)})
        servers(transport, 1)[0].status("agent")
        self.assertEqual(transport.calls[0][1], ["python3", ROOT + "/bin/progon-server.pyz", "status", "--protocol", "1",
                                                 "--owner", "agent"])

    def test_error_reply_keeps_code_details_and_exit_class(self):
        transport = FakeTransport({("h1", "status"): fail("config_invalid", 4, {"key": "reserve.cpu"})})
        with self.assertRaises(ServerError) as caught:
            servers(transport, 1)[0].status("agent")
        self.assertEqual((caught.exception.code, caught.exception.exit_code, caught.exception.details),
                         ("config_invalid", 4, {"key": "reserve.cpu"}))
        self.assertFalse(caught.exception.transport)

    def test_client_outdated_names_the_update_command(self):
        details = {"server_protocol": 2, "client_path": ROOT + "/dist/progon.pyz", "client_version": "0.3.0"}
        transport = FakeTransport({("h1", "hello"): fail("client_outdated", 4, details)})
        with self.assertRaises(ClientOutdated) as caught:
            servers(transport, 1)[0].hello()
        self.assertEqual(caught.exception.code, "client_outdated")
        self.assertTrue(caught.exception.line().endswith("; update with: progon update"))

    def test_a_wait_of_0_seconds_asks_for_the_state_at_once(self):
        # after a stop the client reads the container's end without waiting (protocol §3: wait --seconds 0..300)
        transport = FakeTransport({("h1", "wait"): ok(state="exited", exit_code=137, oom_killed=False,
                                                      finished_at="f")})
        Grant(servers(transport, 1)[0], "g1", "secret").wait(0)
        argv = transport.calls[0][1]
        self.assertEqual(argv[argv.index("--seconds") + 1], "0")

    def test_stream_command_error_comes_on_stderr(self):
        transport = FakeTransport({("h1", "upload"): fail("upload_too_large", 4, stream=True)})
        grant = Grant(servers(transport, 1)[0], "g1", "secret")
        with self.assertRaises(ServerError) as caught:
            grant.upload(io.BytesIO(b"tar"))
        self.assertEqual((caught.exception.code, caught.exception.exit_code), ("upload_too_large", 4))

    def test_ssh_failure_without_a_reply_is_a_transport_failure(self):
        transport = FakeTransport({("h1", "status"): (255, b"", b"ssh: connect to host h1 port 22: No route\n")})
        with self.assertRaises(ServerError) as caught:
            servers(transport, 1)[0].status("agent")
        self.assertEqual(caught.exception.code, server.SSH_FAILED)
        self.assertTrue(caught.exception.transport)

    def test_text_instead_of_json_is_a_bad_reply(self):
        transport = FakeTransport({("h1", "status"): (1, b"Traceback ...\n", b"")})
        with self.assertRaises(ServerError) as caught:
            servers(transport, 1)[0].status("agent")
        self.assertEqual(caught.exception.code, server.BAD_REPLY)

    def test_an_acquire_reply_without_a_grant_is_a_bad_reply_in_the_calls_log(self):
        logged = []
        transport = FakeTransport({("h1", "acquire"): ok()})
        with self.assertRaises(ServerError) as caught:
            Server(transport, "h1", ROOT, "vm1", logged.append).acquire(REQUEST)
        self.assertEqual(caught.exception.code, server.BAD_REPLY)
        self.assertEqual(len(logged), 2)
        self.assertEqual(logged[0], "vm1 acquire: ok")
        self.assertTrue(logged[1].startswith("vm1 acquire: exit "))
        self.assertIn(server.BAD_REPLY, logged[1])

    def test_credentialed_calls_carry_grant_and_token_and_the_log_never_the_token(self):
        logged = []
        transport = FakeTransport({("h1", "stop"): ok(stopped=True)})
        grant = Grant(Server(transport, "h1", ROOT, "vm1", logged.append), "g1", "tok-123")
        grant.stop()
        self.assertEqual(transport.calls[0][1][5:], ["--grant", "g1", "--token", "tok-123"])
        self.assertEqual(logged, ["vm1 stop: ok"])

    def test_live_decodes_the_file_tails(self):
        files = {"progon/phase.txt": {"size": 5, "tail_b64": base64.b64encode(b"test\n").decode()}}
        transport = FakeTransport({("h1", "live"): ok(state={"state": "running"}, files=files)})
        grant = Grant(servers(transport, 1)[0], "g1", "t")
        self.assertEqual(grant.live(["progon/phase.txt", "progon/stages.tsv"], 4096), {"progon/phase.txt": "test\n"})
        self.assertEqual(transport.calls[0][1][9:], ["--file", "progon/phase.txt", "--file", "progon/stages.tsv",
                                                     "--max-bytes", "4096"])

    def test_wait_seconds_are_capped_at_the_protocol_limit(self):
        transport = FakeTransport({("h1", "wait"): ok(state="running")})
        Grant(servers(transport, 1)[0], "g1", "t").wait(900)
        self.assertEqual(transport.calls[0][1][9:], ["--seconds", "300"])

    def test_start_sends_the_runner_spec_as_json_on_stdin(self):
        transport = FakeTransport({("h1", "start"): ok(container_id="c", started_at="t", lease_deadline="d")})
        Grant(servers(transport, 1)[0], "g1", "t").start({"image": "python:3.12", "cpu": 2})
        self.assertEqual(json.loads(transport.calls[0][2]), {"image": "python:3.12", "cpu": 2})


class AcquireTest(unittest.TestCase):
    def test_the_vm_with_most_room_is_asked_first(self):
        transport = FakeTransport({("h1", "status"): status(8, 4096), ("h2", "status"): status(4, 16384),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t", workdir="w")})
        chosen, grant = acquire(servers(transport), REQUEST)
        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))
        self.assertNotIn(("h1", "acquire"), transport.commands())

    def test_equal_memory_room_prefers_more_cpu_and_status_keeps_the_request_owner(self):
        transport = FakeTransport({("h1", "status"): status(4, 8192), ("h2", "status"): status(8, 8192),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t"),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})

        chosen, grant = acquire(servers(transport), REQUEST)

        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))
        status_owners = {host: argv[argv.index("--owner") + 1] for host, argv, _ in transport.calls
                         if argv[2] == "status"}
        self.assertEqual(status_owners, {"h1": "agent", "h2": "agent"})

    def test_a_vm_short_only_of_a_room_it_estimates_is_asked_after_those_that_fit(self):
        short = dict(cpu=8, memory_mib=16384, disk_mib=REQUEST["disk_mib"] - 1)
        refusal = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]})
        transport = FakeTransport({("h1", "status"): status(**short, room_provisional=["disk_mib"]),
                                   ("h2", "status"): status(4, 4096),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t"),
                                   ("h2", "acquire"): [ok(grant_id="g2", token="t"), refusal]})
        self.assertEqual(acquire(servers(transport), REQUEST)[0].label, "vm2")
        self.assertNotIn(("h1", "acquire"), transport.commands())
        self.assertEqual(acquire(servers(transport), REQUEST)[0].label, "vm1")

    def test_a_vm_short_of_a_room_it_measures_is_not_asked(self):
        for name, room, more in (("an older server", {}, {}), ("nothing estimated", {}, {"room_provisional": []}),
                                 ("memory short too", {"memory_mib": 1024}, {"room_provisional": ["disk_mib"]}),
                                 ("not a list", {}, {"room_provisional": "disk_mib"})):
            with self.subTest(name):
                short = dict(dict(cpu=8, memory_mib=16384, disk_mib=REQUEST["disk_mib"] - 1), **room)
                transport = FakeTransport({("h1", "status"): status(**short, **more)})
                with self.assertRaises(Refused):
                    acquire(servers(transport, 1), REQUEST)
                self.assertNotIn(("h1", "acquire"), transport.commands())

    def test_acquire_sends_the_request_with_its_idempotent_key(self):
        transport = FakeTransport({("h1", "status"): status(8, 8192), ("h1", "acquire"): ok(grant_id="g", token="t")})
        acquire(servers(transport, 1), REQUEST)
        argv = [a for _, a, _ in transport.calls if a[2] == "acquire"][0]
        self.assertEqual(argv[5:], ["--owner", "agent", "--request-key", "run-1", "--project", "demo", "--task",
                                    "progon unit run-1", "--cpu", "2", "--memory-mib", "2048", "--disk-mib", "4096"])

    def test_insufficient_capacity_moves_on_to_the_next_vm(self):
        holders = [{"grant_id": "x", "task": "other", "cpu": 4, "memory_mib": 8192}]
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
            ("h1", "acquire"): fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"],
                                                                  "holders": holders}),
            ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), REQUEST)
        self.assertEqual(chosen.label, "vm2")

    def test_no_room_and_no_wait_is_refused_at_once(self):
        transport = FakeTransport({("h1", "status"): status(1, 16384), ("h2", "status"): status(8, 1024)})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=0)
        refusal = caught.exception.refusal
        self.assertEqual((refusal["code"], refusal["quota_wait_expired"]), ("insufficient_capacity", False))
        self.assertEqual(refusal["vm_reasons"], {"vm1": {"reason": "insufficient_capacity", "kind": "transient_shortage"},
                                                 "vm2": {"reason": "insufficient_capacity", "kind": "transient_shortage"}})
        self.assertFalse(refusal["never_fits"])
        self.assertEqual(caught.exception.capacity_line,
                         "vm1 (h1): no room now for cpu (requested 2, room 1); vm2 (h2): no room now for memory_mib "
                         "(requested 2048, room 1024)")
        self.assertNotIn("acquire", [c for _, c in transport.commands()])

    def test_a_budget_no_vm_can_ever_grant_ends_the_quota_wait_at_once(self):
        clock = Clock()
        lines = []
        small = {"cpu": 2, "memory_mib": 8192, "disk_mib": 400000}
        transport = FakeTransport({("h1", "status"): status(1, 16384, capacity=small),
                                   ("h2", "status"): status(2, 16384, capacity={**small, "cpu": 1})})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=600, on_wait=lines.append, clock=clock)
        refusal = caught.exception.refusal
        self.assertEqual((clock.now, lines), (1000.0, []))
        self.assertEqual((refusal["never_fits"], refusal["quota_wait_expired"]), (True, False))
        self.assertEqual(refusal["vm_reasons"], {
            "vm1": {"reason": "insufficient_capacity", "kind": "measurement_boundary", "capacity": {"cpu": 2}},
            "vm2": {"reason": "insufficient_capacity", "kind": "exceeds_static_cap", "capacity": {"cpu": 1}}})
        self.assertEqual(caught.exception.capacity_line,
                         "vm1 (h1): cpu 2 equals the VM's capacity 2 (total minus reserves), which measured use never "
                         "leaves free; waiting cannot help; vm2 (h2): cpu 2 exceeds the VM's capacity 1 (total minus "
                         "reserves); waiting cannot help")
        self.assertNotIn("acquire", [c for _, c in transport.commands()])

    def test_a_never_fits_refusal_of_acquire_ends_the_wait_too(self):
        details = {"kind": "exceeds_static_cap", "resources": ["disk_mib"], "capacity": {"disk_mib": 1000},
                   "requested": {"disk_mib": 4096}}
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h1", "acquire"): fail("insufficient_capacity", 10, details)})
        clock = Clock()
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertTrue(caught.exception.refusal["never_fits"])
        self.assertEqual(clock.now, 1000.0)

    def test_a_vm_that_could_fit_later_keeps_the_wait_going(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(1, 16384, capacity={"cpu": 1, "memory_mib": 8192,
                                                                                "disk_mib": 400000}),
                                   ("h2", "status"): status(1, 16384)})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=25, clock=clock)
        self.assertEqual((caught.exception.refusal["never_fits"], caught.exception.refusal["quota_wait_expired"]),
                         (False, True))
        self.assertGreaterEqual(clock.now - 1000.0, 25)

    def test_quota_wait_asks_again_until_a_vm_has_room(self):
        clock = Clock()
        lines = []
        transport = FakeTransport({("h1", "status"): [status(1, 16384), status(1, 16384), status(4, 16384)],
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        _, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=60, on_wait=lines.append, clock=clock)
        self.assertEqual(grant.grant_id, "g")
        self.assertEqual(len(lines), 2)
        self.assertEqual(clock.now - 1000.0, 2 * server.QUOTA_POLL_SECONDS)

    def test_quota_wait_that_expires_says_so(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(1, 16384)})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=25, clock=clock)
        self.assertTrue(caught.exception.refusal["quota_wait_expired"])
        self.assertGreaterEqual(clock.now - 1000.0, 25)

    def test_interrupt_ends_the_quota_wait(self):
        transport = FakeTransport({("h1", "status"): status(1, 16384)})
        with self.assertRaises(server.Interrupted):
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, interrupted=lambda: True, clock=Clock())

    def test_unreachable_vms_are_refused_without_waiting(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): (255, b"", b"ssh: timeout\n"),
                                   ("h2", "status"): (255, b"", b"ssh: timeout\n")})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertEqual(caught.exception.refusal["code"], server.NO_SERVER)
        self.assertEqual(clock.now, 1000.0)

    def test_a_vm_the_network_kept_from_answering_is_asked_again_while_the_wait_lasts(self):
        # sshd's MaxStartups drops a connection when many start at once: a moment, not a VM that is gone
        clock = Clock()
        lines = []
        transport = FakeTransport({("h1", "status"): [RESET, RESET, status(8, 16384)],
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        chosen, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, on_wait=lines.append,
                                clock=clock)
        self.assertEqual((chosen.label, grant.grant_id), ("vm1", "g"))
        self.assertEqual(clock.now - 1000.0, 2 * server.QUOTA_POLL_SECONDS)
        self.assertEqual(len(lines), 2)
        self.assertIn("vm1 (h1) did not answer (ssh_failed)", lines[0])

    def test_a_vm_the_network_keeps_from_answering_ends_the_wait_only_when_it_expires(self):
        for wait in (25, 0):
            with self.subTest(quota_wait=wait):
                clock = Clock()
                transport = FakeTransport({("h1", "status"): RESET, ("h2", "status"): RESET})
                with self.assertRaises(Refused) as caught:
                    acquire(servers(transport), REQUEST, quota_wait_seconds=wait, clock=clock)
                refusal = caught.exception.refusal
                self.assertEqual((refusal["code"], refusal["quota_wait_expired"]), (server.NO_SERVER, bool(wait)))
                self.assertGreaterEqual(clock.now - 1000.0, wait)
                if not wait:
                    self.assertEqual(clock.now, 1000.0)  # no wait asked for: refused at once, as before

    def test_a_failure_that_is_not_of_the_network_ends_the_wait_at_once(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): (255, b"", b"user@h1: Permission denied (publickey).\n")})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertEqual(caught.exception.refusal["code"], server.NO_SERVER)
        self.assertEqual(clock.now, 1000.0)

    def test_an_acquire_the_network_cut_off_is_asked_again_on_the_same_vm(self):
        # the request key is idempotent on the VM: a grant the cut-off acquire made is the one replayed
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h1", "acquire"): [RESET, RESET, ok(grant_id="g1", token="t", replayed=True)]})
        choice = server.Choice()
        lines = []
        chosen, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock, choice=choice,
                                on_wait=lines.append)
        self.assertEqual((chosen.label, grant.grant_id, choice.silent), ("vm1", "g1", {}))
        self.assertEqual([c for c in transport.commands() if c[1] == "acquire"], [("h1", "acquire")] * 3)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].partition("; ")[2], "vm1 (h1) did not answer its acquire (ssh_failed)")

    def keys(self, transport):
        argv = [a for _, a, _ in transport.calls if a[2] == "acquire"]
        return [a[a.index("--request-key") + 1] for a in argv]

    def test_a_grant_whose_answer_was_lost_on_the_last_room_is_taken_back_by_its_key(self):
        # the acquire reached the VM and made the grant; its answer was cut off twice. The grant now takes the room
        # (and the VM may have been drained meanwhile): the next status shows none, and the same key replays it
        for after in (status(0, 0), status(8, 16384, draining=drained())):
            with self.subTest(after=after):
                clock = Clock()
                transport = FakeTransport({("h1", "status"): [status(8, 16384), after],
                                           ("h1", "acquire"): [RESET, RESET, ok(grant_id="g", token="t2",
                                                                                replayed=True)]})
                choice = server.Choice()
                chosen, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock,
                                        choice=choice)
                self.assertEqual((chosen.label, grant.grant_id, choice.silent), ("vm1", "g", {}))
                self.assertEqual(self.keys(transport), ["run-1"] * 3)  # one key: the VM's own grant comes back
                self.assertEqual(clock.now - 1000.0, server.QUOTA_POLL_SECONDS)  # one round on, not the whole wait

    def test_a_lost_grant_the_vm_no_longer_holds_is_refused_and_forgotten(self):
        # the replay of the key finds nothing (the VM had made none): its refusal tells, and the wait goes on
        clock = Clock()
        refusal = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]})
        transport = FakeTransport({("h1", "status"): [status(8, 16384), status(0, 0), status(8, 16384)],
                                   ("h1", "acquire"): [RESET, RESET, refusal, ok(grant_id="g", token="t")]})
        choice = server.Choice()
        chosen, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock, choice=choice)
        self.assertEqual((grant.grant_id, choice.silent), ("g", {}))
        self.assertEqual(self.keys(transport), ["run-1"] * 4)

    def test_no_round_and_no_acquire_begins_after_the_deadline(self):
        clock = Clock()
        # rounds at 0, 10 and 20 s; the wait of 25 s ends in the pause after the third: a fourth status would have
        # shown room, and no acquire is made from it
        transport = FakeTransport({("h1", "status"): [RESET, RESET, RESET, status(8, 16384)],
                                   ("h1", "acquire"): ok(grant_id="late", token="t")})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=25, clock=clock)
        self.assertEqual(transport.commands(), [("h1", "status")] * 3)
        self.assertEqual(clock.now - 1000.0, 25)
        self.assertEqual((caught.exception.refusal["code"], caught.exception.refusal["quota_wait_expired"]),
                         (server.NO_SERVER, True))

    def test_the_first_probe_timeout_keeps_a_subsecond_quota_wait_open(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        calls = []
        run = transport.run

        def delayed_status(host, argv, **kwargs):
            if argv[2] == "status":
                calls.append(host)
                if len(calls) == 1:
                    clock.sleep(1.5)
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return run(host, argv, **kwargs)

        with mock.patch.object(transport, "run", side_effect=delayed_status), self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=2, clock=clock)

        self.assertEqual(clock.now, 1002)
        self.assertEqual(calls, ["h1"])
        self.assertEqual(caught.exception.refusal["vm_reasons"], {"vm1": {"reason": server.CALL_TIMEOUT}})
        self.assertTrue(caught.exception.refusal["quota_wait_expired"])
        self.assertIsNone(caught.exception.capacity_line)

    def test_a_later_acquire_that_loses_its_reply_at_the_deadline_is_not_replayed(self):
        clock = Clock()
        wait = server.QUOTA_POLL_SECONDS + 1
        transport = FakeTransport({("h1", "status"): [status(1, 16384), status(8, 16384)],
                                   ("h1", "acquire"): [RESET, ok(grant_id="late", token="t")]})
        run = transport.run

        def lost_reply(host, argv, **kwargs):
            if argv[2] == "acquire":
                clock.sleep(1)
            return run(host, argv, **kwargs)

        with mock.patch.object(transport, "run", side_effect=lost_reply), self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=wait, clock=clock)

        self.assertEqual(transport.commands(), [("h1", "status"), ("h1", "status"), ("h1", "acquire")])
        self.assertEqual(caught.exception.refusal["vm_reasons"], {"vm1": {"reason": server.SSH_FAILED}})
        self.assertTrue(caught.exception.refusal["quota_wait_expired"])

    def test_a_lasting_vm_failure_keeps_its_reason_when_the_other_vm_cannot_fit(self):
        denied = (255, b"", b"Permission denied (publickey).\n")
        for reply, acquire_reply, reason in ((ok(room={"cpu": 8}), None, server.BAD_REPLY),
                                             ((0, b"not JSON", b""), None, server.BAD_REPLY),
                                             (status(8, 8192), denied, server.SSH_FAILED)):
            with self.subTest(reason=reason, reply=reply):
                clock = Clock()
                wait = server.QUOTA_POLL_SECONDS + 2
                capacity = {"cpu": 1, "memory_mib": 8192, "disk_mib": 100000}
                transport = FakeTransport({("h1", "status"): reply, ("h1", "acquire"): acquire_reply,
                                           ("h2", "status"): status(1, 8192, capacity=capacity)})

                with self.assertRaises(Refused) as caught:
                    acquire(servers(transport), REQUEST, quota_wait_seconds=wait, clock=clock)

                refusal = caught.exception.refusal
                self.assertEqual(refusal["vm_reasons"]["vm1"], {"reason": reason})
                self.assertEqual(refusal["vm_reasons"]["vm2"]["kind"], "exceeds_static_cap")
                self.assertFalse(refusal["never_fits"])
                self.assertTrue(refusal["quota_wait_expired"])
                self.assertEqual(transport.commands("h1").count(("h1", "status")), 1)
                self.assertEqual(clock.now, 1000 + wait)

    def test_a_malformed_room_does_not_skip_the_next_vm_with_room(self):
        transport = FakeTransport({("h1", "status"): ok(room={"cpu": 8}), ("h2", "status"): status(8, 16384),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, grant = acquire(servers(transport), REQUEST)
        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))

    def test_an_acquire_the_network_cuts_off_to_the_end_is_the_expired_wait_with_its_reason(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h1", "acquire"): RESET})
        choice = server.Choice()
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=25, clock=clock, choice=choice)
        refusal = caught.exception.refusal
        self.assertEqual((refusal["code"], refusal["quota_wait_expired"]), (server.NO_SERVER, True))
        self.assertEqual(refusal["vm_reasons"]["vm1"]["reason"], server.SSH_FAILED)
        self.assertEqual(list(choice.silent), ["vm1"])  # for the reclaim of a grant it may have made
        # without a wait, the acquire's own error, as before
        with self.assertRaises(ServerError):
            acquire(servers(FakeTransport({("h1", "status"): status(8, 16384), ("h1", "acquire"): RESET}), 1),
                    REQUEST, quota_wait_seconds=0, clock=Clock())

    def test_a_vm_whose_failure_lasts_is_not_asked_again_while_another_keeps_the_wait(self):
        clock = Clock()
        denied = (255, b"", b"u@h1: Permission denied (publickey).\n")
        transport = FakeTransport({("h1", "status"): denied, ("h2", "status"): [RESET, RESET, status(8, 16384)],
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertEqual(chosen.label, "vm2")
        self.assertEqual(transport.commands("h1"), [("h1", "status")])
        # an acquire denied the same way is not asked again at once either
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h1", "acquire"): denied})
        with self.assertRaises(ServerError):
            acquire(servers(transport, 1), REQUEST)
        self.assertEqual([c for c in transport.commands() if c[1] == "acquire"], [("h1", "acquire")])

    def test_a_vm_that_grants_is_taken_in_the_round_another_did_not_answer(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): RESET, ("h2", "status"): status(8, 16384),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertEqual((chosen.label, clock.now), ("vm2", 1000.0))

    def test_an_acquire_without_reply_is_retried_on_the_same_vm_first(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
                                   ("h1", "acquire"): [(255, b"", b"broken pipe\n"), ok(grant_id="g1", token="t")]})
        chosen, grant = acquire(servers(transport), REQUEST)
        self.assertEqual((chosen.label, grant.grant_id), ("vm1", "g1"))
        self.assertEqual([c for c in transport.commands() if c[1] == "acquire"], [("h1", "acquire"), ("h1", "acquire")])

    def test_an_acquire_silent_twice_moves_on_to_the_next_vm_and_is_remembered(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
                                   ("h1", "acquire"): (255, b"", b"broken pipe\n"),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        choice = server.Choice(now=lambda: 36000.0)
        chosen, grant = acquire(servers(transport), REQUEST, choice=choice)
        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))
        self.assertEqual([c for c in transport.commands() if c[1] == "acquire"],
                         [("h1", "acquire"), ("h1", "acquire"), ("h2", "acquire")])
        self.assertEqual({label: (srv.host, sent) for label, (srv, sent) in choice.silent.items()},
                         {"vm1": ("h1", 36000.0)})

    def test_an_acquire_silent_everywhere_ends_with_its_error(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h1", "acquire"): (255, b"", b"broken pipe\n")})
        choice = server.Choice()
        with self.assertRaises(ServerError) as caught:
            acquire(servers(transport, 1), REQUEST, choice=choice)
        self.assertEqual(caught.exception.code, server.SSH_FAILED)
        self.assertEqual(list(choice.silent), ["vm1"])

    def test_a_silent_vm_that_later_grants_is_the_choice_not_an_orphan(self):
        clock = Clock()
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
            ("h1", "acquire"): [(255, b"", b"x\n"), (255, b"", b"x\n"), ok(grant_id="g1", token="t", replayed=True)],
            ("h2", "acquire"): fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]})})
        choice = server.Choice()
        chosen, grant = acquire(servers(transport), REQUEST, quota_wait_seconds=60, clock=clock, choice=choice)
        self.assertEqual((chosen.label, grant.grant_id, choice.silent), ("vm1", "g1", {}))

    def test_a_final_acquire_error_is_not_moved_to_another_vm(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
                                   ("h1", "acquire"): fail("invalid_spec", 4)})
        with self.assertRaises(ServerError) as caught:
            acquire(servers(transport), REQUEST)
        self.assertEqual(caught.exception.code, "invalid_spec")
        self.assertNotIn(("h2", "acquire"), transport.commands())

    def test_client_outdated_on_any_vm_ends_the_request(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h2", "status"): fail("client_outdated", 4, {"server_protocol": 2})})
        with self.assertRaises(ClientOutdated):
            acquire(servers(transport), REQUEST)


class ReclaimTest(unittest.TestCase):
    """A VM that gave no reply to acquire may hold a grant: the same request key is replayed there and released."""

    def reclaim(self, replies):
        transport = FakeTransport(replies)
        return server.reclaim(servers(transport, 1)[0], REQUEST), transport

    def test_the_grant_the_silent_acquire_made_is_replayed_and_released(self):
        result, transport = self.reclaim({("h1", "acquire"): ok(grant_id="g1", token="t2", replayed=True),
                                          ("h1", "release"): ok(state="released")})
        self.assertEqual(result, {"outcome": server.RECLAIM_RELEASED, "replayed": True, "code": None})
        acquire_argv = [a for _, a, _ in transport.calls if a[2] == "acquire"][0]
        self.assertEqual(acquire_argv[acquire_argv.index("--request-key") + 1], REQUEST["request_key"])
        release_argv = [a for _, a, _ in transport.calls if a[2] == "release"][0]
        self.assertEqual((release_argv[release_argv.index("--grant") + 1],
                          release_argv[release_argv.index("--token") + 1]), ("g1", "t2"))

    def test_a_vm_that_had_no_grant_gets_its_new_one_released_too(self):
        result, _ = self.reclaim({("h1", "acquire"): ok(grant_id="g9", token="t"),
                                  ("h1", "release"): ok(state="released")})
        self.assertEqual(result, {"outcome": server.RECLAIM_RELEASED, "replayed": False, "code": None})

    def test_a_vm_still_silent_is_left_to_expire(self):
        result, transport = self.reclaim({("h1", "acquire"): (255, b"", b"ssh: connect to host h1: Connection "
                                                                         b"timed out\n")})
        self.assertEqual(result, {"outcome": server.RECLAIM_SILENT, "replayed": False, "code": server.SSH_FAILED})
        self.assertEqual(transport.commands(), [("h1", "acquire")])

    def test_a_refusal_means_the_vm_holds_no_grant_of_the_key(self):
        result, _ = self.reclaim({("h1", "acquire"): fail("insufficient_capacity", 10, {"kind": "transient_shortage"})})
        self.assertEqual(result, {"outcome": server.RECLAIM_NONE, "replayed": False, "code": "insufficient_capacity"})

    def test_a_release_that_fails_is_reported(self):
        result, _ = self.reclaim({("h1", "acquire"): ok(grant_id="g1", token="t", replayed=True),
                                  ("h1", "release"): fail("cleanup_pending", 10)})
        self.assertEqual(result, {"outcome": server.RECLAIM_FAILED, "replayed": True, "code": "cleanup_pending"})


class RepositoryTest(unittest.TestCase):
    """`acquire --repository` goes only to a VM whose `status` names the feature (protocol §3): an older server refuses
    an argument it does not know, so it is asked as before."""

    NAMED = dict(REQUEST, repository="https://git.example.org/team/demo.git")
    FEATURES = ["export_paths", "token_stdin", "report", "stats", "repository"]

    def acquire_argv(self, transport):
        return [argv[5:] for _, argv, _ in transport.calls if argv[2] == "acquire"]

    def test_the_repository_goes_only_to_a_vm_that_names_the_feature(self):
        for features, request, sent in (
                (FEATURES_ABSENT, self.NAMED, False), (self.FEATURES, self.NAMED, True),
                (["export_paths", "stats"], self.NAMED, False), ("repository", self.NAMED, False),
                (self.FEATURES, REQUEST, False)):
            with self.subTest(features=features, repository=request.get("repository")):
                more = {} if features is FEATURES_ABSENT else {"features": features}
                transport = FakeTransport({("h1", "status"): status(8, 8192, **more),
                                           ("h1", "acquire"): ok(grant_id="g", token="t")})
                acquire(servers(transport, 1), request)
                [argv] = self.acquire_argv(transport)
                self.assertEqual(argv[:14], ["--owner", "agent", "--request-key", "run-1", "--project", "demo",
                                             "--task", "progon unit run-1", "--cpu", "2", "--memory-mib", "2048",
                                             "--disk-mib", "4096"])
                self.assertEqual(argv[14:], ["--repository=" + self.NAMED["repository"]] if sent else [])

    def test_each_vm_is_asked_by_what_its_own_status_named(self):
        # the VM with the most room is an older server; once it refuses for capacity the next one, a current server,
        # gets the key
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384), ("h2", "status"): status(8, 8192, features=self.FEATURES),
            ("h1", "acquire"): fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]}),
            ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), self.NAMED)
        self.assertEqual(chosen.label, "vm2")
        acquires = {host: argv[5:] for host, argv, _ in transport.calls if argv[2] == "acquire"}
        self.assertFalse(any(arg.startswith("--repository") for arg in acquires["h1"]))
        self.assertEqual(acquires["h2"][-1], "--repository=" + self.NAMED["repository"])

    def test_the_reclaim_of_a_silent_acquire_repeats_it_with_the_repository(self):
        transport = FakeTransport({("h1", "status"): status(8, 8192, features=self.FEATURES),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t2", replayed=True),
                                   ("h1", "release"): ok(state="released")})
        [vm] = servers(transport, 1)
        vm.status("agent")
        server.reclaim(vm, self.NAMED)
        [argv] = self.acquire_argv(transport)
        self.assertEqual(argv[-1], "--repository=" + self.NAMED["repository"])

    def test_a_name_that_starts_with_a_dash_is_one_argument(self):
        transport = FakeTransport({("h1", "status"): status(8, 8192, features=self.FEATURES),
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        acquire(servers(transport, 1), dict(REQUEST, repository="-demo"))
        [argv] = self.acquire_argv(transport)
        self.assertEqual(argv[14:], ["--repository=-demo"])


FEATURES_ABSENT = object()  # a status without `features`: a server before it


class ImageBuildChoiceTest(unittest.TestCase):
    """A kind with image_build goes only to a VM whose status says it can build project images (protocol §3
    `status.image_build`), and asks it with `--image-build`; other kinds choose among all VMs as before."""

    BUILDING = dict(REQUEST, image_build=True)
    HINT = "set buildkit_image in server.toml (install.md)"

    def mixed_pool(self):
        """An old server (no field), one not set up, one whose check passes, and a ready one with the least room."""
        return FakeTransport({
            ("h1", "status"): status(14, 60000),
            ("h2", "status"): status(14, 60000,
                                      image_build=builder("unavailable", "buildkit_image_missing", self.HINT)),
            ("h3", "status"): status(14, 60000, image_build=builder("unknown", "builder_failed", "retry later")),
            ("h4", "status"): status(4, 8192, image_build=builder("ready")),
            ("h1", "acquire"): ok(grant_id="g1", token="t"), ("h2", "acquire"): ok(grant_id="g2", token="t"),
            ("h3", "acquire"): ok(grant_id="g3", token="t"), ("h4", "acquire"): ok(grant_id="g4", token="t")})

    def acquires(self, transport):
        return [(host, argv[5:]) for host, argv, _ in transport.calls if argv[2] == "acquire"]

    def test_only_the_ready_vm_gets_the_acquire_and_with_the_flag(self):
        transport = self.mixed_pool()
        chosen, grant = acquire(servers(transport, 4), self.BUILDING)
        self.assertEqual((chosen.label, grant.grant_id), ("vm4", "g4"))
        self.assertEqual([host for host, _ in self.acquires(transport)], ["h4"])
        self.assertEqual(self.acquires(transport)[0][1][-1], "--image-build")

    def test_a_kind_without_image_build_takes_any_vm_and_sends_no_flag(self):
        transport = self.mixed_pool()
        chosen, _ = acquire(servers(transport, 4), REQUEST)
        self.assertEqual(chosen.label, "vm1")  # the most room, though its server cannot build
        self.assertNotIn("--image-build", self.acquires(transport)[0][1])

    def test_room_with_evictable_space_is_taken_as_the_server_gives_it(self):
        # vm1's disk room is just the request, and most of it is what eviction could free: the client chooses by
        # the room as given (the server counts the evictable in it), more memory first, never less the evictable
        tight = status(8, 16384, disk_mib=REQUEST["disk_mib"],
                       image_build=builder("ready", evictable_mib=REQUEST["disk_mib"]))
        transport = FakeTransport({("h1", "status"): tight,
                                   ("h2", "status"): status(8, 8192, image_build=builder("ready")),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t"),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), self.BUILDING)
        self.assertEqual(chosen.label, "vm1")

    def test_no_ready_vm_is_refused_before_any_acquire_with_each_vm_s_reason(self):
        transport = self.mixed_pool()
        transport.replies[("h4", "status")] = [status(4, 8192, image_build=builder("unknown", "check_unavailable"))]
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 4), self.BUILDING, quota_wait_seconds=0)
        self.assertEqual(self.acquires(transport), [])
        refusal = caught.exception.refusal
        self.assertEqual(refusal["code"], "image_builder_unavailable")
        seen = {vm: (r["reason"], r["state"], r["builder_reason"]) for vm, r in refusal["vm_reasons"].items()}
        self.assertEqual(seen,
                         {"vm1": ("image_builder_unavailable", "outdated", None),
                          "vm2": ("image_builder_unavailable", "unavailable", "buildkit_image_missing"),
                          "vm3": ("image_builder_unavailable", "unknown", "builder_failed"),
                          "vm4": ("image_builder_unavailable", "unknown", "check_unavailable")})
        self.assertEqual(refusal["vm_reasons"]["vm2"]["hint"], self.HINT)  # what to set up, from the server
        self.assertEqual(refusal["never_fits"], False)

    def test_each_vm_s_line_names_it_its_reason_and_the_server_s_hint_or_the_advice_in_its_place(self):
        transport = self.mixed_pool()
        transport.replies.update({
            ("h3", "status"): [status(14, 60000, image_build=builder("unknown", "builder_failed",
                                                                     "restart the builder"))],
            ("h4", "status"): [status(4, 8192, image_build=builder("unknown", "check_unavailable"))],
            ("h5", "status"): [status(14, 60000, image_build=builder("unavailable", "runner_is_root"))],
            ("h6", "status"): [status(14, 60000, image_build=builder("unknown"))]})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 6), self.BUILDING, quota_wait_seconds=0)
        parts = re.split(r"; (?=vm\d \(h\d\): )", caught.exception.capacity_line)
        lines = {part.split(" ", 1)[0]: part for part in parts}
        self.assertEqual(sorted(lines), ["vm1", "vm2", "vm3", "vm4", "vm5", "vm6"])  # each line names its VM
        for index in range(1, 7):
            self.assertTrue(lines[f"vm{index}"].startswith(f"vm{index} (h{index}): "))
        self.assertIn("update it", lines["vm1"])  # an old server
        self.assertIn("(buildkit_image_missing)", lines["vm2"])
        self.assertTrue(lines["vm2"].endswith("; " + self.HINT), lines["vm2"])  # the server's hint
        self.assertIn("(builder_failed)", lines["vm3"])
        self.assertTrue(lines["vm3"].endswith("; restart the builder"), lines["vm3"])
        # without a hint: what to set up for a builder not set up, a retry for a passing reason
        self.assertIn("(runner_is_root)", lines["vm5"])
        self.assertTrue(lines["vm5"].endswith("; set it up as progon-server install.md says"), lines["vm5"])
        self.assertIn("(check_unavailable)", lines["vm4"])
        self.assertTrue(lines["vm4"].endswith("; retry later"), lines["vm4"])
        # without a reason: none named
        self.assertEqual(lines["vm6"], "vm6 (h6): cannot build project images now, a passing reason; retry later")

    def test_a_pool_that_cannot_build_for_good_ends_a_quota_wait_at_once(self):
        transport = FakeTransport({
            ("h1", "status"): status(14, 60000),
            ("h2", "status"): status(14, 60000, image_build=builder("unavailable", "runner_is_root", self.HINT))})
        clock = Clock()
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), self.BUILDING, quota_wait_seconds=600, clock=clock)
        self.assertEqual((caught.exception.refusal["code"], clock.now), ("image_builder_unavailable", 1000.0))

    def test_a_passing_reason_keeps_the_quota_wait_until_the_vm_is_ready(self):
        transport = FakeTransport({
            ("h1", "status"): [status(8, 16384, image_build=builder("unknown", "builder_failed")),
                               status(8, 16384, image_build=builder("ready"))],
            ("h1", "acquire"): ok(grant_id="g1", token="t")})
        clock = Clock()
        chosen, _ = acquire(servers(transport, 1), self.BUILDING, quota_wait_seconds=600, clock=clock)
        self.assertEqual(chosen.label, "vm1")
        # not asked while its reason lasted: the acquire comes after the second status
        self.assertEqual(transport.commands(), [("h1", "status"), ("h1", "status"), ("h1", "acquire")])
        self.assertGreater(clock.now, 1000.0)

    def test_the_server_s_own_refusal_of_the_build_moves_on_to_the_next_ready_vm(self):
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384, image_build=builder("ready")),
            ("h2", "status"): status(4, 8192, image_build=builder("ready")),
            ("h1", "acquire"): fail("image_builder_unavailable", 10,
                                    {"reason": "image_store_not_containerd", "hint": "use containerd"}),
            ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), self.BUILDING)
        self.assertEqual(chosen.label, "vm2")
        self.assertEqual([host for host, _ in self.acquires(transport)], ["h1", "h2"])

    def test_the_server_s_refusal_of_the_build_names_its_reason_and_hint(self):
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384, image_build=builder("ready")),
            ("h1", "acquire"): fail("image_builder_unavailable", 10,
                                    {"reason": "image_store_not_containerd", "hint": "use containerd"})})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), self.BUILDING, quota_wait_seconds=0)
        refusal = caught.exception.refusal
        self.assertEqual(refusal["code"], "image_builder_unavailable")
        vm1 = refusal["vm_reasons"]["vm1"]
        self.assertEqual((vm1["builder_reason"], vm1["hint"]), ("image_store_not_containerd", "use containerd"))
        line = caught.exception.capacity_line
        self.assertTrue(line.startswith("vm1 (h1): "), line)
        self.assertIn("(image_store_not_containerd)", line)
        self.assertTrue(line.endswith("; use containerd"), line)

    def test_the_server_s_refusal_of_the_build_passes_or_lasts_by_its_reason(self):
        # protocol §status image_build: builder_failed and check_unavailable pass (`unknown`), the others last
        # (`unavailable`); a refusal that names no reason is taken as one that may pass
        for details, state, builder_reason in (
                ({"reason": "image_store_not_containerd"}, "unavailable", "image_store_not_containerd"),
                ({"reason": "builder_failed"}, "unknown", "builder_failed"),
                ({"reason": "check_unavailable"}, "unknown", "check_unavailable"),
                ({}, "unknown", None)):
            with self.subTest(details=details):
                transport = FakeTransport({
                    ("h1", "status"): status(8, 16384, image_build=builder("ready")),
                    ("h1", "acquire"): fail("image_builder_unavailable", 10, details)})
                with self.assertRaises(Refused) as caught:
                    acquire(servers(transport, 1), self.BUILDING, quota_wait_seconds=0)
                refusal = caught.exception.refusal
                self.assertEqual(refusal["code"], "image_builder_unavailable")
                vm1 = refusal["vm_reasons"]["vm1"]
                self.assertEqual((vm1["state"], vm1["builder_reason"]), (state, builder_reason))

    def test_a_silent_vm_that_refuses_the_build_on_its_replay_is_forgotten(self):
        # vm1's acquire got no reply twice; asked again with its key in the next round, it refuses: it holds no
        # grant of the key, so nothing of it is left to reclaim when vm2 grants
        transport = FakeTransport({
            ("h1", "status"): status(14, 60000, image_build=builder("ready")),
            ("h2", "status"): [status(0, 0, image_build=builder("ready")),
                               status(8, 16384, image_build=builder("ready"))],
            ("h1", "acquire"): [RESET, RESET, fail("image_builder_unavailable", 10, {"reason": "builder_failed"})],
            ("h2", "acquire"): ok(grant_id="g2", token="t")})
        choice = server.Choice()
        chosen, _ = acquire(servers(transport), self.BUILDING, quota_wait_seconds=600, clock=Clock(), choice=choice)
        self.assertEqual(chosen.label, "vm2")
        self.assertEqual([host for host, _ in self.acquires(transport)], ["h1", "h1", "h1", "h2"])
        self.assertEqual(choice.silent, {})


class DrainTest(unittest.TestCase):
    """A VM its operator drained (progon-server `drain`) has no room: the client takes another one, or waits."""

    def test_a_drained_vm_is_not_asked_even_with_the_most_room(self):
        transport = FakeTransport({("h1", "status"): status(14, 60000, draining=drained()),
                                   ("h2", "status"): status(4, 8192), ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), REQUEST)
        self.assertEqual(chosen.label, "vm2")
        self.assertNotIn(("h1", "acquire"), transport.commands())

    def test_a_vm_drained_after_its_status_moves_the_acquire_on(self):
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384), ("h2", "status"): status(4, 8192),
            ("h1", "acquire"): fail("draining", 10, {"reason": "kernel", "since": "x", "retryable": True}),
            ("h2", "acquire"): ok(grant_id="g2", token="t")})
        chosen, _ = acquire(servers(transport), REQUEST)
        self.assertEqual(chosen.label, "vm2")

    def test_a_drain_reported_by_acquire_names_the_vm_in_the_refusal(self):
        transport = FakeTransport({
            ("h1", "status"): status(8, 16384),
            ("h1", "acquire"): fail("draining", 10, {"reason": "kernel", "since": "x", "retryable": True})})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=0)
        self.assertEqual(caught.exception.capacity_line, "vm1 (h1): draining (kernel)")

    def test_all_vms_drained_without_a_wait_is_refused_with_the_reasons(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384, draining=drained()),
                                   ("h2", "status"): status(8, 16384, draining={"reason": None, "since": "x"})})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=0)
        refusal = caught.exception.refusal
        self.assertEqual((refusal["code"], refusal["never_fits"], refusal["quota_wait_expired"]),
                         ("draining", False, False))
        self.assertEqual(refusal["vm_reasons"], {"vm1": {"reason": "draining", "drain_reason": "docker upgrade"},
                                                 "vm2": {"reason": "draining", "drain_reason": None}})
        self.assertEqual(caught.exception.capacity_line, "vm1 (h1): draining (docker upgrade); vm2 (h2): draining")

    def test_the_quota_wait_waits_through_a_drain_until_the_undrain(self):
        clock = Clock()
        lines = []
        transport = FakeTransport({("h1", "status"): [status(8, 16384, draining=drained()),
                                                      status(8, 16384, draining=drained()), status(8, 16384)],
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        _, grant = acquire(servers(transport, 1), REQUEST, quota_wait_seconds=60, on_wait=lines.append, clock=clock)
        self.assertEqual(grant.grant_id, "g")
        self.assertEqual(len(lines), 2)
        self.assertIn("vm1 (h1): draining (docker upgrade)", lines[0])
        self.assertEqual([c for c in transport.commands() if c[1] == "acquire"], [("h1", "acquire")])

    def test_a_wait_that_ends_with_every_vm_drained_is_an_expired_wait(self):
        clock = Clock()
        transport = FakeTransport({("h1", "status"): status(8, 16384, draining=drained())})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=25, clock=clock)
        refusal = caught.exception.refusal
        self.assertEqual((refusal["code"], refusal["quota_wait_expired"]), ("draining", True))
        self.assertGreaterEqual(clock.now - 1000.0, 25)

    def test_a_drain_keeps_the_wait_going_beside_a_vm_that_can_never_fit(self):
        clock = Clock()
        small = {"cpu": 1, "memory_mib": 8192, "disk_mib": 400000}
        transport = FakeTransport({("h1", "status"): status(8, 16384, draining=drained()),
                                   ("h2", "status"): status(1, 16384, capacity=small)})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport), REQUEST, quota_wait_seconds=25, clock=clock)
        refusal = caught.exception.refusal
        self.assertEqual((refusal["code"], refusal["never_fits"], refusal["quota_wait_expired"]),
                         ("insufficient_capacity", False, True))
        self.assertGreaterEqual(clock.now - 1000.0, 25)

    def test_a_budget_a_drained_vm_can_never_grant_is_not_waited_for(self):
        clock = Clock()
        small = {"cpu": 1, "memory_mib": 8192, "disk_mib": 400000}
        transport = FakeTransport({("h1", "status"): status(1, 16384, capacity=small, draining=drained())})
        with self.assertRaises(Refused) as caught:
            acquire(servers(transport, 1), REQUEST, quota_wait_seconds=600, clock=clock)
        self.assertTrue(caught.exception.refusal["never_fits"])
        self.assertEqual(clock.now, 1000.0)


# The owner in its forms (the same table, byte for byte, is in server/tests/test_cli.py): a base with a space, an
# apostrophe and a letter beyond ASCII; a base with two identities; the fingerprint form; and a form of exactly 128.
OWNER_FORMS = (
    "José O'Neil",
    "team/claude=a,codex=b",
    "team/id-24a38dcfc2f775a6ee512ebf8872df46",
    "équipe/claude=" + "a" * 64 + ",codex=" + "c" * 43,
)

class SshTransportTest(unittest.TestCase):
    """The real transport with `ssh` replaced by a script that prints its arguments."""

    def setUp(self):
        if not shutil.which("sh"):
            self.skipTest("sh is not installed")
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        fake = self.directory / "ssh"
        fake.write_text("#!/bin/sh\nfor a in \"$@\"; do printf '%s\\n' \"$a\"; done\n")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        self.env = dict(os.environ, PATH="%s%s%s" % (self.directory, os.pathsep, os.environ.get("PATH", "")))

    def test_ssh_runs_in_batch_mode_with_one_quoted_remote_command(self):
        code, out, _ = SshTransport(self.env).run("user@h1", ["python3", "/srv/a b/x.pyz", "status"])
        lines = out.decode().splitlines()
        self.assertEqual(code, 0)
        self.assertEqual(lines[:2], ["-o", "BatchMode=yes"])
        self.assertEqual(lines[-2:], ["user@h1", "python3 '/srv/a b/x.pyz' status"])

    def test_input_reaches_a_call_slower_than_one_poll(self):
        # A full pipe leaves some bytes unsent when the first reply poll expires.
        ready = self.directory / "read-stdin"
        slow = self.directory / "ssh"
        slow.write_text('#!/bin/sh\nwhile [ ! -e "$PROGON_TEST_READ_READY" ]; do sleep 0.02; done\nexec cat\n')
        payload = bytes(range(256)) * 8192  # 2 MiB, larger than the pipe buffer

        def allow_read():
            ready.touch()
            return False

        transport = SshTransport(dict(self.env, PROGON_TEST_READ_READY=str(ready)))
        code, out, _ = transport.run("user@h1", ["python3", "x.pyz", "source-ask"], stdin=payload,
                                     interrupt=allow_read, timeout=10)
        self.assertEqual((code, out), (0, payload))

    def test_a_call_without_input_does_not_send_the_callers_stdin(self):
        if not shutil.which("cat"):
            self.skipTest("cat is not installed")
        (self.directory / "ssh").write_text("#!/bin/sh\nexec cat\n")
        popen = subprocess.Popen
        with tempfile.TemporaryFile() as inherited_input:
            inherited_input.write(b"from the caller\n")
            inherited_input.seek(0)

            def inherit_stdin(*args, **kwargs):
                if kwargs.get("stdin") is None:
                    kwargs["stdin"] = inherited_input
                return popen(*args, **kwargs)

            with mock.patch.object(subprocess, "Popen", side_effect=inherit_stdin):
                code, out, _ = SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "status"])

        self.assertEqual((code, out), (0, b""))

    def test_an_interrupt_during_a_call_that_answered_is_raised_all_the_same(self):
        with self.assertRaises(server.Interrupted):
            SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "status"], interrupt=lambda: True)

    def test_a_reply_after_a_fractional_ssh_deadline_is_timed_out(self):
        now = [0.0]
        waits = []

        def late_reply(input=None, timeout=None):
            waits.append(timeout)
            now[0] = 0.3
            return b"reply", b""

        child = mock.Mock(returncode=0)
        child.communicate.side_effect = late_reply
        with (mock.patch.object(server.time, "monotonic", side_effect=lambda: now[0]),
              mock.patch.object(subprocess, "Popen", return_value=child),
              self.assertRaises(subprocess.TimeoutExpired)):
            SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "status"], timeout=0.25)
        self.assertEqual(waits[0], 0.25)

    def test_a_stream_is_copied_into_its_file_and_a_full_disk_there_is_its_own_error(self):
        # (progon-264) the copy is made here, not by ssh: the write's ENOSPC is seen, whatever ssh's exit says
        big = self.directory / "ssh"
        big.write_text("#!/bin/sh\nhead -c 300000 /dev/zero\n")
        with tempfile.TemporaryFile() as output:
            code, out, _ = SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "results"], stdout=output)
            self.assertEqual((code, out, output.tell()), (0, b"", 300000))

        class Full:
            def write(self, data):
                raise OSError(28, "No space left on device")

            def flush(self):
                pass
        with self.assertRaises(OSError) as caught:
            SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "results"], stdout=Full(), timeout=30)
        self.assertEqual(caught.exception.errno, 28)

    def test_a_copy_stalled_on_the_disk_times_the_call_out(self):
        # (progon-264) ssh has ended, its output's copy is stuck writing: the call ends at its deadline
        big = self.directory / "ssh"
        big.write_text("#!/bin/sh\nexec head -c 300000 /dev/zero\n")
        release = threading.Event()

        class Stalled:
            def write(self, data):
                release.wait(30)

            def flush(self):
                pass
        started = time.monotonic()
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                SshTransport(self.env).run("user@h1", ["python3", "x.pyz", "results"], stdout=Stalled(), timeout=2)
        finally:
            release.set()
        self.assertLess(time.monotonic() - started, 15)

    def test_without_ssh_or_scp_on_path_the_call_is_a_configuration_error(self):
        bare = dict(self.env, PATH=str(self.directory / "empty"))
        for request in (None, b"a request with a body"):
            with self.subTest(stdin=request):
                with self.assertRaises(ProgonError) as caught:
                    SshTransport(bare).run("user@h1", ["python3", "x.pyz", "status"], stdin=request)
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
        problem = SshTransport(bare).copy_from("user@h1", "/srv/x", self.directory / "copy")
        self.assertTrue(problem.startswith("cannot run scp"), problem)

    def test_env_script_variables_reach_the_transport(self):
        script = self.directory / "env.sh"
        script.write_text("echo noise\nexport PROGON_TEST_AGENT=sock-1\n")
        self.assertEqual(load_environment(str(script))["PROGON_TEST_AGENT"], "sock-1")


    def test_each_form_of_the_owner_is_one_word_of_the_remote_command(self):
        # `ssh` hands its remote command to a real sh, where `python3` is a recorder of its arguments that answers
        # status and acquire; what sh gave it after --owner must be the owner, byte for byte, as one word
        from unittest import mock
        from progon.config import load_config
        record = self.directory / "record"
        record.mkdir()
        recorder = record / "python3"
        recorder.write_text(
            "#!/bin/sh\n"
            "printf '%%s\\000' \"$@\" > %s/argv.\"$2\"\n"
            "case \"$2\" in\n"
            "status) printf '%%s\\n' '{\"ok\": true, \"room\": {\"cpu\": 8, \"memory_mib\": 16384, "
            "\"disk_mib\": 100000}, \"active_grants\": 0, \"own\": []}' ;;\n"
            "acquire) printf '%%s\\n' '{\"ok\": true, \"grant_id\": \"g-1\", \"token\": \"tok-1\", "
            "\"workdir\": \"/srv/progon/runs/g-1\", \"activation_deadline\": \"d\"}' ;;\n"
            "esac\n" % shlex.quote(str(record)))
        recorder.chmod(recorder.stat().st_mode | stat.S_IXUSR)
        ssh = self.directory / "ssh"
        ssh.write_text("#!/bin/sh\nfor last in \"$@\"; do :; done\nPATH=%s:\"$PATH\"\nexport PATH\n"
                       "exec sh -c \"$last\"\n" % shlex.quote(str(record)))
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
        # the sources of each form, then the form as load_config makes it from them
        sources = {OWNER_FORMS[0]: ("José O'Neil", {}),
                   OWNER_FORMS[1]: ("team", {"CLAUDE_CODE_SESSION_ID": "a", "CODEX_THREAD_ID": "b"}),
                   OWNER_FORMS[2]: ("team", {"CLAUDE_CODE_SESSION_ID": "x" * 64, "CODEX_THREAD_ID": "y" * 64}),
                   OWNER_FORMS[3]: ("équipe", {"CLAUDE_CODE_SESSION_ID": "a" * 64, "CODEX_THREAD_ID": "c" * 43})}
        self.assertEqual(len(OWNER_FORMS[3]), 128)
        config = self.directory / "config.toml"

        def recorded(command):
            return [word.decode() for word in (record / ("argv." + command)).read_bytes().split(b"\0")[:-1]]

        pyz = "/srv/progon/bin/progon-server.pyz"
        for owner in OWNER_FORMS:
            with self.subTest(owner=owner):
                base, environment = sources[owner]
                config.write_text('[run]\nowner = "%s"\n' % base, encoding="utf-8")
                cleared = {name: "" for name in ("PROGON_OWNER", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",
                                                 "GROK_SESSION_ID", "KIMI_CODE_SESSION_ID")}
                with mock.patch.dict(os.environ, dict(cleared, PROGON_CONFIG=str(config), **environment)):
                    self.assertEqual(load_config().owner, owner)
                for name in ("argv.status", "argv.acquire"):
                    (record / name).unlink(missing_ok=True)
                vm = Server(SshTransport(self.env), "user@h1", "/srv/progon", "vm1")
                self.assertEqual(vm.status(owner)["own"], [])
                grant = vm.acquire({"owner": owner, "request_key": "demo-unit-1", "project": "demo",
                                    "task": "progon unit demo-unit-1", "cpu": 2, "memory_mib": 2048,
                                    "disk_mib": 4096})
                self.assertEqual(grant.grant_id, "g-1")
                self.assertEqual(recorded("status"), [pyz, "status", "--protocol", "1", "--owner", owner])
                self.assertEqual(recorded("acquire"),
                                 [pyz, "acquire", "--protocol", "1", "--owner", owner, "--request-key",
                                  "demo-unit-1", "--project", "demo", "--task", "progon unit demo-unit-1", "--cpu",
                                  "2", "--memory-mib", "2048", "--disk-mib", "4096"])


class TokenStdinTest(unittest.TestCase):
    """The grant token on stdin for a server that names `token_stdin` in acquire (protocol §3); `--token` otherwise."""

    TOKEN = "tok-SECRET-1"

    def grant(self, features):
        transport = FakeTransport({("h1", command): ok(files=1, bytes=6) for command in
                                   ("upload", "start", "diagnostics", "release", "image", "secret")})
        reply = {"grant_id": "g-1", "token": self.TOKEN, "features": features}
        return Grant(Server(transport, "h1", ROOT, "vm1"), "g-1", self.TOKEN, reply), transport

    def test_with_the_feature_the_token_is_never_on_the_command_line(self):
        grant, transport = self.grant(["export_paths", "token_stdin"])
        archive_file = io.BytesIO(b"tar bytes")
        grant.upload(archive_file)
        grant.start({"cpu": 2})
        grant.diagnostics()
        grant.secret("netrc", b"machine x")
        for _, argv, data in transport.calls:
            with self.subTest(command=argv[2]):
                self.assertNotIn(self.TOKEN, " ".join(argv))
                self.assertEqual(argv[5:8], ["--grant", "g-1", "--token-stdin"])
                self.assertTrue(data.startswith(self.TOKEN.encode() + b"\n"), data)
        bodies = {argv[2]: data[len(self.TOKEN) + 1:] for _, argv, data in transport.calls}
        self.assertEqual((bodies["upload"], bodies["start"], bodies["diagnostics"], bodies["secret"]),
                         (b"tar bytes", b'{"cpu": 2}', b"", b"machine x"))

    def test_without_the_feature_the_token_stays_an_argument(self):
        for features in (None, ["export_paths"]):
            with self.subTest(features=features):
                grant, transport = self.grant(features)
                grant.diagnostics()
                grant.start({"cpu": 2})
                (_, diagnostics, data), (_, start, body) = transport.calls
                self.assertEqual(diagnostics[5:9], ["--grant", "g-1", "--token", self.TOKEN])
                self.assertIsNone(data)
                self.assertEqual(body, b'{"cpu": 2}')

    def test_a_grant_of_a_release_debt_uses_token(self):
        transport = FakeTransport({("h1", "release"): ok(state="released")})
        Grant(Server(transport, "h1", ROOT, "vm1"), "g-1", self.TOKEN).release()
        self.assertIn("--token", transport.calls[0][1])

    def test_the_real_transport_feeds_the_token_line_then_the_file(self):
        if not shutil.which("sh") or not shutil.which("cat"):
            self.skipTest("sh is not installed")
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        fake = directory / "ssh"
        fake.write_text("#!/bin/sh\ncat\n")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        env = dict(os.environ, PATH="%s%s%s" % (directory, os.pathsep, os.environ.get("PATH", "")))
        payload = directory / "archive.tar.gz"
        payload.write_bytes(os.urandom(300 * 1024))  # more than a pipe's buffer
        with open(payload, "rb") as handle:
            code, out, _ = SshTransport(env).run("user@h1", ["python3", "x.pyz", "upload"],
                                                 stdin=server.Prefixed(b"tok\n", handle), timeout=30)
        self.assertEqual((code, out), (0, b"tok\n" + payload.read_bytes()))


class ReportAndStatsCallTest(unittest.TestCase):
    """`Grant.report` and `Server.stats` as protocol §3 has them: arguments, the token, the time limit."""

    TOKEN = "tok-SECRET-1"

    class Timed(FakeTransport):
        def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
            self.timeouts = getattr(self, "timeouts", []) + [timeout]
            return super().run(host, argv, stdin, stdout, timeout, interrupt)

    def transport(self):
        return self.Timed({("h1", "report"): ok(grant_id="g-1", at="2026-12-01T00:00:00Z", oseq=1, changed=True),
                           ("h1", "stats"): ok(format=1),
                           ("h1", "acquire"): [ok(grant_id="g-1", token="tok-first", features=["token_stdin"]),
                                               ok(grant_id="g-1", token="tok-latest", features=["token_stdin"],
                                                  replayed=True)]})

    def test_stats_sends_the_window_start_in_utc_whatever_the_local_zone(self):
        zone = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.__setitem__("TZ", zone) if zone is not None else os.environ.pop("TZ", None))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        transport = self.transport()
        vm = Server(transport, "h1", ROOT, "vm1")
        since = 1796083200  # 2026-12-01T00:00:00Z
        self.assertEqual(vm.stats(since, "alice", full=True, timeout=7), {"ok": True, "format": 1})
        vm.stats(since)
        (_, full, _), (_, short, _) = transport.calls
        self.assertEqual(full[2:], ["stats", "--protocol", "1", "--since", "2026-12-01T00:00:00Z", "--base", "alice",
                                    "--full"])
        self.assertEqual(short[2:], ["stats", "--protocol", "1", "--since", "2026-12-01T00:00:00Z"])
        self.assertEqual(transport.timeouts, [7, server.TIMEOUTS["stats"]])

    def test_report_sends_the_outcome_with_the_token_on_stdin_and_at_most_10_seconds(self):
        transport = self.transport()
        grant = Grant(Server(transport, "h1", ROOT, "vm1"), "g-1", self.TOKEN,
                      {"grant_id": "g-1", "token": self.TOKEN, "features": ["token_stdin", "report"]})
        seen = []
        grant.observer = lambda command, reply: seen.append(command)
        self.assertTrue(grant.takes_report)
        grant.report("INFRASTRUCTURE FAILURE", 12.7, "alice", {"passed": 3, "failed": 1, "skipped": None},
                     timeout=60)
        [(_, argv, data)] = transport.calls
        self.assertNotIn(self.TOKEN, " ".join(argv))
        self.assertEqual(argv[2:], ["report", "--protocol", "1", "--grant", "g-1", "--token-stdin",
                                    "--verdict", "INFRASTRUCTURE FAILURE", "--waited-seconds", "12",
                                    "--base", "alice", "--passed", "3", "--failed", "1"])
        self.assertEqual(data, self.TOKEN.encode() + b"\n")
        self.assertEqual(transport.timeouts, [10])
        self.assertLessEqual(server.TIMEOUTS["report"], 10)
        self.assertEqual(seen, [])  # report moves no deadline: the release debt is not told

    def test_report_without_token_stdin_carries_the_token_and_a_vm_without_report_is_not_asked(self):
        transport = self.transport()
        grant = Grant(Server(transport, "h1", ROOT, "vm1"), "g-1", self.TOKEN,
                      {"grant_id": "g-1", "token": self.TOKEN, "features": ["report"]})
        grant.report("GREEN", 0, "alice", timeout=3)
        [(_, argv, data)] = transport.calls
        self.assertEqual(argv[5:15], ["--grant", "g-1", "--token", self.TOKEN, "--verdict", "GREEN",
                                      "--waited-seconds", "0", "--base", "alice"])
        self.assertEqual(len(argv), 15)
        self.assertIsNone(data)
        self.assertEqual(transport.timeouts, [3])
        self.assertFalse(Grant(Server(transport, "h1", ROOT, "vm1"), "g-1", self.TOKEN,
                               {"features": ["token_stdin"]}).takes_report)

    def test_after_a_replayed_acquire_report_sends_the_latest_token(self):
        transport = self.transport()
        vm = Server(transport, "h1", ROOT, "vm1")
        request = {"owner": "alice", "request_key": "k", "project": "demo", "task": "progon unit r", "cpu": 2,
                   "memory_mib": 512, "disk_mib": 1024}
        vm.acquire(request)
        latest = vm.acquire(request)
        latest.report("GREEN", 0, "alice")
        _, argv, data = transport.calls[-1]
        self.assertEqual((argv[2], data), ("report", b"tok-latest\n"))


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def test_snapshot_round_trip_keeps_relative_names(self):
        src = self.directory / "src"
        (src / "pkg").mkdir(parents=True)
        (src / "pkg" / "a.py").write_text("x = 1\n")
        buffer = io.BytesIO()
        archive.pack(src, buffer)
        buffer.seek(0)
        import tarfile
        with tarfile.open(fileobj=buffer, mode="r:gz") as tar:
            self.assertEqual(sorted(tar.getnames()), ["pkg", "pkg/a.py"])
        buffer.seek(0)
        self.assertEqual(archive.unpack(buffer, self.directory / "out"), 1)
        self.assertEqual((self.directory / "out" / "pkg" / "a.py").read_text(), "x = 1\n")

    def _tar(self, *members):
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for info in members:
                tar.addfile(info, io.BytesIO(b"data") if info.isfile() else None)
        buffer.seek(0)
        return buffer

    def test_a_full_disk_while_unpacking_is_not_a_bad_archive(self):
        # (progon-264) the caller says where the disk filled; any other write failure stays the archive's
        import tarfile
        member = tarfile.TarInfo("a.txt")
        member.size = 4
        for code, expected in ((28, OSError), (13, archive.ArchiveError)):
            with self.subTest(errno=code), mock.patch.object(archive.shutil, "copyfileobj",
                                                             side_effect=OSError(code, os.strerror(code))):
                with self.assertRaises(expected) as caught:
                    archive.unpack(self._tar(member), self.directory / "out")
                self.assertIs(type(caught.exception), expected)

    def test_results_with_unsafe_members_are_refused(self):
        import tarfile
        escaping = tarfile.TarInfo("../outside.txt")
        escaping.size = 4
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        for member in (escaping, link):
            with self.subTest(member=member.name), self.assertRaises(archive.ArchiveError):
                archive.unpack(self._tar(member), self.directory / "out")
        self.assertFalse((self.directory / "outside.txt").exists())


if __name__ == "__main__":
    unittest.main()
