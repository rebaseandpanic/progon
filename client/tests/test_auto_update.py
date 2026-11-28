"""Auto-update before a new run (docs/configuration.md "Updating progon"): a VM serving a newer progon.pyz
replaces the running one, which is executed again with the same arguments; otherwise one line names the update."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, install
from progon.config import Config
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
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED):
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
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED):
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
        for name in (cli.NO_AUTO_UPDATE, cli.AUTO_UPDATED, "PROGON_ENV_SCRIPT"):
            os.environ.pop(name, None)

    def main(self, argv):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(argv)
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

    def profile(self, kinds):
        (self.directory / "demo.toml").write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\n'
                                                  'image = "golang:1.27"\n' + kinds)

    def test_commands_on_existing_runs_and_check_ask_no_vm(self):
        for argv in (["check", "demo", "unit"], ["status", "last"], ["wait", "last"], ["show", "last"],
                     ["list"], ["cancel", "last"]):
            with self.subTest(argv=argv):
                self.main(argv)
                self.assertEqual(self.fake.commands, [])


if __name__ == "__main__":
    unittest.main()
