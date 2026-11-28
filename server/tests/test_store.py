"""Grant files: atomic replacement and the capped event log other components append to."""

import os
import tempfile
import unittest
from pathlib import Path

from progon_server import store
from tests.support import force_remove

GID = "0123456789abcdef0123456789abcdef"


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="progon-store-test-"))
        self.addCleanup(force_remove, self.root)
        store.ensure_layout(self.root)
        store.write_grant(self.root, {"grant_id": GID, "state": "offered", "events": []})

    def test_write_replaces_the_file_and_leaves_no_temporary_files(self):
        store.write_grant(self.root, {"grant_id": GID, "state": "running", "events": []})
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

    def test_append_event_inside_a_held_grant_lock_does_not_deadlock(self):
        with store.grant_lock(self.root, GID):
            store.append_event(self.root, GID, {"kind": "broker", "message": "nested"})
        self.assertEqual(store.read_grant(self.root, GID)["events"][-1]["message"], "nested")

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


if __name__ == "__main__":
    unittest.main()
