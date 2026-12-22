"""Shared NuGet cache: only completed packages move into a run, and nothing a run writes comes back."""

import base64
import hashlib
import stat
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


def trust(root):
    """The operator's mark: the shared cache holds only packages from trusted feeds."""
    shared = nuget.shared_cache(root)
    shared.mkdir(parents=True, exist_ok=True)
    (shared / ".progon-cache-version").write_text("1\n")


class NugetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="progon-nuget-test-"))
        self.addCleanup(force_remove, self.root)
        self.workdir = self.root / "runs" / "g"
        self.workdir.mkdir(parents=True)
        trust(self.root)

    def test_prepare_copies_completed_shared_packages_only(self):
        shared = nuget.shared_cache(self.root)
        write_package(shared, "good.pkg", "2.0.0")
        write_package(shared, "broken.pkg", "1.0.0", checksum="wrong")
        self.assertEqual(nuget.prepare(self.root, self.workdir), 1)
        private = nuget.private_cache(self.workdir)
        self.assertTrue((private / "good.pkg" / "2.0.0" / ".nupkg.metadata").is_file())
        self.assertFalse((private / "broken.pkg").exists())
        self.assertEqual(nuget.prepare(self.root, self.workdir), 0)

    def test_packages_with_credentials_are_not_copied(self):
        directory = write_package(nuget.shared_cache(self.root), "leaky.pkg", "1.0.0")
        (directory / "nuget.config").write_text("<configuration/>")
        self.assertEqual(nuget.prepare(self.root, self.workdir), 0)

    def test_seeded_directories_are_private_and_shared_directory_modes_are_preserved(self):
        source = write_package(nuget.shared_cache(self.root), "good.pkg", "2.0.0")
        nested = source / "lib"
        nested.mkdir()
        (nested / "package.dll").write_bytes(b"package")
        source.chmod(0o775)
        nested.chmod(0o750)
        self.assertEqual(nuget.prepare(self.root, self.workdir), 1)
        seeded = nuget.private_cache(self.workdir) / "good.pkg" / "2.0.0"
        self.assertEqual((seeded / "lib" / "package.dll").read_bytes(), b"package")
        self.assertEqual(stat.S_IMODE(seeded.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((seeded / "lib").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o775)
        self.assertEqual(stat.S_IMODE(nested.stat().st_mode), 0o750)


class NugetRunTest(unittest.TestCase):
    def test_a_shared_cache_without_the_operators_mark_is_not_used(self):
        # A cache an older server used may hold packages a run planted there: it is read only once the operator
        # has emptied or refilled it and marked it.
        site = Site(self)
        write_package(nuget.shared_cache(site.root), "planted.pkg", "1.0.0", payload=b"payload of an old run")
        grant = site.grant()
        site.ok(site.start(grant, nuget_cache=True))
        self.assertFalse((site.root / "runs" / grant["grant_id"] / "nuget" / "planted.pkg").exists())
        self.assertIn("nuget_cache_untrusted", [event["code"] for event in site.stored(grant)["events"]])
        trust(site.root)
        other = site.grant(key="request-2")
        site.ok(site.start(other, nuget_cache=True))
        self.assertTrue((site.root / "runs" / other["grant_id"] / "nuget" / "planted.pkg" / "1.0.0").is_dir())

    def test_a_package_the_run_wrote_never_reaches_the_shared_cache(self):
        # The run writes the .nupkg and its .sha512 itself: a consistent pair proves nothing about the content.
        site = Site(self)
        write_package(nuget.shared_cache(site.root), "shared.pkg", "1.0.0")
        trust(site.root)
        grant = site.grant()
        code, _, _ = site.start(grant, nuget_cache=True)
        self.assertEqual(code, 0)
        self.assertIn("NUGET_PACKAGES=/work/nuget", site.docker.created[0])
        private = site.root / "runs" / grant["grant_id"] / "nuget"
        self.assertTrue((private / "shared.pkg" / "1.0.0").is_dir())
        write_package(private, "planted.pkg", "3.0.0", payload=b"payload of the run")
        self.assertEqual(site.call("release", *site.cred(grant))[0], 0)
        self.assertFalse((nuget.shared_cache(site.root) / "planted.pkg").exists())
        self.assertFalse(private.exists())


if __name__ == "__main__":
    unittest.main()
