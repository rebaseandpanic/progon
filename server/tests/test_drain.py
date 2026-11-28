"""Operator drain (protocol §3 `drain`, `undrain`): new acquires are refused, live grants run to their end."""

import threading
import unittest

from progon_server import store
from tests.support import START, Site, make_tar


class DrainTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def drain(self, *arguments):
        return self.site.ok(self.site.call("drain", *arguments))

    def test_a_drained_vm_refuses_a_new_acquire_with_a_retryable_code_and_the_reason(self):
        self.drain("--reason", "docker upgrade")
        code, document = self.site.acquire(key="new")
        self.assertEqual((code, document["error"]["code"]), (10, "draining"))
        self.assertEqual(document["error"]["details"],
                         {"reason": "docker upgrade", "since": store.iso(START), "retryable": True})
        self.assertEqual(store.list_grant_ids(self.site.root), [])

    def test_status_shows_the_drain_to_clients(self):
        status = self.site.ok(self.site.call("status", "--owner", "alice"))
        self.assertIsNone(status["draining"])
        self.drain("--reason", "kernel")
        status = self.site.ok(self.site.call("status", "--owner", "alice"))
        self.assertEqual(status["draining"], {"reason": "kernel", "since": store.iso(START)})

    def test_a_grant_acquired_before_the_drain_runs_to_its_end(self):
        grant = self.site.grant()
        self.drain()
        cred = self.site.cred(grant)
        self.assertEqual(self.site.call("upload", *cred, stdin=make_tar([("a.txt", "file", b"a")]))[0], 0)
        started = self.site.ok(self.site.start(grant))
        self.site.docker.exit_codes[started["container_id"]] = 0
        waited = self.site.ok(self.site.call("wait", *cred, "--seconds", "1"))
        self.assertEqual((waited["state"], waited["exit_code"]), ("exited", 0))
        self.assertEqual(self.site.call("results", *cred)[0], 0)
        self.assertEqual(self.site.ok(self.site.call("release", *cred))["state"], "released")

    def test_a_replayed_acquire_of_an_existing_grant_still_answers(self):
        grant = self.site.grant()
        self.drain()
        code, document = self.site.acquire()
        self.assertEqual(code, 0)
        self.assertEqual((document["grant_id"], document["replayed"]), (grant["grant_id"], True))

    def test_drain_status_counts_the_grants_left_until_the_vm_is_empty(self):
        first = self.site.grant(key="one", task="first")
        second = self.site.grant(key="two", task="second")
        report = self.drain("--reason", "daemon.json")
        self.assertEqual((report["draining"], report["live_grants"], report["empty"]), (True, 2, False))
        self.assertEqual(sorted(g["grant_id"] for g in report["grants"]),
                         sorted([first["grant_id"], second["grant_id"]]))
        self.site.ok(self.site.call("release", *self.site.cred(first)))
        report = self.drain("--status")
        self.assertEqual((report["live_grants"], report["empty"], report["reason"]), (1, False, "daemon.json"))
        self.assertEqual([(g["grant_id"], g["task"], g["state"]) for g in report["grants"]],
                         [(second["grant_id"], "second", "offered")])
        self.site.ok(self.site.call("release", *self.site.cred(second)))
        report = self.drain("--status")
        self.assertEqual((report["live_grants"], report["empty"], report["grants"]), (0, True, []))

    def test_drain_status_expires_grants_past_their_deadline_before_counting(self):
        grant = self.site.grant()
        self.drain()
        self.site.clock.advance(901)
        report = self.drain("--status")
        self.assertTrue(report["empty"])
        self.assertEqual(self.site.stored(grant)["state"], "expired")

    def test_a_grant_whose_cleanup_is_pending_keeps_the_vm_from_being_empty(self):
        grant = self.site.grant()
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        stored = self.site.stored(grant)
        stored["cleanup_pending"] = True
        store.write_grant(self.site.root, stored)
        self.site.docker.remove_container = lambda cid: None  # nothing can be removed: the cleanup stays pending
        self.site.docker.add_container(store.name_prefix(grant["grant_id"]) + "left",
                                       {"progon.grant": grant["grant_id"], "progon.owner": "alice"})
        report = self.drain()
        self.assertEqual((report["live_grants"], report["empty"]), (1, False))
        self.assertEqual(report["grants"][0]["cleanup_pending"], True)
        self.assertEqual(report["gc_pending"][0]["grant_id"], grant["grant_id"])

    def test_undrain_lets_acquires_in_again(self):
        self.drain()
        self.assertEqual(self.site.ok(self.site.call("undrain")), {"ok": True, "draining": False,
                                                                    "was_draining": True, "owner": None})
        code, _ = self.site.acquire()
        self.assertEqual(code, 0)
        self.assertIsNone(self.site.ok(self.site.call("status", "--owner", "alice"))["draining"])

    def test_drain_and_undrain_are_idempotent(self):
        self.drain("--reason", "first")
        self.site.clock.advance(60)
        report = self.drain()
        self.assertEqual((report["since"], report["reason"]), (store.iso(START), "first"))
        report = self.drain("--reason", "second")
        self.assertEqual((report["since"], report["reason"]), (store.iso(START), "second"))
        self.site.ok(self.site.call("undrain"))
        self.assertFalse(self.site.ok(self.site.call("undrain"))["was_draining"])
        report = self.drain("--status")
        self.assertEqual((report["draining"], report["reason"], report["since"]), (False, None, None))

    def test_invalid_drain_arguments_are_usage_errors(self):
        for arguments in (["--status", "--reason", "x"], ["--reason", "line\nbreak"], ["--reason", "x" * 201]):
            with self.subTest(arguments=arguments):
                code, document, _ = self.site.call("drain", *arguments)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))
        self.assertFalse(self.drain("--status")["draining"])


class DrainOwnerTest(unittest.TestCase):
    """A drain with an owner: only the same owner takes it again or lifts it; `undrain --force` lifts any."""

    def setUp(self):
        self.site = Site(self)

    def call(self, *arguments):
        code, document, _ = self.site.call(*arguments)
        return code, document

    def refused(self, *arguments):
        code, document = self.call(*arguments)
        self.assertEqual((code, document["error"]["code"]), (4, "drain_owned"), document)
        return document["error"]["details"]

    def drained(self):
        return self.site.ok(self.site.call("drain", "--status"))

    def test_another_owner_can_neither_take_over_nor_lift_the_drain(self):
        self.site.ok(self.site.call("drain", "--reason", "rolling update", "--owner", "walk-a"))
        details = self.refused("drain", "--reason", "kernel", "--owner", "walk-b")
        self.assertEqual((details["owner"], details["reason"], details["requested_owner"]),
                         ("walk-a", "rolling update", "walk-b"))
        self.refused("drain", "--reason", "kernel")  # no owner: not this drain's either
        self.refused("undrain", "--owner", "walk-b")
        self.refused("undrain")
        report = self.drained()
        self.assertEqual((report["draining"], report["owner"], report["reason"]), (True, "walk-a", "rolling update"))
        self.assertEqual(self.site.acquire(key="new")[0], 10)  # still drained: no new grant

    def test_the_same_owner_drains_again_idempotently_and_lifts_it(self):
        first = self.site.ok(self.site.call("drain", "--reason", "rolling update", "--owner", "walk-a"))
        self.site.clock.advance(60)
        again = self.site.ok(self.site.call("drain", "--reason", "still rolling", "--owner", "walk-a"))
        self.assertEqual((again["since"], again["reason"], again["owner"]), (first["since"], "still rolling", "walk-a"))
        lifted = self.site.ok(self.site.call("undrain", "--owner", "walk-a"))
        self.assertEqual((lifted["draining"], lifted["was_draining"], lifted["owner"]), (False, True, "walk-a"))
        self.assertFalse(self.drained()["draining"])
        self.assertEqual(self.site.acquire(key="new")[0], 0)

    def test_force_lifts_a_drain_of_any_owner(self):
        self.site.ok(self.site.call("drain", "--owner", "walk-a"))
        lifted = self.site.ok(self.site.call("undrain", "--force"))
        self.assertEqual((lifted["was_draining"], lifted["owner"]), (True, "walk-a"))
        self.assertFalse(self.drained()["draining"])
        code, document = self.call("undrain", "--force", "--owner", "walk-a")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_a_drain_without_an_owner_is_lifted_as_before_but_not_by_an_owner(self):
        self.site.ok(self.site.call("drain", "--reason", "kernel"))
        self.assertIsNone(self.drained()["owner"])
        self.refused("drain", "--owner", "walk-a")
        self.refused("undrain", "--owner", "walk-a")
        self.assertTrue(self.site.ok(self.site.call("undrain"))["was_draining"])

    def test_undrain_of_a_vm_not_drained_is_idempotent_for_any_owner(self):
        lifted = self.site.ok(self.site.call("undrain", "--owner", "walk-a"))
        self.assertEqual((lifted["draining"], lifted["was_draining"]), (False, False))

    def test_clients_do_not_see_the_owner(self):
        self.site.ok(self.site.call("drain", "--reason", "rolling update", "--owner", "walk-a"))
        status = self.site.ok(self.site.call("status", "--owner", "alice"))
        self.assertEqual(status["draining"], {"reason": "rolling update", "since": store.iso(START)})
        code, document = self.site.acquire(key="new")
        self.assertNotIn("owner", document["error"]["details"])

    def test_of_drains_with_two_owners_at_once_exactly_one_holds(self):
        results = {}

        def drain(owner):
            results[owner] = self.call("drain", "--owner", owner)[0]

        threads = [threading.Thread(target=drain, args=("walk-%d" % n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        winners = [owner for owner, code in results.items() if code == 0]
        self.assertEqual(len(results), 8)
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(sorted(set(results.values())), [0, 4])
        self.assertEqual(self.drained()["owner"], winners[0])

    def test_drain_status_gives_the_lease_left_by_the_vm_clock(self):
        offered = self.site.grant(key="one")
        started = self.site.grant(key="two")
        self.site.ok(self.site.call("upload", *self.site.cred(started), stdin=make_tar([("a.txt", "file", b"a")])))
        self.site.ok(self.site.start(started, timeout_seconds=100))  # lease: 100 s plus lease_grace_seconds 600
        self.site.clock.advance(250)
        left = {g["grant_id"]: g["lease_remaining_seconds"] for g in self.drained()["grants"]}
        self.assertEqual(left, {offered["grant_id"]: None, started["grant_id"]: 450})

    def test_owner_and_reason_are_validated_and_status_takes_no_owner(self):
        for arguments in (("drain", "--owner", ""), ("drain", "--owner", "x" * 129), ("undrain", "--owner", "a\nb"),
                          ("drain", "--status", "--owner", "walk-a")):
            with self.subTest(arguments=arguments):
                code, document = self.call(*arguments)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))


if __name__ == "__main__":
    unittest.main()
