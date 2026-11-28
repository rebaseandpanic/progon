"""`progon update`: replace the running pyz by <vm.root>/dist/progon.pyz from the first VM that has it."""

import contextlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipapp
from pathlib import Path
from unittest import mock

from progon import cli, install
from progon.config import Config
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_USAGE, ProgonError, UsageError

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


def completed(code=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


class PackageUpdateTest(unittest.TestCase):
    """`progon update` of an installed package runs the upgrade command of the tool that installed it."""

    def setUp(self):
        self.config = Config(["u@h1"], ROOT, None, "agent", Path(tempfile.gettempdir()), [], None, "environment")
        self.commands = []

    def update(self, installation, result=None, reported="0.7.0+abc1234"):
        def run(argv, **kwargs):
            self.commands.append(argv)
            if isinstance(result, Exception):
                raise result
            return result or completed()

        with mock.patch("progon.cli.installation", return_value=installation), \
                mock.patch("progon.cli._reported_version", return_value=reported), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.cmd_update(self.config, [], transport=AssertionError("no VM"), run=run)
        return code, out.getvalue().splitlines(), err.getvalue()

    def uv_tool(self):
        return install.Installation(install.PACKAGE, "/env/progon", "uv tool", ["uv", "tool", "upgrade", "progon"])

    def test_the_upgrade_command_runs_and_names_the_versions(self):
        code, lines, _ = self.update(self.uv_tool())
        self.assertEqual((code, self.commands), (0, [["uv", "tool", "upgrade", "progon"]]))
        self.assertEqual(len(lines), 1)
        self.assertIn("-> 0.7.0+abc1234", lines[0])

    def test_a_failed_upgrade_is_exit_two_with_the_last_line_of_its_output(self):
        code, lines, err = self.update(self.uv_tool(), completed(2, stderr=b"resolving\nerror: no network\n"))
        self.assertEqual((code, lines), (EXIT_INFRASTRUCTURE, []))
        self.assertIn("error: no network", err)
        code, _, err = self.update(self.uv_tool(), FileNotFoundError(2, "No such file or directory"))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertIn("No such file or directory", err)

    def test_a_package_of_a_tool_without_an_upgrade_command_is_refused_with_its_name(self):
        with self.assertRaises(UsageError) as caught:
            self.update(install.Installation(install.PACKAGE, "/env/progon", "conda", None))
        self.assertIn("conda", str(caught.exception))
        self.assertEqual(self.commands, [])


class CheckoutTest(unittest.TestCase):
    def main_update(self, installation):
        with mock.patch("progon.cli.installation", return_value=installation), \
                mock.patch.dict(os.environ, {"PROGON_OWNER": "o"}), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["update"])
        return code, err.getvalue()

    def test_update_from_a_checkout_is_refused_with_git(self):
        code, err = self.main_update(install.Installation(install.CHECKOUT, "/src/progon"))
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("git -C /src/progon pull", err)

    def test_update_of_a_copy_of_the_sources_is_refused_with_how_to_install(self):
        code, err = self.main_update(install.Installation(install.SOURCES, "/opt/progon/client"))
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("uv tool install progon", err)
        self.assertNotIn("pull", err)

    def test_version_names_how_progon_is_installed(self):
        package = install.Installation(install.PACKAGE, "/env/progon", "pipx", ["pipx", "upgrade", "progon"])
        with mock.patch("progon.cli.installation", return_value=package), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["version"]), 0)
        self.assertTrue(out.getvalue().rstrip().endswith("(protocol 1, package /env/progon, pipx)"), out.getvalue())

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
