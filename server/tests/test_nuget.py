"""Shared NuGet cache: only completed packages move; publish rewrites `.nupkg.metadata`; release publishes."""

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from progon_server import nuget
from tests.support import Site, force_remove


def write_package(base, package, version, payload=b"nupkg-bytes", checksum=None):
    directory = base / package / version
    directory.mkdir(parents=True)
    nupkg = directory / ("%s.%s.nupkg" % (package, version))
    nupkg.write_bytes(payload)
    digest = checksum or base64.b64encode(hashlib.sha512(payload).digest()).decode()
    (directory / (nupkg.name + ".sha512")).write_text(digest)
    (directory / ".nupkg.metadata").write_text('{"version": 2, "contentHash": "old", "source": "x"}')
    return directory


class NugetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="progon-nuget-test-"))
        self.addCleanup(force_remove, self.root)
        self.workdir = self.root / "runs" / "g"
        self.workdir.mkdir(parents=True)

    def test_publish_moves_completed_packages_only(self):
        private = nuget.private_cache(self.workdir)
        write_package(private, "good.pkg", "1.0.0")
        write_package(private, "broken.pkg", "1.0.0", checksum="wrong")
        self.assertEqual(nuget.publish(self.root, self.workdir), 1)
        shared = nuget.shared_cache(self.root)
        self.assertTrue((shared / "good.pkg" / "1.0.0" / "good.pkg.1.0.0.nupkg").is_file())
        self.assertFalse((shared / "broken.pkg").exists())
        metadata = json.loads((shared / "good.pkg" / "1.0.0" / ".nupkg.metadata").read_text())
        expected_hash = base64.b64encode(hashlib.sha512(b"nupkg-bytes").digest()).decode()
        self.assertEqual(metadata, {"version": 2, "contentHash": expected_hash})

    def test_prepare_copies_shared_packages_into_the_private_cache(self):
        write_package(nuget.shared_cache(self.root), "good.pkg", "2.0.0")
        self.assertEqual(nuget.prepare(self.root, self.workdir), 1)
        self.assertTrue((nuget.private_cache(self.workdir) / "good.pkg" / "2.0.0" / ".nupkg.metadata").is_file())
        self.assertEqual(nuget.prepare(self.root, self.workdir), 0)

    def test_packages_with_credentials_are_not_shared(self):
        private = nuget.private_cache(self.workdir)
        directory = write_package(private, "leaky.pkg", "1.0.0")
        (directory / "nuget.config").write_text("<configuration/>")
        self.assertEqual(nuget.publish(self.root, self.workdir), 0)


class NugetRunTest(unittest.TestCase):
    def test_run_with_nuget_cache_gets_the_private_path_and_publishes_at_release(self):
        site = Site(self)
        grant = site.grant()
        code, _, _ = site.start(grant, nuget_cache=True)
        self.assertEqual(code, 0)
        self.assertIn("--env", site.docker.created[0])
        self.assertIn("NUGET_PACKAGES=/work/nuget", site.docker.created[0])
        write_package(site.root / "runs" / grant["grant_id"] / "nuget", "built.pkg", "3.0.0")
        self.assertEqual(site.call("release", *site.cred(grant))[0], 0)
        self.assertTrue((nuget.shared_cache(site.root) / "built.pkg" / "3.0.0").is_dir())


if __name__ == "__main__":
    unittest.main()
