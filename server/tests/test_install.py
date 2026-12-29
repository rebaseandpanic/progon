"""scripts/install.sh against a root on this machine: `ssh` runs the command here, `scp` copies here.

The server pyz is a zipapp of this checkout's package; the client pyz a small zip that names a version.
"""

import compileall
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipapp
import zipfile
from pathlib import Path

import progon_server
from tests.support import SERVER_TOML, force_remove

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "install.sh"

FAKE_SSH = '''#!/bin/sh
# ssh -o BatchMode=yes HOST COMMAND...: the command runs here, as the remote shell would run it.
echo "$*" >> "$FAKE_SSH_LOG"
[ "$(wc -l < "$FAKE_SSH_LOG")" -eq "${FAKE_SSH_FAIL_CALL:-0}" ] && exit 255  # the connection is lost
shift 3
exec sh -c "$*"
'''

FAKE_SCP = '''#!/bin/sh
# scp -q -o BatchMode=yes SOURCE HOST:TARGET
target=${5#*:}
case "$target" in
    *"${FAKE_SCP_FAILS:-//never//}"*) exit 1 ;;
esac
cp "$4" "$target"
'''

FAKE_SYSTEMCTL = '''#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_SYSTEMCTL_LOG"
exit 0
'''


def build_server_pyz(target, stage, *, precompile=False, scheduled_gc=True):
    package = stage / "progon_server"
    shutil.copytree(Path(progon_server.__file__).resolve().parent, package,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if precompile and not compileall.compile_dir(package, legacy=True, quiet=1):
        raise RuntimeError("could not compile the server zipapp fixture")
    if not scheduled_gc:
        (stage / "__main__.py").write_text(
            "import sys\n"
            "from progon_server import cli\n"
            "if sys.argv[1:] == ['gc', '--help']:\n"
            "    print('usage: progon-server gc [--detached] [--dry-run]')\n"
            "else:\n"
            "    cli.run()\n"
        )
    zipapp.create_archive(stage, target, main="progon_server.cli:run" if scheduled_gc else None)


def build_client_pyz(target, main=True):
    """A client pyz double: `VERSION` 9.9.9, and an entry point that answers `version` as the client does."""
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("progon/__init__.py", 'VERSION = "9.9.9"\n')
        if main:
            archive.writestr("__main__.py", 'print("progon 9.9.9 built 2026-01-01 (protocol 1)")\n')


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class InstallTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="progon_install_test_")).resolve()
        self.addCleanup(force_remove, self.base)
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        for name, text in (("ssh", FAKE_SSH), ("scp", FAKE_SCP), ("systemctl", FAKE_SYSTEMCTL)):
            (bin_dir / name).write_text(text)
            (bin_dir / name).chmod(0o755)
        (self.base / "stage").mkdir()
        self.server_pyz = self.base / "progon-server.pyz"
        build_server_pyz(self.server_pyz, self.base / "stage")
        self.client_pyz = self.base / "progon.pyz"
        build_client_pyz(self.client_pyz)
        self.root = self.base / "root"
        self.toml = self.base / "vm1.server.toml"
        self.toml.write_text(SERVER_TOML.replace("runner_uid = 4321", "runner_uid = %d" % os.getuid())
                             .replace("runner_gid = 4322", "runner_gid = %d" % os.getgid()))
        self.ssh_log = self.base / "ssh.log"
        self.systemctl_log = self.base / "systemctl.log"
        self.config_home = self.base / "config"
        self.env = dict(os.environ, PATH="%s%s%s" % (bin_dir, os.pathsep, os.environ.get("PATH", "")),
                        FAKE_SSH_LOG=str(self.ssh_log), FAKE_SYSTEMCTL_LOG=str(self.systemctl_log),
                        XDG_CONFIG_HOME=str(self.config_home))

    def install(self, **env):
        return subprocess.run(["sh", str(SCRIPT), "tester@vm1", str(self.root), str(self.toml), str(self.client_pyz),
                               str(self.server_pyz)], env=dict(self.env, **env), capture_output=True, text=True,
                              timeout=120)

    def leftovers(self):
        return sorted(str(path.relative_to(self.root)) for path in self.root.rglob("*.install-*"))

    def test_the_files_are_installed_and_the_server_answers(self):
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        hello, status = [json.loads(line) for line in completed.stdout.splitlines()[-2:]]
        self.assertEqual((hello["server_version"], hello["client_version"]), (progon_server.server_version(), "9.9.9"))
        self.assertTrue(status["ok"])
        self.assertEqual((self.root / "bin" / "progon-server.pyz").read_bytes(), self.server_pyz.read_bytes())
        self.assertEqual((self.root / "server.toml").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.leftovers(), [])

    def test_install_enables_one_gc_timer_per_root(self):
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        units = self.config_home / "systemd" / "user"
        [timer] = units.glob("*.timer")
        service = timer.with_suffix(".service")
        command = f"/usr/bin/env python3 {self.root}/bin/progon-server.pyz gc --protocol 1 --root {self.root}"
        service.write_text(f"[Service]\nType=oneshot\nExecStart={command} --detached\n")
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(list(units.glob("*.timer")), [timer])
        self.assertIn(f"ExecStart={command} --scheduled\n", service.read_text())
        self.assertEqual(self.systemctl_log.read_text().splitlines().count(f"--user enable --now {timer.name}"), 2)

    def test_install_downgrade_keeps_the_timer_compatible_with_the_server_it_installs(self):
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        [service] = (self.config_home / "systemd" / "user").glob("*.service")
        self.assertIn(" --scheduled\n", service.read_text())
        build_server_pyz(self.server_pyz, Path(tempfile.mkdtemp(dir=self.base)), scheduled_gc=False)
        downgrade = self.install()
        self.assertEqual(downgrade.returncode, 0, downgrade.stderr)
        self.assertIn(" --detached\n", service.read_text())

    def test_the_closing_status_enables_the_history_once_on_a_new_and_on_an_updated_root(self):
        meta = self.root / "state" / "history" / "meta.json"
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIsInstance(json.loads(meta.read_bytes())["enabled_at"], str)
        # an older server's root: grant records, no history yet
        force_remove(self.root / "state" / "history")
        (self.root / "state" / "grants").mkdir(mode=0o700, exist_ok=True)
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        written = meta.read_bytes()
        self.assertIsInstance(json.loads(written)["enabled_at"], str)
        completed = self.install()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(meta.read_bytes(), written)

    def test_a_server_toml_the_server_refuses_changes_nothing_on_the_vm(self):
        for case, text in (("no [reserve]", self.toml.read_text().split("[reserve]")[0]),
                           ("runner_uid as a string", self.toml.read_text().replace(
                               "runner_uid = %d" % os.getuid(), 'runner_uid = "%d"' % os.getuid()))):
            with self.subTest(case):
                self.toml.write_text(text)
                completed = self.install()
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertIn("server configuration", completed.stderr)
                self.assertFalse(self.ssh_log.exists())
                self.assertFalse(self.root.exists())

    def test_a_pyz_that_does_not_start_changes_nothing_on_the_vm(self):
        for case, prepare in (("client not a zip", lambda: self.client_pyz.write_bytes(b"garbage")),
                              ("client without entry point", lambda: build_client_pyz(self.client_pyz, main=False)),
                              ("server not a zip", lambda: self.server_pyz.write_bytes(b"garbage"))):
            with self.subTest(case):
                prepare()
                completed = self.install()
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertFalse(self.ssh_log.exists())
                self.assertFalse(self.root.exists())
                build_client_pyz(self.client_pyz)
                build_server_pyz(self.server_pyz, Path(tempfile.mkdtemp(dir=self.base)))

    def test_a_failed_copy_leaves_no_temporary_file_and_replaces_nothing(self):
        completed = self.install(FAKE_SCP_FAILS="server.toml")
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.root / "bin" / "progon-server.pyz").exists())

    def test_temporary_files_that_cannot_be_removed_are_named(self):
        # The copy fails, then the connection is lost before the cleanup (ssh calls: uid, mkdir, cleanup).
        completed = self.install(FAKE_SCP_FAILS="server.toml", FAKE_SSH_FAIL_CALL="3")
        self.assertNotEqual(completed.returncode, 0)
        self.assertRegex(completed.stderr, r"temporary files may remain on tester@vm1: .*progon-server\.pyz\.install-[0-9a-f]{16}")
        self.assertTrue(re.search(r"\.install-[0-9a-f]{16}", " ".join(self.leftovers())))

    def test_a_running_server_needs_nothing_more_from_its_pyz_once_another_one_replaced_it(self):
        # An install renames a new pyz over the one a running command or broker was started from.
        self.root.mkdir()
        program = (
            "import os, sys\n"
            "root, pyz = sys.argv[1], sys.argv[2]\n"
            "sys.argv = ['progon-server', 'hello', '--protocol', '1', '--root', root]\n"
            "from progon_server import cli\n"
            "try:\n"
            "    cli.run()\n"
            "except SystemExit:\n"
            "    pass\n"
            "with open(pyz + '.new', 'wb') as handle:\n"
            "    handle.write(os.urandom(os.path.getsize(pyz)))\n"
            "os.replace(pyz + '.new', pyz)\n"
            "import progon_server.broker.serve, progon_server.context\n"
            "from pathlib import Path\n"
            "from progon_server import broker\n"
            "tools = Path(root) / 'tools'\n"
            "tools.mkdir()\n"
            "(tools / 'host-tool').write_bytes(b'tool')\n"
            "host = str(tools / 'host-tool')\n"
            "broker._install_tools(tools, {'docker': host, 'compose': host, 'buildx': None})\n"
            "sys.stdout.buffer.write((tools / 'docker-transport.py').read_bytes())\n"
            "print('still running')\n")
        completed = subprocess.run([sys.executable, "-B", "-P", "-c", program, str(self.root), str(self.server_pyz)],
                                   env=dict(self.env, PYTHONPATH=str(self.server_pyz)), cwd=self.base,
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        self.assertEqual(completed.stdout.splitlines()[-1], "still running")
        # The broker's start installs the build transport of the pyz the process started from.
        transport = (Path(progon_server.__file__).resolve().parent / "broker" / "transport.py").read_text()
        self.assertTrue(completed.stdout.endswith(transport + "still running\n"), completed.stdout[-300:])


if __name__ == "__main__":
    unittest.main()
