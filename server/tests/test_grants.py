"""Grant lifecycle through the command line: acquire, idempotency, admission, deadlines, status, gc."""

import contextlib
import json
import unittest

from progon_server import store
from tests.support import START, Site, host_sample, make_tar


class AcquireTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_acquire_creates_an_offered_grant_with_its_workdir(self):
        code, document = self.site.acquire()
        self.assertEqual(code, 0)
        gid = document["grant_id"]
        self.assertRegex(gid, r"^[0-9a-f]{32}$")
        self.assertEqual(document["workdir"], str(self.site.root / "runs" / gid))
        self.assertEqual(document["activation_deadline"], store.iso(START + 900))
        marker = json.loads((self.site.root / "runs" / gid / ".owner").read_text())
        self.assertEqual(marker, {"grant_id": gid, "owner": "alice"})
        stored = self.site.stored(document)
        self.assertEqual(stored["state"], "offered")
        self.assertNotIn(document["token"], json.dumps(stored))

    def test_same_request_key_returns_the_same_grant_with_a_new_token(self):
        first = self.site.grant()
        code, second = self.site.acquire()
        self.assertEqual(code, 0)
        self.assertEqual(second["grant_id"], first["grant_id"])
        self.assertTrue(second["replayed"])
        old_code, old_document, _ = self.site.call("diagnostics", *self.site.cred(first))
        self.assertEqual((old_code, old_document["error"]["code"]), (3, "invalid_credential"))
        new_code, _, _ = self.site.call("diagnostics", *self.site.cred(second))
        self.assertEqual(new_code, 0)

    def test_same_request_key_with_another_budget_is_a_conflict(self):
        self.site.grant()
        code, document = self.site.acquire(cpu="3")
        self.assertEqual((code, document["error"]["code"]), (4, "idempotency_conflict"))

    def test_request_over_host_capacity_is_refused_with_details(self):
        self.site.sample = host_sample(cpu_total=8)
        code, document = self.site.acquire(cpu="20")
        self.assertEqual(code, 10)
        error = document["error"]
        self.assertEqual(error["code"], "insufficient_capacity")
        self.assertEqual(error["details"]["kind"], "exceeds_static_cap")
        self.assertEqual(error["details"]["requested"]["cpu"], 20.0)

    def test_unstarted_grants_hold_their_budget_against_the_next_acquire(self):
        self.site.sample = host_sample(cpu_total=8)
        first = self.site.grant(key="one", cpu="4", task="first-task")
        code, document = self.site.acquire(key="two", cpu="4")
        self.assertEqual(code, 10)
        details = document["error"]["details"]
        self.assertEqual(details["kind"], "transient_shortage")
        self.assertEqual(details["room"]["cpu"], 2.0)
        self.assertEqual(details["holders"], [{"grant_id": first["grant_id"], "task": "first-task", "cpu": 4.0,
                                               "memory_mib": 2048}])

    def test_tokens_can_be_passed_as_a_separate_command_line_value(self):
        # `--token T` breaks for a T that starts with "-": argparse reads it as an option.
        self.site.sample = host_sample(cpu_total=1000, memory_available_mib=10 ** 7)
        for number in range(100):
            grant = self.site.grant(key="key-%d" % number, cpu="1", memory="64", disk="1")
            self.assertFalse(grant["token"].startswith("-"))
        code, _, _ = self.site.call("diagnostics", *self.site.cred(grant))
        self.assertEqual(code, 0)

    def test_invalid_budget_is_a_usage_error(self):
        code, document = self.site.acquire(cpu="0")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))


class DeadlineTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_grant_expires_after_the_activation_window(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        code, document, _ = self.site.call("upload", *self.site.cred(grant), stdin=make_tar([]))
        self.assertEqual((code, document["error"]["code"]), (4, "grant_expired"))
        self.assertEqual(self.site.stored(grant)["state"], "expired")
        self.assertFalse((self.site.root / "runs" / grant["grant_id"]).exists())

    def test_credentialed_calls_before_start_refresh_the_activation_window(self):
        grant = self.site.grant()
        archive = make_tar([("a.txt", "file", b"a")])
        self.site.clock.advance(800)
        self.assertEqual(self.site.call("upload", *self.site.cred(grant), stdin=archive)[0], 0)
        self.site.clock.advance(800)
        self.assertEqual(self.site.call("upload", *self.site.cred(grant), stdin=archive)[0], 0)
        self.assertEqual(self.site.stored(grant)["activation_deadline"], store.iso(START + 1600 + 900))

    def test_image_preparation_refreshes_the_activation_window(self):
        grant = self.site.grant()
        self.site.clock.advance(850)
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "busybox:1.36")
        self.assertEqual(code, 0)
        self.assertTrue(document["pulled"])
        self.assertEqual(self.site.stored(grant)["activation_deadline"], store.iso(START + 850 + 900))

    def test_started_grant_expires_when_its_lease_passes(self):
        grant = self.site.grant()
        code, started, _ = self.site.start(grant, timeout_seconds=100)
        self.assertEqual(code, 0)
        self.assertEqual(started["lease_deadline"], store.iso(START + 100 + 600))
        self.site.clock.advance(701)
        code, document, _ = self.site.call("wait", *self.site.cred(grant), "--seconds", "0")
        self.assertEqual((code, document["error"]["code"]), (4, "grant_expired"))
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.stored(grant)["state"], "expired")
        self.assertIn(grant["grant_id"], self.site.broker.cleaned)

    def test_gc_expires_grants_without_a_client_call(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        code, document, _ = self.site.call("gc")
        self.assertEqual(code, 0)
        self.assertIn({"grant_id": grant["grant_id"], "action": "expired", "reason": "activation"},
                      document["removed"])

    def test_acquire_leaves_other_grants_cleanups_to_a_detached_gc_pass(self):
        expired = self.site.grant()
        self.site.clock.advance(901)
        self.site.spawned = []
        code, document = self.site.acquire(key="request-2")
        self.assertEqual(code, 0)
        self.assertEqual(self.site.spawned, [self.site.root])  # the pass is started, not waited for
        self.assertEqual(self.site.stored(expired)["state"], "offered")  # acquire itself cleaned nothing
        self.assertNotIn(expired["grant_id"], self.site.broker.cleaned)
        code, swept, _ = self.site.call("gc", "--detached")
        self.assertEqual(code, 0)
        self.assertIn({"grant_id": expired["grant_id"], "action": "expired", "reason": "activation"},
                      swept["removed"])
        self.assertEqual(self.site.stored(expired)["state"], "expired")

    def test_a_detached_gc_pass_is_skipped_while_another_one_runs(self):
        expired = self.site.grant()
        self.site.clock.advance(901)
        with store.gc_lock(self.site.root) as held:
            self.assertTrue(held)
            code, document, _ = self.site.call("gc", "--detached")
        self.assertEqual((code, document["skipped"], document["removed"]), (0, "gc_running", []))
        self.assertEqual(self.site.stored(expired)["state"], "offered")
        code, document, _ = self.site.call("gc")  # the operator's gc does not wait for it
        self.assertEqual(self.site.stored(expired)["state"], "expired")

    def test_spawn_gc_starts_the_server_detached_once_at_a_time(self):
        import os
        import sys
        from unittest import mock
        from progon_server import release
        from progon_server.context import Context
        ctx = Context(root=self.site.root, config=None)
        store.ensure_layout(self.site.root)
        with mock.patch.object(os, "posix_spawn", return_value=4242) as spawn:
            self.assertEqual(release.spawn_gc(ctx), 4242)
            with store.gc_lock(self.site.root):
                self.assertIsNone(release.spawn_gc(ctx))  # a detached pass runs: nothing more is started
        self.assertEqual(spawn.call_count, 1)
        command = spawn.call_args.args[1]
        self.assertEqual(command, [sys.executable, str(self.site.root / "bin" / "progon-server.pyz"), "gc",
                                   "--protocol", "1", "--root", str(self.site.root), "--detached", "--lock-fd", "3"])
        self.assertTrue(spawn.call_args.kwargs["setsid"])
        actions = spawn.call_args.kwargs["file_actions"]
        # stdin, stdout and stderr on /dev/null: the client reads acquire's answer to its end without waiting for gc
        self.assertEqual(actions[:3], [(os.POSIX_SPAWN_OPEN, n, os.devnull, os.O_RDWR, 0) for n in (0, 1, 2)])
        self.assertEqual((actions[3][0], actions[3][2]), (os.POSIX_SPAWN_DUP2, 3))  # the held lock, handed over
        with mock.patch.object(os, "posix_spawn", side_effect=OSError("no exec")):
            self.assertIsNone(release.spawn_gc(ctx))  # left to the next acquire or gc
        with store.gc_lock(self.site.root) as free:
            self.assertTrue(free)  # a failed start keeps no lock

    def test_two_acquires_at_once_start_one_pass(self):
        # the lock is taken before the start and handed to the pass: a second acquire meanwhile starts nothing
        import os
        import threading
        from unittest import mock
        from progon_server import release
        from progon_server.context import Context
        ctx = Context(root=self.site.root, config=None)
        store.ensure_layout(self.site.root)
        starting = threading.Event()
        go_on = threading.Event()

        def slow_spawn(*args, **kwargs):
            starting.set()
            go_on.wait(10)
            return 4242
        with mock.patch.object(os, "posix_spawn", side_effect=slow_spawn) as spawn:
            first = threading.Thread(target=release.spawn_gc, args=(ctx,))
            first.start()
            self.assertTrue(starting.wait(10))
            self.assertIsNone(release.spawn_gc(ctx))
            go_on.set()
            first.join(10)
        self.assertEqual(spawn.call_count, 1)

    def test_the_pass_runs_on_the_lock_it_was_handed(self):
        import os
        expired = self.site.grant()
        self.site.clock.advance(901)
        fd = store.open_gc_lock(self.site.root)
        self.assertTrue(store.try_flock(fd))  # held by the starting acquire's open file
        code, document, _ = self.site.call("gc", "--detached", "--lock-fd", str(fd))
        self.assertEqual(code, 0)
        self.assertNotIn("skipped", document)
        self.assertEqual(self.site.stored(expired)["state"], "expired")
        with self.assertRaises(OSError):
            os.fstat(fd)  # the pass closed it at its end
        with store.gc_lock(self.site.root) as free:
            self.assertTrue(free)

    def test_a_handed_lock_must_be_the_root_s(self):
        import os
        import tempfile
        with tempfile.TemporaryFile() as other:
            fd = os.dup(other.fileno())
            code, document, _ = self.site.call("gc", "--detached", "--lock-fd", str(fd))
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_a_lock_file_that_cannot_be_opened_skips_the_pass_and_admission_answers(self):
        import os
        from unittest import mock
        from progon_server import release
        store.ensure_layout(self.site.root)
        lock = store.state_dir(self.site.root) / "gc.lock"
        os.symlink(self.site.root / "elsewhere", lock)  # O_NOFOLLOW refuses it, as a full disk refuses a new file
        self.site.spawn_gc = release.spawn_gc
        with mock.patch.object(os, "posix_spawn") as spawn:
            code, document = self.site.acquire(cpu="999")
            self.assertEqual((code, document["error"]["code"]), (10, "insufficient_capacity"))
            code, document = self.site.acquire()
            self.assertEqual(code, 0)
        spawn.assert_not_called()

    def test_any_error_of_handing_the_lock_over_skips_the_pass_and_admission_answers(self):
        # EMFILE when the lock's descriptor is copied for the pass (taken when it is open on the fd it goes to), or
        # a flock the kernel refuses: no pass, the lock free again, acquire answered as usual
        import errno
        import os
        from unittest import mock
        from progon_server import release
        store.ensure_layout(self.site.root)
        self.site.spawn_gc = release.spawn_gc
        real_open = store.open_gc_lock

        def opened_on_the_handed_fd(root):
            fd = real_open(root)
            release.GC_LOCK_FD = fd  # the copy is made only when the lock is open on that very fd
            return fd
        emfile = OSError(errno.EMFILE, "Too many open files")
        cases = {"dup": (mock.patch.object(release, "GC_LOCK_FD", 3),
                         mock.patch.object(store, "open_gc_lock", side_effect=opened_on_the_handed_fd),
                         mock.patch.object(os, "dup", side_effect=emfile)),
                 "flock": (mock.patch.object(store, "try_flock", side_effect=OSError(errno.ENOLCK, "No locks")),)}
        for key, (name, patches) in enumerate(cases.items()):
            with self.subTest(failing=name):
                with contextlib.ExitStack() as stack:
                    for patch in patches:
                        stack.enter_context(patch)
                    spawn = stack.enter_context(mock.patch.object(os, "posix_spawn"))
                    code, document = self.site.acquire(key="request-emfile-%d" % key)
                self.assertEqual((code, document.get("error")), (0, None))
                spawn.assert_not_called()
                with store.gc_lock(self.site.root) as free:
                    self.assertTrue(free)

    def test_gc_deletes_grant_files_after_the_retention_period(self):
        grant = self.site.grant()
        self.assertEqual(self.site.call("release", *self.site.cred(grant))[0], 0)
        self.site.clock.advance(6 * 86400)
        self.site.call("gc")
        self.assertIsNotNone(self.site.stored(grant))
        self.site.clock.advance(2 * 86400)
        code, document, _ = self.site.call("gc")
        self.assertIn({"grant_id": grant["grant_id"], "action": "deleted"}, document["removed"])
        code, document, _ = self.site.call("diagnostics", *self.site.cred(grant))
        self.assertEqual((code, document["error"]["code"]), (3, "unknown_grant"))


class ReplayTest(unittest.TestCase):
    """A replay of acquire before the detached gc pass has handled the grant (protocol §3 `acquire`)."""

    def setUp(self):
        self.site = Site(self)
        self.site.spawned = []  # the gc pass only started, never run

    def replay_refused(self, grant, code):
        before = self.site.stored(grant)["token_hash"]
        status, document = self.site.acquire()
        self.assertEqual((status, document["error"]["code"]), (4, code))
        self.assertEqual(self.site.stored(grant)["token_hash"], before)  # the token was not rotated
        self.assertNotIn(grant["grant_id"], self.site.broker.cleaned)  # acquire cleaned nothing itself
        return document

    def test_past_its_activation_deadline(self):
        grant = self.site.grant()
        self.site.clock.advance(901)
        document = self.replay_refused(grant, "grant_expired")
        self.assertEqual(document["error"]["details"]["reason"], "activation")
        self.assertEqual(self.site.stored(grant)["state"], "offered")

    def test_past_its_lease_deadline(self):
        grant = self.site.grant()
        self.assertEqual(self.site.start(grant, timeout_seconds=100)[0], 0)
        self.site.clock.advance(701)
        document = self.replay_refused(grant, "grant_expired")
        self.assertEqual(document["error"]["details"]["reason"], "lease")

    def test_its_cleanup_has_begun(self):
        grant = self.site.grant()
        store.open_path(self.site.root, grant["grant_id"]).unlink()  # a cleanup's first step, not yet recorded
        status, document = self.site.acquire()
        self.assertEqual((status, document["error"]["code"]), (10, "cleanup_pending"))
        recorded = self.site.stored(grant)
        recorded["closing"] = "released"
        store.write_grant(self.site.root, recorded)
        self.replay_refused(grant, "grant_released")

    def test_a_live_grant_still_gets_a_new_token(self):
        grant = self.site.grant()
        self.site.clock.advance(800)
        status, document = self.site.acquire()
        self.assertEqual((status, document["grant_id"], document["replayed"]), (0, grant["grant_id"], True))
        self.assertNotEqual(document["token"], grant["token"])

    def test_waiting_for_the_grant_lock_holds_no_other_acquire(self):
        import threading
        grant = self.site.grant()
        results = {}
        with store.grant_lock(self.site.root, grant["grant_id"]):  # as a cleanup holds it through Docker calls
            replay = threading.Thread(target=lambda: results.update(replay=self.site.acquire()))
            replay.start()
            replay.join(0.5)
            self.assertTrue(replay.is_alive())  # the replay waits for the grant
            other = threading.Thread(target=lambda: results.update(other=self.site.acquire(key="request-2",
                                                                                           cpu="1", memory="512")))
            other.start()
            other.join(10)
            self.assertFalse(other.is_alive())  # another request is not held behind it
            self.assertEqual(results["other"][0], 0)
        replay.join(10)
        self.assertEqual(results["replay"][0], 0)


class StatusTest(unittest.TestCase):
    def test_status_shows_room_and_only_the_callers_grants(self):
        site = Site(self)
        site.sample = host_sample(cpu_total=16, cpu_busy=0)
        mine = site.grant(owner="alice", key="a", cpu="2")
        site.grant(owner="bob", key="b", cpu="3")
        code, document, _ = site.call("status", "--owner", "alice")
        self.assertEqual(code, 0)
        self.assertEqual(document["active_grants"], 2)
        self.assertEqual([g["grant_id"] for g in document["own"]], [mine["grant_id"]])
        self.assertEqual(document["room"]["cpu"], 9.0)
        self.assertEqual(document["capacity"], {"cpu": 14.0, "memory_mib": 61440, "disk_mib": 494880})
        self.assertNotIn("token_hash", document["own"][0])


class CpuFloorTest(unittest.TestCase):
    """`cpu_floor` of server.toml reaches the room of `status` and `acquire` (protocol §2, §4): 8 cores, 1 busy,
    reserve 2, a running 4-CPU grant measured at 0.5 core."""

    def site(self, floor):
        from tests.support import SERVER_TOML
        site = Site(self, toml=SERVER_TOML.replace("logs_max_bytes = 4096\n",
                                                  "logs_max_bytes = 4096\ncpu_floor = %s\n" % floor))
        site.sample = host_sample(cpu_total=8, cpu_busy=1)
        grant = site.grant(key="long", cpu="4")
        code, document, _ = site.start(grant)
        self.assertEqual(code, 0, document)
        site.sample.own_usage = {grant["grant_id"]: {"cpu": 0.5, "memory_mib": 100}}
        return site

    def room(self, site):
        return site.ok(site.call("status", "--owner", "alice"))["room"]["cpu"]

    def test_past_the_startup_window_a_running_grant_keeps_its_floor(self):
        site = self.site(0.75)
        site.clock.advance(59)
        self.assertEqual(self.room(site), 1.5)  # 4 - 0.5 owed in the window
        site.clock.advance(1)
        self.assertEqual(self.room(site), 2.5)  # 4 × 0.75 - 0.5 owed past it
        code, document = site.acquire(key="next", cpu="3")
        self.assertEqual(code, 10, document)
        error = document["error"]
        self.assertEqual((error["code"], error["details"]["kind"], error["details"]["room"]["cpu"]),
                         ("insufficient_capacity", "transient_shortage", 2.5))

    def test_a_floor_of_0_counts_only_the_measured_use(self):
        site = self.site(0)
        site.clock.advance(60)
        self.assertEqual(self.room(site), 5.0)
        code, document = site.acquire(key="next", cpu="3")
        self.assertEqual(code, 0, document)


class ReconcileTest(unittest.TestCase):
    def test_labelled_containers_count_against_the_grant_budget(self):
        site = Site(self)
        grant = site.grant(cpu="2")
        gid = grant["grant_id"]
        site.docker.add_container(store.name_prefix(gid) + "fixture",
                                  {"progon.grant": gid, "progon.owner": "alice"}, cpu=1.0)
        code, document, _ = site.start(grant, cpu=2)
        self.assertEqual((code, document["error"]["code"]), (10, "budget_exceeded"))
        code, _, _ = site.start(grant, cpu=1, memory_mib=1024)
        self.assertEqual(code, 0)

    def test_container_with_a_foreign_owner_label_is_not_adopted(self):
        site = Site(self)
        grant = site.grant(cpu="2")
        gid = grant["grant_id"]
        site.docker.add_container(store.name_prefix(gid) + "intruder",
                                  {"progon.grant": gid, "progon.owner": "mallory"}, cpu=2.0)
        code, _, _ = site.start(grant, cpu=2)
        self.assertEqual(code, 0)
        self.assertEqual(len(site.stored(grant)["containers"]), 1)


if __name__ == "__main__":
    unittest.main()
