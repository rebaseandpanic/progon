"""How the sources go up (progon.sources): the manifest of one pass over src/, the choice of the way, the exchange of
`source-ask` and `source-put` with its fallbacks to `upload` (the archive packed only then), the activation deadline
the client keeps, and the run's record of the way (protocol §3 "Source store operations")."""

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

from progon import archive, debts, server, sources, store
from progon.server import ClientOutdated, Server, ServerError

ROOT = "/srv/progon"
REQUEST = {"owner": "agent", "request_key": "run-1", "project": "demo", "task": "progon unit run-1",
           "cpu": 2, "memory_mib": 2048, "disk_mib": 4096}
MTIME = 1700000000
SSH_DOWN = (255, b"", b"ssh: connect to host h1 port 22: Connection timed out")
UNREADABLE = (0, b"not a reply", b"")
TIMEOUT = "timeout"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def ok(**payload):
    return (0, json.dumps(dict(payload, ok=True)).encode(), b"")


def fail(code, exit_code=4, stream=False):
    body = json.dumps({"ok": False, "error": {"code": code, "message": "m", "details": {}}}).encode()
    return (exit_code, b"", body) if stream else (exit_code, body, b"")


def activation(**payload):
    """A reply of a command of the source store: every successful one carries the activation fields."""
    return ok(activation_seconds=payload.pop("activation_seconds", 900),
              activation_deadline="2026-12-15T10:00:00Z", **payload)


class Clock:
    def __init__(self, now=10000.0):
        self.now = now

    def time(self):
        return self.now


class Transport:
    """Answers each command with its scripted steps in turn (the last one repeats): a reply, TIMEOUT, or a callable
    of no arguments returning one. Records (command, stdin bytes, timeout) and each call's arguments."""

    def __init__(self, script):
        self.script = {key: list(value) if isinstance(value, list) else [value] for key, value in script.items()}
        self.calls = []
        self.arguments = []  # (command, the arguments after it)
        self.interrupts = []  # (command, the interrupt it was given)

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        command = argv[2]
        data = stdin if isinstance(stdin, bytes) else stdin.read() if stdin is not None else None
        self.calls.append((command, data, timeout))
        self.arguments.append((command, list(argv[3:])))
        self.interrupts.append((command, interrupt))
        queue = self.script[command]
        step = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(step):
            step = step()
        if step == TIMEOUT:
            raise subprocess.TimeoutExpired(argv, timeout)
        return step

    def commands(self):
        return [command for command, _, _ in self.calls]

    def data(self, command, index=-1):
        return [data for name, data, _ in self.calls if name == command][index]


def put_members(data):
    """(token, op, [(name, bytes)]) of the stdin of a `source-put`."""
    token, op, body = data.split(b"\n", 2)
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        members = [(member.name, tar.extractfile(member).read()) for member in tar]
    return token, op, members


# The reference src/: overlaid sources, the runner's folder with its history bundle, a baseline patch and mutation
# state, a name that is not UTF-8, a link, an empty directory, owner execute bits.
TREE = [
    # (path bytes, kind, mode, content or link text)
    (b".progon-run", "d", 0o755, None),
    (b".progon-run/history.bundle", "f", 0o644, b"# v2 git bundle\n"),
    (b".progon-run/runner.sh", "f", 0o700, b"#!/bin/sh\n# runner\n"),
    (b".progon-run/since.patch", "f", 0o644, b"--- a/a.txt\n+++ b/a.txt\n"),
    (b".progon-run/state", "d", 0o700, None),
    (b".progon-run/state/mutants.json", "f", 0o600, b"{}\n"),
    (b"a.txt", "f", 0o644, b"alpha\n"),
    (b"bin", "d", 0o755, None),
    (b"bin/run.sh", "f", 0o755, b"#!/bin/sh\necho run\n"),
    (b"caf\xe9.txt", "f", 0o600, b"cafe\n"),
    (b"empty", "d", 0o700, None),
    (b"lib", "d", 0o755, None),
    (b"lib/copy.py", "f", 0o644, b"x = 1\n"),  # the same content as util.py, from another source
    (b"lib/util.py", "f", 0o640, b"x = 1\n"),
    (b"link", "l", None, b"a.txt"),
    (b"link-to-cafe", "l", None, b"caf\xe9.txt"),  # a link whose text is not UTF-8
]


def make_tree(src):
    os.mkdir(src)
    for path, kind, mode, content in TREE:
        target = os.path.join(os.fsencode(src), path)
        if kind == "d":
            os.mkdir(target)
        elif kind == "f":
            with open(target, "wb") as handle:
                handle.write(content)
        else:
            os.symlink(content, target)
        if kind != "l":
            os.chmod(target, mode)
    for path, _, _, _ in reversed(TREE):  # children first: a directory's time is set after its entries are made
        os.utime(os.path.join(os.fsencode(src), path), (MTIME, MTIME), follow_symlinks=False)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)


class PrepareTest(Case):
    """The manifest of one pass over src/."""

    def prepared(self):
        make_tree(str(self.tmp / "src"))
        return sources.prepare(self.tmp / "src")

    def test_the_manifest_lists_each_member_as_the_archive_holds_it(self):
        prepared = self.prepared()
        document = json.loads(gzip.decompress(prepared.manifest))
        self.assertEqual(document["format"], 1)

        def f(path, data, x=False):
            return {"p": path, "t": "f", "h": sha(data), "s": len(data), "x": x}
        self.assertEqual(document["entries"], [
            {"p": ".progon-run", "t": "d"},
            f(".progon-run/history.bundle", b"# v2 git bundle\n"),
            f(".progon-run/runner.sh", b"#!/bin/sh\n# runner\n", x=True),
            f(".progon-run/since.patch", b"--- a/a.txt\n+++ b/a.txt\n"),
            {"p": ".progon-run/state", "t": "d"},
            f(".progon-run/state/mutants.json", b"{}\n"),
            f("a.txt", b"alpha\n"),
            {"p": "bin", "t": "d"},
            f("bin/run.sh", b"#!/bin/sh\necho run\n", x=True),
            {"pb": "Y2Fm6S50eHQ=", "t": "f", "h": sha(b"cafe\n"), "s": 5, "x": False},
            {"p": "empty", "t": "d"},
            {"p": "lib", "t": "d"},
            f("lib/copy.py", b"x = 1\n"),
            f("lib/util.py", b"x = 1\n"),
            {"p": "link", "t": "l", "l": "a.txt"},
            {"p": "link-to-cafe", "t": "l", "lb": "Y2Fm6S50eHQ="},
        ])
        self.assertEqual(prepared.files, 9)

    def test_a_file_shorter_than_its_member_is_refused_as_pack_refuses_it(self):
        make_tree(str(self.tmp / "src"))
        real = archive.entries

        def grown(src):  # the member says one byte more than the file holds when it is read
            for info, source in real(src):
                if info.name == "a.txt":
                    info.size += 1
                yield info, source
        with mock.patch.object(archive, "entries", grown), self.assertRaises(archive.ArchiveError) as caught:
            sources.prepare(self.tmp / "src")
        self.assertIn("a.txt", str(caught.exception))


class ExecuteBitTest(Case):
    """`x` of a manifest entry is the owner's execute bit, whatever the group's and the others' say."""

    def test_only_the_owner_execute_bit_makes_x(self):
        src = self.tmp / "modes"
        src.mkdir()
        for name, mode in (("others-x", 0o605), ("group-x", 0o610), ("owner-x", 0o700), ("all-x", 0o755)):
            (src / name).write_bytes(name.encode())
            (src / name).chmod(mode)
        prepared = sources.prepare(src)
        entries = json.loads(gzip.decompress(prepared.manifest))["entries"]
        self.assertEqual({entry["p"]: entry["x"] for entry in entries if entry["t"] == "f"},
                         {"others-x": False, "group-x": False, "owner-x": True, "all-x": True})


class ChooseTest(unittest.TestCase):
    """The way the sources take."""

    def test_the_source_store_only_with_the_feature_and_without_the_switch(self):
        offered = {"features": ["token_stdin", "source_store"]}
        cases = [
            ("no feature", {"features": ["token_stdin"]}, {}, ("archive", "no_feature")),
            ("no features at all", {}, {}, ("archive", "no_feature")),
            ("switched off", offered, {"PROGON_NO_SOURCE_STORE": "1"}, ("archive", "client_off")),
            ("0", offered, {"PROGON_NO_SOURCE_STORE": "0"}, ("source_store", None)),
            ("true", offered, {"PROGON_NO_SOURCE_STORE": "true"}, ("source_store", None)),
            ("empty", offered, {"PROGON_NO_SOURCE_STORE": ""}, ("source_store", None)),
            ("unset", offered, {}, ("source_store", None)),
        ]
        for label, reply, env, expected in cases:
            with self.subTest(label):
                self.assertEqual(sources.choose(reply, env), expected)


FILES = {"a.txt": b"alpha\n", "b.txt": b"beta\n", "c.txt": b"alpha\n", "d/e.txt": b"echo\n"}


def members(source):
    """[(name, type, bytes or None)] of an archive (a binary file) or, packed by archive.pack, of a tree (a path)."""
    if isinstance(source, Path):
        packed = io.BytesIO()
        archive.pack(source, packed)
        packed.seek(0)
        source = packed
    with tarfile.open(fileobj=source, mode="r:gz") as tar:
        return [(m.name, m.type, tar.extractfile(m).read() if m.isfile() else None) for m in tar]
FEATURES = ["token_stdin", "source_store"]


class ExchangeCase(Case):
    """A grant of a fake server on a clock the test moves, and src/ of four files (two with one content)."""

    def setUp(self):
        super().setUp()
        self.src = self.tmp / "src"
        for name, data in FILES.items():
            path = self.src / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.run_dir = self.tmp / "run"
        self.run_dir.mkdir()
        self.clock = Clock()
        # the budget's elapsed time on the same clock as the grant's, unless a test splits them
        patcher = mock.patch.object(sources, "monotonic", lambda: self.clock.time())
        patcher.start()
        self.addCleanup(patcher.stop)

    def grant(self, script, features=FEATURES, activation_seconds=900, acquire=None):
        acquired = ok(grant_id="g-1", token="tok", workdir=ROOT + "/runs/g-1",
                      activation_deadline="2026-12-15T10:00:00Z", features=features,
                      **({"activation_seconds": activation_seconds} if activation_seconds is not None else {}))
        script = dict({"upload": ok(files=4, bytes=21), "diagnostics": ok(grant_id="g-1", events=[])}, **script)
        self.transport = Transport(dict(script, acquire=acquire or acquired))
        srv = Server(self.transport, "h1", ROOT, "vm1", clock=self.clock.time)
        return srv.acquire(REQUEST)

    def send(self, grant, env=None, between=None, interrupt=None, offer=()):
        """(record, the members of src/ as the manifest was made of it) of one sending, `offer` the paths prepare
        offers; `between` runs once the manifest is made, before the first call."""
        expected, real = members(self.src), sources.prepare

        def prepare(src, offer=()):
            self.prepared = real(src, offer)
            if between is not None:
                between()
            return self.prepared
        with mock.patch.object(sources, "prepare", prepare), \
                mock.patch.object(sources.archive, "pack", wraps=archive.pack) as self.pack, \
                mock.patch.object(sources, "_pack_checked", wraps=sources._pack_checked) as self.checked:
            record = sources.send(grant, self.src, self.run_dir, interrupt=interrupt, env={} if env is None else env,
                                  offer=offer)
        return record, expected

    def recorded(self):
        return store.read_state(self.run_dir).get("upload")

    def assert_uploaded(self, expected):
        """`upload` went once, with the archive of src/ packed for it."""
        self.assertEqual(self.transport.commands().count("upload"), 1)
        token, body = self.transport.data("upload").split(b"\n", 1)
        self.assertEqual(token, b"tok")
        self.assertEqual(members(io.BytesIO(body)), expected)
        self.assertEqual(self.pack.call_count + self.checked.call_count, 1)

    def assert_not_packed(self):
        """No archive was packed: the store served the run."""
        self.pack.assert_not_called()
        self.checked.assert_not_called()


class ExchangeTest(ExchangeCase):
    """The new way: `source-ask`, then `source-put` with exactly what `need` names."""

    def test_the_put_sends_each_content_asked_for_once_in_its_order(self):
        need = [sha(b"echo\n"), sha(b"alpha\n"), sha(b"echo\n")]  # a repeat in need is sent once
        grant = self.grant({"source-ask": activation(action="need", op="0123456789abcdef", need=need,
                                                     need_bytes=11),
                            "source-put": activation(files=4, bytes=21, sent_files=2, sent_bytes=11)})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
        token, op, members = put_members(self.transport.data("source-put"))
        self.assertEqual((token, op), (b"tok", b"0123456789abcdef"))
        self.assertEqual(members, [(sha(b"echo\n"), b"echo\n"), (sha(b"alpha\n"), b"alpha\n")])
        expected = {"via": "source_store", "manifest_files": 4, "sent_files": 2, "sent_bytes": 11}
        self.assertEqual(record, expected)
        self.assertEqual(self.recorded(), expected)
        self.assert_not_packed()

    def test_the_manifest_goes_on_stdin_after_the_token(self):
        grant = self.grant({"source-ask": activation(action="none", op="0123456789abcdef"),
                            "source-put": activation(files=4, bytes=21, sent_files=0, sent_bytes=0)})
        sources.send(grant, self.src, self.run_dir, env={})
        self.assertEqual(self.transport.data("source-ask"), b"tok\n" + sources.prepare(self.src).manifest)

    def test_nothing_needed_sends_an_empty_put(self):
        grant = self.grant({"source-ask": activation(action="none", op="0123456789abcdef"),
                            "source-put": activation(files=4, bytes=21, sent_files=0, sent_bytes=0)})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
        self.assertEqual(put_members(self.transport.data("source-put"))[2], [])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 0, "sent_bytes": 0})
        self.assert_not_packed()

    def test_a_tree_published_already_needs_no_put(self):
        grant = self.grant({"source-ask": activation(action="published", files=4, bytes=21, sent_files=1,
                                                     sent_bytes=5)})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1, "sent_bytes": 5})
        self.assert_not_packed()

    def test_without_the_feature_or_with_the_switch_only_upload_goes(self):
        for label, features, env, reason in (("no feature", ["token_stdin"], {}, "no_feature"),
                                             ("switch", FEATURES, {"PROGON_NO_SOURCE_STORE": "1"}, "client_off")):
            with self.subTest(label):
                grant = self.grant({}, features=features, activation_seconds=None)
                record, data = self.send(grant, env=env)
                self.assertEqual(self.transport.commands(), ["acquire", "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": reason})
                self.assertEqual(self.recorded(), record)


NEED_ALPHA = activation(action="need", op="0123456789abcdef", need=[sha(b"alpha\n")], need_bytes=6)
PUT_DONE = activation(files=4, bytes=21, sent_files=1, sent_bytes=6)


class FallbackTest(ExchangeCase):
    """What `upload` survives ends the new way in `upload` of the same archive on the same grant."""

    def test_each_survivable_failure_ends_in_upload_with_its_reason(self):
        cases = [
            # (label, script, the calls before upload, the record)
            ("ask: ssh", {"source-ask": SSH_DOWN}, ["source-ask"], ("fallback", "ssh_failed")),
            ("ask: timeout", {"source-ask": TIMEOUT}, ["source-ask"], ("fallback", "call_timeout")),
            ("ask: unreadable", {"source-ask": UNREADABLE}, ["source-ask"], ("fallback", "bad_reply")),
            ("ask: store unusable", {"source-ask": fail("source_store_unavailable", 12)}, ["source-ask"],
             ("fallback", "source_store_unavailable")),
            ("ask: store disabled", {"source-ask": fail("source_store_disabled")}, ["source-ask"],
             ("fallback", "source_store_disabled")),
            ("put: stale", {"source-ask": NEED_ALPHA, "source-put": fail("source_stale", stream=True)},
             ["source-ask", "source-put"], ("fallback", "source_stale")),
            ("put: store unusable", {"source-ask": NEED_ALPHA,
                                     "source-put": fail("source_store_unavailable", 12, stream=True)},
             ["source-ask", "source-put"], ("fallback", "source_store_unavailable")),
        ]
        cases += [("archive: " + reason, {"source-ask": activation(action="archive", reason=reason)}, ["source-ask"],
                   (reason, None)) for reason in ("miss", "manifest", "ledger", "promised")]
        cases += [("put: %s twice" % code, {"source-ask": NEED_ALPHA, "source-put": fail(code, stream=True)},
                   ["source-ask", "source-put", "source-ask", "source-put"], ("fallback", code))
                  for code in ("source_missing", "source_mismatch")]
        for label, script, calls, (reason, code) in cases:
            with self.subTest(label):
                grant = self.grant(script)
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire"] + calls + ["upload"])
                self.assert_uploaded(data)
                expected = {"via": "archive", "reason": reason}
                if code is not None:
                    expected["code"] = code
                self.assertEqual(record, expected)  # no counts of the attempt that failed
                self.assertEqual(self.recorded(), expected)

    def test_a_missing_content_once_is_sent_again_with_a_new_ask(self):
        grant = self.grant({"source-ask": NEED_ALPHA,
                            "source-put": [fail("source_missing", stream=True), PUT_DONE]})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask",
                                                     "source-put"])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1, "sent_bytes": 6})

    def assert_refused_changed(self, grant, change, calls):
        """src/ changed by `change` once the manifest was made: the snapshot stage fails, no archive of the changed
        tree goes up, the calls sent are `calls`."""
        refused = "changed since the manifest|a member of its manifest is gone"
        with self.assertRaisesRegex(archive.ArchiveError, refused):
            self.send(grant, between=change)
        self.assertEqual(self.transport.commands(), ["acquire"] + calls)
        self.assertIsNone(self.recorded())

    def test_a_directory_made_a_link_after_the_manifest_fails_the_snapshot(self):
        # d/ replaced by a link to a copy of itself: the content is the same, but it is no longer the tree's path
        def relink():
            shutil.copytree(self.src / "d", self.src / "d-copy")
            os.rename(self.src / "d", self.src / "d-old")
            os.symlink("d-copy", self.src / "d")
        grant = self.grant({"source-ask": activation(action="need", op="0123456789abcdef", need=[sha(b"echo\n")],
                                                     need_bytes=5), "source-put": PUT_DONE})
        self.assert_refused_changed(grant, relink, ["source-ask"])

    def test_a_file_changed_after_the_manifest_fails_the_snapshot(self):
        for label, data in (("same size", b"ALPHA\n"), ("another size", b"alpha!\n")):
            with self.subTest(label):
                grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})
                self.assert_refused_changed(grant, lambda: (self.src / "a.txt").write_bytes(data), ["source-ask"])
                (self.src / "a.txt").write_bytes(b"alpha\n")

    def test_a_tree_changed_where_no_call_reads_it_fails_the_snapshot_when_upload_goes(self):
        # the store fails for a reason of its own; src/ changed meanwhile in a file the put does not read (b.txt), or
        # lost one, or gained one: the archive is checked against the manifest as it is packed
        unusable = {"source-ask": fail("source_store_unavailable", 12)}
        for label, change in (("changed", lambda: (self.src / "b.txt").write_bytes(b"BETA\n")),
                              ("removed", lambda: os.unlink(self.src / "b.txt")),
                              ("added", lambda: (self.src / "z.txt").write_bytes(b"new\n"))):
            with self.subTest(label):
                self.assert_refused_changed(self.grant(unusable), change, ["source-ask"])
                (self.src / "b.txt").write_bytes(b"beta\n")
                if (self.src / "z.txt").exists():
                    os.unlink(self.src / "z.txt")

    def test_an_unchanged_tree_goes_up_whole_after_the_store_fails(self):
        grant = self.grant({"source-ask": fail("source_store_unavailable", 12)})
        record, data = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
        self.assert_uploaded(data)
        self.assertEqual(self.checked.call_count, 1)  # checked against the manifest as it was packed
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "source_store_unavailable"})


FATAL = ["grant_expired", "grant_released", "grant_started", "cleanup_pending", "unknown_grant", "invalid_credential",
         "ownership_mismatch", "unsafe_path", "unsafe_archive", "upload_too_large", "client_outdated"]


class FatalTest(ExchangeCase):
    """What `upload` would not survive either is raised, without `upload`."""

    def test_a_fatal_code_of_either_command_raises_it_without_upload(self):
        for code in FATAL:
            for where, script, calls in (
                    ("ask", {"source-ask": fail(code, 3)}, ["source-ask"]),
                    ("put", {"source-ask": NEED_ALPHA, "source-put": fail(code, 3, stream=True)},
                     ["source-ask", "source-put"])):
                with self.subTest(code=code, where=where):
                    grant = self.grant(script)
                    with self.assertRaises(ServerError) as caught:
                        self.send(grant)
                    self.assertEqual(caught.exception.code, code)
                    if code == "client_outdated":
                        self.assertIsInstance(caught.exception, ClientOutdated)
                    self.assertEqual(self.transport.commands(), ["acquire"] + calls)
                    self.assertIsNone(self.recorded())

    def test_an_interrupt_stops_the_sending_without_upload(self):
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})

        def interrupted(*arguments, **keywords):
            raise server.Interrupted()
        with mock.patch.object(self.transport, "run", interrupted), self.assertRaises(server.Interrupted):
            self.send(grant)
        self.assertIsNone(self.recorded())


class LostAnswerTest(ExchangeCase):
    """A `source-put` whose outcome is unknown is followed by exactly one `source-ask` with the same manifest."""

    def test_a_published_tree_goes_on_with_its_counts(self):
        for label, lost in (("ssh", SSH_DOWN), ("timeout", TIMEOUT), ("unreadable", UNREADABLE)):
            with self.subTest(label):
                published = activation(action="published", files=4, bytes=21, sent_files=1, sent_bytes=6)
                grant = self.grant({"source-ask": [NEED_ALPHA, published], "source-put": lost})
                record, _ = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask"])
                asks = [data for name, data, _ in self.transport.calls if name == "source-ask"]
                self.assertEqual(asks[0], asks[1])  # the same manifest
                self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1,
                                          "sent_bytes": 6})

    def test_any_other_answer_of_the_check_ends_in_upload(self):
        for label, check in (("need", NEED_ALPHA), ("none", activation(action="none", op="fedcba9876543210")),
                             ("archive", activation(action="archive", reason="miss")),
                             ("an error", fail("source_store_unavailable", 12))):
            with self.subTest(label):
                grant = self.grant({"source-ask": [NEED_ALPHA, check], "source-put": TIMEOUT})
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(),
                                 ["acquire", "source-ask", "source-put", "source-ask", "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "call_timeout"})

    def test_a_lost_publication_check_is_retried_without_reuploading_the_tree(self):
        published = activation(action="published", files=4, bytes=21, sent_files=1, sent_bytes=6)
        cases = [
            ("put", FEATURES, {"source-ask": [NEED_ALPHA, SSH_DOWN, published], "source-put": TIMEOUT},
             ["acquire", "source-ask", "source-put", "source-ask", "source-ask"]),
            ("publishing ask", FEATURES + ["source_publish"], {"source-ask": [TIMEOUT, SSH_DOWN, published]},
             ["acquire", "source-ask", "source-ask", "source-ask"]),
        ]
        for label, features, script, commands in cases:
            with self.subTest(label):
                grant = self.grant(script, features=features)
                record, _ = self.send(grant)
                self.assertEqual(self.transport.commands(), commands)
                self.assertEqual(self.transport.data("source-ask", -2), self.transport.data("source-ask", -1))
                self.assertFalse(any("--publish" in args for name, args in self.transport.arguments[-2:]))
                self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1,
                                          "sent_bytes": 6})
                self.assert_not_packed()


class BudgetTest(ExchangeCase):
    """The calls of the new way stay within 780 s."""

    def test_a_check_after_the_second_put_fits_the_budget(self):
        grant = self.grant({"source-ask": [NEED_ALPHA, NEED_ALPHA, activation(action="none", op="0123456789abcdef")],
                            "source-put": [fail("source_missing", stream=True), TIMEOUT]})
        self.send(grant)
        calls = [(name, timeout) for name, _, timeout in self.transport.calls if name.startswith("source-")]
        self.assertEqual(calls, [("source-ask", 60), ("source-put", 300), ("source-ask", 60), ("source-put", 300),
                                 ("source-ask", 60)])
        self.assertLessEqual(sum(timeout for _, timeout in calls), 780)
        self.assertEqual(self.transport.commands()[-1], "upload")
        self.assertEqual((server.TIMEOUTS["source-ask"], server.TIMEOUTS["source-put"]), (60, 300))

    def test_a_lost_check_is_not_retried_without_time_for_the_call_and_archive(self):
        for label, elapsed, activation_seconds in (("budget", 721, 3600), ("deadline", 300, 400)):
            with self.subTest(label):
                self.clock = Clock()

                def lost_check():
                    self.clock.now += elapsed
                    return SSH_DOWN

                need = activation(action="need", op="0123456789abcdef", need=[sha(b"alpha\n")], need_bytes=6,
                                  activation_seconds=activation_seconds)
                grant = self.grant({"source-ask": [need, lost_check], "source-put": TIMEOUT},
                                   activation_seconds=activation_seconds)
                record, expected = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask",
                                                            "upload"])
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "call_timeout"})
                self.assert_uploaded(expected)

    def test_the_time_the_calls_took_counts_against_the_budget(self):
        # a put that takes 500 s: one more ask fits (500 + 60 <= 780), one more put does not (560 + 300 > 780)
        def slow_missing():
            self.clock.now += 500
            return fail("source_missing", stream=True)
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": [slow_missing, PUT_DONE]})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask", "upload"])
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "activation_deadline"})

    def test_the_budget_counts_monotonic_time_whatever_the_wall_clock_does(self):
        # the put takes 500 s while the wall clock is set back 60 s: 440 s of wall time pass, 500 s of monotonic
        # time; one more ask fits (500 + 60), one more put does not (560 + 300 > 780) though the wall clock says 500
        steady = Clock()
        patcher = mock.patch.object(sources, "monotonic", steady.time)
        patcher.start()
        self.addCleanup(patcher.stop)

        def slow_missing():
            steady.now += 500
            self.clock.now += 440
            return fail("source_missing", stream=True)
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": [slow_missing, PUT_DONE]}, activation_seconds=3600)
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask", "upload"])
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "activation_deadline"})


PUBLISHING = FEATURES + ["source_publish"]
PUBLISHED = activation(action="published", op="0123456789abcdef", files=4, bytes=21, sent_files=0, sent_bytes=0)


class PublishTest(ExchangeCase):
    """A server that names `source_publish`: `source-ask --publish` publishes a tree whose contents its store holds
    all, so one call serves the run; the rest goes on as without it."""

    def asks(self):
        """(its `--publish`, if any, timeout) of each `source-ask`."""
        timeouts = [timeout for name, _, timeout in self.transport.calls if name == "source-ask"]
        flags = [tuple(a for a in args if a == "--publish") for name, args in self.transport.arguments
                 if name == "source-ask"]
        return list(zip(flags, timeouts))

    def test_a_store_that_holds_every_content_takes_one_call(self):
        grant = self.grant({"source-ask": PUBLISHED}, features=PUBLISHING)
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
        self.assertEqual(self.asks(), [(("--publish",), 300)])
        expected = {"via": "source_store", "manifest_files": 4, "sent_files": 0, "sent_bytes": 0}
        self.assertEqual(record, expected)
        self.assertEqual(self.recorded(), expected)
        self.assert_not_packed()

    def test_contents_the_store_lacks_still_go_with_a_put(self):
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE}, features=PUBLISHING)
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1, "sent_bytes": 6})

    def ask_input(self, index=-1):
        """(manifest bytes, the offered [(name, bytes)]) of a `source-ask`'s stdin after its token line."""
        token, body = self.transport.data("source-ask", index).split(b"\n", 1)
        self.assertEqual(token, b"tok")
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        decompressor.decompress(body)
        rest = decompressor.unused_data
        manifest = body[:len(body) - len(rest)]
        if not rest:
            return manifest, []
        with tarfile.open(fileobj=io.BytesIO(rest), mode="r:gz") as tar:
            return manifest, [(member.name, tar.extractfile(member).read()) for member in tar]

    def test_the_offered_contents_follow_the_manifest_of_a_publishing_ask(self):
        grant = self.grant({"source-ask": activation(action="published", op="0123456789abcdef", files=4, bytes=21,
                                                     sent_files=1, sent_bytes=5)}, features=PUBLISHING)
        record, _ = self.send(grant, offer=["d/e.txt", "a.txt", "c.txt", "absent.txt"])
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
        manifest, offered = self.ask_input()
        self.assertEqual(manifest, sources.prepare(self.src).manifest)
        # one member per content (a.txt and c.txt hold one), in the order of the tree, a path not in it left out
        self.assertEqual(offered, [(sha(b"alpha\n"), b"alpha\n"), (sha(b"echo\n"), b"echo\n")])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1, "sent_bytes": 5})
        self.assert_not_packed()

    def test_a_plain_ask_offers_nothing(self):
        for label, features, script in (
                ("no feature", FEATURES, {"source-ask": activation(action="none", op="0123456789abcdef"),
                                          "source-put": PUT_DONE}),
                ("the check after a lost put", PUBLISHING, {"source-ask": [NEED_ALPHA, PUBLISHED],
                                                            "source-put": TIMEOUT})):
            with self.subTest(label):
                grant = self.grant(script, features=features)
                record, _ = self.send(grant, offer=["d/e.txt"])
                self.assertEqual(record["via"], "source_store")
                self.assertEqual(self.ask_input()[1], [])

    def test_an_offered_file_changed_since_the_manifest_fails_the_snapshot(self):
        grant = self.grant({"source-ask": PUBLISHED}, features=PUBLISHING)
        with self.assertRaisesRegex(archive.ArchiveError, "d/e.txt: changed since the manifest"):
            self.send(grant, offer=["d/e.txt"], between=lambda: (self.src / "d/e.txt").write_bytes(b"ECHO\n"))
        self.assertEqual(self.transport.commands(), ["acquire"])

    def test_an_offer_that_cannot_be_read_ends_in_upload(self):
        grant = self.grant({"source-ask": PUBLISHED}, features=PUBLISHING)
        real, opened = sources.links.Tree.open, []

        def once(tree, parts):  # the first file opened after the manifest: the offered one
            opened.append(parts)
            if len(opened) == 1:
                raise PermissionError(13, "denied")
            return real(tree, parts)
        denied = mock.patch.object(sources.links.Tree, "open", autospec=True, side_effect=once)
        try:
            record, data = self.send(grant, offer=["d/e.txt"], between=denied.start)
        finally:
            denied.stop()
        self.assertEqual(opened[0], ("d", "e.txt"))
        self.assertEqual(self.transport.commands(), ["acquire", "upload"])
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "client_io"})
        self.assert_uploaded(data)

    def test_a_server_without_the_feature_gets_the_plain_ask(self):
        grant = self.grant({"source-ask": activation(action="none", op="0123456789abcdef"),
                            "source-put": activation(files=4, bytes=21, sent_files=0, sent_bytes=0)})
        record, _ = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
        self.assertEqual(self.asks(), [((), 60)])
        self.assertEqual(record["via"], "source_store")

    def test_a_missing_content_once_is_asked_again(self):
        for label, second, calls in (("published", PUBLISHED, ["source-ask", "source-ask"]),
                                     ("then needed", NEED_ALPHA, ["source-ask", "source-ask", "source-put"])):
            with self.subTest(label):
                grant = self.grant({"source-ask": [fail("source_missing"), second], "source-put": PUT_DONE},
                                   features=PUBLISHING)
                record, _ = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire"] + calls)
                self.assertEqual(record["via"], "source_store")
                self.assertEqual([args for args, _ in self.asks()], [("--publish",), ("--publish",)])

    def test_what_upload_survives_ends_in_upload(self):
        cases = [
            ("missing twice", {"source-ask": fail("source_missing")}, ["source-ask", "source-ask"],
             "source_missing"),
            ("missing, then a put missing", {"source-ask": [fail("source_mismatch"), NEED_ALPHA],
                                             "source-put": fail("source_missing", stream=True)},
             ["source-ask", "source-ask", "source-put"], "source_missing"),
            ("stale", {"source-ask": fail("source_stale")}, ["source-ask"], "source_stale"),
            ("store unusable", {"source-ask": fail("source_store_unavailable", 12)}, ["source-ask"],
             "source_store_unavailable"),
        ]
        for label, script, calls, code in cases:
            with self.subTest(label):
                grant = self.grant(script, features=PUBLISHING)
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire"] + calls + ["upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": code})

    def test_an_ask_without_an_answer_is_checked_with_a_plain_ask(self):
        lost = [("ssh", SSH_DOWN, "ssh_failed"), ("timeout", TIMEOUT, "call_timeout"),
                ("unreadable", UNREADABLE, "bad_reply"), ("published without its counts",
                                                          activation(action="published"), "bad_reply")]
        published = activation(action="published", files=4, bytes=21, sent_files=0, sent_bytes=0)
        for label, reply, code in lost:
            with self.subTest(label, check="published"):
                grant = self.grant({"source-ask": [reply, published]}, features=PUBLISHING)
                record, _ = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-ask"])
                self.assertEqual(self.asks(), [(("--publish",), 300), ((), 60)])
                self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 0,
                                          "sent_bytes": 0})
            with self.subTest(label, check="not published"):
                grant = self.grant({"source-ask": [reply, NEED_ALPHA]}, features=PUBLISHING)
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-ask", "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": code})

    def test_a_fatal_code_is_raised_without_upload(self):
        for code in FATAL:
            with self.subTest(code):
                grant = self.grant({"source-ask": fail(code, 3)}, features=PUBLISHING)
                with self.assertRaises(ServerError) as caught:
                    self.send(grant)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
                self.assertIsNone(self.recorded())

    def test_a_publishing_ask_begins_only_with_the_time_of_a_put_left(self):
        # 300 s for the ask and 60 s for upload: with 359 s left before the deadline it does not begin
        for seconds, asked in ((359, False), (360, True)):
            with self.subTest(seconds=seconds):
                grant = self.grant({"source-ask": PUBLISHED}, features=PUBLISHING, activation_seconds=seconds)
                record, _ = self.send(grant)
                if asked:
                    self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
                else:
                    self.assertEqual(self.transport.commands(), ["acquire", "upload"])
                    self.assertEqual(record["code"], "activation_deadline")


class DeadlineTest(ExchangeCase):
    """A call begins only while the deadline, counted from the sending of the last call that renewed it, leaves its
    timeout and 60 s for `upload`."""

    def slow(self, seconds, reply):
        def answer():
            self.clock.now += seconds
            return reply
        return answer

    def test_the_deadline_counts_from_the_sending_of_the_acquire(self):
        grant = self.grant({}, activation_seconds=400, acquire=self.slow(10, ok(
            grant_id="g-1", token="tok", workdir=ROOT, activation_deadline="x", features=FEATURES,
            activation_seconds=400)))
        self.assertEqual(grant.activation_deadline, 10400)

    def test_a_slow_answer_leaves_no_time_for_the_put(self):
        replies = {"need": NEED_ALPHA, "none": activation(action="none", op="0123456789abcdef")}
        for action, reply in replies.items():
            for hold in (False, True):
                for seconds, put in ((50, False), (30, True)):  # 400 - 50 < 300 + 60 <= 400 - 30
                    with self.subTest(action=action, hold=hold, seconds=seconds):
                        self.clock.now = 10000.0
                        answered = list(reply)
                        answered[1] = json.dumps(dict(json.loads(reply[1]), activation_seconds=400)).encode()
                        grant = self.grant({"source-ask": self.slow(seconds, tuple(answered)),
                                            "source-put": PUT_DONE}, activation_seconds=400)
                        if hold:
                            srv = types.SimpleNamespace(label="vm1", host="u@h1", root=ROOT)
                            held = debts.Hold.open(self.tmp / ("home-%s-%d" % (action, seconds)), srv, grant,
                                                   "r", "agent", now=self.clock.time)
                            self.addCleanup(held.owe)
                        record, _ = self.send(grant)
                        if put:
                            self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
                        else:
                            self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
                            self.assertEqual(record, {"via": "archive", "reason": "fallback",
                                                      "code": "activation_deadline"})

    def test_no_ask_begins_without_its_time_and_the_entry_of_upload(self):
        for seconds, asked in ((119, False), (120, True)):
            with self.subTest(seconds=seconds):
                grant = self.grant({"source-ask": activation(action="published", files=4, bytes=21, sent_files=0,
                                                             sent_bytes=0)}, activation_seconds=seconds)
                record, _ = self.send(grant)
                if asked:
                    self.assertEqual(self.transport.commands(), ["acquire", "source-ask"])
                else:
                    self.assertEqual(self.transport.commands(), ["acquire", "upload"])
                    self.assertEqual(record["code"], "activation_deadline")


class RecordAfterLostAnswersTest(ExchangeCase):
    """When the put's and the check's answers are lost and `upload` fails, the grant's diagnostics names the way its
    tree was published; without it, `unknown`."""

    def test_the_record_takes_the_way_from_diagnostics(self):
        cases = [
            ("published by the put", ok(grant_id="g-1", uploaded={"via": "source_store", "files": 4}), "source_store"),
            ("no field", ok(grant_id="g-1", events=[]), "unknown"),
            ("no answer", SSH_DOWN, "unknown"),
        ]
        for label, diagnostics, via in cases:
            with self.subTest(label):
                grant = self.grant({"source-ask": [NEED_ALPHA, SSH_DOWN], "source-put": SSH_DOWN,
                                    "upload": fail("upload_refused", 12, stream=True), "diagnostics": diagnostics})
                with self.assertRaises(ServerError) as caught:
                    self.send(grant)
                self.assertEqual(caught.exception.code, "upload_refused")
                self.assertEqual(self.transport.commands(),
                                 ["acquire", "source-ask", "source-put", "source-ask", "source-ask", "upload",
                                  "diagnostics"])
                self.assertEqual(self.recorded(), {"via": via})

    def test_a_put_answered_without_its_counts_is_an_unknown_outcome_too(self):
        # the answer says nothing of what was published: when the check and `upload` fail, diagnostics tells the way
        grant = self.grant({"source-ask": [NEED_ALPHA, SSH_DOWN], "source-put": activation(),
                            "upload": fail("upload_refused", 12, stream=True),
                            "diagnostics": ok(grant_id="g-1", uploaded={"via": "source_store", "files": 4})})
        with self.assertRaises(ServerError) as caught:
            self.send(grant)
        self.assertEqual(caught.exception.code, "upload_refused")
        self.assertEqual(self.transport.commands(),
                         ["acquire", "source-ask", "source-put", "source-ask", "source-ask", "upload", "diagnostics"])
        self.assertEqual(self.recorded(), {"via": "source_store"})



class RecordWithoutLostAnswersTest(ExchangeCase):
    """A failed `upload` with no `source-put` left without an answer: nothing is recorded and diagnostics is not
    asked, by the archive's way and after a fallback alike."""

    def test_a_failed_upload_records_nothing(self):
        cases = [
            ("the archive's way", FEATURES[:1], {}, ["acquire", "upload"]),
            ("after a miss", FEATURES, {"source-ask": activation(action="archive", reason="miss")},
             ["acquire", "source-ask", "upload"]),
            ("after a refused put", FEATURES, {"source-ask": NEED_ALPHA,
                                               "source-put": fail("source_stale", stream=True)},
             ["acquire", "source-ask", "source-put", "upload"]),
        ]
        for label, features, script, calls in cases:
            with self.subTest(label):
                grant = self.grant(dict(script, upload=fail("upload_refused", 12, stream=True)), features=features)
                with self.assertRaises(ServerError) as caught:
                    self.send(grant)
                self.assertEqual(caught.exception.code, "upload_refused")
                self.assertEqual(self.transport.commands(), calls)
                self.assertIsNone(self.recorded())


class InterruptTest(ExchangeCase):
    """Every call of a sending is given the caller's interrupt, whichever way it goes."""

    def test_each_call_takes_the_interrupt(self):
        cases = [
            ("the store", FEATURES, {"source-ask": NEED_ALPHA, "source-put": PUT_DONE},
             ["source-ask", "source-put"]),
            ("the archive's way", FEATURES[:1], {}, ["upload"]),
            ("a fallback", FEATURES, {"source-ask": fail("source_store_unavailable", 12)}, ["source-ask", "upload"]),
            ("a check after a lost put", FEATURES, {"source-ask": [NEED_ALPHA, SSH_DOWN], "source-put": SSH_DOWN},
             ["source-ask", "source-put", "source-ask", "source-ask", "upload"]),
        ]
        for label, features, script, calls in cases:
            with self.subTest(label):
                grant = self.grant(script, features=features)
                interrupt = mock.Mock(return_value=False)
                self.send(grant, interrupt=interrupt)
                self.assertEqual(self.transport.interrupts[1:], [(command, interrupt) for command in calls])


class LocalFile:
    """A temporary file for the contents of a `source-put` whose `failing` method (flush, seek, close) fails as a
    full disk does; the rest is the real file's."""

    def __init__(self, real, failing):
        self.real, self.failing = real, failing

    def __getattr__(self, name):
        if name == self.failing:
            def fail(*args, **kwargs):
                if name == "close":
                    self.real.close()
                raise OSError(28, "No space left on device")
            return fail
        return getattr(self.real, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def first_then_real(factory):
    """A stand-in for TemporaryFile whose first call is `factory`'s (the contents of the `source-put`) and every later
    one the real file (the archive of `upload`)."""
    real, calls = tempfile.TemporaryFile, []

    def make(**kwargs):
        calls.append(kwargs)
        return factory(**kwargs) if len(calls) == 1 else real(**kwargs)
    return make


class LocalFailureTest(ExchangeCase):
    """A local failure while the contents of a `source-put` are put together: one `upload` of the archive on the same
    grant, recorded `client_io`; closing the file loses no answer."""

    def send_with(self, grant, factory):
        """`send` with `factory` in place of TemporaryFile from after the manifest is prepared until the send ends."""
        patcher = mock.patch.object(sources.tempfile, "TemporaryFile", factory)
        try:
            return self.send(grant, between=patcher.start)
        finally:
            patcher.stop()

    def test_a_temporary_file_that_cannot_be_made_or_written_ends_in_upload(self):
        real = tempfile.TemporaryFile

        def unmade(**kwargs):
            raise OSError(28, "No space left on device")
        cases = [("made", first_then_real(unmade)),
                 ("flushed", first_then_real(lambda **kwargs: LocalFile(real(**kwargs), "flush"))),
                 ("read back", first_then_real(lambda **kwargs: LocalFile(real(**kwargs), "seek")))]
        for label, factory in cases:
            with self.subTest(label):
                grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})
                record, data = self.send_with(grant, factory)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "client_io"})
                self.assertEqual(self.recorded(), record)

    def test_the_contents_are_written_in_the_run_directory(self):
        real, places = tempfile.TemporaryFile, []

        def factory(**kwargs):
            places.append(kwargs.get("dir"))
            return real(**kwargs)
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})
        record, _ = self.send_with(grant, factory)
        self.assertEqual(record["via"], "source_store")
        self.assertEqual(places, [self.run_dir])

    def test_a_file_that_cannot_be_closed_keeps_the_answer(self):
        real = tempfile.TemporaryFile
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})
        record, _ = self.send_with(grant, lambda **kwargs: LocalFile(real(**kwargs), "close"))
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put"])
        self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1, "sent_bytes": 6})


class DeadlineWhileReadingTest(ExchangeCase):
    """The deadline is kept while the contents of a `source-put` are read: time that reading takes counts, and
    `upload` still enters with its 60 s left."""

    def test_reading_that_takes_the_time_left_ends_in_upload_before_the_line(self):
        real = sources._Hashing.read

        def slow(reader, size=-1):
            self.clock.now += 600  # a read of the contents takes 600 s of the clock: 300 s are left after it
            return real(reader, size)
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE})
        patcher = mock.patch.object(sources._Hashing, "read", slow)  # after prepare, which reads through it too
        try:
            record, data = self.send(grant, between=patcher.start)
        finally:
            patcher.stop()
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
        self.assert_uploaded(data)
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "activation_deadline"})
        # the ask was sent at 10000: its deadline is 10900, and upload entered at least 60 s before it
        self.assertEqual(grant.sent, 10600)
        self.assertGreaterEqual(10900 - grant.sent, sources.UPLOAD_ENTRY_SECONDS)

    def test_the_read_after_the_line_does_not_begin(self):
        # two contents: the first read takes 600 s, so the second may not begin; `upload` enters at once
        real, reads = sources._Hashing.read, []

        def slow(reader, size=-1):
            reads.append(size)
            self.clock.now += 600
            return real(reader, size)
        need = activation(action="need", op="0123456789abcdef", need=[sha(b"alpha\n"), sha(b"beta\n")],
                          need_bytes=11)
        grant = self.grant({"source-ask": need, "source-put": PUT_DONE})
        patcher = mock.patch.object(sources._Hashing, "read", slow)
        try:
            record, _ = self.send(grant, between=patcher.start)
        finally:
            patcher.stop()
        self.assertEqual(len(reads), 1)
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "activation_deadline"})
        self.assertEqual(grant.sent, 10600)

    def test_a_grant_without_a_known_span_sends_no_ask(self):
        # the acquire named the store but no `activation_seconds`: the deadline cannot be told, `upload` goes
        grant = self.grant({"source-ask": NEED_ALPHA, "source-put": PUT_DONE}, activation_seconds=None)
        record, data = self.send(grant)
        self.assertEqual(self.transport.commands(), ["acquire", "upload"])
        self.assert_uploaded(data)
        self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "activation_deadline"})

    def test_no_contents_are_read_when_the_put_cannot_begin(self):
        def ask():
            self.clock.now += 541  # the ask answers with less than 300 + 60 s left
            return NEED_ALPHA
        grant = self.grant({"source-ask": ask, "source-put": PUT_DONE})
        with mock.patch.object(sources._Exchange, "_contents") as contents:
            record, _ = self.send(grant)
        contents.assert_not_called()
        self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
        self.assertEqual(record["code"], "activation_deadline")


class ReplyFieldsTest(ExchangeCase):
    """A reply the client cannot act on, though it is JSON with `ok`: the fields of its action (protocol §3)."""

    def test_an_ask_without_the_fields_of_its_action_is_a_bad_reply(self):
        cases = [
            ("no action", activation()),
            ("an action not known", activation(action="later", op="0123456789abcdef")),
            ("none without op", activation(action="none")),
            ("need without its list", activation(action="need", op="0123456789abcdef", need_bytes=6)),
            ("need with a list of numbers", activation(action="need", op="0123456789abcdef", need=[1], need_bytes=6)),
            ("need without need_bytes", activation(action="need", op="0123456789abcdef", need=[sha(b"alpha\n")])),
            ("need_bytes that is a text", activation(action="need", op="0123456789abcdef", need=[sha(b"alpha\n")],
                                                     need_bytes="6")),
            ("archive without a reason", activation(action="archive")),
            ("published without its counts", activation(action="published", op="0123456789abcdef")),
            ("published with a count that is a text", activation(action="published", files=4, bytes=21,
                                                                 sent_files="1", sent_bytes=6)),
            ("published with a count that is true", activation(action="published", files=4, bytes=21,
                                                               sent_files=True, sent_bytes=6)),
            # what the put would send: an op that is not one line, a content the manifest does not list
            ("an op of two lines", activation(action="none", op="0123\n4567")),
            ("need of a content not in the manifest", activation(action="need", op="0123456789abcdef",
                                                                 need=[sha(b"alpha\n"), sha(b"other\n")],
                                                                 need_bytes=12)),
        ]
        for label, reply in cases:
            with self.subTest(label):
                grant = self.grant({"source-ask": reply})
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "bad_reply"})

    def test_a_put_without_the_published_counts_is_checked_as_an_unknown_outcome(self):
        published = activation(action="published", files=4, bytes=21, sent_files=1, sent_bytes=6)
        for label, reply in (("ok alone", activation()), ("a count missing", activation(files=4, bytes=21,
                                                                                       sent_files=1)),
                             ("a count that is a text", activation(files=4, bytes="21", sent_files=1, sent_bytes=6))):
            with self.subTest(label, check="published"):
                grant = self.grant({"source-ask": [NEED_ALPHA, published], "source-put": reply})
                record, _ = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask"])
                self.assertEqual(self.transport.data("source-ask", 0), self.transport.data("source-ask", 1))
                self.assertEqual(record, {"via": "source_store", "manifest_files": 4, "sent_files": 1,
                                          "sent_bytes": 6})
            with self.subTest(label, check="not published"):
                grant = self.grant({"source-ask": [NEED_ALPHA, NEED_ALPHA], "source-put": reply})
                record, data = self.send(grant)
                self.assertEqual(self.transport.commands(), ["acquire", "source-ask", "source-put", "source-ask",
                                                             "upload"])
                self.assert_uploaded(data)
                self.assertEqual(record, {"via": "archive", "reason": "fallback", "code": "bad_reply"})


class RefreshTest(unittest.TestCase):
    """What the grant's deadline counts from: only calls the server refreshes activation with (protocol §2, §3)."""

    def setUp(self):
        self.clock = Clock()

    def server(self, script):
        self.transport = Transport(script)
        return Server(self.transport, "h1", ROOT, "vm1", clock=self.clock.time)

    def acquired(self):
        return ok(grant_id="g-1", token="tok", workdir=ROOT + "/runs/g-1", activation_deadline="d",
                  features=FEATURES, activation_seconds=900)

    def test_the_span_is_the_one_the_last_refreshing_answer_gave(self):
        srv = self.server({"acquire": ok(grant_id="g-1", token="tok", workdir=ROOT + "/runs/g-1",
                                         activation_deadline="d", features=FEATURES, activation_seconds=1),
                           "upload": activation(files=4, bytes=21, activation_seconds=300)})
        grant = srv.acquire(REQUEST)
        self.assertEqual(grant.activation_deadline, 10001)  # 1 s is a span: the least the protocol allows
        self.clock.now += 50
        grant.upload(b"archive")
        self.assertEqual(grant.activation_deadline, 10350)  # sent at 10050, with the span its answer gave

    def test_an_acquire_repeated_after_a_lost_answer_counts_from_the_first_sending(self):
        srv = self.server({"acquire": [TIMEOUT, self.acquired()]})
        with self.assertRaises(ServerError):
            srv.acquire(REQUEST)
        self.clock.now += 120  # the same request again: it may be the replay of the grant the first call made
        grant = srv.acquire(REQUEST)
        self.assertEqual((grant.refreshed, grant.activation_deadline), (10000, 10900))
        # another request key on the same server counts from its own sending
        self.clock.now += 30
        other = srv.acquire(dict(REQUEST, request_key="run-2"))
        self.assertEqual(other.refreshed, 10150)

    def test_only_the_heartbeats_of_an_image_stage_move_the_deadline(self):
        script = {"acquire": self.acquired()}
        srv = self.server(script)
        grant = srv.acquire(REQUEST)
        steps = [
            # (the call, its reply, whether it moves the deadline)
            (lambda: grant.image_build_begin({}), ok(stage_id="s-1", state="running", need=[]), True),
            (lambda: grant.image_build_context("sha256:" + "1" * 64, b"tree"), ok(tree="t", stored=True), True),
            (lambda: grant.image_build_poll(5, 0), ok(state="running"), True),
            (lambda: grant.image_build_poll(5, 0), ok(state="succeeded", outcome={}), False),
            (lambda: grant.image_build_log("base", 0), ok(folder="base", offset=0, data="", complete=True), False),
            (lambda: grant.image_build_cancel(), ok(state="cancelled"), False),
        ]
        for index, (call, reply, moves) in enumerate(steps):
            with self.subTest(index, reply=reply[1]):
                self.clock.now += 100
                before = grant.refreshed
                self.transport.script["image-build"] = [reply]
                call()
                self.assertEqual(grant.refreshed, self.clock.now if moves else before)


if __name__ == "__main__":
    unittest.main()
