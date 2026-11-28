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


class RelativePathsTest(ConfigCase):
    """Relative paths are made absolute against the current directory once, when the config is loaded: a background
    supervisor works from its run directory, where they would name other files."""

    def test_paths_from_the_environment_and_from_the_file_become_absolute(self):
        (self.workspace / "conf").mkdir()
        (self.workspace / "conf" / "progon.toml").write_text(
            '[vm]\nenv_script = "ssh-env.sh"\n[run]\nhome = "state"\nprofile_path = ["profiles"]\n')
        os.environ.update({"PROGON_CONFIG": "conf/progon.toml", "PROGON_OWNER": "o"})
        config = load_config()
        here = Path.cwd()
        self.assertEqual((config.source, config.env_script, config.home, config.profile_path),
                         (str(here / "conf/progon.toml"), str(here / "ssh-env.sh"), here / "state", [here / "profiles"]))
        os.environ.update({"PROGON_HOME": "env-state", "PROGON_ENV_SCRIPT": "env.sh", "PROGON_PROFILE_PATH": "a:b"})
        config = load_config()
        self.assertEqual((config.env_script, config.home, config.profile_path),
                         (str(here / "env.sh"), here / "env-state", [here / "a", here / "b"]))

    def test_a_background_supervisor_gets_the_absolute_paths_in_its_environment(self):
        os.environ.update({"PROGON_HOME": "state", "PROGON_ENV_SCRIPT": "env.sh", "PROGON_PROFILE_PATH": "p",
                           "PROGON_NETRC_FILE": "netrc", "PROGON_OWNER": "o"})
        (self.workspace / ".progon" / "config.local.toml").write_text(LOCAL)
        config = load_config()
        here = Path.cwd()
        env = config.child_environment(os.environ)
        self.assertEqual({k: env[k] for k in ("PROGON_CONFIG", "PROGON_HOME", "PROGON_ENV_SCRIPT",
                                              "PROGON_PROFILE_PATH", "PROGON_NETRC_FILE")},
                         {"PROGON_CONFIG": str(here / ".progon" / "config.local.toml"),
                          "PROGON_HOME": str(here / "state"), "PROGON_ENV_SCRIPT": str(here / "env.sh"),
                          "PROGON_PROFILE_PATH": str(here / "p"), "PROGON_NETRC_FILE": str((here / "netrc").resolve())})
        os.chdir(self.root)  # what the supervisor loads from elsewhere names the same files
        with mock.patch.dict(os.environ, env):
            again = load_config()
        self.assertEqual((again.source, again.home, again.env_script, again.profile_path, again.netrc_file),
                         (config.source, config.home, config.env_script, config.profile_path, config.netrc_file))

    def test_a_supervisor_in_its_run_directory_reads_the_relative_paths_of_the_file_as_the_parent_did(self):
        (self.workspace / ".progon" / "config.local.toml").write_text(
            '[vm]\nhosts = ["a@h1"]\nroot = "/srv/p"\nenv_script = "ssh-env.sh"\n'
            '[run]\nowner = "o"\nhome = "state"\nprofile_path = ["profiles"]\nnetrc_file = "netrc"\n')
        config = load_config()
        here = Path.cwd()
        env = config.child_environment(os.environ)
        run_dir = self.root / "home" / "runs" / "demo-unit-1"
        run_dir.mkdir(parents=True)
        os.chdir(run_dir)
        with mock.patch.dict(os.environ, env, clear=True):
            again = load_config()
        self.assertEqual((again.source, again.home, again.env_script, again.profile_path, again.netrc_file),
                         (config.source, config.home, config.env_script, config.profile_path, config.netrc_file))
        self.assertEqual((again.home, again.env_script), (here / "state", str(here / "ssh-env.sh")))

    def test_a_section_that_is_not_a_table_or_a_value_that_is_not_a_string_is_a_configuration_error(self):
        os.environ["PROGON_OWNER"] = "o"
        for text in ('vm = "x"\n', '[run]\nhome = 3\n', '[run]\nowner = []\n', '[vm]\nenv_script = false\n'):
            with self.subTest(text=text):
                (self.workspace / ".progon" / "config.local.toml").write_text(text)
                with self.assertRaises(ProgonError) as caught:
                    load_config()
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))


if __name__ == "__main__":
    unittest.main()
