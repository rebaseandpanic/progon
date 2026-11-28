"""Config file lookup and precedence."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon.config import default_config_path, load_config
from progon.errors import EXIT_USAGE, ProgonError

LOCAL = """
[vm]
hosts = ["tester@vm-local.example"]
root = "/srv/local"
[run]
owner = "local-owner"
"""


class ConfigCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.workspace = self.root / "workspace"
        (self.workspace / ".progon").mkdir(parents=True)
        self.user = self.root / "xdg" / "progon"
        self.user.mkdir(parents=True)
        (self.user / "config.toml").write_text('[run]\nowner = "user-owner"\n')
        previous = os.getcwd()
        os.chdir(self.workspace)
        self.addCleanup(os.chdir, previous)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("PROGON_")}
        clean["XDG_CONFIG_HOME"] = str(self.root / "xdg")
        patcher = mock.patch.dict(os.environ, clean, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)


class ConfigLookupTest(ConfigCase):
    def test_user_config_without_a_local_file(self):
        self.assertEqual(default_config_path(), self.user / "config.toml")
        self.assertEqual(load_config().owner, "user-owner")

    def test_local_file_wins_over_the_user_config(self):
        (self.workspace / ".progon" / "config.local.toml").write_text(LOCAL)
        config = load_config()
        self.assertEqual((config.owner, config.hosts, config.root),
                         ("local-owner", ["tester@vm-local.example"], "/srv/local"))
        self.assertEqual(Path(config.source).resolve(), (self.workspace / ".progon" / "config.local.toml").resolve())

    def test_explicit_config_wins_over_the_local_file(self):
        (self.workspace / ".progon" / "config.local.toml").write_text(LOCAL)
        explicit = self.root / "explicit.toml"
        explicit.write_text('[run]\nowner = "explicit-owner"\n')
        with mock.patch.dict(os.environ, {"PROGON_CONFIG": str(explicit)}):
            self.assertEqual(load_config().owner, "explicit-owner")

    def test_environment_wins_over_the_local_file(self):
        (self.workspace / ".progon" / "config.local.toml").write_text(LOCAL)
        with mock.patch.dict(os.environ, {"PROGON_OWNER": "env-owner", "PROGON_VM_HOSTS": "a@h1,b@h2"}):
            config = load_config()
        self.assertEqual((config.owner, config.hosts, config.root), ("env-owner", ["a@h1", "b@h2"], "/srv/local"))
        with mock.patch.dict(os.environ, {"PROGON_VM_ROOT": "/srv/env"}):
            self.assertEqual(load_config().root, "/srv/env")


class VmSettingsTest(ConfigCase):
    def config_error(self, text=None, env=None):
        if text is not None:
            (self.workspace / ".progon" / "config.local.toml").write_text(text)
        with mock.patch.dict(os.environ, dict(env or {}, PROGON_OWNER="o")), self.assertRaises(ProgonError) as caught:
            load_config().require_vm()
        return caught.exception

    def test_a_run_needs_the_root(self):
        error = self.config_error('[vm]\nhosts = ["a@h1"]\n')
        self.assertEqual((error.stage, error.exit_code), ("config", 64))
        self.assertIn("vm.root", error.reason)

    def test_netrc_file_from_the_file_resolves_against_the_current_directory_and_the_environment_wins(self):
        os.environ["PROGON_OWNER"] = "o"
        (self.workspace / ".progon" / "config.local.toml").write_text('[run]\nnetrc_file = "secrets/netrc"\n')
        self.assertEqual(load_config().netrc_file, str(self.workspace.resolve() / "secrets" / "netrc"))
        with mock.patch.dict(os.environ, {"PROGON_NETRC_FILE": str(self.root / "other")}):
            self.assertEqual(load_config().netrc_file, str(self.root / "other"))

    def test_an_unknown_user_without_an_owner_is_a_configuration_error_of_the_run_only(self):
        # A container whose uid has no passwd entry and no USER/LOGNAME: getpass has no user name.
        (self.user / "config.toml").write_text("")
        for error in (KeyError("getpwuid(): uid not found: 1000"), OSError("No username set in the environment")):
            with self.subTest(error=type(error).__name__), mock.patch("getpass.getuser", side_effect=error):
                config = load_config()  # commands that make no request (list, show, check) still work
                with self.assertRaises(ProgonError) as caught:
                    config.owner
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
                self.assertEqual(caught.exception.reason,
                                 "cannot determine the run owner: set PROGON_OWNER or run.owner")
        with mock.patch("getpass.getuser", return_value="me"), mock.patch("socket.gethostname", return_value="box"):
            self.assertEqual(load_config().owner, "me@box")

    def test_netrc_file_is_unset_by_default_and_must_be_a_path(self):
        os.environ["PROGON_OWNER"] = "o"
        self.assertIsNone(load_config().netrc_file)
        (self.workspace / ".progon" / "config.local.toml").write_text('[run]\nnetrc_file = 1\n')
        with self.assertRaises(ProgonError) as caught:
            load_config()
        self.assertIn("run.netrc_file must be a path", caught.exception.reason)

    def test_a_relative_root_is_refused(self):
        self.assertEqual(self.config_error('[vm]\nhosts = ["a@h1"]\nroot = "srv/p"\n').stage, "config")


if __name__ == "__main__":
    unittest.main()
