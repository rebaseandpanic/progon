"""`progon update`: replace the running pyz by <vm.root>/dist/progon.pyz from the first VM that has it."""

import contextlib
import io
import os
import shutil
import stat
import tempfile
import unittest
import zipapp
from pathlib import Path
from unittest import mock

from progon import cli
from progon.config import Config
from progon.errors import EXIT_USAGE, ProgonError

ROOT = "/srv/progon"


def make_pyz(path, version):
    """A runnable pyz whose `version` prints like progon's."""
    source = Path(tempfile.mkdtemp())
    try:
        (source / "__main__.py").write_text("print('progon %s (protocol 1, pyz x)')\n" % version)
        zipapp.create_archive(source, path)
    finally:
        shutil.rmtree(source)


class FakeCopy:
    """scp played locally: `sources[host]` is a pyz path to copy, or the reason the copy fails."""

    def __init__(self, sources):
        self.sources = sources
        self.copied = []

    def copy_from(self, host, remote_path, dest, timeout=300):
        self.copied.append((host, remote_path))
        source = self.sources[host]
        if not isinstance(source, Path):
            return source
        shutil.copyfile(source, dest)
        return None


class UpdateTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.target = self.directory / "bin" / "progon"
        self.target.parent.mkdir()
        self.target.write_bytes(b"old pyz")
        os.chmod(self.target, 0o751)
        self.new = self.directory / "new.pyz"
        make_pyz(self.new, "9.9.9")
        self.config = Config(["u@h1", "u@h2"], ROOT, None, "agent", self.directory, [], None, "environment")
        patcher = mock.patch("progon.cli.running_pyz", return_value=self.target)
        patcher.start()
        self.addCleanup(patcher.stop)

    def update(self, fake):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.cmd_update(self.config, [], transport=fake)

    def test_the_running_pyz_is_replaced_keeping_its_mode(self):
        fake = FakeCopy({"u@h1": self.new})
        self.assertEqual(self.update(fake), 0)
        self.assertEqual(self.target.read_bytes(), self.new.read_bytes())
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o751)
        self.assertEqual(fake.copied, [("u@h1", ROOT + "/dist/progon.pyz")])
        self.assertEqual(sorted(p.name for p in self.target.parent.iterdir()), ["progon"])

    def test_an_unreachable_vm_is_skipped_for_the_next(self):
        fake = FakeCopy({"u@h1": "scp exit 255: connection timed out", "u@h2": self.new})
        self.assertEqual(self.update(fake), 0)
        self.assertEqual(self.target.read_bytes(), self.new.read_bytes())

    def test_a_download_that_does_not_run_never_replaces_the_pyz(self):
        broken = self.directory / "broken.pyz"
        broken.write_bytes(b"not a zip")
        with self.assertRaises(ProgonError) as caught:
            self.update(FakeCopy({"u@h1": broken, "u@h2": "scp exit 1: No such file"}))
        self.assertEqual(caught.exception.stage, "server")
        self.assertEqual(self.target.read_bytes(), b"old pyz")
        self.assertEqual(sorted(p.name for p in self.target.parent.iterdir()), ["progon"])


class CheckoutTest(unittest.TestCase):
    def test_update_from_a_checkout_is_refused(self):
        with mock.patch("progon.cli.running_pyz", return_value=None), \
                mock.patch.dict(os.environ, {"PROGON_OWNER": "o"}), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["update"]), EXIT_USAGE)
        self.assertIn("git -C", err.getvalue())

    def test_version_names_the_protocol(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["version"]), 0)
        self.assertTrue(out.getvalue().startswith("progon %s (protocol 1, " % cli.VERSION))

    def test_version_of_a_build_names_the_commit_and_the_date(self):
        with mock.patch("progon.BUILD", "abc1234"), mock.patch("progon.BUILT", "2026-11-17"), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["version"]), 0)
        self.assertTrue(out.getvalue().startswith("progon %s+abc1234 built 2026-11-17 (protocol 1, " % cli.VERSION))


if __name__ == "__main__":
    unittest.main()
