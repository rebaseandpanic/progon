"""Protocol envelope (protocol §3): one JSON object, exit classes, protocol mismatch, stream errors on stderr."""

import argparse
import fcntl
import functools
import io
import json
import os
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import progon_server
from progon_server import cli, preparation, store
from tests.broker_fakes import FakeNative, image_id
from tests.test_preparation import checked
from tests.support import Site


class ImageCheckTest(unittest.TestCase):
    """`image_check_seconds` of server.toml, applied by the `image` command (protocol §2, §3, §5)."""

    def site(self, seconds):
        from tests.support import SERVER_TOML
        toml = SERVER_TOML.replace("logs_max_bytes = 4096\n", "logs_max_bytes = 4096\nimage_check_seconds = %d\n"
                                   % seconds)
        site = Site(self, toml=toml)
        native = FakeNative()
        native._store("rust:latest", "1", ["rust@sha256:" + "1" * 64])
        native.registry["rust:latest"] = "1"
        site.preparation = SimpleNamespace(pull=functools.partial(preparation.pull, native=native),
                                           derive=functools.partial(preparation.derive, native=native),
                                           pending=preparation.pending)
        return site, native, site.grant()

    def image(self, site, grant):
        code, document, _ = site.call("image", *site.cred(grant), "--image", "rust:latest")
        self.assertEqual(code, 0, document)
        return document

    def test_the_interval_of_server_toml(self):
        import time
        site, native, grant = self.site(60)
        checked(site.root, "rust:latest", epoch=time.time() - 50)  # within 60 s: not asked
        self.image(site, grant)
        self.assertEqual(native.pulls, [])
        checked(site.root, "rust:latest", epoch=time.time() - 61)  # past it: asked, and the tag moved
        native.registry["rust:latest"] = "2"
        document = self.image(site, grant)
        self.assertEqual(len(native.pulls), 1)
        self.assertEqual((document["image_id"], document["repo_digest"], document["refreshed"]),
                         (image_id("2"), "rust@sha256:" + "2" * 64, True))
        self.assertIsInstance(document["checked_at"], str)
        events = [e for e in site.call("diagnostics", *site.cred(grant))[1]["events"] if e["kind"] == "image_ready"]
        for field in ("digest=rust@sha256:" + "2" * 64, "refreshed=True", "checked_at=" + document["checked_at"]):
            self.assertIn(field, events[-1]["message"])

    def test_0_checks_on_every_image(self):
        site, native, grant = self.site(0)
        self.image(site, grant)
        document = self.image(site, grant)
        self.assertEqual((len(native.pulls), document["refreshed"]), (2, False))

    def test_a_check_that_failed_is_in_the_reply_and_the_event(self):
        site, native, grant = self.site(0)
        native.pull_exit, native.pull_stderr = 1, b"dial tcp: lookup registry-1.docker.io: no such host"
        document = self.image(site, grant)
        self.assertEqual((document["image_id"], document["repo_digest"], document["check_failed"]),
                         (image_id("1"), "rust@sha256:" + "1" * 64, "registry_unreachable"))
        events = [e for e in site.call("diagnostics", *site.cred(grant))[1]["events"] if e["kind"] == "image_ready"]
        self.assertIn("check_failed=registry_unreachable", events[-1]["message"])

    def test_the_key_is_checked(self):
        from progon_server import config
        from progon_server.errors import ProgonError
        from tests.support import SERVER_TOML
        for value in ("-1", "1.5", '"60"', "true"):
            with self.subTest(value=value), self.assertRaises(ProgonError) as caught:
                config.parse(tomllib_loads(SERVER_TOML.replace("logs_max_bytes = 4096\n", "logs_max_bytes = 4096\n"
                                                               "image_check_seconds = %s\n" % value)))
            self.assertEqual(caught.exception.code, "config_invalid")
        self.assertEqual(config.parse(tomllib_loads(SERVER_TOML)).image_check_seconds, 3600)


def tomllib_loads(text):
    import tomllib
    return tomllib.loads(text)


# The owner in its forms (the same table, byte for byte, is in client/tests/test_server.py): a base with a space, an
# apostrophe and a letter beyond ASCII; a base with two identities; the fingerprint form; and a form of exactly 128.
OWNER_FORMS = (
    "José O'Neil",
    "team/claude=a,codex=b",
    "team/id-24a38dcfc2f775a6ee512ebf8872df46",
    "équipe/claude=" + "a" * 64 + ",codex=" + "c" * 43,
)


class OwnerFormsTest(unittest.TestCase):
    """The owner a client sends, in each of its forms, is one value to the server's command line: its grants are the
    ones of that string, and of no other."""

    @staticmethod
    def own(site, owner):
        document = site.ok(site.call("status", "--owner", owner))
        return [grant["grant_id"] for grant in document["own"]]

    def test_status_and_acquire_take_each_form_as_one_value(self):
        self.assertEqual(len(OWNER_FORMS[3]), 128)
        for owner in OWNER_FORMS:
            with self.subTest(owner=owner):
                site = Site(self)
                self.assertEqual(self.own(site, owner), [])
                code, grant = site.acquire(key="demo-unit-1", owner=owner)
                self.assertEqual(code, 0, grant)
                self.assertFalse(grant["replayed"])
                marker = json.loads((Path(grant["workdir"]) / ".owner").read_text(encoding="utf-8"))
                self.assertEqual(marker, {"grant_id": grant["grant_id"], "owner": owner})
                self.assertEqual(self.own(site, owner), [grant["grant_id"]])
                # the same form cut short (at its first space, else by its last character) is another owner
                other = owner.split(" ")[0] if " " in owner else owner[:-1]
                self.assertNotEqual(other, owner)
                self.assertNotIn(grant["grant_id"], self.own(site, other))
                code, again = site.acquire(key="demo-unit-1", owner=owner)
                self.assertEqual(code, 0, again)
                self.assertEqual((again["grant_id"], again["replayed"]), (grant["grant_id"], True))

    def test_a_grant_is_its_owners_by_the_string_whatever_wrote_it(self):
        # a grant an earlier client made with a hand-written owner is the grant of an owner worked out the same
        site = Site(self)
        grant = site.grant(owner="team/claude=sessone", key="demo-unit-1")
        self.assertEqual(self.own(site, "team/claude=sessone"), [grant["grant_id"]])
        self.assertNotIn(grant["grant_id"], self.own(site, "team/claude=sesstwo"))
        code, again = site.acquire(key="demo-unit-1", owner="team/claude=sessone")
        self.assertEqual(code, 0, again)
        self.assertEqual((again["grant_id"], again["replayed"]), (grant["grant_id"], True))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)

    def test_report_ignores_arguments_it_does_not_know_and_every_other_command_refuses_them(self):
        grant = self.site.grant()
        cred = self.site.cred(grant)
        outcome = ("--verdict", "GREEN", "--waited-seconds", "0", "--base", "alice")
        self.site.ok(self.site.call("report", *cred, *outcome, "--future-x", "1"))
        # `--pass` is no abbreviation of `--passed`: the outcome has no counter
        self.site.ok(self.site.call("report", *cred, "--verdict", "FAILED", "--waited-seconds", "0", "--base", "alice",
                                    "--pass", "3"))
        recorded = self.site.stored(grant)["client_outcome"]
        self.assertEqual(recorded["verdict"], "FAILED")
        self.assertNotIn("passed", recorded)
        parser = cli.build_parser()
        commands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
        for command in sorted(commands.choices):
            if command in ("report", "stats"):
                continue
            with self.subTest(command=command):
                before, _, _ = self.site.call(command)  # a usage error already without it, or none
                code, document, _ = self.site.call(command, "--future-x", "1")
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"), document)
                if before != 2:
                    self.assertIn("unrecognized arguments: --future-x 1", document["error"]["message"])
        self.assertNotIn("refused:report", [event["kind"] for event in self.site.stored(grant)["events"]])

    def test_stats_answers_its_document_for_the_window_it_is_given(self):
        grant = self.site.grant()
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.site.clock.advance(5)
        short = self.site.ok(self.site.call("stats", "--base", "alice"))
        skeleton = {"ok", "format", "window", "coverage", "ended", "live", "with_outcome", "verdicts", "oom", "expired",
                    "mine", "projects", "repositories", "wait", "preparation", "run", "capacity", "peaks"}
        self.assertEqual(set(short), skeleton)
        self.assertEqual((short["ended"], short["mine"]["inferred"]), (1, 1))
        self.assertEqual(short["window"]["since"], store.iso(self.site.clock() - 7 * 86400))
        full = self.site.ok(self.site.call("stats", "--base", "alice", "--full"))
        self.assertEqual([record["grant_id"] for record in full["grants"]], [grant["grant_id"]])
        self.assertTrue(skeleton < set(full))
        # unknown arguments are ignored, and `--ful` is none of the known ones: the document stays short
        self.assertEqual(set(self.site.ok(self.site.call("stats", "--future-x", "1"))), skeleton)
        self.assertEqual(set(self.site.ok(self.site.call("stats", "--ful"))), skeleton)

    def test_stats_reads_since_as_utc_whatever_the_zone_and_refuses_another_form(self):
        zone = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.__setitem__("TZ", zone) if zone is not None else os.environ.pop("TZ", None))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        document = self.site.ok(self.site.call("stats", "--since", "2026-12-01T00:00:00Z"))
        self.assertEqual(document["window"]["since"], "2026-12-01T00:00:00Z")
        for since in ("2026-12-01", "2026-12-01T00:00:00+03:00", "2026-12-01 00:00:00Z", "2026-13-01T00:00:00Z",
                      "2026-12-01T00:00:00.5Z", "yesterday", ""):
            with self.subTest(since=since):
                code, document, _ = self.site.call("stats", "--since", since)
                self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_stats_answers_on_a_drained_vm(self):
        self.site.ok(self.site.call("drain", "--reason", "maintenance"))
        code, document = self.site.acquire()
        self.assertEqual(code, 10, document)
        self.assertEqual(self.site.ok(self.site.call("stats"))["ended"], 0)

    def test_hello_reports_protocol_and_client_location(self):
        code, document, _ = self.site.call("hello")
        self.assertEqual(code, 0)
        self.assertTrue(document["ok"])
        self.assertEqual(document["protocol"], 1)
        # none needs the config
        self.assertEqual(document["features"], ["export_paths", "token_stdin", "report", "stats", "repository",
                                                "pool_status", "wait_announce", "stats_week", "drain_no_wait"])
        self.assertEqual(document["client_path"], str(self.site.root / "dist" / "progon.pyz"))
        self.assertIsNone(document["client_version"])

    def test_protocol_mismatch_names_the_client_to_install(self):
        (self.site.root / "dist").mkdir()
        with zipfile.ZipFile(self.site.root / "dist" / "progon.pyz", "w") as archive:
            archive.writestr("progon/__init__.py", '"""client"""\n\nVERSION = "9.8.7"\n')
        code, document, _ = self.site.call("status", "--owner", "alice", protocol="2")
        self.assertEqual(code, 4)
        error = document["error"]
        self.assertEqual(error["code"], "client_outdated")
        self.assertEqual(error["details"]["server_protocol"], 1)
        self.assertEqual(error["details"]["client_path"], str(self.site.root / "dist" / "progon.pyz"))
        self.assertEqual(error["details"]["client_version"], "9.8.7")

    def test_hello_names_the_build_of_the_server_and_of_the_shipped_client(self):
        (self.site.root / "dist").mkdir()
        with zipfile.ZipFile(self.site.root / "dist" / "progon.pyz", "w") as archive:
            archive.writestr("progon/__init__.py", '"""client"""\n\nVERSION = "9.8.7"\n')
            archive.writestr("progon/_build.py", 'BUILD = "abc1234"\nBUILT = "2026-11-17"\n')
        with mock.patch.object(progon_server, "BUILD", "def5678"):
            _, document, _ = self.site.call("hello")
        self.assertEqual(document["server_version"], progon_server.SERVER_VERSION + "+def5678")
        self.assertEqual(document["client_version"], "9.8.7+abc1234")

    def test_argument_errors_are_json_with_exit_2(self):
        code, document, _ = self.site.call("status")
        self.assertEqual(code, 2)
        self.assertFalse(document["ok"])
        self.assertEqual(document["error"]["code"], "invalid_arguments")
        self.assertIsInstance(document["error"]["details"], dict)

    def test_missing_protocol_is_a_usage_error(self):
        out = io.BytesIO()
        code = cli.main(["hello", "--root", str(self.site.root)], stdin=io.BytesIO(), stdout=out,
                        stderr=io.BytesIO(), make_context=self.site.context)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "invalid_arguments")

    def test_missing_configuration_is_config_invalid(self):
        (self.site.root / "server.toml").unlink()
        code, document, _ = self.site.call("status", "--owner", "alice")
        self.assertEqual(code, 12)
        self.assertEqual(document["error"]["code"], "config_invalid")

    def test_stream_command_errors_go_to_stderr(self):
        grant = self.site.grant()
        out = io.BytesIO()
        err = io.BytesIO()
        argv = ["results", "--protocol", "1", "--root", str(self.site.root), "--grant", grant["grant_id"],
                "--token", "wrong"]
        code = cli.main(argv, stdin=io.BytesIO(), stdout=out, stderr=err, make_context=self.site.context)
        self.assertEqual(code, 3)
        self.assertEqual(out.getvalue(), b"")
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "invalid_credential")

    def test_unknown_grant_is_a_credential_error(self):
        code, document, _ = self.site.call("wait", "--grant", "0" * 32, "--token", "t", "--seconds", "0")
        self.assertEqual(code, 3)
        self.assertEqual(document["error"]["code"], "unknown_grant")

    def test_malformed_grant_id_is_refused_without_touching_paths(self):
        code, document, _ = self.site.call("wait", "--grant", "../../etc", "--token", "t", "--seconds", "0")
        self.assertEqual(code, 3)
        self.assertEqual(document["error"]["code"], "invalid_credential")

    def test_errors_of_the_preparation_component_keep_their_code_and_exit(self):
        class ComponentError(Exception):
            def __init__(self):
                super().__init__("pull_failed: manifest unknown")
                self.code = "pull_failed"
                self.message = "manifest unknown"
                self.exit_code = 12
                self.details = {"image": "missing:1"}

        def failing_pull(root, grant, image, record_cache_hit=True, check_seconds=None):
            raise ComponentError()

        self.site.preparation.pull = failing_pull
        grant = self.site.grant()
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "missing:1")
        self.assertEqual(code, 12)
        self.assertEqual(document["error"]["code"], "pull_failed")
        self.assertEqual(document["error"]["details"], {"image": "missing:1"})

    def test_image_with_setup_builds_the_runner_image_and_names_it(self):
        grant = self.site.grant()
        stdin = json.dumps({"run": ["apt-get install -y qpdf"]}).encode()
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "node:22", "--setup",
                                           "--network", "grant", stdin=stdin)
        self.assertEqual(code, 0)
        self.assertEqual((document["built"], document["image_tag"].split("/")[1].split(":")[0]), (True, "build"))
        # built from the image the pull answered, by its id: the tag may move meanwhile
        self.assertEqual(self.site.preparation.derived,
                         [(grant["grant_id"], "sha256:" + "c" * 64, ["apt-get install -y qpdf"], "grant")])

    def test_image_of_a_cached_image_answers_while_another_preparation_holds_the_flock(self):
        native = FakeNative()
        native.images["node:22"] = {"Id": image_id("1"), "Os": "linux", "Architecture": "amd64"}
        self.site.preparation = SimpleNamespace(
            pull=functools.partial(preparation.pull, native=native, wait_seconds=0.3),
            derive=functools.partial(preparation.derive, native=native), pending=preparation.pending)
        grant = self.site.grant()
        checked(self.site.root, "node:22")  # checked with its registry within the interval
        (self.site.root / "state").mkdir(exist_ok=True)
        fd = os.open(preparation.lock_path(self.site.root), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "node:22")
        self.assertEqual(code, 0, document)
        self.assertEqual((document["image_id"], document["pulled"]), (image_id("1"), False))
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "missing:1")
        self.assertEqual(document["error"]["code"], "preparation_busy")
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "node:22", "--setup",
                                           stdin=json.dumps({"run": ["true"]}).encode())
        self.assertEqual(document["error"]["code"], "preparation_busy")  # the setup build needs the flock
        self.assertEqual(native.pulls, [])

    def test_image_setup_needs_its_commands_on_stdin(self):
        grant = self.site.grant()
        code, document, _ = self.site.call("image", *self.site.cred(grant), "--image", "node:22", "--setup",
                                           stdin=b"not json")
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_arguments"))

    def test_operator_clears_an_unknown_preparation_without_a_grant_credential(self):
        self.site.preparation = preparation
        grant = self.site.grant()
        directory = self.site.root / "state" / "preparations"
        directory.mkdir(parents=True, exist_ok=True)
        for job_id, state in (("a" * 24, "unknown"), ("b" * 24, "running")):
            (directory / f"{job_id}.json").write_text(json.dumps({
                "job_id": job_id, "grant_id": grant["grant_id"], "kind": "pull", "state": state,
                "reference": "alpine:3.20", "started_at": "2026-11-16T08:57:57+00:00", "pid": None,
                "error_code": "image_pull_timeout" if state == "unknown" else None}))
        code, document, _ = self.site.call("preparation-clear", "--job", "a" * 24)
        self.assertEqual(code, 0)
        self.assertEqual({key: document[key] for key in ("ok", "job_id", "kind", "image", "grant_id", "state", "reason")},
                         {"ok": True, "job_id": "a" * 24, "kind": "pull", "image": "alpine:3.20",
                          "grant_id": grant["grant_id"], "state": "failed", "reason": "operator_cleared"})
        stored = json.loads((directory / ("a" * 24 + ".json")).read_text())
        self.assertEqual((stored["state"], stored["reason"]), ("failed", "operator_cleared"))
        code, document, _ = self.site.call("preparation-clear", "--job", "b" * 24)
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]["state"]),
                         (4, "job_not_unknown", "running"))
        self.assertEqual(json.loads((directory / ("b" * 24 + ".json")).read_text())["state"], "running")


if __name__ == "__main__":
    unittest.main()
