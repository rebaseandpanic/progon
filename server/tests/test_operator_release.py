"""The operator's release of a grant by its id (`release --grant ID --force --reason TEXT`, protocol §3): the
grant's cleanup without its token, kept in its event log; the token form unchanged."""

import unittest

from progon_server import store
from tests.support import Site


class OperatorReleaseTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.gid = self.grant["grant_id"]
        self.other = self.site.grant(key="request-2", task="other")
        self.site.ok(self.site.start(self.grant))
        self.site.ok(self.site.start(self.other))

    def force(self, gid=None, reason="client lost its token"):
        arguments = ["--grant", gid or self.gid, "--force"] + (["--reason", reason] if reason is not None else [])
        return self.site.call("release", *arguments)

    def operator_events(self, grant):
        return [e for e in self.site.stored(grant).get("events", []) if e["kind"] == "operator_release"]

    def assert_untouched(self, grant):
        stored = self.site.stored(grant)
        self.assertEqual(stored["state"], "running")
        self.assertTrue((self.site.root / "runs" / grant["grant_id"]).exists())
        self.assertTrue(any(c["Config"]["Labels"].get("progon.grant") == grant["grant_id"]
                            for c in self.site.docker.containers.values()))
        self.assertEqual(self.operator_events(grant), [])

    def test_it_releases_a_running_grant_and_keeps_why_in_its_log(self):
        code, document, _ = self.force()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.stored(self.grant)["state"], "released")
        self.assertFalse((self.site.root / "runs" / self.gid).exists())
        self.assertFalse(any(c["Config"]["Labels"].get("progon.grant") == self.gid
                             for c in self.site.docker.containers.values()))
        self.assertEqual([e["message"] for e in self.operator_events(self.grant)], ["client lost its token"])
        self.assert_untouched(self.other)  # the other grant goes on

    def test_it_releases_an_offered_grant(self):
        offered = self.site.grant(key="request-3", task="offered")
        code, document, _ = self.force(offered["grant_id"], "never started")
        self.assertEqual((code, document["state"], document["audit"]), (0, "released", "recorded"))
        self.assertEqual(self.site.stored(offered)["state"], "released")
        self.assertFalse((self.site.root / "runs" / offered["grant_id"]).exists())
        self.assertEqual([e["message"] for e in self.operator_events(offered)], ["never started"])

    def test_again_it_answers_the_same_and_keeps_each_request(self):
        self.site.ok(self.force(reason="first"))
        code, document, _ = self.force(reason="second")
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual([e["message"] for e in self.operator_events(self.grant)], ["first", "second"])

    def test_an_expired_grant_stays_expired(self):
        self.site.clock.advance(10_000)  # past the lease deadline
        self.site.call("gc")
        code, document, _ = self.force()
        self.assertEqual((code, document["state"]), (0, "expired"))
        self.assertEqual(self.site.stored(self.grant)["state"], "expired")

    def test_the_reason_and_the_id_are_checked_before_anything(self):
        for gid, reason in ((self.gid, "r" * 201), (self.gid, "line\nbreak"), ("../" + self.gid, "r"),
                            ("x" * 300, "r")):
            with self.subTest(gid=gid[:20], reason=reason[:20]):
                code, document, _ = self.force(gid, reason)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))
                self.assert_untouched(self.grant)
        code, document, _ = self.force(reason="r" * 200)  # the longest reason taken
        self.assertEqual((code, document["state"]), (0, "released"))

    def test_a_cleanup_left_pending_is_finished_by_the_next_call_and_both_are_on_record(self):
        from tests.test_release import full_disk
        with full_disk():
            code, document, _ = self.force(reason="first")
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        code, document, _ = self.force(reason="second")
        self.assertEqual((code, document["state"]), (0, "released"))
        messages = [e["message"] for e in self.operator_events(self.grant)]
        self.assertEqual(messages[-1], "second")

    def test_the_audit_is_the_events_fate_whichever_write_took_it(self):
        from unittest import mock
        from progon_server import release
        real = release._write
        calls = []

        def first_fails(ctx, grant):
            calls.append(1)
            return False if len(calls) == 1 else real(ctx, grant)
        with mock.patch.object(release, "_write", first_fails):
            code, document, _ = self.force(reason="first write lost")
        self.assertEqual((code, document["audit"]), (0, "recorded"))
        self.assertEqual([e["message"] for e in self.operator_events(self.grant)], ["first write lost"])

    def test_a_docker_failure_keeps_the_reason_on_record(self):
        from unittest import mock
        from progon_server import grants
        from progon_server.errors import ProgonError
        with mock.patch.object(grants, "reconcile", side_effect=ProgonError("docker_unavailable", "down")):
            code, document, _ = self.force(reason="docker was down")
        self.assertEqual(document["error"]["code"], "docker_unavailable")
        self.assertEqual([e["message"] for e in self.operator_events(self.grant)], ["docker was down"])

    def test_a_cleanup_left_pending_says_the_audit_too(self):
        from tests.test_release import full_disk
        with full_disk():
            code, document, _ = self.force(reason="on a full disk")
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertIn(document["error"]["details"]["audit"], ("recorded", "not_recorded"))
        self.assertEqual(document["error"]["details"]["audit"],
                         "recorded" if self.operator_events(self.grant) else "not_recorded")

    def test_a_wrong_form_is_refused_and_changes_nothing(self):
        token = ["--token", self.grant["token"]]
        for arguments in (["--grant", self.gid, "--force"],                                  # no reason
                          ["--grant", self.gid, "--force", "--reason", "r"] + token,         # force and token
                          ["--grant", self.gid, "--reason", "r"],                            # neither
                          ["--grant", self.gid, "--reason", "r"] + token,                    # a reason without force
                          ["--grant", self.gid, "--force", "--reason", ""]):                 # an empty reason
            with self.subTest(arguments=arguments):
                code, document, _ = self.site.call("release", *arguments)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))
                self.assert_untouched(self.grant)

    def test_an_unknown_grant_is_unknown(self):
        missing = "f" * len(self.gid)
        code, document, _ = self.force(missing)
        self.assertEqual(document["error"]["code"], "unknown_grant")
        self.assert_untouched(self.grant)

    def test_the_token_form_is_as_before(self):
        code, document, _ = self.site.call("release", "--grant", self.gid, "--token", "wrong")
        self.assertEqual(document["error"]["code"], "invalid_credential")
        self.assert_untouched(self.grant)
        code, document, _ = self.site.call("release", *self.site.cred(self.grant))
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.operator_events(self.grant), [])


if __name__ == "__main__":
    unittest.main()
