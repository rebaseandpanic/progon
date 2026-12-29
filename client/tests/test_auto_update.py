"""Auto-update before a new run (docs/configuration.md "Updating progon"): a VM serving a newer progon.pyz
replaces the running one, which is executed again with the same arguments; otherwise one line names the update."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, debts, install, model, orchestrate, server, store
from progon.config import IDENTITY_VARIABLES, Config
from progon.errors import EXIT_USAGE, ProgonError, UsageError
from tests.test_update import FakeCopy, make_pyz

ROOT = "/srv/progon"
OWN = "0.9.9"  # this client's VERSION in these tests: 0.10.0 is newer only when compared as numbers


def hello(version):
    return 0, json.dumps({"ok": True, "server_version": "0.4.6", "protocol": 1, "client_version": version,
                          "client_path": ROOT + "/dist/progon.pyz"}).encode(), b""


def reply_without_version():
    return 0, json.dumps({"ok": True, "server_version": "0.1.0", "protocol": 1}).encode(), b""


def outdated(version):
    return 4, json.dumps({"ok": False, "error": {"code": "client_outdated", "message": "m", "details": {
        "server_protocol": 2, "client_version": version}}}).encode(), b""


UNREACHABLE = (255, b"", b"ssh: connect to host h1: Connection timed out\n")


class FakeVms(FakeCopy):
    """`hello` and scp of two VMs: `replies[host]` answers hello, `sources[host]` is what scp copies."""

    def __init__(self, replies, sources=None):
        super().__init__(sources or {})
        self.replies = replies
        self.commands = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        self.commands.append((host, argv[2]))
        return self.replies[host]


class ReleasingVms(FakeVms):
    """FakeVms whose VMs also release any grant asked: `released` lists the grant ids."""

    def __init__(self, replies, sources=None):
        super().__init__(replies, sources)
        self.released = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] != "release":
            return super().run(host, argv, stdin, stdout, timeout, interrupt)
        self.commands.append((host, "release"))
        self.released.append(argv[argv.index("--grant") + 1])
        return 0, json.dumps({"ok": True, "state": "released"}).encode(), b""


IDENTITY = tuple(name for _, name in IDENTITY_VARIABLES)
BAD_SESSION = "my_session/bad"  # a value of an agent's session variable the owner leaves out: it has a `/`


class ReadNames(dict):
    """An environment that notes each name read from it: a name looked up (`get`, `[]`, `in`), or every name when it
    is listed (iteration, `keys`, `items`, `values`), as picking variables by listing them reads them all. While
    `paused` (the environment of ssh, copied whole at the transport) nothing is noted."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read = []
        self.paused = False

    def _note(self, names):
        if not self.paused:
            self.read.extend(names)

    def __getitem__(self, name):
        self._note([name])
        return super().__getitem__(name)

    def get(self, name, default=None):
        self._note([name])
        return super().get(name, default)

    def __contains__(self, name):
        self._note([name])
        return super().__contains__(name)

    def __iter__(self):
        self._note(list(super().keys()))
        return super().__iter__()

    def keys(self):
        self._note(list(super().keys()))
        return super().keys()

    def items(self):
        self._note(list(super().keys()))
        return super().items()

    def values(self):
        self._note(list(super().keys()))
        return super().values()


def _naming(text, name):
    """The lines of `text` that name the variable `name` as a word of its own."""
    word = re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name))
    return [line for line in text.splitlines() if word.search(line)]


def assert_warned(test, out, err, expected, absent=()):
    """One command's output: each variable of `expected` ({name: value}) left out of the owner is said in exactly one
    stderr line of its own, which names no other of them and ends with a reason after the warning's text (`...: why`);
    stdout names none of them; no value is in either stream; the names of `absent` are in no line of either."""
    for name, value in expected.items():
        lines = _naming(err, name)
        test.assertEqual(len(lines), 1, err)
        test.assertEqual([other for other in expected if other != name and _naming(lines[0], other)], [], lines[0])
        head, colon, reason = lines[0].rpartition(": ")
        test.assertTrue(colon and _naming(head, name) and reason.strip(), lines[0])  # the reason, after the text
        test.assertEqual(_naming(out, name), [], out)
        if value:
            test.assertNotIn(value, out + err)
    for name in absent:
        test.assertEqual(_naming(out, name) + _naming(err, name), [], out + err)


def assert_warned_once(test, out, err, name, value):
    assert_warned(test, out, err, {name: value})


def stop_at_prepare(*args, **kwargs):
    """In place of orchestrate.prepare: the run stops there with a line on stdout, none on stderr."""
    raise ProgonError("snapshot", "stopped where the run prepares")


class AutoUpdateTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.target = self.directory / "bin" / "progon"
        self.target.parent.mkdir()
        self.target.write_bytes(b"old pyz")
        self.config = Config(["u@h1", "u@h2"], ROOT, None, "agent", self.directory, [], None, "environment")
        self.execs = []
        for patcher in (mock.patch("progon.cli.running_pyz", return_value=self.target),
                        mock.patch("progon.cli.VERSION", OWN),
                        mock.patch.dict(os.environ, clear=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED, cli.OWNER_WARNED):
            os.environ.pop(name, None)

    def pyz(self, version):
        path = self.directory / ("%s.pyz" % version)
        make_pyz(path, version)
        return path

    def update(self, fake):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.auto_update(self.config, ["demo", "unit", "--background"], transport=fake,
                            execv=lambda *args: self.execs.append(args))
        return out.getvalue().splitlines()

    def test_a_newer_pyz_replaces_this_one_which_runs_again_with_the_same_arguments(self):
        newest = self.pyz("0.10.0+aaa1111")
        fake = FakeVms({"u@h1": hello("0.9.10+bbb2222"), "u@h2": hello("0.10.0+aaa1111")},
                       {"u@h1": self.pyz("0.9.10+bbb2222"), "u@h2": newest})
        self.assertEqual(self.update(fake), ["progon updated 0.9.9 -> 0.10.0"])
        self.assertEqual(self.target.read_bytes(), newest.read_bytes())
        self.assertEqual(fake.copied, [("u@h2", ROOT + "/dist/progon.pyz")])  # the VM with the newest copy
        self.assertEqual(self.execs, [(sys.executable, [sys.executable, str(self.target.resolve()),
                                                        "demo", "unit", "--background"])])
        self.assertEqual(os.environ[cli.AUTO_UPDATED], "0.10.0+aaa1111")
        self.assertEqual(sorted(p.name for p in self.target.parent.iterdir()), ["progon"])

    def test_a_vm_that_refuses_the_protocol_still_names_its_client(self):
        fake = FakeVms({"u@h1": outdated("1.0.0+ccc3333"), "u@h2": UNREACHABLE},
                       {"u@h1": self.pyz("1.0.0+ccc3333")})
        self.assertEqual(self.update(fake), ["progon updated 0.9.9 -> 1.0.0"])
        self.assertEqual(len(self.execs), 1)

    def test_nothing_happens_when_no_vm_serves_a_newer_client(self):
        for replies in ({"u@h1": hello("0.9.9+ddd4444"), "u@h2": hello("0.9.8+eee5555")},
                        {"u@h1": reply_without_version(), "u@h2": UNREACHABLE},
                        {"u@h1": hello("0.10"), "u@h2": hello("not a version")}):
            with self.subTest(replies=replies):
                fake = FakeVms(replies)
                self.assertEqual(self.update(fake), [])
                self.assertEqual((fake.copied, self.execs, self.target.read_bytes()), ([], [], b"old pyz"))

    def test_the_hint_when_auto_update_is_off(self):
        os.environ[cli.NO_AUTO_UPDATE] = "1"
        fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": hello("0.10.0+aaa1111")},
                       {"u@h1": self.pyz("0.10.0+aaa1111")})
        self.assertEqual(self.update(fake), ["progon 0.10.0 is on the VMs (you have 0.9.9): progon update"])
        self.assertEqual((fake.copied, self.execs, self.target.read_bytes()), ([], [], b"old pyz"))

    def test_a_download_of_another_version_is_not_installed_and_the_run_goes_on(self):
        fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": UNREACHABLE},
                       {"u@h1": self.pyz("0.10.1+fff6666")})
        lines = self.update(fake)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("progon 0.10.0 is on the VMs (you have 0.9.9): progon update; "
                                            "auto-update failed: "), lines[0])
        self.assertIn("vm1: the downloaded progon.pyz is 0.10.1+fff6666, not 0.10.0+aaa1111", lines[0])
        self.assertEqual((self.execs, self.target.read_bytes()), ([], b"old pyz"))
        self.assertEqual(sorted(p.name for p in self.target.parent.iterdir()), ["progon"])

    def test_the_hint_when_the_pyz_cannot_be_replaced(self):
        if os.geteuid() == 0:
            self.skipTest("root can write any directory")
        os.chmod(self.target.parent, 0o555)
        self.addCleanup(os.chmod, self.target.parent, 0o755)
        fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": UNREACHABLE}, {"u@h1": self.pyz("0.10.0+aaa1111")})
        self.assertEqual(self.update(fake), ["progon 0.10.0 is on the VMs (you have 0.9.9): progon update; "
                                             "auto-update: %s is not writable" % self.target.parent.resolve()])
        self.assertEqual((fake.copied, self.execs), ([], []))

    def test_a_vm_that_did_not_answer_hello_is_not_asked_by_the_next_run(self):
        fake = FakeVms({"u@h1": hello("0.9.9+ddd4444"), "u@h2": UNREACHABLE})
        self.assertEqual(self.update(fake), [])
        self.assertIn(("u@h2", "hello"), fake.commands)
        again = FakeVms({"u@h1": hello("0.9.9+ddd4444"), "u@h2": hello("0.10.0+aaa1111")})
        self.assertEqual(self.update(again), [])
        self.assertEqual(again.commands, [("u@h1", "hello")])

    def test_a_checkout_and_a_client_just_updated_ask_no_vm(self):
        fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": hello("0.10.0+aaa1111")})
        with mock.patch("progon.cli.running_pyz", return_value=None):
            self.assertEqual(self.update(fake), [])
        os.environ[cli.AUTO_UPDATED] = "0.10.0+aaa1111"
        self.assertEqual(self.update(fake), [])
        self.assertNotIn(cli.AUTO_UPDATED, os.environ)  # what the updated client starts does not inherit it
        self.assertEqual((fake.commands, self.execs), ([], []))


class PackageAutoUpdateTest(unittest.TestCase):
    """An installed package never replaces its files: it names the upgrade command, and stops when a VM requires it."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.config = Config(["u@h1", "u@h2"], ROOT, None, "agent", self.directory, [], None, "environment")
        self.package = install.Installation(install.PACKAGE, self.directory / "progon", "uv tool",
                                            ["uv", "tool", "upgrade", "progon"])
        for patcher in (mock.patch("progon.cli.installation", side_effect=lambda: self.package),
                        mock.patch("progon.cli.VERSION", OWN), mock.patch.dict(os.environ, clear=False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED, cli.OWNER_WARNED):
            os.environ.pop(name, None)

    def update(self, fake):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.auto_update(self.config, ["demo", "unit"], transport=fake,
                            execv=lambda *args: self.fail("a package is never executed again"))
        return out.getvalue().splitlines()

    def test_a_newer_client_on_the_vms_is_one_line_with_the_upgrade_command_and_the_run_goes_on(self):
        for off in ("", "1"):
            with self.subTest(no_auto_update=off):
                os.environ[cli.NO_AUTO_UPDATE] = off
                fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": hello("0.9.10+bbb2222")}, {})
                self.assertEqual(self.update(fake), ["progon 0.10.0 is available: uv tool upgrade progon"])
                self.assertEqual(fake.copied, [])

    def test_a_vm_that_refuses_this_protocol_stops_the_run_with_the_upgrade_command(self):
        fake = FakeVms({"u@h1": hello("0.9.9+ddd4444"), "u@h2": outdated("1.0.0+ccc3333")}, {})
        with self.assertRaises(ProgonError) as caught:
            self.update(fake)
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("vm2", caught.exception.reason)
        self.assertTrue(caught.exception.reason.endswith(": uv tool upgrade progon"), caught.exception.reason)
        self.assertEqual(fake.copied, [])

    def test_nothing_is_said_when_the_package_is_as_new_as_the_vms(self):
        fake = FakeVms({"u@h1": hello("0.9.9+ddd4444"), "u@h2": UNREACHABLE}, {})
        self.assertEqual(self.update(fake), [])

    def test_a_tool_without_an_upgrade_command_is_named(self):
        self.package = install.Installation(install.PACKAGE, self.directory / "progon", "conda", None)
        fake = FakeVms({"u@h1": hello("0.10.0+aaa1111"), "u@h2": UNREACHABLE}, {})
        self.assertEqual(self.update(fake), ["progon 0.10.0 is available: upgrade progon with conda"])


class CommandsTest(unittest.TestCase):
    """Only a command that starts a new run asks the VMs; commands on existing runs and `check` do not."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.fake = FakeVms({"u@h1": hello("99.0.0+aaa1111"), "u@h2": UNREACHABLE}, {"u@h1": "scp exit 1: denied"})
        env = {"PROGON_CONFIG": str(self.directory / "none.toml"), "PROGON_VM_HOSTS": "u@h1,u@h2",
               "PROGON_VM_ROOT": ROOT, "PROGON_OWNER": "agent", "PROGON_HOME": str(self.directory),
               "PROGON_PROFILE_PATH": str(self.directory)}
        for patcher in (mock.patch("progon.cli.running_pyz", return_value=self.directory / "progon"),
                        mock.patch("progon.server.SshTransport", return_value=self.fake),
                        mock.patch.dict(os.environ, env)):
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.directory / "progon").write_bytes(b"old pyz")
        # nothing of the environment the tests run in: an agent's session, a marker of an earlier client
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED, cli.OWNER_WARNED, "PROGON_ENV_SCRIPT") + IDENTITY:
            os.environ.pop(name, None)
        self.err = self.out = ""

    def main(self, argv):
        """`(code, stdout lines)` of the command; what it wrote on stderr is in self.err."""
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(argv)
        self.err = err.getvalue()
        self.out = out.getvalue()
        return code, out.getvalue().splitlines()

    def test_a_run_its_local_checks_refuse_asks_no_vm(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        for argv in (["demo", "unit", "--kep"], ["nothere", "unit"], ["demo", "integration"],
                     ["demo", "unit", "--cpu", "nan"], ["demo", "unit", "--baseline-without", "absent.patch"],
                     ["demo", "unit", "--split", "2"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.main(argv)[0], EXIT_USAGE)
                self.assertEqual(self.fake.commands, [])

    def test_a_run_whose_local_checks_pass_asks_the_vms_before_it_prepares(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        with mock.patch("progon.orchestrate.prepare", side_effect=UsageError("stopped after the update check")):
            code, lines = self.main(["demo", "unit"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertEqual([c for _, c in self.fake.commands], ["hello", "hello"])
        self.assertTrue(lines[0].startswith("progon 99.0.0 is on the VMs (you have %s): progon update; "
                                            "auto-update failed: " % cli.VERSION), lines)

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_an_installed_pyz_replays_the_group_and_its_owner_warnings_after_updating(self):
        self.git_repo()
        for script in ("focus.sh", "other.sh"):
            (self.directory / "repo" / script).write_text("exit 0\n")
        (self.directory / "demo.toml").write_text(
            'schema = 1\nroot = "repo"\n[defaults]\nadapter = "shell"\nimage = "python:3.12"\n'
            '[kind.unit.selection]\ndefault = ["other.sh"]\n')
        (self.directory / "alternate").mkdir()
        alternate = self.directory / "alternate" / "demo.toml"
        alternate.write_text('schema = 1\nroot = "../repo"\n[defaults]\nadapter = "shell"\nimage = "python:3.12"\n'
                             '[kind.integration.selection]\ndefault = ["other.sh"]\n')
        newest = self.directory / "new.pyz"
        make_pyz(newest, "99.0.0+aaa1111")
        self.fake.sources["u@h1"] = newest
        os.environ["MY_A"] = BAD_SESSION

        class ExecHandoff(BaseException):
            pass

        execs = []
        launched = []
        auto_update = cli.auto_update

        def execv(program, argv):
            execs.append((program, argv))
            raise ExecHandoff

        def update(*args, **kwargs):
            return auto_update(*args, **kwargs, execv=execv)

        def start(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            run = store.read_json(run_dir / "run.json")
            launched.append((plan["kind"], plan["selection"]["targets"], plan["keep"], run["quota_wait_seconds"]))

        argv = ["--group", "--background", "--quota-wait", "123", "--part", "demo", "unit", "--keep", "focus.sh",
                "--part", "demo", "integration", "--profile", str(alternate), "--quota-wait=4"]
        with self.source(run='owner = "team"\nowner_env = ["MY_A"]\n'), \
                mock.patch.object(cli, "auto_update", side_effect=update), \
                mock.patch.object(orchestrate, "start_background", side_effect=start):
            first_out, first_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(first_out), contextlib.redirect_stderr(first_err):
                try:
                    cli.main(argv)
                except ExecHandoff:
                    pass
                else:
                    self.fail(first_out.getvalue() + first_err.getvalue())
            (program, replay), = execs
            self.assertEqual((program, replay[:2]), (sys.executable, [sys.executable, str(self.directory / "progon")]))
            self.assertEqual(replay[2:], argv)
            self.assertEqual((self.directory / "progon").read_bytes(), newest.read_bytes())
            self.assertFalse(launched)
            code, lines = self.main(replay[2:])
        self.assertEqual(code, 0, (lines, self.err))
        self.assertEqual(launched, [("unit", ["focus.sh"], True, 123), ("integration", ["other.sh"], False, 4)])
        self.assertEqual(self.fake.commands, [("u@h1", "hello"), ("u@h2", "hello")])
        assert_warned_once(self, first_out.getvalue(), first_err.getvalue(), "MY_A", BAD_SESSION)
        assert_warned(self, self.out, self.err, {}, absent=["MY_A"])

    def test_without_ssh_the_run_stops_with_a_configuration_error_before_it_prepares(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')

        class NoSsh:
            def run(self, *args, **kwargs):
                raise ProgonError("config", "cannot run ssh: No such file or directory")

        with mock.patch("progon.server.SshTransport", return_value=NoSsh()), \
                mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
            code, lines = self.main(["demo", "unit"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("cannot run ssh", lines[-1])

    def test_a_missing_env_script_stops_a_run_of_any_installation_before_any_vm(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        checkout = install.Installation(install.CHECKOUT, "/src/progon")
        with mock.patch.dict(os.environ, {"PROGON_ENV_SCRIPT": str(self.directory / "absent.sh")}), \
                mock.patch("progon.cli.installation", return_value=checkout), \
                mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
            code, lines = self.main(["demo", "unit", "--background"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("vm.env_script %s does not exist" % (self.directory / "absent.sh"), lines[-1])
        self.assertEqual(self.fake.commands, [])

    def test_an_env_script_that_fails_stops_the_run_before_any_vm(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        script = self.directory / "ssh-env.sh"
        script.write_text("export SSH_AUTH_SOCK=/nonexistent\nfalse\n")  # its last command fails, no `exit`
        with mock.patch.dict(os.environ, {"PROGON_ENV_SCRIPT": str(script)}), \
                mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
            code, lines = self.main(["demo", "unit"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("sourcing vm.env_script %s failed (exit 1)" % script, lines[-1])
        self.assertEqual(self.fake.commands, [])

    def test_a_package_a_vm_refuses_stops_the_run_with_exit_64_also_when_the_vm_names_no_client(self):
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        self.fake.replies["u@h1"] = outdated(None)  # its dist/progon.pyz is missing or unreadable
        package = install.Installation(install.PACKAGE, self.directory / "progon", "uv tool",
                                       ["uv", "tool", "upgrade", "progon"])
        with mock.patch("progon.cli.installation", return_value=package), \
                mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
            code, lines = self.main(["demo", "unit"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertTrue(lines[-1].startswith("configuration error: stage=config reason=vm1 refuses progon"), lines)
        self.assertTrue(lines[-1].endswith("upgrade: uv tool upgrade progon"), lines)

    def test_a_profile_named_after_a_command_leaves_the_command_working_and_its_usage_error_names_it(self):
        for name in ("status", "cancel", "list", "wait"):
            (self.directory / ("%s.toml" % name)).write_text('schema = 1\n')  # on PROGON_PROFILE_PATH
        code, _ = self.main(["list"])
        self.assertEqual(code, 0)
        for argv in (["status", "last"], ["cancel", "last"], ["wait", "--all"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.main(argv)
                self.assertNotIn("named after the command", err.getvalue())  # what the command says, as ever
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["status", "unit"])  # meant as the project `status`, kind `unit`
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("%s is named after the command `progon status`" % (self.directory / "status.toml"),
                      err.getvalue())

    def test_a_profile_named_stats_leaves_progon_stats_the_command_and_its_usage_error_names_it(self):
        (self.directory / "stats.toml").write_text('schema = 1\n')  # on PROGON_PROFILE_PATH
        with mock.patch("progon.server.local_transport", side_effect=AssertionError("a VM was asked")):
            for argv, noted in ((["stats", "unit"], True), (["stats", "last"], False), (["stats", "--bogus"], False)):
                with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                    with contextlib.redirect_stdout(io.StringIO()):
                        code = cli.main(argv)
                    self.assertEqual(code, EXIT_USAGE)
                    self.assertTrue(err.getvalue().startswith("progon: stats does not take"), err.getvalue())
                    self.assertEqual("%s is named after the command `progon stats`" % (self.directory / "stats.toml")
                                     in err.getvalue(), noted)

    def profile(self, kinds):
        (self.directory / "demo.toml").write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\n'
                                                  'image = "golang:1.27"\n' + kinds)

    def test_commands_on_existing_runs_and_check_ask_no_vm(self):
        for argv in (["check", "demo", "unit"], ["status", "last"], ["wait", "last"], ["show", "last"],
                     ["list"], ["cancel", "last"]):
            with self.subTest(argv=argv):
                self.main(argv)
                self.assertEqual(self.fake.commands, [])

    # The owner of a run (docs/configuration.md "The run owner"): worked out once per command that starts a run,
    # before any VM; each identity variable it leaves out is one line on stderr for the whole command.

    @contextlib.contextmanager
    def source(self, env=(), run=None, user="me"):
        """The owner's sources: `env` added to the environment (PROGON_OWNER unset unless it is there), `run` the
        body of the [run] table of the config file (None: no file), `user` what getpass answers. Yields the file."""
        config = Path(os.environ["PROGON_CONFIG"])
        config.unlink(missing_ok=True)
        if run is not None:
            config.write_text("[run]\n" + run)
        with mock.patch.dict(os.environ, env), mock.patch("getpass.getuser", return_value=user):
            if "PROGON_OWNER" not in env:
                os.environ.pop("PROGON_OWNER", None)
            yield config

    @contextlib.contextmanager
    def reading(self):
        """os.environ noting each name a command reads from it. The SSH transport's copy is taken whole without a
        note, and is a recorder too, writing to the same list: a name read from it later is noted. The transport
        itself (SshTransport, a double here) only keeps the copy."""
        environ = ReadNames(os.environ)
        load = server.load_environment

        def load_environment(env_script):
            environ.paused = True
            try:
                copy = ReadNames(load(env_script))
            finally:
                environ.paused = False
            copy.read = environ.read
            return copy

        with mock.patch.object(os, "environ", environ), \
                mock.patch("progon.server.load_environment", side_effect=load_environment):
            yield environ

    def unusable_sources(self):
        """(what the configuration error names, environment, [run] table, getpass's user) of each source the owner can
        come from, each unusable: it starts with `-`."""
        return [(("PROGON_OWNER",), {"PROGON_OWNER": "-1"}, None, "me"),
                (("run.owner in", Path(os.environ["PROGON_CONFIG"]).name), {}, 'owner = "-"\n', "me"),
                (("<user>@<hostname>",), {}, None, "-x")]

    def said(self, name):
        """The lines of the last command's stderr that name `name`."""
        return [line for line in self.err.splitlines() if name in line]

    def assert_said_once(self, name, value):
        assert_warned_once(self, self.out, self.err, name, value)

    def git_repo(self):
        """repo/, the profile's root, as a git repository with one commit of a Go module."""
        repo = self.directory / "repo"
        repo.mkdir()
        (repo / "go.mod").write_text("module example.com/demo\n")
        (repo / "a.go").write_text("package demo\n")
        for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "A"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True)

    def finished_run(self, run_id, finished=True):
        """A run of demo unit in PROGON_HOME: finished green, or one whose supervisor is gone without a result."""
        run_dir = self.directory / "runs" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "kind": "unit"}))
        (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": 0, "vm": "vm1"} if finished
                                                       else {"status": "running"}))
        if finished:
            report = model.new_report({"run_id": run_id, "project": "demo", "kind": "unit", "seconds": 3})
            report["results"]["tests"] = [model.new_test("TestA", model.PASSED, ["p"])]
            model.write_report(run_dir / "report.json", report)
            (run_dir / "summary.txt").write_text("progon demo unit: summary of %s\n" % run_id)

    def owe(self, gid):
        """A release debt in PROGON_HOME: the grant `gid` on vm1, left by an earlier run."""
        from types import SimpleNamespace
        srv = SimpleNamespace(label="vm1", host="u@h1", root=ROOT)
        grant = SimpleNamespace(grant_id=gid, token="tok-1", reply={})
        debts.Hold.open(self.directory, srv, grant, run_id="demo-unit-1", owner="agent").owe()

    def debts(self):
        base = debts.directory(self.directory)
        return sorted(p.name for p in base.glob("*.json")) if base.is_dir() else []

    def test_an_unusable_owner_source_stops_a_run_before_any_vm_without_a_line_of_the_identity(self):
        # a run of one stops at an unusable source before any VM, and says nothing of the identity
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        os.environ["CLAUDE_CODE_SESSION_ID"] = BAD_SESSION
        for named, env, run, user in self.unusable_sources():
            with self.subTest(source=named[0]):
                self.fake.commands.clear()
                with self.source(env, run, user), \
                        mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
                    code, lines = self.main(["demo", "unit"])
                self.assertEqual(code, EXIT_USAGE)
                self.assertEqual(self.fake.commands, [])  # not even the hello of the auto-update
                self.assertTrue(lines[-1].startswith("configuration error: stage=config "), lines)
                for part in named:
                    self.assertIn(part, lines[-1])
                self.assertEqual(self.said("CLAUDE_CODE_SESSION_ID"), [])
        # the control on the same doubles: a usable source asks the VMs, and the run goes on to its preparation
        with self.source(run='owner = "team"\n'), \
                mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare) as prepare:
            self.main(["demo", "unit"])
        self.assertEqual([c for _, c in self.fake.commands], ["hello", "hello"])
        prepare.assert_called_once()

    def test_an_owner_env_of_the_wrong_form_is_refused_by_any_command_before_any_vm(self):
        # a bad run.owner_env fails the config at load, for a run and for any other command
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        with self.source(run='owner_env = ["claude"]\n') as config:
            with mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
                code, lines = self.main(["demo", "unit"])
            self.assertEqual((code, self.fake.commands), (EXIT_USAGE, []))
            for part in (config.name, "run.owner_env"):
                self.assertIn(part, "\n".join(lines) + self.err)
            code, lines = self.main(["status", "last"])
            self.assertEqual(code, EXIT_USAGE)
            self.assertIn("run.owner_env", "\n".join(lines) + self.err)
        with self.source(run='owner_env = ["MY_OK"]\n'), \
                mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare) as prepare:
            self.main(["demo", "unit"])
        self.assertEqual([c for _, c in self.fake.commands], ["hello", "hello"])
        prepare.assert_called_once()

    def test_commands_that_send_no_owner_work_with_an_unusable_source_and_read_no_identity(self):
        # the commands that send no owner load the same config, settle debts and read no identity
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        self.finished_run("demo-unit-1")
        self.finished_run("demo-unit-2", finished=False)
        newest = self.directory / "new.pyz"
        make_pyz(newest, "99.0.0+aaa1111")
        vms = ReleasingVms(self.fake.replies, {"u@h1": newest})
        os.environ["CLAUDE_CODE_SESSION_ID"] = BAD_SESSION
        commands = {  # command: (argv, exit code, a text of its own result)
            "status": (["status", "--json", "demo-unit-1"], 0, None),
            "list": (["list"], 0, "demo-unit-1"),
            "wait": (["wait", "demo-unit-1"], 0, "progon demo unit: summary of demo-unit-1"),
            "show": (["show", "demo-unit-1"], 0, "progon demo unit: summary of demo-unit-1"),
            "cancel": (["cancel", "demo-unit-1"], 0, "run demo-unit-1 is not running"),
            "check": (["check", "demo", "unit"], 0, "kind unit is valid (adapter go, image golang:1.27"),
            "update": (["update"], 0, "updated "),
            "accept": (["accept", "demo-unit-2", "x1", "--reason", "r"], EXIT_USAGE, None),
        }
        with mock.patch("progon.server.SshTransport", return_value=vms):
            for named, env, run, user in self.unusable_sources():
                for name, (argv, code, text) in commands.items():
                    with self.subTest(source=named[0], command=name):
                        self.owe("g-1")
                        (self.directory / "progon").write_bytes(b"old pyz")
                        vms.released.clear()
                        with self.source(env, run, user), self.reading() as environ:
                            got, lines = self.main(argv)
                        output = "\n".join(lines)
                        self.assertEqual(got, code, (output, self.err))
                        self.assertTrue(lines or name == "accept", self.err)
                        if text:
                            self.assertIn(text, output)
                        if name == "status":  # the run named, in its end state
                            document = json.loads(output)
                            self.assertEqual((document["run_id"], document["status"]), ("demo-unit-1", "finished"))
                        if name == "update":
                            self.assertEqual((self.directory / "progon").read_bytes(), newest.read_bytes())
                        if name == "accept":  # its own refusal, not the owner's
                            self.assertIn(cli.NOT_FINISHED, self.err)
                            self.assertNotIn("run owner", output + self.err)
                        if name in ("status", "list", "wait"):
                            self.assertIn("released grant g-1", self.err)
                            self.assertEqual((vms.released, self.debts()), (["g-1"], []))
                        self.assertEqual(self.said("CLAUDE_CODE_SESSION_ID"), [])
                        self.assertEqual([n for n in environ.read if n in IDENTITY], [])

    def test_with_progon_owner_a_run_reads_no_identity_and_says_nothing(self):
        # PROGON_OWNER given: no identity variable is read, nothing is said
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        os.environ.update({"CLAUDE_CODE_SESSION_ID": BAD_SESSION, "MY_A": "my_a/bad"})
        with self.source({"PROGON_OWNER": "agent"}, 'owner_env = ["MY_A"]\n'), self.reading() as environ, \
                mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare) as prepare:
            self.main(["demo", "unit"])
        prepare.assert_called_once()
        self.assertEqual(self.err, "")
        self.assertEqual([n for n in environ.read if n in IDENTITY + ("MY_A",)], [])

    @unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
    def test_the_env_script_is_no_source_of_the_identity(self):
        # what the env script exports is for ssh only: it does not reach the owner
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        script = self.directory / "ssh-env.sh"
        script.write_text("export CODEX_THREAD_ID=my_envscript\n")
        owners = []

        def prepare(config, *args, **kwargs):
            owners.append(config.owner)
            return stop_at_prepare()

        with self.source(run='owner = "team"\n'), mock.patch.dict(os.environ, {"PROGON_ENV_SCRIPT": str(script)}), \
                mock.patch("progon.orchestrate.prepare", side_effect=prepare), \
                mock.patch("progon.server.SshTransport", return_value=self.fake) as transport:
            self.main(["demo", "unit"])
        self.assertEqual([c for _, c in self.fake.commands], ["hello", "hello"])
        # the env script did run: its variable is in the environment of ssh, and not in the owner
        self.assertEqual(transport.call_args.args[0].get("CODEX_THREAD_ID"), "my_envscript")
        self.assertEqual(owners, ["team"])

    def test_a_client_an_older_one_executed_again_says_each_variable_once(self):
        # an older client sets PROGON_AUTO_UPDATED and no marker of names: the new one says every name once
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        os.environ.update({cli.AUTO_UPDATED: "99.0.0+aaa1111", "MY_A": "my_a/bad", "MY_B": "my_b/bad"})
        with self.source(run='owner = "team"\nowner_env = ["MY_A", "MY_B"]\n'), \
                mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare):
            self.main(["demo", "unit"])
        assert_warned(self, self.out, self.err, {"MY_A": "my_a/bad", "MY_B": "my_b/bad"})

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_the_client_an_update_executes_again_says_only_the_names_not_said(self):
        # the marker of names said, from the client that updates to the one it executes again, and not further
        self.git_repo()
        self.profile('[kind.unit]\n')
        newest = self.directory / "new.pyz"
        make_pyz(newest, "99.0.0+aaa1111")
        self.fake.sources["u@h1"] = newest
        values = {"MY_Z": "my_z/bad", "MY_A": "my_a/bad", "MY_B": "my_b/bad"}
        os.environ.update({"MY_Z": values["MY_Z"], "MY_A": values["MY_A"]})
        executed = []
        update = cli.auto_update

        def auto_update(config, argv, transport=None, warned=()):
            return update(config, argv, transport=transport, warned=warned,
                          execv=lambda *args: executed.append(dict(os.environ)))

        # the first client: the pyz is replaced and executed again
        with self.source(run='owner = "team"\nowner_env = ["MY_Z", "MY_A"]\n'), \
                mock.patch.object(cli, "auto_update", side_effect=auto_update), \
                mock.patch("progon.orchestrate.prepare", side_effect=stop_at_prepare):
            self.main(["demo", "unit", "--background"])
        first, first_out = self.err, self.out
        assert_warned(self, first_out, first, {name: values[name] for name in ("MY_Z", "MY_A")}, absent=["MY_B"])
        self.assertEqual((self.directory / "progon").read_bytes(), newest.read_bytes())
        self.assertEqual(len(executed), 1)
        environment = executed[0]
        self.assertEqual(set(environment[cli.OWNER_WARNED].split(",")), {"MY_Z", "MY_A"})  # names, no value
        self.assertIn(cli.AUTO_UPDATED, environment)
        # the client executed again: its environment, the names in the other order, and a new variable left out
        os.environ.clear()
        os.environ.update(environment)
        os.environ["MY_B"] = values["MY_B"]
        popen = []

        def record_popen(argv, **kwargs):
            popen.append(kwargs["env"])
            from types import SimpleNamespace
            return SimpleNamespace(pid=os.getpid())

        background = ModuleWith(subprocess, Popen=record_popen)
        with self.source(run='owner = "team"\nowner_env = ["MY_A", "MY_Z", "MY_B"]\n'), \
                mock.patch.object(orchestrate, "subprocess", background):
            code, lines = self.main(["demo", "unit", "--background"])
            self.assertNotIn(cli.OWNER_WARNED, os.environ)
        self.assertEqual(code, 0, (lines, self.err))
        self.assertEqual(len(popen), 1)  # the real start_background
        self.assertNotIn(cli.OWNER_WARNED, popen[0])
        second = self.err
        assert_warned(self, self.out, self.err, {"MY_B": values["MY_B"]}, absent=["MY_Z", "MY_A"])
        for name, value in values.items():  # over the whole command, each name once, on stderr only
            self.assertEqual(sum(name in line for line in (first + second).splitlines()), 1, first + second)
            self.assertEqual([line for line in (first_out + self.out).splitlines() if name in line], [])
            self.assertNotIn(value, first + second + first_out + self.out)

    def test_a_run_that_fails_after_its_owner_says_each_variable_once(self):
        # the run stops after its owner is worked out, before any request carries it: its lines are said once
        (self.directory / "repo").mkdir()
        self.profile('[kind.unit]\n')
        os.environ["MY_A"] = "my_a/bad"
        which = shutil.which

        def finding(*present):
            """shutil.which that finds of ssh and scp only those `present`; any other tool as the host does."""
            def lookup(tool, mode=os.F_OK | os.X_OK, path=None):
                if tool in ("ssh", "scp"):
                    return "/usr/bin/" + tool if tool in present else None
                return which(tool, mode, path)
            return lookup

        with self.source(run='owner = "team"\nowner_env = ["MY_A"]\n'):
            # (a) scp is on the PATH, ssh is not: the local transport refuses for ssh alone
            with mock.patch("shutil.which", side_effect=finding("scp")), \
                    mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
                code, lines = self.main(["demo", "unit"])
            self.assertEqual((code, self.fake.commands), (EXIT_USAGE, []), self.err)
            self.assertTrue(lines[-1].startswith("configuration error: stage=config "), lines)
            missing = lines[-1].split(";")[0]  # what is missing, before the advice
            self.assertIn("ssh", missing)
            self.assertNotIn("scp", missing)
            self.assert_said_once("MY_A", "my_a/bad")
            # (b) both on the PATH: a package a VM refuses on hello
            self.fake.replies["u@h1"] = outdated(None)
            package = install.Installation(install.PACKAGE, self.directory / "progon", "uv tool",
                                           ["uv", "tool", "upgrade", "progon"])
            with mock.patch("shutil.which", side_effect=finding("ssh", "scp")), \
                    mock.patch("progon.cli.installation", return_value=package), \
                    mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("prepared")):
                code, lines = self.main(["demo", "unit"])
            self.assertEqual(code, EXIT_USAGE)
            self.assertIn("hello", [c for _, c in self.fake.commands])
            self.assertTrue(lines[-1].startswith("configuration error: stage=config reason=vm1 refuses progon"), lines)
            self.assert_said_once("MY_A", "my_a/bad")


class ModuleWith:
    """A module seen through another name: `module`'s attributes, but those given."""

    def __init__(self, module, **attributes):
        self._module = module
        self.__dict__.update(attributes)

    def __getattr__(self, name):
        return getattr(self._module, name)


if __name__ == "__main__":
    unittest.main()
