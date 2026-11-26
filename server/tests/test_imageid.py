"""Images by config digest on a daemon that names images by manifest digest (the containerd image store)."""

import io
import json
import shutil
import tarfile
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from progon_server import imageid

CONFIG = {"architecture": "amd64", "os": "linux", "rootfs": {"type": "layers", "diff_ids": []}}


def cfg(char):
    return "sha256:" + char * 64


def mid(char):
    return "sha256:" + char.upper().lower() * 63 + "0"  # a manifest digest: another 64 hex


class Stream(io.BytesIO):
    status = 200


class Connection:
    def close(self):
        pass


class ContainerdDaemon:
    """Knows images by manifest id only. `images`: {manifest id: (size, [config digests], tags)}."""

    def __init__(self, images):
        self.images = images
        self.saves = []

    def _id(self, ref):
        ref = urllib.parse.unquote(ref)
        for image_id, (_, _, tags) in self.images.items():
            if ref == image_id or ref in tags:
                return image_id
        return None

    def get_or_none(self, path):
        image_id = self._id(path.split("/")[2])
        return {"Id": image_id} if image_id else None

    def json(self, method, path):
        return [{"Id": i, "Size": size} for i, (size, _, _) in self.images.items()]

    def open_stream(self, method, path, raw, content_type, timeout):
        image_id = self._id(path.split("/")[2])
        self.saves.append(image_id)
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as archive:
            def add(name, data):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            add("blobs/sha256/" + "0" * 64, b"L" * 200000)  # a layer first: not JSON, far over the config limit
            for digest in self.images[image_id][1]:
                add("blobs/sha256/" + digest[7:], json.dumps(CONFIG).encode())
            add("blobs/sha256/" + "f" * 64, b"L" * 100)  # a small blob that is no config
            add("manifest.json", b"[]")
        return Connection(), Stream(out.getvalue())


class ResolveTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.daemon = ContainerdDaemon({
            mid("a"): (900, [cfg("4")], ["minio:1"]),
            mid("b"): (100, [cfg("5")], []),
            mid("c"): (500, [cfg("6")], ["mc:1"]),
        })

    def test_a_reference_the_daemon_knows_is_returned_as_it_is_without_reading_anything(self):
        self.assertEqual(imageid.resolve(self.root, self.daemon, mid("a")), mid("a"))
        self.assertEqual(self.daemon.saves, [])

    def test_a_config_digest_finds_the_image_and_is_remembered(self):
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("6")), mid("c"))
        reads = list(self.daemon.saves)
        self.assertEqual(reads, [mid("b"), mid("c")])  # smaller images first; the lookup stops at the hit
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("6")), mid("c"))
        self.assertEqual(self.daemon.saves, reads)  # from the index, nothing read again
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("6")[7:]), mid("c"))  # the bare hex too
        self.assertEqual(imageid.resolve(self.root, self.daemon, "docker.io/library/" + cfg("6")), mid("c"))  # a pull's form

    def test_what_a_lookup_passed_on_the_way_is_not_read_again(self):
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("4")), mid("a"))
        self.assertEqual(self.daemon.saves, [mid("b"), mid("c"), mid("a")])
        state = json.loads((self.root / "state" / imageid.STATE_FILE).read_text())
        self.assertEqual(state["configs"], {cfg("5"): mid("b"), cfg("6"): mid("c"), cfg("4"): mid("a")})
        self.assertEqual(sorted(state["scanned"]), sorted([mid("b"), mid("c")]))  # `a` was left at the hit
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("5")), mid("b"))
        self.assertEqual(len(self.daemon.saves), 3)

    def test_a_digest_no_image_has_is_not_found_and_the_images_are_read_once(self):
        self.assertIsNone(imageid.resolve(self.root, self.daemon, cfg("9")))
        self.assertEqual(sorted(self.daemon.saves), sorted(self.daemon.images))
        self.assertIsNone(imageid.resolve(self.root, self.daemon, cfg("9")))
        self.assertEqual(len(self.daemon.saves), 3)

    def test_an_image_that_is_gone_is_forgotten(self):
        self.assertEqual(imageid.resolve(self.root, self.daemon, cfg("6")), mid("c"))
        del self.daemon.images[mid("c")]
        self.assertIsNone(imageid.resolve(self.root, self.daemon, cfg("6")))
        state = json.loads((self.root / "state" / imageid.STATE_FILE).read_text())
        self.assertNotIn(cfg("6"), state["configs"])

    def test_the_time_a_lookup_may_read_is_bounded(self):
        ticks = iter([0, 0, 1000, 1000, 1000])
        self.assertIsNone(imageid.resolve(self.root, self.daemon, cfg("9"), seconds=5, clock=lambda: next(ticks, 1000)))
        self.assertLessEqual(len(self.daemon.saves), 1)

    def test_only_digests_are_looked_up(self):
        for ref in ("minio:1", "redis@sha256:" + "4" * 64, "sha256:short", ""):
            with self.subTest(ref=ref):
                self.assertIsNone(imageid.resolve(self.root, self.daemon, ref))
        self.assertEqual(self.daemon.saves, [])
        self.assertTrue(imageid.is_digest_ref(cfg("4")) and imageid.is_digest_ref("4" * 64)
                        and imageid.is_digest_ref("library/" + cfg("4")))
        self.assertFalse(imageid.is_digest_ref("redis:7"))

    def test_an_image_that_cannot_be_saved_is_left_unread(self):
        class Broken(ContainerdDaemon):
            def open_stream(self, *args):
                raise OSError("socket gone")

        self.assertIsNone(imageid.resolve(self.root, Broken(self.daemon.images), cfg("9")))
        state = json.loads((self.root / "state" / imageid.STATE_FILE).read_text())
        self.assertEqual(state["scanned"], [])


if __name__ == "__main__":
    unittest.main()
