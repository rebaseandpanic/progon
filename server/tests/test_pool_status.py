"""`status` with `pool_status` (protocol §3): the host's load from the sample `room` is counted on, the live grants of
every owner of the root, one moment for the answer, and the gc pass a grant past its deadline starts."""

import errno
import fcntl
import hashlib
import json
import os
import unittest
from types import SimpleNamespace

from progon_server import imagestore, store
from tests.support import IMAGE, START, Site, host_sample

URL = "https://git.example.org/team/demo.git"
POOL_KEYS = {"grant_id", "owner", "project", "repository", "kind", "state", "overdue", "request_key_hash", "cpu",
             "memory_mib", "disk_mib", "created_at", "started_at", "finished_at", "activation_deadline",
             "lease_deadline", "timeout_seconds"}
OLD_FEATURES = ["export_paths", "token_stdin", "report", "stats", "repository"]


def key_hash(owner, request_key):
    """`request_key_hash` as protocol §3 defines it: sha256 of owner, NUL, request key."""
    return hashlib.sha256((owner + "\0" + request_key).encode()).hexdigest()


def edit(site, grant, drop=(), **fields):
    """Rewrite the grant's record: `fields` set, the keys in `drop` removed (a record as an older server wrote it)."""
    record = store.read_grant(site.root, grant["grant_id"])
    record.update(fields)
    for name in drop:
        record.pop(name, None)
    store.write_grant(site.root, record)


def status(site, owner="alice"):
    return site.ok(site.call("status", "--owner", owner))


def pool(document):
    return {entry["grant_id"]: entry for entry in document["grants"]}


def with_context(site, change):
    """Every later context of `site` passes through `change(ctx)`."""
    make = site.context

    def context(root, config):
        ctx = make(root, config)
        change(ctx)
        return ctx
    site.context = context


class TickingClock:
    """A clock that moves on by one second at every reading."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        moment = self.now
        self.now += 1
        return moment


class PoolGrantsTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_every_owners_live_grants_and_nothing_else_with_own_room_and_capacity_as_before(self):
        site = self.site
        mine = site.grant(owner="alice", key="a1")
        theirs = site.grant(owner="bob", key="b1")
        released = site.grant(owner="bob", key="b2")
        site.ok(site.call("release", *site.cred(released)))
        closing = site.grant(owner="alice", key="a3")
        edit(site, closing, state="released", cleanup_pending=True, released_at=store.iso(START))  # cleanup unfinished
        document = status(site)
        self.assertEqual(set(pool(document)), {mine["grant_id"], theirs["grant_id"]})
        self.assertEqual(document["active_grants"], 2)
        self.assertEqual(document["own"], [{
            "grant_id": mine["grant_id"], "project": "demo", "repository": None, "task": "unit", "state": "offered",
            "request_key_hash": key_hash("alice", "a1"), "cpu": 2.0, "memory_mib": 2048, "disk_mib": 1024,
            "created_at": store.iso(START), "activation_deadline": store.iso(START + 900), "lease_deadline": None}])
        self.assertEqual(document["room"], {"cpu": 10.0, "memory_mib": 51808, "disk_mib": 392832})
        self.assertEqual(document["capacity"], {"cpu": 14.0, "memory_mib": 61440, "disk_mib": 494880})
        self.assertIsNone(document["draining"])

    def test_an_entry_has_the_contracts_keys_and_none_of_the_task_token_spec_or_workdir(self):
        site = self.site
        run_id = "20261215-run-7f3a9c"
        theirs = site.grant(owner="bob", key="b1", task="progon unit %s" % run_id)
        self.assertEqual(site.start(theirs)[0], 0)
        mine = site.grant(owner="alice", key="a1", repository=URL)
        document = status(site)
        entries = pool(document)
        for entry in entries.values():
            self.assertEqual(set(entry), POOL_KEYS)
        shown = json.dumps({"now": document["now"], "host": document["host"], "grants": document["grants"]})
        for secret in (run_id, theirs["token"], hashlib.sha256(theirs["token"].encode()).hexdigest(),
                       theirs["workdir"], IMAGE):
            self.assertNotIn(secret, shown)
        self.assertEqual((entries[theirs["grant_id"]]["kind"], entries[mine["grant_id"]]["kind"]), ("unit", None))
        self.assertEqual((entries[theirs["grant_id"]]["repository"], entries[mine["grant_id"]]["repository"]),
                         (None, URL))
        self.assertEqual((entries[theirs["grant_id"]]["owner"], entries[theirs["grant_id"]]["project"]),
                         ("bob", "demo"))
        own = document["own"][0]
        self.assertEqual((own["task"], entries[mine["grant_id"]]["request_key_hash"]),
                         ("unit", own["request_key_hash"]))

    def test_state_overdue_strictly_past_the_deadline_and_the_runs_timeout(self):
        site = self.site
        site.spawned = []  # the pass a grant past its deadline starts is only recorded
        offered = site.grant(key="offered")
        edit(site, offered, drop=("spec",))  # a record of an older server
        running = site.grant(key="running")
        exited = site.grant(key="exited")
        odd = site.grant(key="odd")
        for grant in (running, exited, odd):
            self.assertEqual(site.start(grant, timeout_seconds=100)[0], 0)  # lease: START + 100 + 600
        edit(site, exited, state="exited", finished_at=store.iso(START + 50))
        record = store.read_grant(site.root, odd["grant_id"])
        edit(site, odd, spec=dict(record["spec"], timeout_seconds=100.5))
        entries = pool(status(site))
        self.assertEqual(
            [(entries[g["grant_id"]]["state"], entries[g["grant_id"]]["started_at"],
              entries[g["grant_id"]]["finished_at"], entries[g["grant_id"]]["timeout_seconds"],
              entries[g["grant_id"]]["lease_deadline"])
             for g in (offered, running, exited, odd)],
            [("offered", None, None, None, None), ("running", store.iso(START), None, 100, store.iso(START + 700)),
             ("exited", store.iso(START), store.iso(START + 50), 100, store.iso(START + 700)),
             ("running", store.iso(START), None, None, store.iso(START + 700))])
        for moment, expected in ((700, [None, None, None, None]), (701, [None, "lease", "lease", "lease"]),
                                 (900, [None, "lease", "lease", "lease"]),
                                 (901, ["activation", "lease", "lease", "lease"])):
            with self.subTest(seconds=moment):
                site.clock.now = START + moment
                entries = pool(status(site))
                self.assertEqual([entries[g["grant_id"]]["overdue"] for g in (offered, running, exited, odd)],
                                 expected)


class OverdueGcTest(unittest.TestCase):
    def overdue_site(self, bind=False):
        site = Site(self)
        theirs = site.grant(owner="bob", key="b1")
        if bind:  # an image store bound to the daemon, without a snapshot: stale
            (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
            (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                      "path": str(site.image_store)}))
        site.clock.advance(901)
        site.spawned = []
        return site, theirs

    def test_another_owners_grant_past_its_deadline_starts_one_pass_not_waited_for(self):
        for bind in (False, True):
            with self.subTest(stale_snapshot_too=bind):
                site, theirs = self.overdue_site(bind)
                document = status(site)
                self.assertEqual(site.spawned, [site.root])
                self.assertEqual(pool(document)[theirs["grant_id"]]["overdue"], "activation")
                self.assertEqual(site.stored(theirs)["state"], "offered")

    def test_no_pass_without_a_grant_past_its_deadline(self):
        site = Site(self)
        site.grant(owner="bob", key="b1")
        site.spawned = []
        status(site)
        self.assertEqual(site.spawned, [])

    def test_an_idle_root_is_swept_by_the_pass_status_starts(self):
        site = Site(self)
        theirs = site.grant(owner="bob", key="b1")
        site.clock.advance(901)  # the pass runs in place (Site.spawned None)
        self.assertEqual(pool(status(site))[theirs["grant_id"]]["overdue"], "activation")
        document = status(site)
        self.assertEqual((document["grants"], document["active_grants"]), ([], 0))
        self.assertEqual(site.stored(theirs)["state"], "expired")

    def test_a_stale_snapshot_and_a_deadline_crossed_during_sampling_share_the_pass(self):
        site, grant = self.overdue_site(bind=True)
        site.clock.now = START + 900
        site.spawned = None  # run the requested pass in place, at the clock time of the request

        def sample(ctx, grants):
            site.clock.advance(1)
            return site.sample

        with_context(site, lambda ctx: setattr(ctx, "sampler", sample))
        document = status(site)
        self.assertEqual(pool(document)[grant["grant_id"]]["overdue"], "activation")
        self.assertEqual(site.stored(grant)["state"], "expired")

    def test_a_skipped_pass_leaves_the_grant_overdue_not_running(self):
        site = Site(self)
        theirs = site.grant(owner="bob", key="b1")
        fd = store.open_gc_lock(site.root)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)  # another pass holds the gc lock: the one status starts does nothing
        site.clock.advance(901)
        for _ in range(2):
            document = status(site)
            entry = pool(document)[theirs["grant_id"]]
            self.assertEqual((entry["state"], entry["overdue"], document["active_grants"]),
                             ("offered", "activation", 1))
        self.assertEqual(site.stored(theirs)["state"], "offered")


class HostLoadTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.site.sample = host_sample(cpu_total=12.0, memory_total_mib=32768.5, memory_available_mib=20000.25,
                                       disk_total_mib=500000.5, disk_free_mib=100000.25, disk_bfree_mib=130000.75)

    def test_the_host_comes_from_the_sample_of_room_and_the_load_average_of_this_call(self):
        site = self.site
        loads = iter([(2.75, 2.0, 1.0), (3.25, 2.0, 1.0)])
        site.loadavg = lambda: next(loads)
        # a second measure of the filesystem would read other numbers
        other = SimpleNamespace(f_bavail=7 * 1024 ** 3, f_bfree=8 * 1024 ** 3, f_frsize=1, f_bsize=1,
                                f_blocks=9 * 1024 ** 3, f_favail=5, f_ffree=5, f_files=5)
        with_context(site, lambda ctx: setattr(ctx, "statvfs", lambda path=None: other))
        document = status(site)
        self.assertEqual(document["host"], {
            "load1": 2.75, "cores": 12, "memory_total_mib": 32768.5, "memory_available_mib": 20000.25,
            "disk_total_mib": 500000.5, "disk_free_mib": 130000.75, "disk_available_mib": 100000.25})
        self.assertEqual(document["room"], {"cpu": 10.0, "memory_mib": 15904, "disk_mib": 94880})
        self.assertEqual(document["capacity"]["disk_mib"], 494880)
        self.assertEqual(status(site)["host"]["load1"], 3.25)

    def test_an_unreadable_load_average_is_a_null_host_in_a_whole_answer(self):
        site = self.site

        def unreadable():
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        site.loadavg = unreadable
        mine = site.grant(key="a1")
        document = status(site)
        self.assertIsNone(document["host"])
        self.assertEqual((list(pool(document)), document["room"]["cpu"], document["now"]),
                         ([mine["grant_id"]], 8.0, store.iso(START)))

    def test_a_failing_sampler_fails_status_as_before(self):
        site = self.site

        def sampler(ctx, grants):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        with_context(site, lambda ctx: setattr(ctx, "sampler", sampler))
        code, document, _ = site.call("status", "--owner", "alice")
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                         (12, "internal_error", {"type": "OSError"}))


class OldClientTest(unittest.TestCase):
    def test_a_status_without_new_arguments_keeps_every_field_and_the_feature_is_named_everywhere(self):
        site = Site(self)
        mine = site.grant(owner="alice", key="a1")
        document = status(site)
        self.assertEqual((document["room"], document["capacity"], document["active_grants"], document["draining"],
                          document["network_ipv6"]),
                         ({"cpu": 12.0, "memory_mib": 53856, "disk_mib": 393856},
                          {"cpu": 14.0, "memory_mib": 61440, "disk_mib": 494880}, 1, None, "off"))
        self.assertEqual(document["own"], [{
            "grant_id": mine["grant_id"], "project": "demo", "repository": None, "task": "unit", "state": "offered",
            "request_key_hash": key_hash("alice", "a1"), "cpu": 2.0, "memory_mib": 2048, "disk_mib": 1024,
            "created_at": store.iso(START), "activation_deadline": store.iso(START + 900), "lease_deadline": None}])
        self.assertEqual(set(document["image_build"]), {"state", "reason", "hint", "evictable_mib", "measured_at"})
        for features in (document["features"], site.ok(site.call("hello"))["features"],
                         site.grant(owner="alice", key="a2")["features"]):
            self.assertEqual(features[:len(OLD_FEATURES)], OLD_FEATURES)
            self.assertIn("pool_status", features)


class OneMomentTest(unittest.TestCase):
    def test_deadlines_in_the_fractional_second_of_the_published_now_are_not_overdue(self):
        site = Site(self)
        offered = site.grant(key="offered")
        running = site.grant(key="running")
        boundary = START + 900
        deadline = store.iso(boundary)
        edit(site, running, state="running", started_at=store.iso(START), lease_deadline=deadline)
        site.spawned = []
        for offset, expected in ((0.5, (None, None)), (1, ("activation", "lease"))):
            with self.subTest(offset=offset):
                site.clock.now = boundary + offset
                document = status(site)
                rows = pool(document)
                self.assertEqual(document["now"], deadline if offset < 1 else store.iso(boundary + 1))
                self.assertEqual((rows[offered["grant_id"]]["overdue"], rows[running["grant_id"]]["overdue"]),
                                 expected)

    def test_now_the_deadlines_and_the_room_are_counted_on_one_reading_of_the_clock(self):
        """An offered grant whose activation ends at B, a running 4-CPU grant whose startup window ends after B: at
        B the first is not overdue and the second owes all its CPU; from B + 1 the first is overdue and the second
        owes its floor (cpu_floor 0.5). The clock moves on at every reading; status starts at several moments, so
        that one answer reads B for `now`."""
        boundary = START + 900
        # (overdue of the offered grant, room CPU: 16 - 2 reserved - 2 offered - 4 or 2 running)
        expected = {"at or before B": (None, 8.0), "after B": ("activation", 10.0)}
        seen = set()
        for lead in range(16):
            with self.subTest(lead=lead):
                site = Site(self)
                site.sample = host_sample(cpu_total=16.0)
                offered = site.grant(key="offered", cpu="2")
                running = site.grant(key="running", cpu="4")
                edit(site, running, state="running", started_at=store.iso(boundary - 59),
                     lease_deadline=store.iso(boundary + 3600))
                site.spawned = []
                site.clock = TickingClock(boundary - lead)
                document = status(site)
                now = store.epoch(document["now"])
                seen.add(now)
                self.assertEqual((pool(document)[offered["grant_id"]]["overdue"], document["room"]["cpu"]),
                                 expected["after B" if now > boundary else "at or before B"])
        self.assertIn(boundary, seen)


if __name__ == "__main__":
    unittest.main()
