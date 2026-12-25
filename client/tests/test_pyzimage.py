"""A progon.pyz process keeps running the build it started with when progon.pyz is replaced under it (progon update,
another command's auto-update): its later imports and resources, and the supervisor of a background run it starts.

Each test builds the real pyz (scripts/build-pyz.sh, run by the real sh) and, as the replacement, another build of
it: every entry moved by a padding entry in front, the build named `replaced`, a module and a help topic changed. A
process started from the first build (its own `__main__.py`, as `python progon.pyz` runs it) waits until the file
was replaced by the second, atomically as progon update does, then does what a long command does later."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent

# argv: <pyz> [<more>...]. Starts as `python <pyz> version` does (its line kept off stdout), says `ready`, then
# waits for a line on stdin; sys.argv is the script's own again afterwards.
START = """
import contextlib, io, runpy, sys
ARGV = list(sys.argv)
sys.argv = [ARGV[1], "version"]
with contextlib.redirect_stdout(io.StringIO()):
    try:
        runpy.run_path(ARGV[1], run_name="__main__")
    except SystemExit:
        pass
sys.argv = ARGV
print("ready", flush=True)
sys.stdin.readline()
"""

# Later imports and resources, as `progon wait` or a run's end loads them.
LATER = START + """
import json, linecache
from importlib import resources
import progon.acceptance
docs = resources.files("progon").joinpath("docs", "profiles.md").read_text(encoding="utf-8")
import importlib
importlib.invalidate_caches()  # as any code may: zipimport then reads the file now at the path
try:
    import progon.added_later
    added = "imported"
except ModuleNotFoundError as exc:
    added = exc.name
print(json.dumps({
    "replaced_module": hasattr(progon.acceptance, "REPLACED"),
    "docs_head": docs.splitlines()[0],
    "source_line": linecache.getline(progon.acceptance.__file__, 1, progon.acceptance.__dict__),
    "added_later": added,
}))
"""

# A background run started now (argv: <pyz> <run dir> <argv file> <stdin file>): instead of starting the
# supervisor, its command line goes to <argv file> and what it is given on stdin to <stdin file>.
BACKGROUND = START + """
import io, json
from pathlib import Path
from progon import orchestrate, store


class Stdin(io.BytesIO):
    def close(self):
        Path(sys.argv[4]).write_bytes(self.getvalue())
        super().close()


class Recorded:
    def __init__(self, argv, **kwargs):
        Path(sys.argv[3]).write_text(json.dumps(argv))
        self.pid = 4242
        self.stdin = Stdin() if kwargs.get("stdin") == orchestrate.subprocess.PIPE else None


class Config:
    def child_environment(self, environ):
        return dict(environ)


orchestrate.subprocess.Popen = Recorded
store.update_state(Path(sys.argv[2]), status="prepared")
orchestrate.start_background(Config(), Path(sys.argv[2]))
"""


def replacement(original, path):
    """Write to `path` another build of the pyz `original`: entries moved, build `replaced`, a module (its first line)
    and a help topic changed, a module added."""
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(path, "w") as target:
        target.writestr("progon/aaa_padding.txt", "x" * 4096)
        target.writestr("progon/added_later.py", "ADDED = True\n")
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == "progon/_build.py":
                data = b'BUILD = "replaced"\nBUILT = "2000-01-01"\n'
            elif info.filename == "progon/acceptance.py":
                data = b"REPLACED = True\n" + data
            elif info.filename == "progon/docs/profiles.md":
                data = b"REPLACED\n" + data
            target.writestr(info, data)


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class ReplacedPyzTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp()).resolve()
        checkout = cls.root / "client"
        for name in ("scripts", "progon", "docs"):
            shutil.copytree(CLIENT / name, checkout / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_build.py"))
        shutil.rmtree(checkout / "progon" / "docs", ignore_errors=True)
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(cls.root))  # outside any work tree: build `unknown`
        env.pop("CDPATH", None)
        cls.built = cls.root / "built.pyz"
        result = subprocess.run(["sh", "scripts/build-pyz.sh", str(cls.built)], cwd=checkout, env=env,
                                capture_output=True, timeout=300)
        if result.returncode != 0:
            shutil.rmtree(cls.root)
            raise AssertionError("build-pyz.sh failed: %s" % result.stderr.decode(errors="replace"))
        cls.other = cls.root / "other.pyz"
        replacement(cls.built, cls.other)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(dir=self.root))
        self.pyz = self.work / "progon"
        shutil.copyfile(self.built, self.pyz)

    def run_replaced(self, script, *args):
        """Start `script` on the pyz, replace the pyz once it is ready, let it go on; its stdout after `ready`."""
        process = subprocess.Popen([sys.executable, "-I", "-c", script, str(self.pyz), *map(str, args)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        first = []
        reader = threading.Thread(target=lambda: first.append(process.stdout.readline()), daemon=True)
        reader.start()
        reader.join(timeout=120)
        if first != [b"ready\n"]:
            process.kill()
            _, err = process.communicate()
            self.fail("the process did not get ready (%r): %s" % (first, err.decode(errors="replace")))
        staged = self.work / ".progon.new"
        shutil.copyfile(self.other, staged)
        os.replace(staged, self.pyz)
        out, err = process.communicate(b"go\n", timeout=120)
        self.assertEqual(process.returncode, 0, err.decode(errors="replace"))
        return out

    def test_replacement_between_loading_the_entry_and_opening_the_archive_exits_cleanly(self):
        run_entry = """
import os, sys, zipimport
archive, replacement = sys.argv[1:]
loader = zipimport.zipimporter(archive)
entry = loader.get_code("__main__")
os.replace(replacement, archive)
exec(entry, {"__name__": "__main__", "__loader__": loader})
"""
        for older in (True, False):
            with self.subTest(older=older):
                shutil.copyfile(self.built, self.pyz)
                staged = self.work / "startup-replacement.pyz"
                with zipfile.ZipFile(self.built) as source, zipfile.ZipFile(staged, "w") as replacement:
                    replacement.writestr("__main__.py", "raise SystemExit(0)\n")
                    if not older:
                        replacement.writestr("progon/pyzimage.py", source.read("progon/pyzimage.py"))
                process = subprocess.run([sys.executable, "-I", "-c", run_entry, str(self.pyz), str(staged)],
                                         capture_output=True, timeout=30)
                self.assertEqual(process.returncode, 2)
                self.assertEqual(process.stdout, b"")
                self.assertNotIn(b"Traceback", process.stderr)
                self.assertIn(b"retry", process.stderr)

    def test_modules_and_files_loaded_after_the_replacement_are_the_starting_build(self):
        result = json.loads(self.run_replaced(LATER))
        self.assertFalse(result["replaced_module"])
        self.assertNotEqual(result["docs_head"], "REPLACED")
        # a traceback through the module shows the starting build's source
        with zipfile.ZipFile(self.built) as built:
            first = built.read("progon/acceptance.py").decode().splitlines(keepends=True)[0]
        self.assertEqual(result["source_line"], first)
        # a module only the replacement has is missing, not loaded from the file now at the path
        self.assertEqual(result["added_later"], "progon.added_later")

    def test_a_background_run_started_after_the_replacement_runs_the_starting_build(self):
        run_dir = self.work / "run"
        run_dir.mkdir()
        argv_file, stdin_file = self.work / "argv.json", self.work / "stdin.bin"
        self.run_replaced(BACKGROUND, run_dir, argv_file, stdin_file)
        argv = json.loads(argv_file.read_text())
        self.assertEqual(argv[-2:], ["_supervise", str(run_dir)])
        # the supervisor's command, asked for the version instead, with what it was given: the starting build
        supervisor = subprocess.run(argv[:-2] + ["version"], input=stdin_file.read_bytes(), capture_output=True,
                                    timeout=60)
        self.assertEqual(supervisor.returncode, 0, supervisor.stderr.decode(errors="replace"))
        line = supervisor.stdout.decode()
        self.assertTrue(line.split()[1].endswith("+unknown"), line)
        self.assertIn("pyz %s)" % self.pyz, line)  # still a pyz installation: progon update replaces that file
        # the same file run again now is the replacement: the supervisor did not take its build from the path
        again = subprocess.run([sys.executable, "-I", str(self.pyz), "version"], capture_output=True, timeout=60)
        self.assertTrue(again.stdout.decode().split()[1].endswith("+replaced"), again.stdout)


if __name__ == "__main__":
    unittest.main()
