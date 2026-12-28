"""The memory of unreachable VMs (docs/configuration.md "Unreachable VMs"): backoff, its reset, what counts as a
network failure, and how `status` and `hello` skip or probe a backed-off host."""

import fcntl
import json
import multiprocessing
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from progon import reach, server
from progon.reach import BACKOFF_CAP, BACKOFF_FIRST, HostMemory
from progon.server import Choice, Refused, Server, ServerError, acquire
from tests.test_server import REQUEST, ROOT, Clock, FakeTransport, ok, status

TIMED_OUT = (255, b"", b"ssh: connect to host h1 port 22: Connection timed out\r\n")
NO_ROUTE = (255, b"", b"ssh: connect to host 2001:db8::1 port 22: No route to host\r\n")
DENIED = (255, b"", b"u@h1: Permission denied (publickey).\r\n")
HOST_KEY = (255, b"", b"Host key verification failed.\r\n")


class Now:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


def _hammer(home, host, rounds):
    memory = HostMemory(home)
    for _ in range(rounds):
        memory.failed(host, 1e12, "x")  # a call started after every record: each failure counts


class MemoryCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.now = Now()
        self.factors = []

    def memory(self, factor=1.0):
        def rand(low, high):
            self.factors.append((low, high))
            return factor
        return HostMemory(self.home, now=self.now, rand=rand)


class BackoffTest(MemoryCase):
    def test_the_delay_doubles_from_one_minute_up_to_the_cap(self):
        memory = self.memory()
        delays = []
        for _ in range(6):
            record = memory.failed("u@h1", self.now(), "timeout")
            delays.append(record["next_probe"] - self.now())
            self.now.value += 1
        self.assertEqual(delays, [60, 120, 240, 480, 900, 900])
        self.assertEqual((BACKOFF_FIRST, BACKOFF_CAP), (60, 900))

    def test_jitter_spreads_the_delay_but_never_past_the_cap(self):
        record = self.memory(1.2).failed("u@h1", self.now(), "timeout")
        self.assertEqual(record["next_probe"] - self.now(), 72)
        self.assertEqual(self.factors, [(0.8, 1.2)])
        memory = self.memory(1.2)
        for _ in range(5):
            self.now.value += 1
            record = memory.failed("u@h1", self.now(), "timeout")
        self.assertEqual(record["next_probe"] - self.now(), 900)

    def test_a_host_is_backed_off_until_its_next_probe(self):
        memory = self.memory()
        memory.failed("u@h1", self.now(), "timeout")
        self.assertIsNotNone(memory.backed_off("u@h1"))
        self.assertIsNone(memory.backed_off("u@h2"))
        self.now.value += 60
        self.assertIsNone(memory.backed_off("u@h1"))
        self.assertIsNotNone(memory.state("u@h1"))  # due for a probe, not forgotten

    def test_an_answer_clears_the_record_and_the_next_failure_starts_over(self):
        memory = self.memory()
        for _ in range(3):
            memory.failed("u@h1", self.now(), "timeout")
            self.now.value += 1
        memory.answered("u@h1")
        self.assertIsNone(memory.state("u@h1"))
        self.now.value += 1
        record = memory.failed("u@h1", self.now(), "timeout")
        self.assertEqual((record["failures"], record["next_probe"] - self.now(), record["since"]), (1, 60, self.now()))

    def test_since_is_the_first_failure_of_the_outage(self):
        memory = self.memory()
        first = self.now()
        memory.failed("u@h1", first, "timeout")
        self.now.value += 100
        self.assertEqual(memory.failed("u@h1", self.now(), "timeout")["since"], first)

    def test_calls_in_flight_during_one_outage_advance_the_backoff_once(self):
        memory = self.memory()
        started = self.now()
        self.now.value += 10
        memory.failed("u@h1", started, "timeout")
        self.now.value += 1
        record = memory.failed("u@h1", started, "timeout")
        self.assertEqual(record["failures"], 1)

    def test_a_failure_of_a_call_older_than_an_answer_does_not_count(self):
        memory = self.memory()
        started = self.now()
        self.now.value += 5
        memory.answered("u@h1")
        self.now.value += 5
        memory.failed("u@h1", started, "timeout")
        self.assertIsNone(memory.state("u@h1"))

    def test_concurrent_processes_do_not_lose_each_others_failures(self):
        workers, rounds = 6, 25
        context = multiprocessing.get_context("fork")
        processes = [context.Process(target=_hammer, args=(str(self.home), "u@h1", rounds)) for _ in range(workers)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(60)
        self.assertEqual([p.exitcode for p in processes], [0] * workers)
        self.assertEqual(HostMemory(self.home).state("u@h1")["failures"], workers * rounds)
        files = sorted(p.name for p in (self.home / reach.DIRECTORY).iterdir())
        self.assertEqual([name for name in files if name.endswith(".tmp")], [])
        json.loads((self.home / reach.DIRECTORY / [n for n in files if n.endswith(".json")][0]).read_text())


class CountsTest(unittest.TestCase):
    def test_only_network_failures_count(self):
        cases = [
            ("ssh_failed", "ssh: connect to host h port 22: Connection timed out", "status", True),
            ("ssh_failed", "ssh: connect to host h port 22: No route to host", "hello", True),
            ("ssh_failed", "ssh: connect to host h port 22: Network is unreachable", "acquire", True),
            ("ssh_failed", "ssh: connect to host h port 22: Connection refused", "status", True),
            ("ssh_failed", "kex_exchange_identification: read: Connection reset by peer", "status", True),
            ("ssh_failed", "u@h: Permission denied (publickey).", "status", False),
            ("ssh_failed", "Host key verification failed.", "status", False),
            ("ssh_failed", "no reply (exit 255)", "status", False),
            ("call_timeout", "no reply within 60 s", "status", True),
            ("call_timeout", "no reply within 60 s", "hello", True),
            ("call_timeout", "no reply within 120 s", "acquire", False),
            ("bad_reply", "exit 1: python3: not found", "status", False),
            ("client_outdated", "m", "status", False),
            ("draining", "m", "acquire", False),
        ]
        for code, message, command, expected in cases:
            with self.subTest(code=code, message=message, command=command):
                error = ServerError("vm1", command, code, message)
                self.assertEqual(reach.counts(error, command), expected)


class CallMemoryTest(MemoryCase):
    def server(self, replies):
        return Server(FakeTransport(replies), "h1", ROOT, "vm1", memory=self.memory())

    def test_a_network_failure_of_status_backs_the_host_off(self):
        with self.assertRaises(ServerError):
            self.server({("h1", "status"): TIMED_OUT}).status("agent")
        self.assertEqual(self.memory().state("h1")["failures"], 1)

    def test_authentication_and_host_key_failures_are_reported_and_not_remembered(self):
        for reply in (DENIED, HOST_KEY):
            with self.subTest(reply=reply):
                with self.assertRaises(ServerError) as caught:
                    self.server({("h1", "status"): reply}).status("agent")
                self.assertEqual(caught.exception.code, "ssh_failed")
                self.assertIsNone(self.memory().state("h1"))

    def test_a_protocol_refusal_is_an_answer_and_clears_the_record(self):
        self.memory().failed("h1", self.now(), "timeout")
        self.now.value += 1
        body = json.dumps({"ok": False, "error": {"code": "client_outdated", "message": "m",
                                                  "details": {"server_protocol": 2}}}).encode()
        with self.assertRaises(server.ClientOutdated):
            self.server({("h1", "status"): (4, body, b"")}).status("agent")
        self.assertIsNone(self.memory().state("h1"))

    def test_a_long_call_without_reply_is_not_remembered(self):
        srv = self.server({("h1", "upload"): TIMED_OUT})
        with self.assertRaises(ServerError):
            srv.call("upload")
        self.assertIsNone(self.memory().state("h1"))


class BlockingTransport(FakeTransport):
    """FakeTransport whose calls to `blocked` hosts wait until `release` is set."""

    def __init__(self, replies, blocked):
        super().__init__(replies)
        self.blocked = blocked
        self.release = threading.Event()
        self.timeouts = {}
        self.called = threading.Condition()

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        with self.called:
            self.timeouts[(host, argv[2])] = timeout
            self.called.notify_all()
        if host in self.blocked:
            self.release.wait(HANG_GUARD_SECONDS)
        return super().run(host, argv, stdin, stdout, timeout, interrupt)

    def timeout_of(self, host, call):
        """The timeout `host` was asked `call` with, once it was: a probe asks in its own thread, which may not have
        started when `acquire` returns. The wait is a hang guard, never what the test asserts."""
        with self.called:
            self.called.wait_for(lambda: (host, call) in self.timeouts, timeout=HANG_GUARD_SECONDS)
            return self.timeouts.get((host, call))


class RecordingMemory(HostMemory):
    """HostMemory that tells when it has recorded a host's outcome (`failed`, `answered`): a probe acquire does not
    wait for records it when it ends, in its own thread; a test waits for that, not for a time."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.recorded = []
        self.changed = threading.Condition()

    def failed(self, host, started, error, **options):
        result = super().failed(host, started, error, **options)
        self._note(host, "failed")
        return result

    def answered(self, host, **options):
        result = super().answered(host, **options)
        self._note(host, "answered")
        return result

    def _note(self, host, kind):
        with self.changed:
            self.recorded.append((host, kind))
            self.changed.notify_all()

    def wait_for(self, host, kind):
        """Until `host`'s outcome `kind` is recorded; a hang guard, never what the test asserts."""
        with self.changed:
            self.changed.wait_for(lambda: (host, kind) in self.recorded, timeout=HANG_GUARD_SECONDS)
        return (host, kind) in self.recorded


HANG_GUARD_SECONDS = 600


class ChoiceTest(MemoryCase):
    def servers(self, transport, count=2, log=None):
        self.recorder = RecordingMemory(self.home, now=self.now, rand=lambda low, high: 1.0)
        return [Server(transport, "h%d" % n, ROOT, "vm%d" % n, log=log, memory=self.recorder)
                for n in range(1, count + 1)]

    def test_a_status_reply_survives_a_busy_reachability_lock_and_a_later_reply_updates_it(self):
        memory = self.memory()
        memory.failed("h1", self.now(), "timeout")
        transport = FakeTransport({("h1", "status"): status(8, 16384)})
        srv = Server(transport, "h1", ROOT, "vm1", memory=memory)
        lock, = memory.directory.glob("*.lock")
        reply = Future()

        def status_with_lock_held():
            try:
                reply.set_result(srv.status(REQUEST["owner"]))
            except Exception as error:
                reply.set_exception(error)

        with lock.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            worker = threading.Thread(target=status_with_lock_held, daemon=True)
            worker.start()
            self.assertEqual(reply.result(timeout=2)["room"]["cpu"], 8)
            self.assertIsNotNone(memory.state("h1"))
        worker.join(10)
        self.assertEqual(srv.status(REQUEST["owner"])["room"]["cpu"], 8)
        self.assertIsNone(memory.state("h1"))

    def test_a_failed_status_returns_with_the_host_lock_held_and_later_records_backoff(self):
        memory = self.memory()
        memory.failed("h1", self.now(), "previous timeout")
        earlier = memory.state("h1")
        self.now.value = earlier["next_probe"] + 1
        transport = FakeTransport({("h1", "status"): TIMED_OUT})
        srv = Server(transport, "h1", ROOT, "vm1", memory=memory)
        lock, = memory.directory.glob("*.lock")

        with ThreadPoolExecutor(max_workers=1) as pool, lock.open("r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            failure = pool.submit(srv.status, REQUEST["owner"])
            with self.assertRaises(ServerError) as caught:
                failure.result(timeout=2)  # a hang guard while the lock holder is still here
            self.assertEqual(caught.exception.code, server.SSH_FAILED)
            self.assertTrue(reach.counts(caught.exception, "status"))
            self.assertEqual(memory.state("h1"), earlier)

        with self.assertRaises(ServerError) as caught:
            srv.status(REQUEST["owner"])
        self.assertEqual(caught.exception.code, server.SSH_FAILED)
        self.assertEqual(memory.state("h1")["failures"], 2)

    def test_a_backed_off_host_is_not_asked_and_the_choice_names_it(self):
        self.memory().failed("h2", self.now(), "timeout")
        transport = FakeTransport({("h1", "status"): status(8, 16384), ("h1", "acquire"): ok(grant_id="g", token="t")})
        choice = Choice()
        log = []
        chosen, _ = acquire(self.servers(transport, log=log.append), REQUEST, choice=choice)
        self.assertEqual(chosen.label, "vm1")
        self.assertEqual(transport.commands("h2"), [])
        self.assertEqual(list(choice.skipped), ["vm2"])
        self.assertIn("vm2 (h2) skipped: unreachable since 00:16, next probe 00:17 UTC", log)
        self.assertEqual(reach.skipped_text("vm2", choice.skipped["vm2"]),
                         "vm2 skipped: unreachable since 00:16, next probe 00:17 UTC")

    def test_quota_refusal_keeps_the_backed_off_vms_probe_times(self):
        memory = self.memory()
        memory.failed("h2", self.now(), "timeout")
        previous = memory.state("h2")
        transport = FakeTransport({("h1", "status"): status(1, 16384)})

        with self.assertRaises(Refused) as caught:
            acquire(self.servers(transport), REQUEST)

        self.assertEqual(caught.exception.refusal["vm_reasons"]["vm2"],
                         {"reason": "unreachable", "since": previous["since"], "next_probe": previous["next_probe"]})
        self.assertEqual(transport.commands("h2"), [])

    def test_a_backed_off_host_alone_whose_probe_fails_is_probed_again_within_the_wait(self):
        # every host backed off: each round probes them (above); a probe the network cuts off waits for the next
        self.memory().failed("h1", self.now(), "Connection reset by peer")
        reset = (255, b"", b"kex_exchange_identification: read: Connection reset by peer\n")
        transport = FakeTransport({("h1", "status"): [reset, status(8, 16384)],
                                   ("h1", "acquire"): ok(grant_id="g", token="t")})
        now = self.now

        class Clock:
            value = 0.0

            def monotonic(self):
                return self.value

            def sleep(self, seconds):  # the memory's time goes on with the wait
                self.value += seconds
                now.value += seconds
        clock = Clock()
        lines = []
        chosen, _ = acquire(self.servers(transport, 1), REQUEST, quota_wait_seconds=600, on_wait=lines.append,
                            clock=clock)
        self.assertEqual(chosen.label, "vm1")
        self.assertEqual(clock.value, server.QUOTA_POLL_SECONDS)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].partition("; ")[2], "vm1 (h1) did not answer (ssh_failed)")

    def test_a_skipped_host_is_a_reason_and_no_never_fits_is_concluded_without_it(self):
        self.memory().failed("h2", self.now(), "timeout")
        small = {"cpu": 1, "memory_mib": 8192, "disk_mib": 400000}
        transport = FakeTransport({("h1", "status"): status(1, 8192, capacity=small)})
        lines = []
        with self.assertRaises(Refused) as caught:
            acquire(self.servers(transport), REQUEST, quota_wait_seconds=1, on_wait=lines.append, clock=Clock())
        refusal = caught.exception.refusal
        self.assertFalse(refusal["never_fits"])
        self.assertEqual(refusal["vm_reasons"]["vm2"]["reason"], server.UNREACHABLE)
        self.assertEqual(refusal["vm_reasons"]["vm1"]["kind"], "exceeds_static_cap")
        self.assertEqual(len(lines), 1)
        self.assertIn("vm2 (h2) skipped: unreachable since 00:16, next probe 00:17 UTC", lines[0])

    def test_when_every_host_is_backed_off_all_are_probed_with_the_short_limit(self):
        for host in ("h1", "h2"):
            self.memory().failed(host, self.now(), "timeout")
        self.now.value += 1
        # h2's probe is not held: with no VM that answered as usual, the choice may wait for it, and a hold would only
        # make it wait so long
        transport = BlockingTransport({("h1", "status"): status(8, 16384), ("h2", "status"): TIMED_OUT,
                                       ("h1", "acquire"): ok(grant_id="g", token="t")}, ())
        chosen, _ = acquire(self.servers(transport), REQUEST)
        self.assertEqual(chosen.label, "vm1")
        self.assertIsNone(self.memory().state("h1"))
        # h2's probe runs in its own thread, maybe still (or not yet) when acquire returned: its call and the failure
        # it records are read once it has recorded that
        self.assertTrue(self.recorder.wait_for("h2", "failed"))
        self.assertEqual((transport.timeouts[("h1", "status")], transport.timeouts[("h2", "status")]),
                         (server.PROBE_SECONDS, server.PROBE_SECONDS))
        self.assertEqual(self.memory().state("h2")["failures"], 2)  # a new attempt that failed again

    def test_a_due_probe_does_not_hold_up_a_vm_that_fits(self):
        self.memory().failed("h2", self.now(), "timeout")
        self.now.value += BACKOFF_CAP
        transport = BlockingTransport({("h1", "status"): status(8, 16384), ("h2", "status"): status(8, 65536),
                                       ("h1", "acquire"): ok(grant_id="g", token="t")}, ("h2",))
        try:
            chosen, _ = acquire(self.servers(transport), REQUEST)
            self.assertEqual(chosen.label, "vm1")
            self.assertEqual(transport.timeout_of("h2", "status"), server.PROBE_SECONDS)
            self.assertEqual(transport.timeout_of("h1", "status"), server.TIMEOUTS["status"])
            self.assertIsNotNone(self.memory().state("h2"))  # its probe is still going on
        finally:
            transport.release.set()
        # The probe ends in the background and its answer clears the record.
        self.assertTrue(self.recorder.wait_for("h2", "answered"))
        self.assertIsNone(self.memory().state("h2"))

    def test_a_due_probe_is_waited_for_when_no_other_vm_fits(self):
        self.memory().failed("h2", self.now(), "timeout")
        self.now.value += BACKOFF_CAP
        transport = BlockingTransport({("h1", "status"): status(1, 1024), ("h2", "status"): status(8, 16384),
                                       ("h2", "acquire"): ok(grant_id="g2", token="t")}, ("h2",))
        threading.Timer(0.2, transport.release.set).start()
        chosen, grant = acquire(self.servers(transport), REQUEST)
        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))
        self.assertIsNone(self.memory().state("h2"))

    def test_a_provisional_candidate_waits_for_a_pending_probe(self):
        for probe_fits in (True, False):
            with self.subTest(probe_fits=probe_fits):
                transport = FakeTransport({
                    ("h1", "status"): status(8, 16384, REQUEST["disk_mib"] - 1, room_provisional=["disk_mib"]),
                    ("h1", "acquire"): ok(grant_id="g1", token="t"),
                    ("h2", "status"): status(8 if probe_fits else 1, 16384),
                    ("h2", "acquire"): ok(grant_id="g2", token="t"),
                })
                regular, probe = self.servers(transport)
                ready = Future()
                ready.set_result(regular.status(REQUEST["owner"]))
                pending = mock.Mock(spec=Future)
                pending.done.return_value = False
                pending.result.side_effect = lambda: probe.status(REQUEST["owner"])
                with mock.patch.object(server, "call_all", return_value=(
                        [(regular, ready)], [(probe, pending)], {})):
                    chosen, _ = acquire([regular, probe], REQUEST)
                self.assertEqual(chosen, probe if probe_fits else regular)
                self.assertEqual(transport.commands()[-2:], [("h2", "status"), (chosen.host, "acquire")])

    def test_a_measured_fit_grants_without_waiting_for_a_pending_probe(self):
        transport = FakeTransport({("h1", "status"): status(8, 16384),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t")})
        regular, probe = self.servers(transport)
        ready = Future()
        ready.set_result(regular.status(REQUEST["owner"]))
        pending = mock.Mock(spec=Future)
        pending.done.return_value = False
        pending.result.side_effect = AssertionError("a measured fit can grant before the probe completes")

        with mock.patch.object(server, "call_all", return_value=(
                [(regular, ready)], [(probe, pending)], {})):
            chosen, grant = acquire([regular, probe], REQUEST)

        self.assertEqual((chosen.label, grant.grant_id), ("vm1", "g1"))

    def test_a_completed_probe_competes_with_the_regular_status_replies(self):
        transport = FakeTransport({("h1", "status"): status(8, 8192),
                                   ("h2", "status"): status(8, 16384),
                                   ("h1", "acquire"): ok(grant_id="g1", token="t"),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        regular, probe = self.servers(transport)

        def start_calls(servers, call):
            ready, probed = Future(), Future()
            ready.set_result(call(regular, None))
            probed.set_result(call(probe, server.PROBE_SECONDS))
            return [(regular, ready)], [(probe, probed)], {}

        with mock.patch.object(server, "call_all", side_effect=start_calls):
            chosen, grant = acquire([regular, probe], REQUEST)

        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))

    def test_a_pending_probe_with_estimated_disk_room_can_grant(self):
        transport = FakeTransport({("h1", "status"): status(1, 8192),
                                   ("h2", "status"): status(8, 16384, REQUEST["disk_mib"] - 1,
                                                             room_provisional=["disk_mib"]),
                                   ("h2", "acquire"): ok(grant_id="g2", token="t")})
        regular, probe = self.servers(transport)
        ready = Future()
        ready.set_result(regular.status(REQUEST["owner"]))
        pending = mock.Mock(spec=Future)
        pending.done.return_value = False
        pending.result.side_effect = lambda: probe.status(REQUEST["owner"], server.PROBE_SECONDS)

        with mock.patch.object(server, "call_all", return_value=(
                [(regular, ready)], [(probe, pending)], {})):
            chosen, grant = acquire([regular, probe], REQUEST)

        self.assertEqual((chosen.label, grant.grant_id), ("vm2", "g2"))

    def test_a_slow_probe_uses_only_the_remaining_wait_and_preserves_a_provisional_shortage(self):
        class Clock:
            elapsed = 0

            def monotonic(self):
                return self.elapsed

            def sleep(self, seconds):
                self.elapsed += seconds

        clock = Clock()
        disk = REQUEST["disk_mib"] - 1
        transport = FakeTransport({("h1", "status"): [
            status(8, 16384, disk), status(8, 16384, disk, room_provisional=["disk_mib"])],
            ("h2", "status"): TIMED_OUT})
        regular, probe = self.servers(transport)

        def start_calls(servers, call):
            ready = Future()
            ready.set_result(call(regular, None))
            if not clock.elapsed:
                return [(regular, ready)], [], {}

            def wait_for_probe(*args, **kwargs):
                try:
                    return call(probe, server.PROBE_SECONDS)
                except ServerError as error:
                    clock.sleep(run.call_args.kwargs["timeout"])
                    return error

            pending = mock.Mock(spec=Future)
            pending.done.return_value = False
            pending.result.side_effect = wait_for_probe
            return [(regular, ready)], [(probe, pending)], {}

        wait = server.QUOTA_POLL_SECONDS + 2
        with (mock.patch.object(server, "call_all", side_effect=start_calls),
              mock.patch.object(transport, "run", wraps=transport.run) as run,
              self.assertRaises(Refused) as caught):
            acquire([regular, probe], REQUEST, quota_wait_seconds=wait, clock=clock)
        self.assertEqual(clock.elapsed, wait)
        self.assertTrue(caught.exception.refusal["quota_wait_expired"])
        vm1 = caught.exception.refusal["vm_reasons"]["vm1"]
        self.assertEqual(vm1["resources"], ["disk_mib"])
        self.assertEqual(vm1["room"]["disk_mib"], disk)

    def test_only_a_full_probe_timeout_extends_the_hosts_backoff(self):
        for remaining, queued, failures, timeouts in ((1, 1, 1, []), (1, 0, 1, [1]), (2, 0, 1, [2]),
                                                       (server.PROBE_SECONDS, 0, 2, [server.PROBE_SECONDS])):
            with self.subTest(remaining=remaining, queued=queued):
                self.setUp()
                clock = Clock()
                memory = self.memory()
                memory.failed("h2", self.now(), "timeout")
                earlier = memory.state("h2")
                self.now.value = earlier["next_probe"] + 1
                transport = FakeTransport({("h1", "status"): status(1, 16384)})
                regular, probe = self.servers(transport)
                run = transport.run
                observed_timeouts = []

                def delayed_run(host, argv, **kwargs):
                    if host != "h2":
                        return run(host, argv, **kwargs)
                    timeout = kwargs["timeout"]
                    observed_timeouts.append(timeout)
                    clock.sleep(timeout)
                    raise subprocess.TimeoutExpired(argv, timeout)

                def start_calls(servers, call):
                    ready = Future()
                    ready.set_result(call(regular, None))
                    if clock.now == started:
                        return [(regular, ready)], [], {}
                    clock.sleep(queued)
                    probed = Future()
                    try:
                        probed.set_result(call(probe, server.PROBE_SECONDS))
                    except ServerError as error:
                        probed.set_result(error)
                    return [(regular, ready)], [(probe, probed)], {}

                started = clock.now
                with (mock.patch.object(server, "call_all", side_effect=start_calls),
                      mock.patch.object(transport, "run", side_effect=delayed_run),
                      self.assertRaises(Refused) as caught):
                    acquire([regular, probe], REQUEST, quota_wait_seconds=server.QUOTA_POLL_SECONDS + remaining,
                            clock=clock)
                self.assertEqual(caught.exception.refusal["vm_reasons"]["vm2"]["reason"], server.CALL_TIMEOUT)
                self.assertEqual(observed_timeouts, timeouts)
                record = memory.state("h2")
                self.assertEqual(record["failures"], failures)
                if remaining < server.PROBE_SECONDS:
                    self.assertEqual(record, earlier)

    def test_a_quota_limited_announcement_timeout_preserves_the_hosts_backoff(self):
        clock = Clock()
        self.now.value = clock.now
        wait_progress = []
        transport = FakeTransport({("h1", "status"): status(1, 8192),
                                   ("h2", "status"): status(1, 8192, features=["wait_announce"])})
        regular, probe = self.servers(transport)
        announcement = server.WaitAnnouncer(REQUEST["owner"], REQUEST["project"], "unit",
                                            REQUEST["request_key"], 2, 2048, 4096, clock.now, clock)
        earlier = None

        def remember_outage(line):
            nonlocal earlier
            wait_progress.append(line)
            self.memory().failed(probe.host, self.now(), "timeout")
            earlier = self.memory().state(probe.host)
            self.now.value = earlier["next_probe"]

        observed_timeouts = []
        run = transport.run

        def delayed_status(host, argv, **kwargs):
            if "--wait-key-hash" in argv:
                timeout = kwargs["timeout"]
                observed_timeouts.append(timeout)
                clock.sleep(timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            return run(host, argv, **kwargs)

        def start_calls(servers, call):
            regular_reply, probe_reply = Future(), Future()
            regular_reply.set_result(call(regular, None))
            if earlier is None:
                probe_reply.set_result(call(probe, None))
                return [(regular, regular_reply), (probe, probe_reply)], [], {}
            try:
                probe_reply.set_result(call(probe, server.PROBE_SECONDS))
            except ServerError as error:
                probe_reply.set_result(error)
            return [(regular, regular_reply)], [(probe, probe_reply)], {}

        with (mock.patch.object(server, "call_all", side_effect=start_calls),
              mock.patch.object(transport, "run", side_effect=delayed_status),
              self.assertRaises(Refused) as caught):
            acquire([regular, probe], REQUEST, quota_wait_seconds=server.QUOTA_POLL_SECONDS + 2,
                    on_wait=remember_outage, clock=clock, announcer=announcement)

        self.assertEqual(observed_timeouts, [2])
        self.assertEqual(len(wait_progress), 1)
        self.assertEqual(caught.exception.refusal["vm_reasons"]["vm2"], {"reason": server.CALL_TIMEOUT})
        self.assertEqual(self.memory().state(probe.host), earlier)

    def test_quota_deadline_expires_while_the_probe_future_is_still_pending(self):
        for status_delay in (0, 2):
            with self.subTest(status_delay=status_delay):
                clock = Clock()
                started = clock.monotonic()
                wait = server.QUOTA_POLL_SECONDS + 2
                disk = REQUEST["disk_mib"] - 1
                wait_progress = []
                transport = FakeTransport({("h1", "status"): [status(8, 16384, disk),
                                                               status(8, 16384, disk, room_provisional=["disk_mib"])],
                                           ("h2", "status"): [
                                               status(8, 8192, disk - 1),
                                               status(8, 8192, disk - 1, room_provisional=["disk_mib"])]})
                first, second, probe = self.servers(transport, 3)

                class PendingProbe(Future):
                    def result(self, timeout=None):
                        if timeout is None:
                            raise AssertionError("a pending probe needs a quota deadline")
                        clock.sleep(timeout)
                        raise TimeoutError

                pending = PendingProbe()

                def start_calls(servers, call):
                    asked = []
                    for regular in (first, second):
                        ready = Future()
                        ready.set_result(call(regular, None))
                        asked.append((regular, ready))
                    if clock.monotonic() == started:
                        return asked, [], {}
                    clock.sleep(status_delay)  # the other VM's status takes some or all of the remaining budget
                    return asked, [(probe, pending)], {}

                with (mock.patch.object(server, "call_all", side_effect=start_calls), self.assertRaises(Refused) as caught):
                    acquire([first, second, probe], REQUEST, quota_wait_seconds=wait, clock=clock,
                            on_wait=wait_progress.append)

                self.assertEqual(clock.monotonic(), started + wait)
                self.assertEqual(len(wait_progress), 1)
                self.assertTrue(caught.exception.refusal["quota_wait_expired"])
                reasons = caught.exception.refusal["vm_reasons"]
                self.assertEqual(reasons["vm1"]["resources"], ["disk_mib"])
                self.assertEqual(reasons["vm1"]["room"]["disk_mib"], disk)
                self.assertEqual(reasons["vm2"]["resources"], ["disk_mib"])
                self.assertEqual(reasons["vm2"]["room"]["disk_mib"], disk - 1)
                self.assertEqual(reasons["vm3"]["reason"], server.CALL_TIMEOUT)
                self.assertEqual(transport.commands(), [("h1", "status"), ("h2", "status")] * 2)


if __name__ == "__main__":
    unittest.main()
