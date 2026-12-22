"""Grant files: atomic replacement and the capped event log other components append to."""

import fcntl
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from progon_server import store
from tests.support import force_remove

GID = "0123456789abcdef0123456789abcdef"
RECORD = {"grant_id": GID, "owner": "alice", "task": "unit", "request_key_hash": "0" * 64,
          "created_at": "2026-11-16T00:00:00Z", "token_hash": "0" * 64, "workdir": "/w", "project": "demo",
          "request_fingerprint": "0" * 64, "activation_deadline": None, "cpu": 1.0, "memory_mib": 512, "disk_mib": 512, "events": []}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="progon-store-test-"))
        self.addCleanup(force_remove, self.root)
        store.ensure_layout(self.root)
        store.write_grant(self.root, dict(RECORD, state="offered"))

    def test_write_replaces_the_file_and_leaves_no_temporary_files(self):
        store.write_grant(self.root, dict(RECORD, state="running"))
        self.assertEqual(store.read_grant(self.root, GID)["state"], "running")
        self.assertEqual(sorted(os.listdir(store.grants_dir(self.root))), [GID + ".json"])

    def test_append_event_keeps_the_newest_128_and_flags_the_drop(self):
        for number in range(130):
            store.append_event(self.root, GID, {"kind": "broker", "code": "denied", "http_status": 403,
                                                "message": "request %d" % number})
        grant = store.read_grant(self.root, GID)
        self.assertEqual(len(grant["events"]), 128)
        self.assertEqual(grant["events"][0]["message"], "request 2")
        self.assertEqual(grant["events"][-1]["message"], "request 129")
        self.assertTrue(grant["events_dropped"])
        self.assertEqual(grant["events"][-1]["http_status"], 403)
        self.assertTrue(grant["events"][-1]["at"].endswith("Z"))

    def test_the_first_refusal_a_client_counts_outlives_newer_events(self):
        # broker_refusal = "fail" of a client of any release ends the run at the first counted refusal in `events`
        refusal = {"kind": "broker_refusal", "code": "unsafe_hostconfig", "http_status": 400,
                   "message": "POST /containers/create: privileged"}
        store.append_event(self.root, GID, {"kind": "broker_refusal", "code": "not_found", "http_status": 404,
                                            "message": "GET /images/x/json: No such image"})  # routine: not kept
        store.append_event(self.root, GID, refusal)
        store.append_event(self.root, GID, dict(refusal, message="POST /containers/create: second"))
        for number in range(200):
            store.append_event(self.root, GID, {"kind": "broker_http2", "code": "grpc_unimplemented",
                                                "http_status": None, "message": "h2c %d" % number})
        events = store.read_grant(self.root, GID)["events"]
        self.assertEqual(len(events), 128)
        self.assertEqual(events[0]["message"], refusal["message"])  # the first counted one, where it stood
        self.assertEqual([e["message"] for e in events[1:3]], ["h2c 73", "h2c 74"])  # then the newest 127
        self.assertEqual(events[-1]["message"], "h2c 199")
        self.assertTrue(store.read_grant(self.root, GID)["events_dropped"])

    def test_a_ping_refusal_is_routine_and_not_kept_past_the_limit(self):
        store.append_event(self.root, GID, {"kind": "broker_refusal", "code": "broker_error", "http_status": 503,
                                            "message": "GET /_ping: transport failure"})
        for number in range(128):
            store.append_event(self.root, GID, {"kind": "broker", "message": "event %d" % number})
        self.assertEqual(store.read_grant(self.root, GID)["events"][0]["message"], "event 0")

    def test_an_events_details_are_kept_only_as_a_bounded_json_object(self):
        # protocol §3: kept while the compact JSON is at most 1000 characters. `{"x":"` + 992 + `"}` is 1000.
        at_bound = {"x": "a" * 992}
        cases = [
            ("numbers", {"limit_cpu": 2.0, "used_memory_bytes": 268435456}, {"limit_cpu": 2.0,
                                                                              "used_memory_bytes": 268435456}),
            ("at the bound, 1000 characters", at_bound, at_bound),
            ("one past the bound, 1001 characters", {"x": "a" * 993}, None),
            ("not an object", ["limit_cpu", 2.0], None),
            ("empty", {}, None),
            ("NaN", {"limit_cpu": float("nan")}, None),
            ("not serializable", {"value": object()}, None),
            ("absent", None, None),
        ]
        for name, details, kept in cases:
            with self.subTest(name):
                event = {"kind": "broker_refusal", "code": "budget_exceeded", "http_status": 403, "message": name}
                if details is not None:
                    event["details"] = details
                store.append_event(self.root, GID, event)
                stored = store.read_grant(self.root, GID)["events"][-1]
                self.assertEqual((stored["message"], stored.get("details", "missing")),
                                 (name, "missing" if kept is None else kept))

    def test_append_event_once_adds_a_kind_only_while_none_of_it_is_kept(self):
        event = {"kind": "broker_http2", "code": "grpc_unimplemented", "message": "h2c"}
        self.assertTrue(store.append_event_once(self.root, GID, event))
        self.assertFalse(store.append_event_once(self.root, GID, dict(event, message="again")))
        self.assertEqual([e["message"] for e in store.read_grant(self.root, GID)["events"]], ["h2c"])

    def test_append_event_inside_a_held_grant_lock_does_not_deadlock(self):
        with store.grant_lock(self.root, GID):
            store.append_event(self.root, GID, {"kind": "broker", "message": "nested"})
        self.assertEqual(store.read_grant(self.root, GID)["events"][-1]["message"], "nested")

    def test_a_second_thread_waits_for_the_grant_lock_and_loses_no_update(self):
        # The broker serves requests in threads: a refusal recorded while a core command rewrites the grant must
        # neither be lost nor overwrite the core's change.
        real_flock = fcntl.flock
        waiting = threading.Event()

        def flock(fd, operation):
            if threading.current_thread() is appender:
                waiting.set()
            return real_flock(fd, operation)

        appender = threading.Thread(target=store.append_event,
                                    args=(self.root, GID, {"kind": "broker", "message": "refused"}))
        with mock.patch.object(fcntl, "flock", flock):
            with store.grant_lock(self.root, GID):
                grant = store.read_grant(self.root, GID)
                appender.start()
                while not waiting.is_set() and appender.is_alive():
                    waiting.wait(0.01)
                grant["closing"] = "released"
                store.write_grant(self.root, grant)
            appender.join(10)
        self.assertFalse(appender.is_alive())
        grant = store.read_grant(self.root, GID)
        self.assertEqual(grant["closing"], "released")
        self.assertEqual([event["message"] for event in grant["events"]], ["refused"])

    def test_oom_counters_of_a_grant_recorded_before_them_survive_the_drop_of_its_records(self):
        # A grant written by an older server: an OOM-killed container in `container_states`, no counters.
        grant = {"container_states": {"aaaaaaaaaaaa": {"container_id": "aaaaaaaaaaaa", "name": "pg", "oom_killed": True}}}
        self.assertEqual(store.oom_counters(grant)[1:], (1, "pg"))
        for number in range(store.MAX_CONTAINER_STATES + 1):  # newer records push the OOM record out
            store.keep_container_state(grant, {"container_id": "%012x" % (number + 1), "name": "x", "oom_killed": False})
        self.assertNotIn("aaaaaaaaaaaa", grant["container_states"])
        self.assertEqual(store.oom_counters(grant)[1:], (1, "pg"))

    def test_names_use_the_first_12_hex_digits(self):
        self.assertEqual(store.network_name(GID), "pg-0123456789ab-net")


class PrivateDirsTest(unittest.TestCase):
    """make_private_dirs: the server's state directories are its own whatever the umask of the host."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="progon-private-dirs-test-")).resolve()
        self.addCleanup(force_remove, self.base)
        self.addCleanup(os.umask, os.umask(0o002))

    def modes(self, *names):
        return {name: stat.S_IMODE(os.stat(self.base / name).st_mode) for name in names}

    def test_every_directory_it_makes_is_0700_under_a_umask_that_lets_the_group_write(self):
        store.make_private_dirs(self.base / "a" / "b" / "c")
        self.assertEqual(self.modes("a", "a/b", "a/b/c"), {"a": 0o700, "a/b": 0o700, "a/b/c": 0o700})

    def test_a_umask_masking_the_owners_bits_leaves_new_directories_usable(self):
        os.umask(0o700)
        store.make_private_dirs(self.base / "a" / "b" / "c")
        self.assertEqual(self.modes("a", "a/b", "a/b/c"), {"a": 0o700, "a/b": 0o700, "a/b/c": 0o700})

    def test_a_directory_that_is_there_is_left_as_it_is(self):
        (self.base / "shared").mkdir()
        os.chmod(self.base / "shared", 0o775)
        store.make_private_dirs(self.base / "shared" / "mine")
        store.make_private_dirs(self.base / "shared")
        self.assertEqual(self.modes("shared", "shared/mine"), {"shared": 0o775, "shared/mine": 0o700})

    def test_a_path_that_is_there_is_refused_without_exist_ok_and_a_file_always(self):
        store.make_private_dirs(self.base / "made")
        with self.assertRaises(FileExistsError):
            store.make_private_dirs(self.base / "made", exist_ok=False)
        (self.base / "file").write_text("")
        for path in (self.base / "file", self.base / "file" / "below"):
            with self.subTest(path=path.name), self.assertRaises(OSError):
                store.make_private_dirs(path)


if __name__ == "__main__":
    unittest.main()
