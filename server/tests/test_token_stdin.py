"""The grant token on the first line of stdin (`--token-stdin`, feature `token_stdin`): the command's own input follows
it, and `--token` keeps working for a client that does not know the feature (protocol §3)."""

import json
import unittest

from tests.support import IMAGE, Site, make_tar


class TokenStdinTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()

    def call(self, command, *arguments, stdin=b"", token=None):
        line = (self.grant["token"] if token is None else token).encode() + b"\n"
        return self.site.call(command, "--grant", self.grant["grant_id"], "--token-stdin", *arguments,
                              stdin=line + stdin)

    def test_acquire_names_the_feature(self):
        self.assertIn("token_stdin", self.grant["features"])

    def test_every_input_of_a_command_follows_the_token_line(self):
        archive = make_tar([("a.txt", "file", b"one\n")])
        upload = self.site.ok(self.call("upload", stdin=archive))
        self.assertEqual(upload["files"], 1)
        spec = {"image": IMAGE, "command": ["sh", "/work/repo/.progon-run.sh"], "timeout_seconds": 100}
        started = self.site.ok(self.call("start", stdin=json.dumps(spec).encode()))
        self.assertTrue(started["container_id"])
        self.site.ok(self.call("diagnostics"))
        released = self.site.ok(self.call("release"))
        self.assertEqual(released["state"], "released")

    def test_a_client_without_the_feature_keeps_using_token(self):
        self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))
        self.assertEqual(self.site.ok(self.site.call("release", *self.site.cred(self.grant)))["state"], "released")

    def test_report_takes_its_token_from_stdin(self):
        outcome = ("--verdict", "GREEN", "--waited-seconds", "12", "--base", "alice")
        self.site.ok(self.call("report", *outcome))
        self.assertEqual(self.site.stored(self.grant)["client_outcome"]["waited_seconds"], 12)
        code, document, _ = self.call("report", *outcome, token="not-the-token")
        self.assertEqual((code, document["error"]["code"]), (3, "invalid_credential"))

    def test_a_wrong_token_on_stdin_is_a_credential_error(self):
        code, document, _ = self.call("diagnostics", token="not-the-token")
        self.assertEqual((code, document["error"]["code"]), (3, "invalid_credential"))

    def test_refusals(self):
        gid = self.grant["grant_id"]
        cases = [("both", ["--token", self.grant["token"], "--token-stdin"], self.grant["token"].encode() + b"\n"),
                 ("no newline", ["--token-stdin"], self.grant["token"].encode()),
                 ("empty line", ["--token-stdin"], b"\n"),
                 ("nothing", ["--token-stdin"], b""),
                 ("too long", ["--token-stdin"], b"x" * 300 + b"\n"),
                 ("not ascii", ["--token-stdin"], "tökén\n".encode()),
                 ("neither", [], b"")]
        for label, arguments, stdin in cases:
            with self.subTest(label):
                code, document, _ = self.site.call("diagnostics", "--grant", gid, *arguments, stdin=stdin)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]["field"]),
                                 (2, "invalid_arguments", "token"))
        # nothing of the grant changed
        self.site.ok(self.site.call("diagnostics", *self.site.cred(self.grant)))

    def test_a_refusal_after_the_token_is_kept_in_the_grant_s_log_either_way(self):
        for label, call in (("stdin", lambda: self.call("start", stdin=b"{}")),
                            ("argument", lambda: self.site.call("start", *self.site.cred(self.grant), stdin=b"{}"))):
            with self.subTest(label):
                before = len(self.site.stored(self.grant)["events"])
                code, document, _ = call()
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))
                events = self.site.stored(self.grant)["events"][before:]
                self.assertEqual([(e["kind"], e["code"]) for e in events], [("refused:start", "invalid_spec")])

    def test_the_line_limit_is_256_bytes_with_its_newline(self):
        code, document, _ = self.call("diagnostics", token="t" * 255)  # 256 bytes: read, then not the token
        self.assertEqual((code, document["error"]["code"]), (3, "invalid_credential"))
        code, document, _ = self.call("diagnostics", token="t" * 256)  # 257 bytes: over the limit
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["field"]),
                         (2, "invalid_arguments", "token"))

    def test_release_force_takes_no_token_on_stdin_either(self):
        code, document, _ = self.site.call("release", "--grant", self.grant["grant_id"], "--force", "--reason", "x",
                                           "--token-stdin", stdin=self.grant["token"].encode() + b"\n")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))


if __name__ == "__main__":
    unittest.main()
