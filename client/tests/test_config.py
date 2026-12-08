"""Config file lookup and precedence; the run owner and its session identity."""

import contextlib
import hashlib
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon.config import Config, compose_owner, default_config_path, load_config
from progon.errors import EXIT_USAGE, ProgonError

LOCAL = """
[vm]
hosts = ["tester@vm-local.example"]
root = "/srv/local"
[run]
owner = "local-owner"
"""

# The session identity variables of the recognised agent CLIs, as the spec names them.
IDENTITY = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "GROK_SESSION_ID", "KIMI_CODE_SESSION_ID")
NO_OWNER = "cannot determine the run owner: set PROGON_OWNER or run.owner"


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
        # Run from an agent's session, its identity would be added to the owner of every test.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("PROGON_") and k not in IDENTITY}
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

    def test_notify_command_from_the_file_is_the_command_of_the_config(self):
        (self.workspace / ".progon" / "config.local.toml").write_text(
            '[run]\nnotify_command = ["notify-send", "progon"]\n')
        self.assertEqual(load_config().notify_command, ["notify-send", "progon"])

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
        for text, fault in (('vm = "x"\n', "[vm] must be a table"),
                            ('[run]\nhome = 3\n', "run.home must be a non-empty string"),
                            ('[run]\nhome = ""\n', "run.home must be a non-empty string"),
                            ('[run]\nowner = []\n', "run.owner must be a string"),
                            ('[vm]\nenv_script = false\n', "vm.env_script must be a non-empty string"),
                            ('[vm]\nenv_script = ""\n', "vm.env_script must be a non-empty string")):
            with self.subTest(text=text):
                (self.workspace / ".progon" / "config.local.toml").write_text(text)
                with self.assertRaises(ProgonError) as caught:
                    load_config()
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
                self.assertEqual(caught.exception.reason,
                                 "%s: %s" % (self.workspace / ".progon" / "config.local.toml", fault))


class RecordingEnvironment(dict):
    """An environment that notes every name read, and whether it was listed (a listing reads every name)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read = []
        self.listed = False

    def __getitem__(self, name):
        self.read.append(name)
        return super().__getitem__(name)

    def get(self, name, default=None):
        self.read.append(name)
        return super().get(name, default)

    def __contains__(self, name):
        self.read.append(name)
        return super().__contains__(name)

    def __iter__(self):
        self.listed = True
        return super().__iter__()

    def keys(self):
        self.listed = True
        return super().keys()

    def items(self):
        self.listed = True
        return super().items()

    def values(self):
        self.listed = True
        return super().values()


def fingerprinted(base, readable):
    """The fingerprint form: the base, `/id-` and the first 32 lower-case hex digits of the SHA-256 of the UTF-8 readable form."""
    return base + "/id-" + hashlib.sha256(readable.encode("utf-8")).hexdigest()[:32]


class OwnerCase(ConfigCase):
    def write_run(self, run):
        """The local config file with `run` as the body of its [run] table."""
        (self.workspace / ".progon" / "config.local.toml").write_text("[run]\n" + run)

    @contextlib.contextmanager
    def environment(self, env=(), user="me", host="box"):
        """os.environ with `env` added, recording what is read; `user` is getpass's answer, or what it raises."""
        recorder = RecordingEnvironment(os.environ)
        recorder.update(env)
        getuser = mock.patch("getpass.getuser", side_effect=user) if isinstance(user, BaseException) else \
            mock.patch("getpass.getuser", return_value=user)
        with mock.patch.object(os, "environ", recorder), getuser, \
                mock.patch("socket.gethostname", return_value=host):
            yield recorder

    def owner(self, run="", env=(), user="me", host="box"):
        """`(owner, warnings)` of a run with this [run] table and environment."""
        self.write_run(run)
        with self.environment(env, user, host):
            config = load_config()
            return config.owner, config.owner_warnings

    def refusal(self, run="", env=(), user="me", host="box"):
        """The configuration error `.owner` raises, after load_config succeeded, and the names read meanwhile."""
        self.write_run(run)
        with self.environment(env, user, host) as recorder:
            config = load_config()
            with self.assertRaises(ProgonError) as caught:
                config.owner
            with self.assertRaises(ProgonError) as again:
                config.owner_warnings
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
        self.assertEqual(again.exception.reason, caught.exception.reason)
        return caught.exception.reason, recorder

    def assert_identity_unread(self, recorder, extra=()):
        self.assertFalse(recorder.listed, "the environment was listed")
        self.assertEqual([name for name in recorder.read if name in IDENTITY + tuple(extra)], [])


class OwnerSourceTest(OwnerCase):
    """Which source gives the owner, and that a source not taken is not looked at."""

    def test_an_explicit_owner_is_taken_as_it_is_and_nothing_else_is_read(self):
        explicit = " Mixed Case Owner "  # neither trimmed nor lower-cased
        env = {"PROGON_OWNER": explicit, "CLAUDE_CODE_SESSION_ID": "idvalqgood", "MY_BAD": "idvalq/bad"}
        # Straight into the function: run.owner is unusable and the base would fail, yet neither is looked at.
        recorder = RecordingEnvironment(env)
        base = mock.Mock(side_effect=KeyError("no user"))
        self.assertEqual(compose_owner(explicit, "-bad", "f.toml", ["MY_BAD"], base=base, environ=recorder),
                         (" Mixed Case Owner ", []))
        base.assert_not_called()
        self.assert_identity_unread(recorder, ["MY_BAD"])
        # The same through load_config and os.environ.
        self.write_run('owner = "-bad"\nowner_env = ["MY_BAD"]\n')
        with self.environment(env, user=KeyError("no user")) as recorder:
            config = load_config()
            self.assertEqual((config.owner, config.owner_warnings), (" Mixed Case Owner ", []))
        self.assert_identity_unread(recorder, ["MY_BAD"])

    def test_an_empty_explicit_owner_is_as_if_unset(self):
        self.assertEqual(self.owner('owner = "team"\n', {"PROGON_OWNER": ""}), ("team", []))
        self.assertEqual(self.owner("", {"PROGON_OWNER": ""}), ("me@box", []))

    def test_an_empty_run_owner_is_unset_with_or_without_an_explicit_owner(self):
        self.assertEqual(self.owner('owner = ""\n', {"PROGON_OWNER": "explicit"}), ("explicit", []))
        self.assertEqual(self.owner('owner = ""\n'), ("me@box", []))

    def test_no_user_and_no_run_owner_is_the_earlier_error_whatever_identity_there_is(self):
        for error in (KeyError("getpwuid(): uid not found: 1000"), OSError("No username set in the environment")):
            with self.subTest(error=type(error).__name__):
                reason, _ = self.refusal("", {"CLAUDE_CODE_SESSION_ID": "idvalqgood"}, user=error)
                self.assertEqual(reason, NO_OWNER)


class OwnerBaseTest(OwnerCase):
    """The owner's base (`Config.owner_base`): the owner without a session identity, for `report` and `stats`."""

    def base(self, run="", env=(), user="me", host="box"):
        self.write_run(run)
        with self.environment(env, user, host):
            return load_config().owner_base

    def test_the_base_is_progon_owner_else_run_owner_else_user_at_host_never_with_a_session(self):
        session = {"CLAUDE_CODE_SESSION_ID": "idvalqgood", "CODEX_THREAD_ID": "t1"}
        self.assertEqual(self.base('owner = "team"\n', dict(session, PROGON_OWNER="x")), "x")
        self.assertEqual(self.base('owner = "team"\n', session), "team")
        self.assertEqual(self.base("", session), "me@box")
        self.assertEqual(self.base("", dict(session, PROGON_OWNER="")), "me@box")
        with self.environment(session):
            self.assertEqual(Config([], "/r", None, None, Path("/h"), [], None, "f.toml", run_owner="").owner_base,
                             "me@box")
            self.assertEqual(Config([], "/r", None, None, Path("/h"), [], None, "f.toml", run_owner="team").owner,
                             "team/claude=idvalqgood,codex=t1")

    def test_an_empty_run_owner_in_the_file_is_unset(self):
        session = {"CLAUDE_CODE_SESSION_ID": "idvalqgood"}
        self.assertEqual(self.base('owner = ""\n', session), "me@box")
        self.assertEqual(self.base('owner = ""\n', dict(session, PROGON_OWNER="x")), "x")
        self.write_run('owner = ""\n')
        with self.environment(session, "me", "box"):
            self.assertEqual(load_config().owner, "me@box/claude=idvalqgood")
        for run in ("owner = 1\n", "owner = []\n"):
            with self.subTest(run=run):
                self.write_run(run)
                with self.environment({}), self.assertRaises(ProgonError) as caught:
                    load_config()
                self.assertIn("run.owner must be a string", caught.exception.reason)

    def test_an_unusable_source_is_the_owner_refusal(self):
        for run, env, user, source in (('owner = "-team"\n', {}, "me", "run.owner in "),
                                       ("", {"PROGON_OWNER": "-x"}, "me", "PROGON_OWNER "),
                                       ("", {}, "-me", "<user>@<hostname> ")):
            with self.subTest(source=source):
                self.write_run(run)
                with self.environment(env, user):
                    config = load_config()
                    with self.assertRaises(ProgonError) as caught:
                        config.owner_base
                    with self.assertRaises(ProgonError) as composed:
                        config.owner
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
                self.assertTrue(caught.exception.reason.startswith("the run owner from " + source),
                                caught.exception.reason)
                self.assertEqual(caught.exception.reason, composed.exception.reason)  # the owner's refusal, word for word
        with self.environment(user=KeyError("no user")):
            self.write_run("")
            config = load_config()
            with self.assertRaises(ProgonError) as caught:
                config.owner_base
        self.assertEqual(caught.exception.reason, NO_OWNER)


class OwnerUsableTest(OwnerCase):
    """The usability of the owner for each of the three sources once it is taken."""

    BAD_IDENTITY = {"CLAUDE_CODE_SESSION_ID": "idvalq/bad"}

    def assert_refused(self, reason, source, value, recorder):
        self.assertIn(source, reason)
        if len(value) > 1:  # a lone "-" is in any sentence about a leading "-"
            self.assertNotIn(value, reason)
        self.assertNotIn("idvalq", reason)
        self.assert_identity_unread(recorder)

    def test_an_unusable_explicit_owner_is_refused_when_it_is_used(self):
        for value in ("-", "-1", "-0.5", "-alice", "x" * 129, "a\x01b", "a\x7fb", "a\udcffb"):
            with self.subTest(value=value):
                reason, recorder = self.refusal('owner = "team"\n', dict(self.BAD_IDENTITY, PROGON_OWNER=value))
                self.assert_refused(reason, "PROGON_OWNER", value, recorder)

    def test_an_unusable_run_owner_is_refused_when_it_is_used(self):
        # TOML cannot hold a surrogate; C0 and DEL come escaped.
        for toml, value in (("-", "-"), ("-1", "-1"), ("-0.5", "-0.5"), ("-alice", "-alice"), ("x" * 129, "x" * 129),
                            ("a\\u0001b", "a\x01b"), ("a\\u007fb", "a\x7fb")):
            with self.subTest(value=value):
                reason, recorder = self.refusal('owner = "%s"\n' % toml, self.BAD_IDENTITY)
                self.assert_refused(reason, "run.owner", value, recorder)
                self.assertIn("config.local.toml", reason)

    def test_an_unusable_user_at_host_is_refused_when_it_is_used(self):
        # The whole `<user>@<host>` is the owner: its length counts the host.
        for user in ("-x", "u" * 125, "a\x01", "a\udcff"):
            with self.subTest(user=user):
                reason, recorder = self.refusal("", self.BAD_IDENTITY, user=user)
                self.assert_refused(reason, "<user>@<hostname>", user + "@box", recorder)

    def test_owners_at_the_limits_are_taken_as_they_are(self):
        for run, owner in (('owner = "%s"\n' % ("o" * 128), "o" * 128),
                           ('owner = "%s"\n' % ("я" * 128), "я" * 128)):
            with self.subTest(owner=owner[:3]):
                self.assertEqual(self.owner(run), (owner, []))
        self.assertEqual(self.owner("", user="u" * 124), ("u" * 124 + "@box", []))


class OwnerIdentityTest(OwnerCase):
    """The session identity added to the base."""

    def test_each_recognised_cli_gives_its_labelled_pair(self):
        for name, owner in (("CLAUDE_CODE_SESSION_ID", "team/claude=v1"), ("CODEX_THREAD_ID", "team/codex=v1"),
                            ("GROK_SESSION_ID", "team/grok=v1"), ("KIMI_CODE_SESSION_ID", "team/kimi=v1")):
            with self.subTest(name=name):
                self.assertEqual(self.owner('owner = "team"\n', {name: "v1"}), (owner, []))

    def test_all_of_them_count_in_one_order_whatever_the_order_of_the_environment(self):
        pairs = [("CLAUDE_CODE_SESSION_ID", "a1"), ("CODEX_THREAD_ID", "b2"), ("GROK_SESSION_ID", "c3"),
                 ("KIMI_CODE_SESSION_ID", "d4"), ("CODEX_TOOL_CALL_ID", "e5"), ("CODEX_SESSION_ID", "f6")]
        for order in (pairs, pairs[::-1], pairs[2:] + pairs[:2]):
            with self.subTest(first=order[0][0]):
                self.assertEqual(self.owner('owner = "team"\n', dict(order)),
                                 ("team/claude=a1,codex=b2,grok=c3,kimi=d4", []))
                self.assertEqual(compose_owner(None, "team", "f.toml", [], environ=dict(order)),
                                 ("team/claude=a1,codex=b2,grok=c3,kimi=d4", []))

    def test_a_kimi_session_value_is_taken(self):
        value = "session_0f8fad5b-d9cb-469f-a165-70867728950e"
        self.assertEqual(len(value), 44)
        self.assertEqual(self.owner('owner = "team"\n', {"KIMI_CODE_SESSION_ID": value}), ("team/kimi=" + value, []))

    def test_owner_env_comes_after_the_recognised_clis_and_each_name_counts_once_at_its_first_place(self):
        run = 'owner = "base"\nowner_env = ["ZED_ID", "CODEX_THREAD_ID", "ALPHA_ID", "ZED_ID"]\n'
        self.assertEqual(self.owner(run, {"CODEX_THREAD_ID": "c", "ZED_ID": "z", "ALPHA_ID": "a"}),
                         ("base/codex=c,ZED_ID=z,ALPHA_ID=a", []))

    def test_a_value_is_taken_only_from_1_to_64_characters_of_its_alphabet(self):
        accepted = {"MY_EMPTY": "", "MY_64": "idvalq" + "6" * 58, "MY_MARKS": "idvalq_.:-"}
        rejected = {"MY_65": "idvalq" + "6" * 59, "MY_SLASH": "idvalq/", "MY_COMMA": "idvalq,",
                    "MY_EQUALS": "idvalq=", "MY_SPACE": "idvalq ", "MY_ACCENT": "idvalqé",
                    "MY_DIGIT": "idvalq٣", "MY_NEWLINE": "idvalq\n"}
        names = list(accepted) + list(rejected) + ["MY_SLASH"]  # a repeated rejected name gives one record
        owner, warnings = self.owner('owner = "team"\nowner_env = [%s]\n' % ", ".join('"%s"' % n for n in names),
                                     dict(accepted, **rejected))
        self.assertEqual(owner, "team/MY_64=%s,MY_MARKS=idvalq_.:-" % accepted["MY_64"])
        self.assertEqual(sorted(name for name, _ in warnings), sorted(rejected))
        for record in warnings:
            with self.subTest(record=record[0]):
                self.assertTrue(record[1])
                self.assertNotIn("idvalq", str(record))


class OwnerEnvKeyTest(OwnerCase):
    """`run.owner_env` is checked when the config is loaded."""

    def test_a_key_of_the_wrong_kind_or_with_a_wrong_name_does_not_load(self):
        for value in ('"X"', "[1]", '[""]', '{ a = "b" }', '["1A"]', '["A-B"]',
                      '["claude"]', '["codex"]', '["grok"]', '["kimi"]', '["OK", "kimi"]',
                      '["PROGON_OWNER_WARNED"]', '["PROGON_X"]', '["OK", "PROGON_X"]'):
            with self.subTest(value=value):
                self.write_run('owner = "team"\nowner_env = %s\n' % value)
                with self.environment(), self.assertRaises(ProgonError) as caught:
                    load_config()
                self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
                self.assertIn("run.owner_env", caught.exception.reason)
                self.assertIn("config.local.toml", caught.exception.reason)

    def test_a_label_or_progon_s_prefix_in_another_case_and_an_empty_list_are_taken(self):
        self.assertEqual(self.owner('owner = "team"\nowner_env = ["Claude"]\n', {"Claude": "x"}),
                         ("team/Claude=x", []))
        self.assertEqual(self.owner('owner = "team"\nowner_env = ["progon_x"]\n', {"progon_x": "y"}),
                         ("team/progon_x=y", []))
        self.assertEqual(self.owner('owner = "team"\nowner_env = []\n', {"CODEX_THREAD_ID": "c"}),
                         self.owner('owner = "team"\n', {"CODEX_THREAD_ID": "c"}))


class OwnerDistinctTest(OwnerCase):
    """Different identities give different owners, the same give the same."""

    def test_different_identities_or_bases_give_different_owners(self):
        run = 'owner = "team"\nowner_env = ["A", "B"]\n'
        for left, right in (({"CODEX_THREAD_ID": "x"}, {"CODEX_THREAD_ID": "y"}),
                            ({"CODEX_THREAD_ID": "x"}, {"CODEX_THREAD_ID": "x", "GROK_SESSION_ID": "y"}),
                            ({"A": "x", "B": "yz"}, {"A": "xy", "B": "z"}),
                            ({"CLAUDE_CODE_SESSION_ID": "p", "CODEX_THREAD_ID": "c1"},
                             {"CLAUDE_CODE_SESSION_ID": "p", "CODEX_THREAD_ID": "c2"})):
            with self.subTest(left=left, right=right):
                self.assertNotEqual(self.owner(run, left)[0], self.owner(run, right)[0])
        same = {"CODEX_THREAD_ID": "x"}
        self.assertNotEqual(self.owner('owner = "team"\n', same)[0], self.owner('owner = "team2"\n', same)[0])
        self.assertEqual(self.owner(run, same), self.owner(run, same))

    def test_a_base_without_pairs_equal_to_a_built_owner_is_the_same_owner(self):
        self.assertEqual(self.owner('owner = "team/codex=x"\n')[0],
                         self.owner('owner = "team"\n', {"CODEX_THREAD_ID": "x"})[0])

    def test_without_a_taken_identity_the_owner_is_the_earlier_one(self):
        for env in ({}, {name: "" for name in IDENTITY}, {name: "idvalq/bad" for name in IDENTITY}):
            with self.subTest(env=sorted(env.values())[:1]):
                self.assertEqual(self.owner('owner = "team"\n', env)[0], "team")
                self.assertEqual(self.owner("", env)[0], "me@box")


class OwnerFingerprintTest(OwnerCase):
    """Past 128 characters the pairs give way to a fingerprint of the whole readable form."""

    def assert_fingerprint(self, owner, base):
        self.assertTrue(owner.startswith(base + "/id-"), owner)
        self.assertRegex(owner[len(base) + 4:], r"\A[0-9a-f]{32}\Z")

    def test_the_readable_form_stays_while_it_fits(self):
        # 128 characters either way; the Cyrillic base makes it far more than 128 bytes.
        for base in ("t" * 100, "б" * 100):
            with self.subTest(base=base[0]):
                owner = self.owner('owner = "%s"\n' % base, {"CLAUDE_CODE_SESSION_ID": "v" * 20})[0]
                self.assertEqual(owner, base + "/claude=" + "v" * 20)
                self.assertEqual(len(owner), 128)

    def test_one_character_more_gives_the_fingerprint_of_the_whole_readable_form(self):
        readable = "t" * 92 + "/claude=" + "v" * 29
        self.assertEqual(len(readable), 129)
        owner = self.owner('owner = "%s"\n' % ("t" * 92), {"CLAUDE_CODE_SESSION_ID": "v" * 29})[0]
        self.assertEqual(owner, fingerprinted("t" * 92, readable))
        self.assert_fingerprint(owner, "t" * 92)
        self.assertEqual(len(owner), 128)

    def test_a_short_base_keeps_all_of_itself_and_a_cyrillic_base_hashes_as_utf_8(self):
        env = {"CLAUDE_CODE_SESSION_ID": "v" * 64, "CODEX_THREAD_ID": "w" * 6}
        for base in ("b" * 50, "б" * 50):
            with self.subTest(base=base[0]):
                readable = base + "/claude=" + "v" * 64 + ",codex=" + "w" * 6
                owner = self.owner('owner = "%s"\n' % base, env)[0]
                self.assertEqual(owner, fingerprinted(base, readable))
                self.assert_fingerprint(owner, base)

    def test_a_long_base_is_cut_at_its_end_to_fit(self):
        base = "t" * 101
        readable = base + "/claude=" + "v" * 20
        owner = self.owner('owner = "%s"\n' % base, {"CLAUDE_CODE_SESSION_ID": "v" * 20})[0]
        self.assertEqual(owner, fingerprinted("t" * 92, readable))
        self.assertEqual(len(owner), 128)

    def test_fingerprints_tell_pairs_and_bases_apart(self):
        long_pairs = {"CLAUDE_CODE_SESSION_ID": "v" * 64, "CODEX_THREAD_ID": "w" * 64}
        base = 'owner = "%s"\n' % ("t" * 60)
        self.assertNotEqual(self.owner(base, long_pairs)[0],
                            self.owner(base, dict(long_pairs, GROK_SESSION_ID="g"))[0])
        # Two bases cut to the same 92 characters still differ by the fingerprint of the whole.
        left = self.owner('owner = "%s"\n' % ("c" * 100 + "A"), long_pairs)[0]
        right = self.owner('owner = "%s"\n' % ("c" * 100 + "B"), long_pairs)[0]
        self.assertEqual(left[:92], right[:92])
        self.assertNotEqual(left, right)

    def test_every_owner_built_from_a_usable_base_is_usable(self):
        builtins = {name: "v" * 64 for name in IDENTITY}
        own = {"MY_%02d" % i: "%02d" % i + "x" * 62 for i in range(20)}
        run_env = "owner_env = [%s]\n" % ", ".join('"%s"' % n for n in own)
        for base in ("b" * 128, "team lead é ж"):
            for count in (0, 1, 4):
                env = dict(list(builtins.items())[:count], **own)
                with self.subTest(base=base[:4], builtins=count):
                    owner = self.owner('owner = "%s"\n%s' % (base, run_env), env)[0]
                    self.assertTrue(1 <= len(owner) <= 128, len(owner))
                    self.assertIsNone(re.search(r"[\x00-\x1f\x7f]", owner))
                    owner.encode("utf-8")
                    self.assertFalse(owner.startswith("-"))


if __name__ == "__main__":
    unittest.main()
