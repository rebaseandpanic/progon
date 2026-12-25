"""Image archives loaded through the broker (protocol §6 "Loading images"): the check, the grant's names, the spool."""

import io
import json
import tarfile
import unittest

from progon_server import imageload
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import GID, make_root, oci_archive, oci_members, remove_root, tar_bytes

BLOB = "blobs/sha256/" + "1" * 64


class ReceiveCase(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)

    def receive(self, data, budget=1024**3):
        return imageload.receive(self.root, GID, io.BytesIO(data), lambda: budget, lambda spooled: None)

    def refused(self, data, budget=1024**3):
        with self.assertRaises(BrokerError) as caught:
            self.receive(data, budget)
        return caught.exception

    def spooled(self):
        return sorted(p.name for p in imageload.spool_dir(self.root, GID).iterdir() if p.name != ".lock")


class ArchiveCheckTest(ReceiveCase):
    def test_spool_credit_is_only_available_on_the_filesystem_the_archive_occupies(self):
        archive = self.receive(oci_archive(["docker.io/library/own:1"]))
        self.addCleanup(archive.discard)
        allocated = archive.path.stat().st_blocks * 512
        self.assertGreater(allocated, 0)
        self.assertEqual(archive.allocated_on(self.root), allocated)
        self.assertEqual(archive.allocated_on("/proc"), 0)

    def test_unsafe_archives_are_refused_before_the_daemon_and_leave_no_spool(self):
        layout = oci_members(["docker.io/library/own:1"])
        cases = [
            ("parent traversal", layout + [("blobs/../../etc/passwd", "file", b"x")], "unsafe_path"),
            ("absolute path", layout + [("/etc/passwd", "file", b"x")], "unsafe_path"),
            ("symlink", layout + [(BLOB, "symlink", b"/etc/shadow")], "link_or_special_file"),
            ("hard link", layout + [(BLOB, "link", b"index.json")], "link_or_special_file"),
            ("fifo", layout + [(BLOB, "fifo", b"")], "link_or_special_file"),
            ("unknown top-level file", layout + [("run.sh", "file", b"x")], "unknown_entry"),
            ("legacy layer directory", layout + [("abc/layer.tar", "file", b"x")], "unknown_entry"),
            ("blob that is not a digest", layout + [("blobs/sha256/nothex", "file", b"x")], "unknown_entry"),
            ("duplicate member", layout + [("index.json", "file", b"{}")], "duplicate_entry"),
            ("no oci-layout", [m for m in layout if m[0] != "oci-layout"], "not_an_oci_layout"),
            ("no index.json", [m for m in layout if m[0] != "index.json"], "not_an_oci_layout"),
            ("image blob missing", [m for m in layout if not m[0].startswith("blobs/sha256/")], "missing_blob"),
        ]
        for label, members, rule in cases:
            with self.subTest(label):
                error = self.refused(tar_bytes(members))
                self.assertEqual((error.code, error.details["rule"], error.http_status),
                                 ("unsafe_load_archive", rule, 400))
                self.assertEqual(self.spooled(), [])

    def test_not_a_tar_is_refused(self):
        error = self.refused(b"this is not an archive" * 100)
        self.assertEqual((error.code, error.details["rule"]), ("unsafe_load_archive", "unreadable_archive"))

    def test_an_archive_beyond_the_grants_disk_left_is_refused_while_it_arrives(self):
        data = oci_archive(["docker.io/library/own:1"])
        error = self.refused(data, budget=len(data) - 1)
        self.assertEqual((error.code, error.http_status, error.details["limit_bytes"]),
                         ("load_too_large", 413, len(data) - 1))
        self.assertEqual(self.spooled(), [])

    def test_a_spooled_archive_counts_against_the_next_spool(self):
        data = oci_archive(["docker.io/library/own:1"])
        waiting = self.receive(data, budget=2 * len(data) + 4096)
        self.addCleanup(waiting.discard)
        self.assertEqual(self.refused(data, budget=len(data) + 4096).code, "load_too_large")

    def test_a_gzip_archive_is_read(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            with tarfile.open(fileobj=io.BytesIO(oci_archive(["own:2"]))) as plain:
                for member in plain:
                    archive.addfile(member, plain.extractfile(member) if member.isreg() else None)
        archive = self.receive(stream.getvalue())
        self.addCleanup(archive.discard)
        self.assertEqual([image.requested for image in archive.images], [["own:2"]])


class NamesTest(ReceiveCase):
    def test_requested_names_are_the_docker_cli_forms(self):
        cases = [
            ("docker.io/library/own:1", ["own:1"]),
            ("docker.io/team/app:2", ["team/app:2"]),
            ("index.docker.io/library/own:3", ["own:3"]),
            ("registry.example:5000/team/app:4", ["registry.example:5000/team/app:4"]),
            ("own", ["own:latest", "own"]),
            ("localhost/app:1", ["localhost/app:1"]),
            ("docker.io/library/own@sha256:" + "a" * 64, []),
            ("Upper/Case:1", []),
            ("", []),
        ]
        for name, expected in cases:
            with self.subTest(name):
                self.assertEqual(imageload.requested_names(name), expected)

    def rewritten(self, archive):
        archive.name("pg-0123456789ab", "j" * 24)
        data = b"".join(archive.rewritten())
        with tarfile.open(fileobj=io.BytesIO(data)) as result:
            names = result.getnames()
            documents = {name: json.loads(result.extractfile(name).read())
                         for name in ("index.json", "manifest.json") if name in names}
            blobs = {name: result.extractfile(name).read() for name in names if name.startswith("blobs/sha256/")}
        return names, documents, blobs

    def test_every_image_gets_the_grants_name_and_the_archives_names_become_its_aliases(self):
        archive = self.receive(oci_archive(["docker.io/library/own:1", None, "docker.io/library/other:2"],
                                           manifest_tags=[["own:1"], ["somebody/else:9"]], repositories=True))
        self.addCleanup(archive.discard)
        names, documents, blobs = self.rewritten(archive)
        annotations = [entry["annotations"] for entry in documents["index.json"]["manifests"]]
        self.assertEqual([a["io.containerd.image.name"] for a in annotations],
                         ["docker.io/pg-0123456789ab/load:%s-%d" % ("j" * 24, n) for n in range(3)])
        self.assertEqual([a["org.opencontainers.image.ref.name"] for a in annotations],
                         ["%s-%d" % ("j" * 24, n) for n in range(3)])
        self.assertEqual(annotations[0]["org.opencontainers.image.created"], "2026-11-23T12:38:24Z")
        self.assertEqual([entry["RepoTags"] for entry in documents["manifest.json"]],
                         [["pg-0123456789ab/load:%s-0" % ("j" * 24)], []])
        self.assertNotIn("repositories", names)
        self.assertEqual([image.requested for image in archive.images], [["own:1"], [], ["other:2"]])
        original = {name: data for name, kind, data in oci_members(["docker.io/library/own:1", None,
                                                                    "docker.io/library/other:2"])
                    if name.startswith("blobs/sha256/") and kind == "file"}
        self.assertEqual(blobs, original)


if __name__ == "__main__":
    unittest.main()
