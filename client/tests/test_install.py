"""How progon runs (progon.install): a pyz, a package and the tool that installed it, a checkout, a copy."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import install


class Distribution:
    """An installed distribution as importlib.metadata shows it: only its INSTALLER record matters here."""

    def __init__(self, installer):
        self.installer = installer

    def read_text(self, name):
        return self.installer if name == "INSTALLER" else None


class LocatedDistribution(Distribution):
    """A pip-installed distribution in `base` (its site directory)."""

    def __init__(self, base):
        super().__init__("pip\n")
        self.base = base

    def locate_file(self, path):
        return Path(self.base) / path


class InstallerTest(unittest.TestCase):
    def test_a_pip_install_in_the_user_site_upgrades_there(self):
        user_site = self.prefix / "user-site"
        user_site.mkdir()
        with mock.patch("site.getusersitepackages", return_value=str(user_site)):
            self.assertEqual(install.installer_of(LocatedDistribution(user_site), self.prefix),
                             ("pip", [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "progon"]))
            self.assertEqual(install.installer_of(LocatedDistribution(self.prefix), self.prefix)[1],
                             [sys.executable, "-m", "pip", "install", "--upgrade", "progon"])

    def setUp(self):
        self.prefix = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.prefix)

    def test_the_tool_and_its_upgrade_command(self):
        for marker, recorded, installer, upgrade in (
                (install.UV_TOOL_RECEIPT, "uv\n", "uv tool", ["uv", "tool", "upgrade", "progon"]),
                (install.PIPX_METADATA, "pip\n", "pipx", ["pipx", "upgrade", "progon"]),
                (None, "pip\n", "pip", [sys.executable, "-m", "pip", "install", "--upgrade", "progon"]),
                (None, "uv\n", "uv", ["uv", "pip", "install", "--python", sys.executable, "--upgrade", "progon"]),
                (None, "conda\n", "conda", None),
                (None, None, None, None)):
            with self.subTest(marker=marker, recorded=recorded):
                for path in self.prefix.iterdir():
                    path.unlink()
                if marker:
                    (self.prefix / marker).write_text("")
                self.assertEqual(install.installer_of(Distribution(recorded), self.prefix), (installer, upgrade))

    def test_a_package_names_its_tool_and_how_to_upgrade(self):
        package = install.Installation(install.PACKAGE, "/env/site-packages/progon", "uv tool",
                                       ["uv", "tool", "upgrade", "progon"])
        self.assertEqual(package.describe(), "package /env/site-packages/progon, uv tool")
        self.assertEqual(package.upgrade_text(), "uv tool upgrade progon")
        unknown = install.Installation(install.PACKAGE, "/env/progon", "conda", None)
        self.assertEqual(unknown.upgrade_text(), "upgrade progon with conda")


class DetectTest(unittest.TestCase):
    def test_a_pyz_is_a_pyz(self):
        found = install.detect(Path("/home/u/.local/bin/progon"))
        self.assertEqual((found.kind, found.path), (install.PYZ, Path("/home/u/.local/bin/progon")))

    def test_files_of_an_installed_distribution_are_a_package(self):
        with mock.patch("progon.install.installed_distribution", return_value=Distribution("pip")), \
                mock.patch("progon.install.work_tree", side_effect=AssertionError("a package needs no git")):
            found = install.detect(None)
        self.assertEqual((found.kind, found.path, found.installer), (install.PACKAGE, install.package_directory(), "pip"))

    def test_files_outside_a_distribution_are_a_checkout_in_a_work_tree_else_a_copy(self):
        with mock.patch("progon.install.installed_distribution", return_value=None):
            with mock.patch("progon.install.work_tree", return_value=Path("/src/progon")):
                found = install.detect(None)
            self.assertEqual((found.kind, found.path), (install.CHECKOUT, Path("/src/progon")))
            with mock.patch("progon.install.work_tree", return_value=None):
                found = install.detect(None)
            self.assertEqual((found.kind, found.path), (install.SOURCES, install.package_directory().parent))

    def test_this_package_is_not_an_installed_distribution_of_other_files(self):
        # The tests run from the sources: whatever progon may be installed elsewhere, its files are not these.
        self.assertIsNone(install.installed_distribution(install.package_directory()))


class InstalledPackageTest(unittest.TestCase):
    """progon installed in a virtual environment as an installer leaves it (the package in site-packages, its
    .dist-info with METADATA, RECORD and INSTALLER), run by that environment's interpreter: `progon version` names
    the package and the tool. The tools themselves are not run: the run container has no network to fetch from."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.env = self.root / "venv"
        try:
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.env)], check=True,
                           capture_output=True, timeout=120)
        except (subprocess.CalledProcessError, OSError) as exc:
            self.skipTest("no virtual environment can be made here: %s" % exc)
        self.python = self.env / "bin" / "python"
        site = Path(subprocess.run([str(self.python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                   check=True, capture_output=True, text=True).stdout.strip())
        self.package = site / "progon"
        shutil.copytree(install.package_directory(), self.package, ignore=shutil.ignore_patterns("__pycache__"))
        info = site / "progon-0.0.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text("Metadata-Version: 2.4\nName: progon\nVersion: 0.0.0\n")
        (info / "RECORD").write_text("")
        self.info = info

    def version(self):
        result = subprocess.run([str(self.python), "-I", "-m", "progon", "version"], capture_output=True, text=True,
                                timeout=60, cwd=str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_package_and_the_tool_that_installed_it(self):
        for marker, recorded, tool in ((None, "pip\n", "pip"), (install.PIPX_METADATA, "pip\n", "pipx"),
                                       (install.UV_TOOL_RECEIPT, "uv\n", "uv tool"), (None, "uv\n", "uv")):
            with self.subTest(tool=tool):
                for name in (install.PIPX_METADATA, install.UV_TOOL_RECEIPT):
                    (self.env / name).unlink(missing_ok=True)
                if marker:
                    (self.env / marker).write_text("{}" if marker.endswith(".json") else "")
                (self.info / "INSTALLER").write_text(recorded)
                self.assertTrue(self.version().endswith("(protocol 1, package %s, %s)" % (self.package, tool)))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class WorkTreeTest(unittest.TestCase):
    def test_the_top_of_a_work_tree_and_none_outside_one(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        (root / "repo" / "client").mkdir(parents=True)
        (root / "plain").mkdir()
        subprocess.run(["git", "-C", str(root / "repo"), "init", "-q"], check=True)
        self.assertEqual(install.work_tree(root / "repo" / "client"), root / "repo")
        with mock.patch.dict("os.environ", {"GIT_CEILING_DIRECTORIES": str(root)}):
            self.assertIsNone(install.work_tree(root / "plain"))


if __name__ == "__main__":
    unittest.main()
