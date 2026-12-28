"""The announcement of a run's wait for quota (progon-server protocol §3 `status --wait-*`): when and to which VM it
goes, the retry without it after `invalid_arguments`, its withdrawal at the end of the wait, and that none of it
changes the search, the host memory or the run."""

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from progon import reach, server, store
from progon.errors import EXIT_INFRASTRUCTURE, ProgonError
from progon.server import Refused, Server, WaitAnnouncer, acquire
from tests.test_run_flow import BASE_SPEC, REPORT_FEATURES, FakeServer, OutcomeCase, fail, ok

ROOT = "/srv/progon"
REQUEST = {"owner": "agent", "request_key": "run-1", "project": "demo", "task": "progon unit run-1",
           "cpu": 2, "memory_mib": 2048, "disk_mib": 4096}
HASH = "68da974a4ef63c26f270d722a4936fdcdfa0bf1aa8ad77762b08f41f48979d3b"  # sha256 of "agent\0run-1"
RUN_HASH = "e3d2403bedb38b202d9cb03ed52a6b4a67717a0e0cf3a33b6f4574dd1d9216dc"  # sha256 of "agent\0demo-unit-1"
NEW = ["export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce"]
OLD = ["export_paths", "token_stdin", "report", "stats", "repository"]  # a server before wait announcements
CAPACITY = {"cpu": 14, "memory_mib": 61440, "disk_mib": 400000}
INVALID = fail("invalid_arguments", 2, {"field": "wait_ttl"})
RESET = (255, b"", b"kex_exchange_identification: read: Connection reset by peer\n")
TIMEOUT = object()  # a call without a reply within its limit
WAIT_TIMELINE = Path(__file__).with_name("fixtures") / "wait-timeline.json"


def st(cpu, features=NEW, capacity=None, draining=None, **more):
    return ok(room={"cpu": cpu, "memory_mib": 16384, "disk_mib": 100000}, active_grants=0, own=[],
              capacity=capacity or CAPACITY, draining=draining, features=list(features), **more)


def busy(features=NEW, **more):
    return st(1, features, **more)  # no room for 2 CPUs now: a transient shortage


def roomy(features=NEW):
    return st(8, features)


def wait_args(seconds, ttl="300", cpu="2"):
    return ["--wait-key-hash", HASH, "--wait-project", "demo", "--wait-kind", "unit", "--wait-cpu", cpu,
            "--wait-memory-mib", "2048", "--wait-disk-mib", "4096", "--wait-seconds", str(seconds), "--wait-ttl", ttl]


def plain():
    return ["--owner", "agent"]


def announced(args):
    """The `--wait-*` arguments of a call, {name: value}."""
    return {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("--wait-")}


def stripped(args):
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg.startswith("--wait-"):
            skip = True
        else:
            out.append(arg)
    return out


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Pool:
    """Plays progon-server on each host: `script[(host, kind)]` is a reply or a list of replies used in turn (the
    last repeats), kind a command or `withdraw` for `status --wait-withdraw`; a reply is (code, out, err), TIMEOUT,
    or a function(argv) that returns one. Every call is recorded with its args, limit and the moment it was made."""

    def __init__(self, clock, script):
        self.clock = clock
        self.script = {key: list(value) if isinstance(value, list) else [value] for key, value in script.items()}
        self.calls = []
        self.lock = threading.Lock()

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        kind = "withdraw" if argv[2] == "status" and "--wait-withdraw" in argv else argv[2]
        with self.lock:
            self.calls.append((host, kind, list(argv[5:]), timeout, self.clock.now))
            queue = self.script.get((host, kind), [ok()])
            reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(reply):
            reply = reply(argv)
        if reply is TIMEOUT:
            raise subprocess.TimeoutExpired(argv, timeout)
        return reply

    def of(self, host, kind="status"):
        return [(when, args) for h, k, args, _, when in self.calls if h == host and k == kind]

    def withdrawn(self):
        return sorted(h for h, k, _, _, _ in self.calls if k == "withdraw")


def servers(pool, count=2, memory=None, log=None):
    """The servers of the pool; `log` a list that takes the lines of their calls log."""
    return [Server(pool, "h%d" % n, ROOT, "vm%d" % n, memory=memory, log=None if log is None else log.append)
            for n in range(1, count + 1)]


def announcer(clock, started=None, cpu=2):
    return WaitAnnouncer("agent", "demo", "unit", "run-1", cpu, 2048, 4096,
                         clock.now if started is None else started, clock)


class Spied:
    """The real host memory under a temporary home, its writes recorded (moment, op, host)."""

    def __init__(self, case, clock):
        home = tempfile.mkdtemp()
        case.addCleanup(shutil.rmtree, home, True)
        self.memory = reach.HostMemory(home, now=lambda: clock.now, rand=lambda low, high: 1.0)
        self.writes = []
        for name in ("answered", "failed"):
            real = getattr(self.memory, name)

            def spy(host, *args, real=real, name=name, **options):
                self.writes.append((clock.now, name, host))
                return real(host, *args, **options)
            setattr(self.memory, name, spy)


def moving(clock, moment, reply):
    """A reply after which the managed clock reads `moment` (the call took that long)."""
    def answer(argv):
        clock.now = max(clock.now, moment)
        return reply
    return answer


def blocking(event, reply, entered=None):
    def answer(argv):
        if entered is not None:
            entered.set()
        event.wait(30)
        return reply
    return answer


class TtlTest(unittest.TestCase):
    """Row 31: `--wait-ttl` = min(300, 2·status + pause + 2·acquire·pool size)."""

    def ttls(self, size):
        clock = Clock()
        pool = Pool(clock, {("h%d" % n, "status"): busy() for n in range(1, size + 1)})
        with self.assertRaises(Refused):
            acquire(servers(pool, size), REQUEST, 15, clock=clock, announcer=announcer(clock))
        return [announced(args)["--wait-ttl"] for _, _, args, _, _ in pool.calls if announced(args)]

    def test_the_ttl_covers_the_longest_round_and_the_next_status_and_grows_with_the_pool(self):
        with mock.patch.dict(server.TIMEOUTS, {"status": 5, "acquire": 10}), \
                mock.patch.object(server, "QUOTA_POLL_SECONDS", 10):
            self.assertEqual(self.ttls(1), ["40"])
            self.assertEqual(self.ttls(2), ["60", "60"])
        self.assertEqual(self.ttls(1), ["300"])
        self.assertEqual(self.ttls(3), ["300"] * 3)


class AppearanceTest(unittest.TestCase):
    """Row 32: the first round of a call announces nothing; from the second a VM whose last status answered with
    `wait_announce` gets all eight arguments; a VM whose first status did not answer gets them a round later."""

    def test_from_the_second_round_to_the_vms_whose_last_status_named_the_feature(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), busy(), roomy()], ("h2", "status"): [TIMEOUT, busy()],
                            ("h1", "acquire"): ok(grant_id="g", token="t")})
        chosen, _ = acquire(servers(pool), dict(REQUEST, cpu=1.234), 600, clock=clock,
                            announcer=announcer(clock, started=993.0, cpu=1.234))
        self.assertEqual(chosen.label, "vm1")
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(17, cpu="1.234")),
                                         (1020.0, plain() + wait_args(27, cpu="1.234"))])
        self.assertEqual(pool.of("h2"), [(1000.0, plain()), (1010.0, plain()),
                                         (1020.0, plain() + wait_args(27, cpu="1.234"))])
        [(_, acquired)] = pool.of("h1", "acquire")
        self.assertEqual(acquired[acquired.index("--cpu") + 1], "1.234")

    def test_the_seconds_waited_count_from_the_start_of_the_search_not_of_the_call(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): busy()})
        waiting = announcer(clock, started=993.0)
        for _ in range(2):
            with self.assertRaises(Refused):
                acquire(servers(pool, 1), REQUEST, 15, clock=clock, announcer=waiting)
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(17)),
                                         (1015.0, plain()), (1025.0, plain() + wait_args(32))])

    def test_a_vm_its_memory_backs_off_is_not_called_and_gets_the_announcement_a_round_after_its_probe(self):
        clock = Clock()
        spied = Spied(self, clock)
        spied.memory.failed("h2", 0, "reset")  # next probe at 1060
        pool = Pool(clock, {("h1", "status"): busy(), ("h2", "status"): busy()})
        with self.assertRaises(Refused):
            acquire(servers(pool, 2, spied.memory), REQUEST, 75, clock=clock,
                    announcer=announcer(clock, started=993.0))
        self.assertEqual(pool.of("h2"), [(1060.0, plain()), (1070.0, plain() + wait_args(77))])
        self.assertEqual([when for when, args in pool.of("h1") if announced(args)],
                         [1010.0, 1020.0, 1030.0, 1040.0, 1050.0, 1060.0, 1070.0])
        # each status within the round's limit, the probe of h2 and its announcing status too
        self.assertEqual([timeout for host, _, _, timeout, _ in pool.calls if host == "h2"], [15, 20])
        self.assertEqual([timeout for host, _, _, timeout, _ in pool.calls if host == "h1"],
                         [60, 60, 56, 46, 36, 26, 20, 20])


class RightTest(unittest.TestCase):
    """Row 33: the right to the arguments is the outcome of the VM's latest poll in the current attempt."""

    def test_a_withdrawn_feature_or_a_failed_status_takes_the_right_for_the_next_round(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), busy(), busy(OLD), busy(), fail("state_corrupt", 12),
                                               busy(), busy()],
                            ("h2", "status"): busy(OLD)})
        log = []
        with self.assertRaises(Refused):
            acquire(servers(pool, log=log), REQUEST, 65, clock=clock, announcer=announcer(clock))
        self.assertEqual([bool(announced(args)) for _, args in pool.of("h1")],
                         [False, True, True, False, True, False, True])
        self.assertEqual([bool(announced(args)) for _, args in pool.of("h2")], [False] * 7)
        self.assertEqual(len(log), 14)  # one line per status of either VM, the failed one included

    def test_only_the_outcome_of_the_latest_poll_gives_the_right(self):
        clock = Clock()
        waiting = announcer(clock)
        [vm1] = servers(Pool(clock, {}), 1)
        waiting.begin(1)
        earlier, latest = waiting.poll(vm1), waiting.poll(vm1)
        waiting.record(vm1, latest, {"features": []})
        waiting.record(vm1, earlier, {"features": NEW})  # it ends after the latest one: it gives nothing
        self.assertIsNone(waiting.args(vm1))

    def test_a_new_call_starts_without_the_right(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): busy()})
        waiting = announcer(clock)
        for _ in range(2):
            with self.assertRaises(Refused):
                acquire(servers(pool, 1), REQUEST, 15, clock=clock, announcer=waiting)
        self.assertEqual([bool(announced(args)) for _, args in pool.of("h1")], [False, True, False, True])

    def test_a_late_probe_of_an_earlier_attempt_gives_neither_arguments_nor_a_withdrawal(self):
        clock = Clock()
        spied = Spied(self, clock)
        go, entered, done = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(go.set)
        pool = Pool(clock, {("h1", "status"): [busy()] * 8 + [roomy()],
                            ("h2", "status"): [busy(), busy(), RESET, blocking(go, busy(), entered)],
                            ("h1", "acquire"): ok(grant_id="g", token="t")})
        vm1, vm2 = servers(pool, 2, spied.memory)
        real = vm2.status

        def traced(*args, **kwargs):
            late = not entered.is_set()  # the call that will reach the blocked reply, not one before it
            try:
                return real(*args, **kwargs)
            finally:
                if late and entered.is_set():
                    done.set()  # the blocked reply came and was taken in
        vm2.status = traced
        waiting = announcer(clock)
        chosen, _ = acquire([vm1, vm2], REQUEST, 600, clock=clock, announcer=waiting)
        self.assertEqual((chosen.label, clock.now), ("vm1", 1080.0))
        self.assertTrue(entered.wait(5))  # vm2's probe of this attempt is still going on
        chosen, _ = acquire([vm1], REQUEST, 0, clock=clock, announcer=waiting)  # the next attempt
        go.set()
        self.assertTrue(done.wait(5))
        self.assertIsNone(waiting.args(vm2))
        waiting.withdraw()
        waiting.join(5)
        self.assertEqual(pool.withdrawn(), ["h1"])
        self.assertEqual([args for host, kind, args, _, _ in pool.calls if kind == "withdraw"],
                         [["--owner", "agent", "--wait-withdraw", waiting.key_hash]])
        polled = len(pool.of("h2"))
        vm2.status("agent", announce=waiting, again=lambda: True)  # vm2's next status, in a round that announces
        self.assertEqual([args for _, args in pool.of("h2")[polled:]], [plain()])

    def test_a_poll_still_going_on_gives_no_withdrawal(self):
        clock = Clock()
        go, entered = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        pool = Pool(clock, {("h1", "status"): [busy(), busy(), blocking(go, busy(), entered)]})
        [vm1] = servers(pool, 1)
        waiting = announcer(clock)
        with self.assertRaises(Refused):
            acquire([vm1], REQUEST, 15, clock=clock, announcer=waiting)
        polling = threading.Thread(target=vm1.status, args=("agent",), kwargs={"announce": waiting}, daemon=True)
        polling.start()
        self.assertTrue(entered.wait(5))
        waiting.withdraw()
        waiting.join(5)
        go.set()
        polling.join(5)
        self.assertEqual(pool.withdrawn(), [])

    def test_server_features_and_their_readers_do_not_change(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), busy(), roomy()], ("h1", "acquire"): ok(grant_id="g", token="t"),
                            ("h1", "withdraw"): ok(features=[])})
        [vm1] = servers(pool, 1)
        waiting = announcer(clock)
        acquire([vm1], dict(REQUEST, repository="https://example.org/demo.git"), 600, clock=clock, announcer=waiting)
        [(_, acquired)] = pool.of("h1", "acquire")
        self.assertIn("--repository=https://example.org/demo.git", acquired)
        waiting.withdraw()
        waiting.join(5)
        self.assertEqual((pool.withdrawn(), vm1.features), (["h1"], tuple(NEW)))


class RetryTest(unittest.TestCase):
    """Row 34: a status whose announcement is refused as invalid_arguments is asked once more without it in that
    round, while the wait lasts; only that call counts in the host memory."""

    def test_one_retry_without_the_announcement_and_none_to_that_vm_again(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), INVALID, busy(), busy(), roomy()],
                            ("h1", "acquire"): ok(grant_id="g", token="t")})
        chosen, _ = acquire(servers(pool, 1), REQUEST, 600, clock=clock, announcer=announcer(clock))
        self.assertEqual(chosen.label, "vm1")
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(10)), (1010.0, plain()),
                                         (1020.0, plain()), (1030.0, plain())])

    def test_the_memory_holds_the_retry_answered_and_the_vm_is_a_candidate_of_the_round(self):
        clock = Clock()
        spied = Spied(self, clock)
        pool = Pool(clock, {("h1", "status"): [busy(), INVALID, roomy()], ("h1", "acquire"): ok(grant_id="g", token="t")})
        chosen, _ = acquire(servers(pool, 1, spied.memory), REQUEST, 600, clock=clock, announcer=announcer(clock))
        self.assertEqual((chosen.label, clock.now), ("vm1", 1010.0))
        # the first status, the retry, the acquire: nothing of the refused call
        self.assertEqual(spied.writes, [(1000.0, "answered", "h1"), (1010.0, "answered", "h1"),
                                        (1010.0, "answered", "h1")])
        self.assertIsNone(spied.memory.state("h1"))

    def test_the_memory_holds_one_failure_of_a_retry_without_a_reply(self):
        clock = Clock()
        spied = Spied(self, clock)
        pool = Pool(clock, {("h1", "status"): [busy(), INVALID, TIMEOUT]})
        log = []
        with self.assertRaises(Refused):
            acquire(servers(pool, 1, spied.memory, log), REQUEST, 15, clock=clock, announcer=announcer(clock))
        self.assertEqual(spied.writes, [(1000.0, "answered", "h1"), (1010.0, "failed", "h1")])
        self.assertEqual([timeout for _, _, _, timeout, _ in pool.calls], [60, 20, 20])  # the retry: the round's limit
        state = spied.memory.state("h1")
        self.assertEqual(state["failures"], 1)
        self.assertIn("call_timeout", state["error"])  # the code and the limit it had: what `stats` and `top` show
        self.assertIn("20", state["error"])
        # the first status, the round that skips the VM backed off and the retry's timeout; the refused call is not
        # the run's
        self.assertEqual(len(log), 3, log)
        self.assertFalse([line for line in log if "invalid_arguments" in line], log)

    def test_no_retry_and_no_memory_once_the_wait_has_ended_during_the_refused_call(self):
        clock = Clock()
        spied = Spied(self, clock)
        pool = Pool(clock, {("h1", "status"): [busy(), moving(clock, 1016.0, INVALID)]})
        with self.assertRaises(Refused) as caught:
            acquire(servers(pool, 1, spied.memory), REQUEST, 15, clock=clock, announcer=announcer(clock))
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(10))])
        self.assertEqual(pool.of("h1", "acquire"), [])
        self.assertEqual(spied.writes, [(1000.0, "answered", "h1")])
        self.assertEqual((caught.exception.refusal["code"], caught.exception.refusal["quota_wait_expired"]),
                         ("insufficient_capacity", True))

    def test_the_time_of_the_retry_counts_in_the_wait_as_a_slow_reply_does(self):
        def lines_of(retried):
            """The wait's lines when the second round's status takes 4 s: a retry after a refused announcement, or
            one slow reply of a search that announces nothing."""
            clock = Clock()
            lines = []
            slow = moving(clock, 1014.0, busy())
            pool = Pool(clock, {("h1", "status"): [busy(), INVALID, slow, busy()] if retried else
                                [busy(), slow, busy()]})
            with self.assertRaises(Refused):
                acquire(servers(pool, 1), REQUEST, 60, on_wait=lines.append, clock=clock,
                        announcer=announcer(clock) if retried else None)
            return lines
        retried = lines_of(True)
        self.assertEqual(retried, lines_of(False))
        self.assertEqual([int(line.split(", ")[1].split(" s left")[0]) for line in retried], [60, 46, 36, 26, 16, 6])

    def test_a_refused_write_on_the_server_is_an_ordinary_reply(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), busy(waiting=[], waiting_incomplete=True), busy()]})
        with self.assertRaises(Refused):
            acquire(servers(pool, 1), REQUEST, 25, clock=clock, announcer=announcer(clock))
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(10)),
                                         (1020.0, plain() + wait_args(20))])


DRAINED = {"reason": "docker upgrade", "since": "2026-11-22T10:00:00Z"}


class RejectedOutcomeTest(unittest.TestCase):
    """Row 35: a VM whose announcement was refused after the deadline keeps the reason of the round before; a round
    with no VM polled ends as the deadline does, with the refusal of the round before."""

    def run_rounds(self, second):
        clock = Clock()
        lines = []
        pool = Pool(clock, {("h1", "status"): [st(8, draining=DRAINED), moving(clock, 1016.0, INVALID)],
                            ("h2", "status"): [busy(), second(clock)]})
        with self.assertRaises(Refused) as caught:
            acquire(servers(pool), REQUEST, 15, on_wait=lines.append, clock=clock, announcer=announcer(clock))
        return caught.exception, lines

    def test_every_vm_refusing_after_the_deadline_ends_with_the_refusal_of_the_round_before(self):
        refused, lines = self.run_rounds(lambda clock: moving(clock, 1016.0, INVALID))
        detail = "vm1 (h1): draining (docker upgrade); vm2 (h2): no room now for cpu (requested 2, room 1)"
        self.assertEqual(refused.refusal, {
            "code": "insufficient_capacity", "quota_wait_expired": True, "never_fits": False, "detail": detail,
            "vm_reasons": {"vm1": {"reason": "draining", "drain_reason": "docker upgrade"},
                           "vm2": {"reason": "insufficient_capacity", "kind": "transient_shortage"}}})
        self.assertEqual(refused.capacity_line, detail)
        self.assertEqual(lines, ["waiting for a grant, 15 s left for VM capacity; " + detail])

    def test_a_mixed_round_takes_the_inherited_reason_and_the_others(self):
        refused, lines = self.run_rounds(lambda clock: st(1, capacity=dict(CAPACITY, cpu=1)))
        detail = "vm2 (h2): cpu 2 exceeds the VM's capacity 1 (total minus reserves); waiting cannot help"
        self.assertEqual(refused.refusal, {
            "code": "insufficient_capacity", "quota_wait_expired": True, "never_fits": False, "detail": detail,
            "vm_reasons": {"vm1": {"reason": "draining", "drain_reason": "docker upgrade"},
                           "vm2": {"reason": "insufficient_capacity", "kind": "exceeds_static_cap",
                                   "capacity": {"cpu": 1}}}})
        self.assertEqual(len(lines), 1)

    def test_a_single_vm_at_the_deadline(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), moving(clock, 1016.0, INVALID)]})
        with self.assertRaises(Refused) as caught:
            acquire(servers(pool, 1), REQUEST, 15, clock=clock, announcer=announcer(clock))
        self.assertEqual(caught.exception.refusal, {
            "code": "insufficient_capacity", "quota_wait_expired": True, "never_fits": False,
            "detail": "vm1 (h1): no room now for cpu (requested 2, room 1)",
            "vm_reasons": {"vm1": {"reason": "insufficient_capacity", "kind": "transient_shortage"}}})


SILENT_ACQUIRE = (255, b"", b"client_loop: send disconnect: Broken pipe\n")


class InvarianceTest(unittest.TestCase):
    """Row 36: the same pool with and without `wait_announce` chooses the same VM, ends with the same refusal, says
    the same on the wait and writes the same host memory; only the `--wait-*` arguments and the withdrawals differ."""

    SCENARIOS = {
        "a grant in the third round": (600, lambda f: {("h1", "status"): [busy(f), busy(f), roomy(f)],
                                                       ("h2", "status"): busy(f),
                                                       ("h1", "acquire"): ok(grant_id="g", token="t")}),
        "the wait expires": (25, lambda f: {("h1", "status"): busy(f), ("h2", "status"): busy(f)}),
        "never fits": (600, lambda f: {("h1", "status"): st(1, f, capacity=dict(CAPACITY, cpu=1)),
                                       ("h2", "status"): st(1, f, capacity=dict(CAPACITY, cpu=1))}),
        "ssh fails on a VM": (600, lambda f: {("h1", "status"): [busy(f), busy(f), roomy(f)], ("h2", "status"): RESET,
                                              ("h1", "acquire"): ok(grant_id="g", token="t")}),
        "an acquire without a reply asked again": (600, lambda f: {
            ("h1", "status"): [busy(f), roomy(f)], ("h2", "status"): busy(f),
            ("h1", "acquire"): [SILENT_ACQUIRE, ok(grant_id="g", token="t")]}),
    }

    def run_pool(self, quota, script):
        clock = Clock()
        spied = Spied(self, clock)
        lines = []
        pool = Pool(clock, script)
        waiting = announcer(clock)
        try:
            chosen, _ = acquire(servers(pool, 2, spied.memory), REQUEST, quota, on_wait=lines.append, clock=clock,
                                announcer=waiting)
            end = chosen.label
        except Refused as exc:
            end = exc.refusal
        waiting.withdraw()
        waiting.join(5)
        calls = {host: [(when, kind, stripped(args)) for h, kind, args, _, when in pool.calls
                        if h == host and kind != "withdraw"] for host in ("h1", "h2")}
        # each host's own writes of the memory, in their order, with their moments: the hosts are polled at once, so
        # the order of writes of two hosts is not the search's
        memory = {host: [(when, name) for when, name, of in spied.writes if of == host]
                  for host in sorted({of for _, _, of in spied.writes})}
        return {"end": end, "clock": clock.now, "lines": lines, "memory": memory, "calls": calls}, pool

    def test_with_and_without_the_feature_the_search_is_the_same(self):
        for name, (quota, script) in self.SCENARIOS.items():
            with self.subTest(name):
                with_feature, new_pool = self.run_pool(quota, script(NEW))
                without, old_pool = self.run_pool(quota, script(OLD))
                self.assertEqual(with_feature, without)
                self.assertEqual(old_pool.withdrawn(), [])
                for _, kind, args, _, _ in old_pool.calls:
                    self.assertEqual(args, plain() if kind == "status" else [
                        "--owner", "agent", "--request-key", "run-1", "--project", "demo", "--task", "progon unit run-1",
                        "--cpu", "2", "--memory-mib", "2048", "--disk-mib", "4096"])
                if name != "never fits":  # a search of one round announces nothing
                    self.assertTrue(any(announced(args) for _, _, args, _, _ in new_pool.calls))

    def test_a_version_that_changes_between_rounds(self):
        script = {("h1", "status"): [busy(NEW), busy(OLD), busy(NEW), busy(NEW)], ("h2", "status"): busy(OLD)}
        changing, pool = self.run_pool(35, script)
        self.assertEqual([bool(announced(args)) for _, args in pool.of("h1")], [False, True, False, True])
        old, _ = self.run_pool(35, {("h1", "status"): busy(OLD), ("h2", "status"): busy(OLD)})
        self.assertEqual(changing, old)


class WithdrawTest(unittest.TestCase):
    """Row 37: at the end of the wait the announcement is withdrawn from the VMs that took it and have the right by
    their latest poll, in parallel, bounded by 10 s, out of the host memory and `features`, its errors silent."""

    def search(self, first, withdraws=None, rounds=3, join=5, log=None):
        """vm1 answers `first` from its third status on; vm2 grants in round `rounds`; then the withdrawal. `log`
        holds the calls log of the search as the withdrawal begins, and the lines after it."""
        clock = Clock()
        script = {("h1", "status"): [busy(), busy()] + first,
                  ("h2", "status"): [busy()] * (rounds - 1) + [roomy()],
                  ("h2", "acquire"): ok(grant_id="g", token="t")}
        script.update(withdraws or {})
        pool = Pool(clock, script)
        waiting = announcer(clock)
        chosen, _ = acquire(servers(pool, log=log), REQUEST, 600, clock=clock, announcer=waiting)
        self.assertEqual(chosen.label, "vm2")
        self.before_withdrawal = list(log or ())
        waiting.withdraw()
        waiting.join(join)
        return pool, waiting

    def test_the_vms_that_took_it_and_have_the_right_get_it(self):
        pool, _ = self.search([busy()])
        self.assertEqual(pool.withdrawn(), ["h1", "h2"])
        for _, kind, args, timeout, _ in pool.calls:
            if kind == "withdraw":
                self.assertEqual((args, timeout), (["--owner", "agent", "--wait-withdraw", HASH], 10))

    def test_after_a_refused_announcement_the_outcome_of_the_retry_decides(self):
        pool, _ = self.search([INVALID, busy(), busy()], rounds=4)
        self.assertEqual(pool.withdrawn(), ["h1", "h2"])
        self.assertEqual(pool.of("h1")[-1], (1030.0, plain()))  # no announcement after the refusal
        for name, retry, withdrawn in (("without the feature", busy(OLD), ["h2"]), ("no reply", TIMEOUT, ["h2"]),
                                       ("with the feature", busy(), ["h1", "h2"])):
            with self.subTest(retry=name):
                pool, _ = self.search([INVALID, retry])
                self.assertEqual(pool.withdrawn(), withdrawn)

    def test_a_refusal_that_ends_the_wait_takes_the_right_to_the_withdrawal(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): [busy(), busy(), moving(clock, 1026.0, INVALID)]})
        waiting = announcer(clock)
        with self.assertRaises(Refused):  # refused past the 25 s: no retry
            acquire(servers(pool, 1), REQUEST, 25, clock=clock, announcer=waiting)
        waiting.withdraw()
        waiting.join(5)
        self.assertEqual(pool.withdrawn(), [])

    def test_a_vm_that_then_did_not_answer_or_dropped_the_feature_gets_none(self):
        for third in (TIMEOUT, busy(OLD)):
            with self.subTest(third="no reply" if third is TIMEOUT else "without the feature"):
                pool, _ = self.search([third])
                self.assertEqual(pool.withdrawn(), ["h2"])

    def test_the_withdrawals_go_at_once(self):
        together = threading.Barrier(2, timeout=5)
        alone = []

        def meet(argv):
            try:
                together.wait()
            except threading.BrokenBarrierError:
                alone.append(argv)
            return ok()
        pool, _ = self.search([busy()], withdraws={("h1", "withdraw"): meet, ("h2", "withdraw"): meet})
        self.assertEqual((pool.withdrawn(), alone), (["h1", "h2"], []))

    def test_a_failed_withdrawal_is_silent(self):
        def broken(argv):
            raise ProgonError("config", "cannot run ssh")
        log = []
        pool, _ = self.search([busy()], withdraws={("h1", "withdraw"): broken, ("h2", "withdraw"): TIMEOUT}, log=log)
        self.assertEqual(pool.withdrawn(), ["h1", "h2"])
        self.assertTrue(self.before_withdrawal)
        self.assertEqual(log, self.before_withdrawal)  # no line of the run's calls log

    def test_the_withdrawals_write_nothing_to_the_host_memory_nor_features(self):
        clock = Clock()
        spied = Spied(self, clock)
        pool = Pool(clock, {("h1", "status"): busy(), ("h2", "status"): [busy(), busy(), roomy()],
                            ("h2", "acquire"): ok(grant_id="g", token="t"), ("h1", "withdraw"): RESET,
                            ("h2", "withdraw"): ok(features=[])})
        vms = servers(pool, 2, spied.memory)
        waiting = announcer(clock)
        acquire(vms, REQUEST, 600, clock=clock, announcer=waiting)
        before = list(spied.writes)
        waiting.withdraw()
        waiting.join(5)
        self.assertEqual(pool.withdrawn(), ["h1", "h2"])
        self.assertEqual(spied.writes, before)
        self.assertEqual((spied.memory.state("h1"), [vm.features for vm in vms]), (None, [tuple(NEW), tuple(NEW)]))

    def test_join_returns_at_its_limit_while_a_withdrawal_hangs(self):
        go, entered = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        _, waiting = self.search([busy()], withdraws={("h1", "withdraw"): blocking(go, ok(), entered)}, join=0.05)
        self.assertTrue(entered.wait(5))
        self.assertEqual([thread.is_alive() for thread in waiting.threads].count(True), 1)  # joined, not waited for
        threading.Timer(0.2, go.set).start()  # the hung one ends: a join within its limit waits for it
        waiting.join(5)
        self.assertEqual([thread.is_alive() for thread in waiting.threads], [False, False])


class ContinuityTest(unittest.TestCase):
    """Row 71: the client renews the announcement every round, the span between two writes on one VM within the TTL
    it sends, and after a span longer than that the next write counts the wait from the same start."""

    def test_every_round_from_the_second_renews_it_with_the_seconds_grown_by_the_round(self):
        clock = Clock()
        pool = Pool(clock, {("h1", "status"): busy()})
        with self.assertRaises(Refused):
            acquire(servers(pool, 1), REQUEST, 45, clock=clock, announcer=announcer(clock))
        self.assertEqual(pool.of("h1"), [(1000.0, plain())] + [(1000.0 + s, plain() + wait_args(s))
                                                               for s in (10, 20, 30, 40)])

    def test_wait_timeline_matches_the_server_suite_copy(self):
        other = Path(__file__).resolve().parents[2] / "server" / "tests" / "fixtures" / WAIT_TIMELINE.name
        if not other.parent.is_dir():
            self.skipTest("the server fixture directory is outside this snapshot")
        self.assertEqual(WAIT_TIMELINE.read_bytes(), other.read_bytes())

    def test_the_shared_timeline_retains_one_wait_start_through_a_renewal_and_a_gap(self):
        timeline = json.loads(WAIT_TIMELINE.read_text(encoding="utf-8"))
        owner, request_key = timeline["owner"], timeline["request_key"]
        expected_hash = hashlib.sha256(f"{owner}\0{request_key}".encode()).hexdigest()

        class DelayedClock(Clock):
            def sleep(self, seconds):
                super().sleep(seconds)
                # The scheduler delays one poll to just before expiry and another past the next expiry.
                self.now = {1011: 1300, 1301: 1711}.get(self.now, self.now)

        clock = DelayedClock()
        start = clock.now
        pool = Pool(clock, {("h1", "status"): busy()})
        request = dict(REQUEST, owner=owner, request_key=request_key)
        wait = WaitAnnouncer(owner, "demo", "unit", request_key, 2, 2048, 4096, start, clock)
        with self.assertRaises(Refused):
            acquire(servers(pool, 1), request, 715, clock=clock, announcer=wait)
        writes = []
        for at, args in pool.of("h1"):
            fields = announced(args)
            if fields:
                self.assertEqual(args[args.index("--owner") + 1], owner)
                self.assertEqual(fields["--wait-key-hash"], expected_hash)
                self.assertEqual(int(fields["--wait-ttl"]), timeline["ttl"])
                writes.append([int(at - start), int(fields["--wait-seconds"])])
        self.assertEqual(writes, timeline["writes"])

    def test_a_round_slowed_by_acquires_is_renewed_within_the_ttl(self):
        clock = Clock()

        def slow(argv):
            clock.now += 20
            return fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]})
        pool = Pool(clock, {("h1", "status"): roomy(), ("h2", "status"): roomy(),
                            ("h1", "acquire"): slow, ("h2", "acquire"): slow})
        with self.assertRaises(Refused):
            acquire(servers(pool), REQUEST, 120, clock=clock, announcer=announcer(clock))
        writes = [(when, announced(args)) for when, args in pool.of("h1") if announced(args)]
        self.assertEqual([when for when, _ in writes], [1050.0, 1100.0])
        self.assertLessEqual(writes[1][0] - writes[0][0], int(writes[0][1]["--wait-ttl"]))
        self.assertEqual([wait["--wait-seconds"] for _, wait in writes], ["50", "100"])

    def test_after_a_round_longer_than_the_ttl_the_wait_counts_from_its_start(self):
        clock = Clock()

        def slow(argv):
            clock.now += 80
            return fail("insufficient_capacity", 10, {"kind": "transient_shortage", "resources": ["cpu"]})
        with mock.patch.dict(server.TIMEOUTS, {"status": 5, "acquire": 10}):
            pool = Pool(clock, {("h1", "status"): [busy(), roomy(), busy()], ("h1", "acquire"): slow})
            with self.assertRaises(Refused):
                acquire(servers(pool, 1), REQUEST, 105, clock=clock, announcer=announcer(clock))
        self.assertEqual(pool.of("h1"), [(1000.0, plain()), (1010.0, plain() + wait_args(10, ttl="40")),
                                         (1100.0, plain() + wait_args(100, ttl="40"))])


class HostFake(FakeServer):
    """FakeServer with each host's own `status` replies (`statuses[name]`, in turn, the last repeating; a function
    of the fake is called), its own `image` replies, and the withdrawals answered by `on_withdraw(name)`."""

    def __init__(self, clock, replies, statuses, images=None, on_withdraw=None):
        super().__init__(clock, replies)
        self.statuses = {name: list(value) for name, value in statuses.items()}
        self.images = {name: list(value) for name, value in (images or {}).items()}
        self.on_withdraw = on_withdraw
        self.withdrawals = []
        self.order = []
        self.lock = threading.Lock()

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        name = host.split("@")[-1]
        if argv[2] == "status":
            withdraw = "--wait-withdraw" in argv
            with self.lock:
                self.calls.append((host, "withdraw" if withdraw else "status"))
                self.argvs.append(list(argv))
                if withdraw:
                    self.withdrawals.append((name, list(argv[5:]), timeout))
                else:
                    queue = self.statuses[name]
                    reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if withdraw:
                answer = self.on_withdraw(name) if self.on_withdraw is not None else ok()
                self.order.append("withdrawn " + name)
                return answer
            return reply(self) if callable(reply) else reply
        if argv[2] == "image" and self.images.get(name):
            self.calls.append((host, "image"))
            queue = self.images[name]
            return queue.pop(0) if len(queue) > 1 else queue[0]
        if argv[2] == "start":
            self.order.append("start")
        return super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)


WAITING_SPEC = dict(BASE_SPEC, quota_wait_seconds=600)
EXCERPT_LINE = re.compile(r"^\s*\| ")  # a line of the calls log a summary quotes
CALLS_LOG = "server/calls.log"


class RunTest(OutcomeCase):
    """Row 38: through the run's own channels, the announcement and its withdrawal change neither the seconds waited
    the VM reports, nor the summary, nor the exit code, nor what the next search chooses."""

    def fake(self, features, vm1=None, on_withdraw=None, images=None, vm2=None):
        replies = self.replies(REPORT_FEATURES)
        return HostFake(None, replies, {"h1": vm1 or [busy(features)],
                                        "h2": vm2 or [busy(features), busy(features), roomy(features)]},
                        images=images, on_withdraw=on_withdraw)

    def steady(self, events, run_dir):
        """What a run shows and logs, with no assumption on the order in which VMs polled at once answer: its lines
        but the excerpt of its calls log (`  | <time> vm1 status: ok`, a run of equal lines folded to `<line>  ×N`
        and cut to a budget, so it depends on that order), and its whole calls log as each VM's own lines in order."""
        by_vm = {}
        for line in (run_dir / CALLS_LOG).read_text().splitlines():
            label, _, text = line.partition(" ")[2].partition(" ")  # after the time: the VM's label, then the call
            by_vm.setdefault(label, []).append(text)
        return [line for line in self.lines(events) if not EXCERPT_LINE.match(line)], by_vm

    def waited(self, events):
        [report] = self.reports(events)
        return self.argument(report[2], "--waited-seconds")

    def test_a_withdrawal_thread_that_cannot_start_does_not_change_the_outcome(self):
        for granted in (True, False):
            with self.subTest(granted=granted):
                second_status = None if granted else [busy()]
                fake = self.fake(NEW, vm2=second_status)
                first = True

                def thread(*args, **kwargs):
                    nonlocal first
                    worker = threading.Thread(*args, **kwargs)
                    if first and kwargs["target"].__name__ == "_withdraw_on":
                        first = False
                        worker.start = mock.Mock(side_effect=RuntimeError("cannot start thread"))
                    return worker

                threads = mock.Mock(wraps=threading)
                threads.Thread.side_effect = thread
                with mock.patch.object(server, "threading", threads):
                    code, events, _, _ = self.run_case(None, spec=dict(WAITING_SPEC, quota_wait_seconds=25),
                                                       fake=fake)

                self.assertEqual(len(fake.withdrawals), 1)
                commands = [kind for _, kind in fake.calls]
                if granted:
                    self.assertEqual(code, 0)
                    self.assertIn("release", commands)
                else:
                    self.assertNotEqual(code, 0)
                    self.assertNotIn("start", commands)
                    self.assertEqual(self.reports(events), [])

    def test_the_run_is_the_same_without_the_announcement_with_its_withdrawal_and_with_one_that_hangs(self):
        joins = []
        real_join = server.WaitAnnouncer.join

        def recorded(announcer_, limit):
            joins.append(limit)
            return real_join(announcer_, 0 if hung else limit)
        go = threading.Event()
        self.addCleanup(go.set)
        hung = False
        with mock.patch.object(server.WaitAnnouncer, "join", recorded):
            control_code, control, control_dir, _ = self.run_case(None, spec=WAITING_SPEC, fake=self.fake(OLD))
            fake = self.fake(NEW)
            code, events, run_dir, _ = self.run_case(None, spec=WAITING_SPEC, fake=fake)
            self.assertEqual(sorted(name for name, _, _ in fake.withdrawals), ["h1", "h2"])
            self.assertEqual({tuple(args) for _, args, _ in fake.withdrawals},
                             {("--owner", "agent", "--wait-withdraw", RUN_HASH)})
            # the run's request as announced from the second round, 10 s into the wait, to a pool of 2 VMs
            first = next(argv for argv in fake.argvs if "--wait-key-hash" in argv)
            self.assertEqual(announced(first), {
                "--wait-key-hash": RUN_HASH, "--wait-project": "demo", "--wait-kind": "unit", "--wait-cpu": "2",
                "--wait-memory-mib": "2048", "--wait-disk-mib": "4096", "--wait-seconds": "10", "--wait-ttl": "300"})
            self.assertEqual((code, self.steady(events, run_dir), self.waited(events)),
                             (control_code, self.steady(control, control_dir), self.waited(control)))
            self.assertEqual(self.waited(control), "20")
            hung = True
            fake = self.fake(NEW, on_withdraw=lambda name: (go.wait(30), ok())[1])
            code, events, run_dir, _ = self.run_case(None, spec=WAITING_SPEC, fake=fake)
            self.assertIn("start", fake.order)
            self.assertFalse(any(step.startswith("withdrawn") for step in fake.order))  # still held after the run
            self.assertEqual((code, self.steady(events, run_dir), self.waited(events)),
                             (control_code, self.steady(control, control_dir), self.waited(control)))
        self.assertEqual(joins, [10, 10, 10])

    def test_the_time_of_a_retry_is_part_of_the_wait_and_of_what_is_left_of_it(self):
        def retry(fake):
            fake.clock.now += 3
            return busy()
        control_code, control, _, _ = self.run_case(None, spec=WAITING_SPEC, fake=self.fake(OLD))
        code, events, _, _ = self.run_case(None, spec=WAITING_SPEC,
                                           fake=self.fake(NEW, vm1=[busy(), INVALID, retry, busy()]))
        self.assertEqual((code, self.waited(events)), (control_code, "23"))
        short = fail("image_insufficient_disk", 12, {"fs": "docker", "available_bytes": 1, "required_bytes": 2})
        ends = []
        for fake in (self.fake(OLD, images={"h2": [short]}),
                     self.fake(NEW, vm1=[busy(), INVALID, retry, busy()], images={"h2": [short]})):
            _, _, _, clock = self.run_case(None, spec=WAITING_SPEC, fake=fake)
            ends.append(clock.now)
        self.assertEqual(ends[0], ends[1])  # the next attempt waits what is left of the same 600 s

    def test_a_refused_run_withdraws_at_once_and_ends_as_before(self):
        control_code, control, control_dir, _ = self.run_case(None, spec=dict(WAITING_SPEC, quota_wait_seconds=25),
                                                              fake=self.fake(OLD, vm2=[busy(OLD)]))
        fake = self.fake(NEW, vm2=[busy()])
        code, events, run_dir, _ = self.run_case(None, spec=dict(WAITING_SPEC, quota_wait_seconds=25), fake=fake)
        self.assertEqual((code, self.steady(events, run_dir), self.reports(events)),
                         (control_code, self.steady(control, control_dir), []))
        self.assertEqual(sorted(name for name, _, _ in fake.withdrawals), ["h1", "h2"])
        self.assertEqual([kind for _, kind in fake.calls][-2:], ["withdraw", "withdraw"])

    def test_a_refusal_on_one_vm_reads_and_lasts_as_without_the_announcement(self):
        # One VM, refused at the end of a 25 s wait: the summary quotes its calls log. With the announcement
        # withdrawn, hung, or refused as invalid_arguments, a run has the same verdict, reported duration and
        # diagnostic calls as the control. The withdrawal takes 7 s of the clock after the run has ended.
        spec = dict(WAITING_SPEC, quota_wait_seconds=25)
        go = threading.Event()
        self.addCleanup(go.set)
        real_join = server.WaitAnnouncer.join

        def join(announcer_, limit):
            go.set()  # the withdrawals go on only now that the run is waiting for them
            return real_join(announcer_, limit)

        def one_vm(statuses):
            return HostFake(None, self.replies(REPORT_FEATURES), {"h1": statuses})

        def withdrawn(fake):
            def answer(name):
                go.wait(5)
                fake.clock.now += 7
                return ok()
            return answer
        stuck = threading.Event()
        self.addCleanup(stuck.set)

        def outcome(fake):
            code, events, run_dir, _ = self.run_case(None, spec=spec, fake=fake, hosts=("u@h1",))
            report = store.read_json(run_dir / "report.json")
            failures = [stage["name"] for stage in report["stages"] if stage["status"] == "fail"]
            self.assertEqual(failures, ["quota"])
            lines, calls = [], Counter()
            for line in self.lines(events):
                if EXCERPT_LINE.match(line):
                    # Even one VM can log parallel status calls on either side of another call.
                    # Compare the count for each diagnostic line regardless of how the excerpt groups it.
                    message, folded, count = line.rpartition("  ×")
                    calls[message if folded else line] += int(count) if folded else 1
                else:
                    lines.append(line)
            return code, lines, calls, report["meta"]["seconds"]
        with mock.patch.object(server.WaitAnnouncer, "join", join), \
                mock.patch.object(server, "WITHDRAW_SECONDS", 0.5):
            control = outcome(one_vm([busy(OLD)]))
            self.assertEqual(control[0], EXIT_INFRASTRUCTURE)
            self.assertIn("  | <time> vm1 status: ok", control[2])
            self.assertEqual(control[3], 25)  # the run lasted its wait
            cases = {"withdrawn": lambda: [busy()], "hung": lambda: [busy()],
                     "refused, asked again": lambda: [busy(), INVALID, busy()]}
            for name, statuses in cases.items():
                with self.subTest(case=name):
                    go.clear()  # set by the run before; this one's withdrawal waits for its own join
                    fake = one_vm(statuses())
                    fake.on_withdraw = (lambda _: (stuck.wait(30), ok())[1]) if name == "hung" else withdrawn(fake)
                    self.assertEqual(outcome(fake), control)
                    announced = [argv for argv in fake.argvs if "--wait-key-hash" in argv]
                    if name == "refused, asked again":
                        # refused once, never announced again; a VM that never took it has nothing to withdraw
                        self.assertEqual((len(announced), fake.withdrawals), (1, []))
                    else:
                        self.assertEqual([who for who, _, _ in fake.withdrawals], ["h1"])

    def test_a_failed_withdrawal_leaves_the_host_memory_as_a_run_without_it(self):
        _, _, control_dir, _ = self.run_case(None, spec=WAITING_SPEC, fake=self.fake(OLD))
        fake = self.fake(NEW, on_withdraw=lambda name: RESET if name == "h1" else ok())
        _, _, run_dir, _ = self.run_case(None, spec=WAITING_SPEC, fake=fake)
        self.assertEqual(sorted(name for name, _, _ in fake.withdrawals), ["h1", "h2"])
        states = []
        for directory in (control_dir, run_dir):
            memory = reach.HostMemory(directory.parent.parent)
            states.append([memory.state(host) for host in ("u@h1", "u@h2")])
            plan = server.reach_plan([Server(None, host, ROOT, label, memory=memory)
                                      for host, label in (("u@h1", "vm1"), ("u@h2", "vm2"))])
            self.assertEqual(([s.label for s in plan[0]], plan[1], plan[2]), (["vm1", "vm2"], [], {}))
        self.assertEqual(states, [[None, None], [None, None]])


if __name__ == "__main__":
    unittest.main()
