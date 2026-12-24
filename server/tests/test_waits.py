"""Wait announcements (protocol §2 `state/waits/`, §3 `status`, `acquire`, `gc`): what a client waiting for quota
writes through `status`, what every caller of `status` sees, what withdraws and sweeps them, and that admission never
waits for them nor counts them."""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon_server import history, store, waits
from tests.support import START, Site, failing_open

STORED_KEYS = {"v", "owner", "project", "kind", "request_key_hash", "cpu", "memory_mib", "disk_mib", "started_at",
               "written_at", "expires_at"}
WAITING_KEYS = {"owner", "project", "kind", "request_key_hash", "cpu", "memory_mib", "disk_mib", "started_at",
                "expires_at", "waited_seconds"}
LONG_AGO = 1_000_000_000  # an expiry past by any clock of these tests, the VM's real one included
WAIT_TIMELINE = Path(__file__).with_name("fixtures") / "wait-timeline.json"


def h(text):
    return hashlib.sha256(text.encode()).hexdigest()


# the request_key_hash of alice's request key `request-1`, as protocol §3 defines it
KEY = hashlib.sha256(b"alice\0request-1").hexdigest()
ANNOUNCEMENT = {"key_hash": h("one"), "project": "demo", "kind": "unit", "cpu": "2", "memory_mib": "2048",
                "disk_mib": "1024", "seconds": "0", "ttl": "300"}


def wait_arguments(values):
    return ["--wait-%s=%s" % (name.replace("_", "-"), value) for name, value in values.items()]


def call_status(site, owner="alice", **values):
    code, document, _ = site.call("status", "--owner", owner, *wait_arguments(values))
    return code, document


def announce(site, owner="alice", **overrides):
    return call_status(site, owner, **dict(ANNOUNCEMENT, **overrides))


def observe(site):
    return site.ok(site.call("status", "--owner", "observer"))


def entries(document):
    return {(entry["owner"], entry["request_key_hash"]): entry for entry in document["waiting"]}


def directory(site):
    return waits.waits_dir(site.root)


def pair(site, owner="alice", key_hash=None):
    return waits.pair_path(site.root, owner, key_hash or ANNOUNCEMENT["key_hash"])


def pair_files(site):
    if not directory(site).is_dir():
        return []
    return sorted(name for name in os.listdir(directory(site)) if name.endswith(".json"))


def contents(site):
    """Every file of `state/waits/` but the lock, with its bytes."""
    if not directory(site).is_dir():
        return {}
    return {name: (directory(site) / name).read_bytes() for name in sorted(os.listdir(directory(site)))
            if name != "lock"}


def record(owner, key_hash, expires_at, started_at=START - 10):
    return {"v": 1, "owner": owner, "project": "demo", "kind": "unit", "request_key_hash": key_hash, "cpu": 1.0,
            "memory_mib": 512, "disk_mib": 64, "started_at": store.iso(started_at), "written_at": store.iso(started_at),
            "expires_at": store.iso(expires_at)}


def lay(site, count, expires_at=LONG_AGO):
    """`count` announcement files laid by the test (other owners'), expired unless `expires_at` says otherwise."""
    directory(site).mkdir(mode=0o700, parents=True, exist_ok=True)
    for number in range(count):
        (directory(site) / ("pad-%04d.json" % number)).write_text(
            json.dumps(record("pad-%d" % number, h("pad-%d" % number), expires_at)))


@contextlib.contextmanager
def held_lock(site):
    """The write lock of `state/waits/` held by this process (another open file: it excludes the server's own)."""
    directory(site).mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(waits.lock_path(site.root), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


HOLDER = """import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
sys.stdout.write("held\\n")
sys.stdout.flush()
if sys.argv[2] == "-":
    sys.stdin.read()
else:
    time.sleep(float(sys.argv[2]))
"""


class Holder:
    """A process of its own that holds the flock of `path`: until it is stopped, or for `seconds`."""

    def __init__(self, testcase, path, seconds=None):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.process = subprocess.Popen([sys.executable, "-c", HOLDER, str(path), "-" if seconds is None
                                         else str(seconds)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        testcase.addCleanup(self.stop)
        line = self.process.stdout.readline()
        if line != b"held\n":
            raise AssertionError("the holder did not take the lock: %r" % line)

    def alive(self):
        return self.process.poll() is None

    def stop(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()


class TickingClock:
    """A clock that moves on by one second at every reading."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        moment = self.now
        self.now += 1
        return moment


def with_context(site, change):
    make = site.context

    def context(root, config):
        ctx = make(root, config)
        change(ctx)
        return ctx
    site.context = context


class ArgumentsTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.assertEqual(announce(self.site, key_hash=h("kept"))[0], 0)  # the caller's pair, which nothing refused moves
        self.before = contents(self.site)

    def refused(self, field, arguments, owner="alice"):
        code, document, _ = self.site.call("status", "--owner", owner, *arguments)
        self.assertEqual((code, document["error"]["code"], document["error"]["details"].get("field")),
                         (2, "invalid_arguments", field))
        self.assertIsInstance(document["error"]["message"], str)
        self.assertTrue(document["error"]["message"])
        self.assertEqual(contents(self.site), self.before)

    def test_an_incomplete_mixed_or_out_of_bounds_announcement_is_refused_and_writes_or_removes_nothing(self):
        cases = []
        for name in waits.ANNOUNCEMENT:
            values = dict(ANNOUNCEMENT)
            del values[name]
            cases.append(("wait_" + name, wait_arguments(values)))
        cases.append(("wait_withdraw", wait_arguments(dict(ANNOUNCEMENT, key_hash=h("kept"), withdraw=h("kept")))))
        for name, value in (("key_hash", "A" * 64), ("key_hash", "a" * 63), ("kind", ""), ("kind", "k" * 65),
                            ("kind", "u\x01nit"), ("kind", "unit\u2028next"), ("kind", "unit\u2029next"),
                            ("cpu", "0"), ("cpu", "-1"), ("cpu", "nan"), ("cpu", "inf"),
                            ("cpu", "abc"), ("memory_mib", "5"), ("disk_mib", "0"), ("disk_mib", "+1"),
                            ("seconds", "-1"), ("seconds", str(2 ** 31)),
                            ("ttl", "0"), ("ttl", "301"), ("seconds", "1e3"), ("memory_mib", "+512"), ("ttl", "+5"),
                            ("memory_mib", str(2 ** 63)), ("disk_mib", str(2 ** 63)),
                            ("project", "p" * 129), ("project", "")):
            cases.append(("wait_" + name, wait_arguments(dict(ANNOUNCEMENT, **{name: value}))))
        cases.append(("wait_withdraw", ["--wait-withdraw=" + "Z" * 64]))
        cases.append(("wait_withdraw", ["--wait-withdraw=" + h("kept")[:63]]))
        for field, arguments in cases:
            with self.subTest(field=field, arguments=arguments):
                self.refused(field, arguments)
        with self.subTest(field="owner"):
            self.refused("owner", wait_arguments(ANNOUNCEMENT), owner="o" * 129)

    def test_the_bounds_themselves_are_taken(self):
        for number, (name, value) in enumerate((("ttl", "1"), ("ttl", "300"), ("seconds", "0"),
                                                ("seconds", str(2 ** 31 - 1)), ("cpu", "0.5"), ("kind", "k" * 64),
                                                ("memory_mib", "6"), ("disk_mib", "1"),
                                                ("memory_mib", "0" * 30 + "6"), ("disk_mib", "0" * 30 + "1"),
                                                ("memory_mib", str(2 ** 63 - 1)), ("disk_mib", str(2 ** 63 - 1)))):
            with self.subTest(name=name, value=value):
                key = h("bound-%d" % number)
                code, document = announce(self.site, key_hash=key, **{name: value})
                self.assertEqual(code, 0, document)
                self.assertTrue(pair(self.site, key_hash=key).exists())
                self.assertIn(("alice", key), entries(document))  # valid as written: listed too

    def test_cpu_uses_ascii_number_syntax(self):
        for value in (" 2 ", "1_0", "٢"):
            with self.subTest(value=value):
                self.refused("wait_cpu", wait_arguments(dict(ANNOUNCEMENT, cpu=value)))

    def test_numeric_refusals_name_the_option_and_use_the_same_ttl_range(self):
        for value in ("0", "301", "one"):
            with self.subTest(ttl=value):
                code, document = announce(self.site, ttl=value)
                self.assertEqual((code, document["error"]["details"]["field"]), (2, "wait_ttl"))
                message = document["error"]["message"]
                self.assertEqual(message.split()[0], "--wait-ttl")
                self.assertTrue(message.endswith("1..300"))
        for field, option, minimum in (("memory_mib", "--wait-memory-mib", 6), ("disk_mib", "--wait-disk-mib", 1)):
            for value in ("bad", str(2 ** 63)):
                with self.subTest(field=field, value=value):
                    code, document = announce(self.site, **{field: value})
                    error = document["error"]
                    self.assertEqual((code, error["code"], error["details"]["field"]),
                                     (2, "invalid_arguments", "wait_" + field))
                    self.assertEqual(error["message"].split()[0], option)
                    self.assertTrue(error["message"].endswith("%d..%d" % (minimum, 2 ** 63 - 1)))


class StoreTest(unittest.TestCase):
    def test_long_valid_unicode_announcement_survives_listing_and_gc(self):
        site = Site(self)
        name, kind = "🚀" * 128, "🧪" * 64
        code, result = announce(site, owner=name, project=name, kind=kind,
                                cpu="1.7976931348623157e308", memory_mib=str(2 ** 63 - 1),
                                disk_mib=str(2 ** 63 - 1), seconds=str(2 ** 31 - 1))
        self.assertEqual(code, 0, result)
        self.assertFalse(result["waiting_incomplete"])
        site.ok(site.call("gc"))
        row = entries(observe(site))[(name, ANNOUNCEMENT["key_hash"])]
        self.assertEqual((row["project"], row["kind"]), (name, kind))

    def test_one_file_per_pair_a_repeat_replaces_it_and_waited_seconds_count_by_the_vms_clock(self):
        site = Site(self)
        self.assertEqual(announce(site, key_hash=h("one"), seconds="20")[0], 0)
        site.clock.advance(10)
        self.assertEqual(announce(site, key_hash=h("one"), seconds="30")[0], 0)
        self.assertEqual(announce(site, owner="bob", key_hash=h("one"))[0], 0)
        self.assertEqual(announce(site, key_hash=h("two"))[0], 0)
        self.assertEqual(len(pair_files(site)), 3)
        # protocol §2: named by the sha256 of `owner \0 request key hash`, in a directory of mode 0700
        self.assertIn(hashlib.sha256(b"alice\0" + h("one").encode()).hexdigest() + ".json", pair_files(site))
        self.assertEqual(stat.S_IMODE(os.lstat(directory(site)).st_mode), 0o700)
        stored = json.loads(pair(site, key_hash=h("one")).read_text())
        self.assertEqual(set(stored), STORED_KEYS)
        self.assertEqual((stored["started_at"], stored["expires_at"]), (store.iso(START - 20), store.iso(START + 310)))
        found = entries(observe(site))
        self.assertEqual(set(found), {("alice", h("one")), ("bob", h("one")), ("alice", h("two"))})
        mine = found[("alice", h("one"))]
        self.assertEqual(set(mine), WAITING_KEYS)
        self.assertEqual((mine["project"], mine["kind"], mine["cpu"], mine["memory_mib"], mine["disk_mib"],
                          mine["started_at"], mine["expires_at"], mine["waited_seconds"]),
                         ("demo", "unit", 2.0, 2048, 1024, store.iso(START - 20), store.iso(START + 310), 30))
        self.assertEqual(found[("alice", h("two"))]["waited_seconds"], 0)  # announced at 0 s, seen at that moment


class WriteMomentTest(unittest.TestCase):
    def test_the_moment_is_taken_after_the_wait_for_the_lock_and_the_ttl_holds_in_whole_seconds(self):
        """Clock START + 0.75, the lock let go 1.5 s later: the announcement (ttl 1) is written at START + 2.25, so it
        holds until START + 3.25 at least: `expires_at` START + 4, its whole second rounded up; an observer at
        START + 3.24, just before the writer's next write, sees it."""
        site = Site(self)
        site.clock.now = START + 0.75
        site.control_time()
        with held_lock(site) as fd:
            def let_go(now):
                if now >= START + 2.2:  # after 15 sleeps of 0.1 s
                    fcntl.flock(fd, fcntl.LOCK_UN)
            site.on_sleep = let_go
            code, document = announce(site, key_hash=KEY, ttl="1", seconds="0")
        site.on_sleep = None
        self.assertEqual((code, document["waiting_incomplete"]), (0, False))
        self.assertAlmostEqual(sum(site.sleeps), 1.5, places=6)
        stored = json.loads(pair(site, key_hash=KEY).read_text())
        self.assertEqual((stored["written_at"], stored["started_at"], stored["expires_at"]),
                         (store.iso(START + 2), store.iso(START + 2), store.iso(START + 4)))
        site.clock.now = START + 3.24
        self.assertIn(("alice", KEY), entries(observe(site)))


class LockDeadlineTest(unittest.TestCase):
    def test_a_sleep_that_overruns_ends_the_wait_at_2_s_with_no_try_after_it(self):
        """Each sleep of 0.1 s takes 1.5 s of the monotonic clock: after the first the wait goes on (1.5 s), after the
        second (3 s) it is over; the lock let go then is not tried for, so the announcement is refused."""
        site = Site(self)
        site.control_time()
        with_context(site, lambda ctx: setattr(ctx, "sleep", lambda seconds: site._sleep(seconds * 15)))
        with held_lock(site) as fd:
            def let_go(now):
                if now >= START + 3:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            site.on_sleep = let_go
            code, document = announce(site, key_hash=KEY)
        site.on_sleep = None
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertEqual([round(seconds, 6) for seconds in site.sleeps], [1.5, 1.5])
        self.assertFalse(pair(site, key_hash=KEY).exists())

    def test_no_sleep_is_longer_than_what_is_left_of_the_2_s(self):
        """A lock held throughout, the clock moving exactly as the sleeps ask: no sleep asks for more than 0.1 s, and
        the waits add up to 2 s of the monotonic clock, not more."""
        site = Site(self)
        site.control_time()
        with held_lock(site):
            code, document = announce(site, key_hash=KEY)
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertTrue(all(seconds <= 0.1 + 1e-9 for seconds in site.sleeps))
        self.assertAlmostEqual(sum(site.sleeps), 2.0, delta=1e-4)
        self.assertAlmostEqual(site.clock.now - START, 2.0, delta=1e-4)  # the clock near 1.8e9 s: steps of ~2.4e-7


class LimitTest(unittest.TestCase):
    def test_nonregular_entries_do_not_use_announcement_slots(self):
        site = Site(self)
        site.spawned = []
        lay(site, 1023)
        (directory(site) / "foreign.json").mkdir()
        os.mkfifo(directory(site) / "fifo.json")
        target = next(directory(site).glob("pad-*.json"))
        (directory(site) / "link.json").symlink_to(target)
        self.assertFalse(observe(site)["waiting_incomplete"])
        code, document = announce(site)
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertIn(("alice", ANNOUNCEMENT["key_hash"]), entries(document))

    def test_1024_files_expired_ones_included_refuse_a_new_pair_but_not_a_replacement(self):
        site = Site(self)
        site.spawned = []  # the pass a root at the limit starts is only recorded
        lay(site, 1023)
        self.assertFalse(observe(site)["waiting_incomplete"])  # one place left: not at the limit
        code, document = announce(site, key_hash=h("last"))  # the 1024th file: taken, and the root is at the limit
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertTrue(pair(site, key_hash=h("last")).exists())
        self.assertEqual(len(pair_files(site)), 1024)
        code, document = announce(site, owner="bob", key_hash=h("over"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertFalse(pair(site, "bob", h("over")).exists())
        self.assertEqual(len(pair_files(site)), 1024)
        site.clock.advance(5)
        code, document = announce(site, key_hash=h("last"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertEqual(json.loads(pair(site, key_hash=h("last")).read_text())["expires_at"],
                         store.iso(START + 305))


class IncompleteTest(unittest.TestCase):
    def test_a_new_root_and_a_first_write_are_complete_and_make_no_mark(self):
        site = Site(self)
        self.assertFalse(observe(site)["waiting_incomplete"])
        self.assertEqual(announce(site)[0], 0)
        self.assertFalse(observe(site)["waiting_incomplete"])
        site.ok(site.call("gc"))
        self.assertFalse(os.path.lexists(waits.refused_path(site.root)))

    def test_the_limit_alone_is_incomplete_until_it_is_swept(self):
        site = Site(self)
        lay(site, 1024)
        self.assertTrue(observe(site)["waiting_incomplete"])  # and the pass it starts runs in place
        self.assertFalse(os.path.lexists(waits.refused_path(site.root)))
        self.assertFalse(observe(site)["waiting_incomplete"])

    def test_a_refusal_holds_for_300_s_of_its_kernel_time_and_others_successes_do_not_lift_it(self):
        site = Site(self)
        site.spawned = []
        lay(site, 1024)
        code, document = announce(site, key_hash=h("refused"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertEqual(stat.S_IMODE(os.lstat(waits.refused_path(site.root)).st_mode), 0o600)  # protocol §2
        site.ok(site.call("gc"))  # below the limit again
        self.assertEqual(pair_files(site), [])
        marked = os.stat(waits.refused_path(site.root)).st_mtime
        site.clock.now = marked + 100
        self.assertEqual(announce(site, owner="bob", key_hash=h("other"))[0], 0)
        for seconds, expected in ((100, True), (299, True), (300, False)):
            with self.subTest(seconds=seconds):
                site.clock.now = marked + seconds
                self.assertIs(observe(site)["waiting_incomplete"], expected)

    def test_a_directory_that_cannot_be_listed_is_incomplete_and_starts_no_pass(self):
        site = Site(self)
        site.spawned = []
        directory(site).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory(site).write_text("")  # `state/waits` a file: nothing can be listed
        document = observe(site)
        self.assertEqual((document["waiting"], document["waiting_incomplete"]), ([], True))
        self.assertEqual(site.spawned, [])  # not known to be at the limit: no gc pass

    def test_a_mark_that_cannot_be_read_is_incomplete(self):
        site = Site(self)
        target = str(waits.refused_path(site.root))
        real = os.stat

        def stat(path, *arguments, **keywords):
            if os.fspath(path) == target:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), target)
            return real(path, *arguments, **keywords)
        with mock.patch("os.stat", stat):
            self.assertTrue(observe(site)["waiting_incomplete"])

    def test_a_later_refusal_outside_the_lock_moves_the_mark_forward(self):
        site = Site(self)
        site.spawned = []
        lay(site, 1024)
        announce(site, key_hash=h("first"))  # refused at the limit
        path = waits.refused_path(site.root)
        aged = os.stat(path).st_mtime - 250  # time passed, not the update under test
        os.utime(path, (aged, aged))
        site.ok(site.call("gc"))  # below the limit again
        site.control_time()  # the wait for the lock costs no real time
        with held_lock(site):
            code, document = announce(site, key_hash=h("second"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertFalse(pair(site, key_hash=h("second")).exists())
        renewed = os.stat(path).st_mtime
        self.assertGreater(renewed, aged)
        for clock, expected in ((aged + 300, True), (renewed + 299, True), (renewed + 300, False)):
            with self.subTest(clock=clock):
                site.clock.now = clock
                self.assertIs(observe(site)["waiting_incomplete"], expected)


class WriteFailureTest(unittest.TestCase):
    @staticmethod
    def temporary(path):
        return "/state/waits/" in path and ".json.tmp-" in path

    def test_a_failed_write_is_an_ok_answer_that_says_incomplete(self):
        site = Site(self)
        hits = []

        def predicate(path):
            found = self.temporary(path)
            if found:
                hits.append(path)
            return found
        with failing_open(predicate):
            code, document = announce(site)
        self.assertTrue(hits)
        self.assertEqual((code, document["waiting_incomplete"], pair_files(site)), (0, True, []))
        self.assertTrue(os.path.lexists(waits.refused_path(site.root)))
        self.assertIsNotNone(document["host"])
        self.assertEqual((document["room"], document["grants"]), (observe(site)["room"], []))

    def test_with_the_mark_failing_too_the_refused_callers_answer_says_incomplete(self):
        site = Site(self)
        hits = []

        def predicate(path):
            found = self.temporary(path) or path.endswith("/state/waits/refused")
            if found:
                hits.append(path)
            return found
        with failing_open(predicate):
            code, document = announce(site)
        self.assertTrue(any(path.endswith("/refused") for path in hits) and any(map(self.temporary, hits)))
        self.assertEqual((code, document["waiting_incomplete"], pair_files(site)), (0, True, []))
        self.assertFalse(os.path.lexists(waits.refused_path(site.root)))
        recovered = observe(site)
        self.assertEqual((recovered["waiting"], recovered["waiting_incomplete"]), ([], False))


class LocksTest(unittest.TestCase):
    def test_announcing_reading_and_withdrawing_never_wait_for_the_admission_or_history_lock(self):
        for name, lock in (("state/lock", lambda root: store.state_dir(root) / "lock"),
                           ("history", history.lock_path)):
            with self.subTest(lock=name):
                site = Site(self)
                observe(site)  # the root's layout and history exist
                holder = Holder(self, lock(site.root))
                announced = site.call_in_thread("status", "--owner", "alice", *wait_arguments(ANNOUNCEMENT))
                self.assertEqual(announced.result(30)[0], 0)
                code, document, _ = site.call_in_thread("status", "--owner", "observer").result(30)
                self.assertIn(("alice", ANNOUNCEMENT["key_hash"]), entries(document))
                withdrawn = site.call_in_thread("status", "--owner", "alice",
                                                "--wait-withdraw=" + ANNOUNCEMENT["key_hash"])
                self.assertEqual(withdrawn.result(30)[0], 0)
                self.assertFalse(pair(site).exists())
                self.assertTrue(holder.alive())

    def test_reading_and_withdrawing_never_wait_for_the_write_lock(self):
        site = Site(self)
        announce(site)
        holder = Holder(self, waits.lock_path(site.root))
        code, document, _ = site.call_in_thread("status", "--owner", "observer").result(30)
        self.assertIn(("alice", ANNOUNCEMENT["key_hash"]), entries(document))
        withdrawn = site.call_in_thread("status", "--owner", "alice", "--wait-withdraw=" + ANNOUNCEMENT["key_hash"])
        self.assertEqual(withdrawn.result(30)[0], 0)
        self.assertFalse(pair(site).exists())
        self.assertTrue(holder.alive())

    def test_a_write_lock_let_go_within_2_s_is_waited_for_and_one_held_longer_refuses(self):
        """A real flock of another open file, the clock moved by the sleeps (`control_time`): let go 1.5 s into the
        wait, the lock is taken and the announcement written; held throughout, the wait ends at 2 s with a refusal."""
        site = Site(self)
        site.control_time()
        with held_lock(site) as fd:
            def let_go(now):
                # by the sleeps, not the clock: near 1.8e9 s fifteen steps of 0.1 s drift by a few ulp of 2.4e-7
                if round(sum(site.sleeps), 6) >= 1.5:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            site.on_sleep = let_go
            code, document = announce(site, key_hash=h("waited"))
        site.on_sleep = None
        self.assertEqual((code, document["waiting_incomplete"]), (0, False))
        self.assertTrue(pair(site, key_hash=h("waited")).exists())
        self.assertAlmostEqual(sum(site.sleeps), 1.5, delta=1e-4)
        site.sleeps = []
        with held_lock(site):  # until the call is over
            code, document = announce(site, key_hash=h("refused"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, True))
        self.assertFalse(pair(site, key_hash=h("refused")).exists())
        self.assertAlmostEqual(sum(site.sleeps), 2.0, delta=1e-4)

    def test_the_limit_mark_and_lock_of_one_root_leave_another_root_alone(self):
        first, second = Site(self), Site(self)
        first.spawned = []
        lay(first, 1024)
        announce(first, key_hash=h("refused"))  # a refusal marked on the first root
        holder = Holder(self, waits.lock_path(first.root))
        code, document = announce(second)
        self.assertEqual((code, document["waiting_incomplete"]), (0, False))
        self.assertTrue(pair(second).exists())
        self.assertTrue(observe(first)["waiting_incomplete"])
        self.assertTrue(holder.alive())

    def test_a_thousand_announcements_change_neither_the_room_nor_admission(self):
        results = []
        for count in (0, 1000):
            site = Site(self)
            lay(site, count, expires_at=START + 3600)  # live ones
            site.grant(key="holder", cpu="10")  # of the 14 CPUs a test host gives grants
            room = observe(site)["room"]
            refused = site.acquire(key="large", cpu="5")
            taken = site.acquire(key="small", cpu="3")
            details = dict(refused[1]["error"]["details"])  # the holders by what they hold: their ids differ by site
            details["holders"] = [{key: value for key, value in holder.items() if key != "grant_id"}
                                  for holder in details.get("holders", [])]
            results.append((room, refused[0], details, taken[0]))
        self.assertEqual(results[0], results[1])
        self.assertEqual((results[0][1], results[0][3]), (10, 0))


class WithdrawTest(unittest.TestCase):
    def test_a_withdrawal_removes_the_callers_pair_only_and_a_missing_one_is_ok(self):
        site = Site(self)
        announce(site)
        announce(site, owner="bob")
        self.assertEqual(call_status(site, withdraw=ANNOUNCEMENT["key_hash"])[0], 0)
        self.assertEqual(set(entries(observe(site))), {("bob", ANNOUNCEMENT["key_hash"])})
        self.assertEqual(call_status(site, withdraw=ANNOUNCEMENT["key_hash"])[0], 0)

    def test_a_withdrawal_that_cannot_remove_the_file_is_an_ok_answer(self):
        site = Site(self)
        announce(site)
        target = str(pair(site))
        real = os.unlink

        def unlink(path, *arguments, **keywords):
            if os.fspath(path) == target:
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), target)
            return real(path, *arguments, **keywords)
        with mock.patch("os.unlink", unlink):
            code, document = call_status(site, withdraw=ANNOUNCEMENT["key_hash"])
        self.assertEqual((code, document["room"], document["grants"]), (0, observe(site)["room"], []))
        self.assertTrue(pair(site).exists())

    def test_acquire_withdraws_the_pair_of_its_request_key_and_a_refused_acquire_leaves_it(self):
        site = Site(self)
        announce(site, key_hash=KEY)
        site.grant(key="request-1")
        self.assertFalse(pair(site, key_hash=KEY).exists())
        announce(site, key_hash=KEY)  # a pair with a live grant: the server shows it as it is
        self.assertIn(("alice", KEY), entries(observe(site)))
        self.assertTrue(site.grant(key="request-1")["replayed"])
        self.assertFalse(pair(site, key_hash=KEY).exists())
        large = hashlib.sha256(b"alice\0large").hexdigest()
        announce(site, key_hash=large)
        self.assertEqual(site.acquire(key="large", cpu="20")[0], 10)
        self.assertTrue(pair(site, key_hash=large).exists())

    def test_the_answer_of_acquire_is_the_same_whether_the_withdrawal_fails_or_not(self):
        answers = []
        for failing in (False, True):
            site = Site(self)
            announce(site, key_hash=KEY)
            target = str(pair(site, key_hash=KEY))
            real = os.unlink

            def unlink(path, *arguments, **keywords):
                if failing and os.fspath(path) == target:
                    raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), target)
                return real(path, *arguments, **keywords)
            with mock.patch("os.unlink", unlink):
                code, document = site.acquire(key="request-1")
            answers.append((code, {key: value for key, value in document.items()
                                   if key not in ("grant_id", "token", "workdir")}))
            self.assertEqual(os.path.exists(target), failing)
        self.assertEqual(answers[0], answers[1])


class SweepTest(unittest.TestCase):
    def test_gc_removes_expired_invalid_and_old_temporary_files_and_keeps_the_rest(self):
        site = Site(self)
        folder = directory(site)
        folder.mkdir(mode=0o700, parents=True)
        (folder / "expired.json").write_text(json.dumps(record("a", h("a"), START - 1)))
        (folder / "invalid.json").write_text("{")
        (folder / "live.json").write_text(json.dumps(record("b", h("b"), START + 60)))
        (folder / "due.json").write_text(json.dumps(record("c", h("c"), START)))  # expires at the pass's start
        (folder / "0-dir.json").mkdir()  # cannot be read or removed: the pass goes on past it
        for number in range(20):
            (folder / ("expired-%02d.json" % number)).write_text(json.dumps(record("d", h("d-%d" % number),
                                                                                   START - 1)))
        for name, age in (("old.json.tmp-aaaa", 301), ("young.json.tmp-bbbb", 10)):
            (folder / name).write_text("{")
            os.utime(folder / name, (START - age, START - age))
        site.ok(site.call("gc"))
        self.assertEqual(sorted(os.listdir(folder)), ["0-dir.json", "live.json", "lock", "young.json.tmp-bbbb"])

    def test_a_link_in_place_of_the_directory_is_neither_read_nor_swept(self):
        site = Site(self)
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (target / "live.json").write_text(json.dumps(record("b", h("b"), START + 60)))
        (target / "expired.json").write_text(json.dumps(record("a", h("a"), START - 1)))
        directory(site).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory(site).symlink_to(target, target_is_directory=True)
        self.assertEqual(observe(site)["waiting"], [])
        site.ok(site.call("gc"))
        self.assertEqual(sorted(os.listdir(target)), ["expired.json", "live.json"])

    def test_a_pair_replaced_while_the_pass_waits_for_the_lock_stays(self):
        for pads in (0, 1023):
            with self.subTest(at_the_limit=bool(pads)):
                site = Site(self)
                lay(site, pads)
                path = pair(site)
                path.write_text(json.dumps(record("alice", ANNOUNCEMENT["key_hash"], START - 1)))
                site.control_time()
                with held_lock(site) as fd:
                    held = [True]

                    def replace(now):
                        if held[0]:  # the client writes a fresh copy, then the lock is let go
                            path.write_text(json.dumps(record("alice", ANNOUNCEMENT["key_hash"], START + 600)))
                            fcntl.flock(fd, fcntl.LOCK_UN)
                            held[0] = False
                    site.on_sleep = replace
                    site.ok(site.call("gc"))
                self.assertFalse(held[0])
                self.assertEqual(json.loads(path.read_text())["expires_at"], store.iso(START + 600))
                self.assertEqual(pair_files(site), [path.name])

    def test_a_lock_held_past_its_wait_leaves_the_files_to_the_next_pass(self):
        site = Site(self)
        lay(site, 1)
        site.control_time()
        with held_lock(site):
            self.assertEqual(site.call("gc")[0], 0)
        self.assertEqual(pair_files(site), ["pad-0000.json"])
        site.ok(site.call("gc"))
        self.assertEqual(pair_files(site), [])


class LimitPassTest(unittest.TestCase):
    def test_a_root_at_the_limit_starts_one_pass_even_with_an_overdue_grant(self):
        for overdue in (False, True):
            with self.subTest(overdue_grant=overdue):
                site = Site(self)
                if overdue:
                    site.grant(owner="bob", key="b1")
                    site.clock.advance(901)
                lay(site, 1024)
                site.spawned = []
                observe(site)
                self.assertEqual(site.spawned, [site.root])

    def test_after_the_pass_an_idle_root_takes_a_new_pair_again(self):
        site = Site(self)
        lay(site, 1024)
        self.assertTrue(observe(site)["waiting_incomplete"])  # the pass it starts runs in place
        code, document = announce(site, key_hash=h("new"))
        self.assertEqual((code, document["waiting_incomplete"]), (0, False))
        self.assertIn(("alice", h("new")), entries(document))


class OldClientTest(unittest.TestCase):
    def test_the_feature_is_named_and_a_status_without_wait_arguments_writes_nothing(self):
        site = Site(self)
        for features in (observe(site)["features"], site.ok(site.call("hello"))["features"],
                         site.grant()["features"]):
            self.assertIn("wait_announce", features)
        self.assertFalse(directory(site).exists())
        announce(site, owner="bob")
        before = contents(site)
        document = site.ok(site.call("status", "--owner", "alice"))
        self.assertEqual(contents(site), before)
        self.assertIn(("bob", ANNOUNCEMENT["key_hash"]), entries(document))

    def test_an_unreadable_or_invalid_file_is_left_out_not_state_corrupt(self):
        site = Site(self)
        announce(site, owner="bob")
        folder = directory(site)
        (folder / "broken.json").write_text("{")
        (folder / "0-folder.json").mkdir()  # before every hex name: what follows it is still read
        (folder / "partial.json").write_text(json.dumps({"v": 1, "owner": "x"}))
        (folder / "bytes.json").write_bytes(b"\xff\xfe")  # not UTF-8
        os.mkfifo(folder / "fifo.json")  # opened without blocking: no writer ever comes
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())) / "outside.json"  # a valid live record
        outside.write_text(json.dumps(record("mallory", h("mallory"), START + 600)))
        (folder / "link.json").symlink_to(outside)  # not a regular file of `state/waits/`
        for number, (field, value) in enumerate((("cpu", 0), ("memory_mib", 5), ("memory_mib", True),
                                                 ("disk_mib", 0), ("started_at", None))):
            owner = "eve-%d" % number  # live, with one field out of its bounds
            (folder / ("%s.json" % owner)).write_text(json.dumps(dict(record(owner, h(owner), START + 600),
                                                                      **{field: value})))
        code, document, _ = site.call_in_thread("status", "--owner", "observer").result(30)
        self.assertEqual(code, 0, document)
        self.assertEqual(set(entries(document)), {("bob", ANNOUNCEMENT["key_hash"])})


class ContinuityTest(unittest.TestCase):
    """The writes a waiting client makes (`--wait-ttl 300`, its seconds from one start), seen by another owner."""

    def setUp(self):
        self.site = Site(self)

    def write(self, moment, seconds):
        self.site.clock.now = START + moment
        self.assertEqual(announce(self.site, key_hash=KEY, seconds=str(seconds))[0], 0)

    def seen(self, moment):
        self.site.clock.now = START + moment
        return entries(observe(self.site)).get(("alice", KEY))

    def test_wait_timeline_matches_the_client_suite_copy(self):
        other = Path(__file__).resolve().parents[2] / "client" / "tests" / "fixtures" / WAIT_TIMELINE.name
        if not other.parent.is_dir():
            self.skipTest("the client fixture directory is outside this snapshot")
        self.assertEqual(WAIT_TIMELINE.read_bytes(), other.read_bytes())

    def test_held_between_writes_within_the_ttl_gone_in_a_longer_gap_back_with_its_start(self):
        timeline = json.loads(WAIT_TIMELINE.read_text(encoding="utf-8"))
        writes = dict(timeline["writes"])
        owner = timeline["owner"]
        key = h(owner + "\0" + timeline["request_key"])
        for moment, waited in timeline["observations"]:
            with self.subTest(moment=moment):
                self.site.clock.now = START + moment
                if moment in writes:
                    code, _ = announce(self.site, owner, key_hash=key, seconds=str(writes.pop(moment)),
                                       ttl=str(timeline["ttl"]))
                    self.assertEqual(code, 0)
                items = entries(observe(self.site))
                if waited is None:
                    self.assertEqual(items, {})
                else:
                    self.assertEqual(set(items), {(owner, key)})
                    entry = items[(owner, key)]
                    self.assertEqual((entry["started_at"], entry["waited_seconds"]), (store.iso(START), waited))
        self.assertEqual(writes, {})

    def test_a_late_write_after_the_withdrawal_and_the_grant_lives_until_its_own_expiry(self):
        self.write(0, 20)
        self.assertEqual(call_status(self.site, withdraw=KEY)[0], 0)
        grant = self.site.grant(key="request-1")
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.assertIsNone(self.seen(5))
        self.write(10, 30)  # a slow probe's announcement, written after all that
        self.assertIsNotNone(self.seen(309))
        self.assertIsNone(self.seen(310))


class OneMomentTest(unittest.TestCase):
    def test_waiting_and_waited_seconds_are_counted_on_the_moment_of_the_answer(self):
        """An announcement written at START, 50 s into its wait, held 300 s: it expires at START + 300, so an answer
        at START + 299 still has it. The clock moves on at every reading; status starts at several moments, so that
        one answer reads START + 299 for `now`."""
        last = START + 299
        seen = set()
        for lead in range(16):
            with self.subTest(lead=lead):
                site = Site(self)
                self.assertEqual(announce(site, key_hash=KEY, seconds="50")[0], 0)
                site.clock = TickingClock(last - lead)
                document = observe(site)
                now = store.epoch(document["now"])
                seen.add(now)
                entry = entries(document).get(("alice", KEY))
                if now <= last:
                    self.assertEqual(entry["waited_seconds"], now - (START - 50))
                else:
                    self.assertIsNone(entry)
        self.assertIn(last, seen)


class LastPlaceTest(unittest.TestCase):
    def test_two_writers_of_new_pairs_for_the_last_place_one_is_taken(self):
        """Both writers are held on their first blocked try until the lock is let go, the later retry of either until
        the other's call is over: no retry is spent while the test waits, whatever the load of the host. Real time
        only bounds a hang."""
        site = Site(self)
        site.spawned = []
        lay(site, 1023)
        waiting = set()
        both, released, first_over = threading.Event(), threading.Event(), threading.Event()
        lock = threading.Lock()

        def sleep(seconds):  # Context.sleep of the writers: the monotonic clock of the Site does not move
            with lock:
                first = threading.get_ident() not in waiting
                waiting.add(threading.get_ident())
                if len(waiting) == 2:
                    both.set()
            (released if first else first_over).wait(30)
        with_context(site, lambda ctx: setattr(ctx, "sleep", sleep))
        with held_lock(site) as fd:
            calls = [site.call_in_thread("status", "--owner", owner, *wait_arguments(dict(ANNOUNCEMENT,
                                                                                            key_hash=h(owner))))
                     for owner in ("alice", "bob")]
            self.assertTrue(both.wait(30), "both writers wait for the lock")
            fcntl.flock(fd, fcntl.LOCK_UN)
            released.set()
            give_up = time.monotonic() + 30
            while all(call.is_alive() for call in calls) and time.monotonic() < give_up:
                calls[0].join(0.01)
            first_over.set()
            answers = {owner: call.result(30) for owner, call in zip(("alice", "bob"), calls)}
        taken = [owner for owner in ("alice", "bob") if pair(site, owner, h(owner)).exists()]
        self.assertEqual(len(taken), 1)
        self.assertEqual(len(pair_files(site)), 1024)
        other = "bob" if taken == ["alice"] else "alice"
        self.assertEqual({code for code, _, _ in answers.values()}, {0})
        self.assertTrue(answers[other][1]["waiting_incomplete"])
        self.assertIn((taken[0], h(taken[0])), entries(observe(site)))


if __name__ == "__main__":
    unittest.main()
