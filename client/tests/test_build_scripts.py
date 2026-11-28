"""scripts/build-pyz.sh, executed by the real sh on a copy of the client outside any git work tree."""

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CLIENT = Path(__file__).resolve().parent.parent

# python3 for the build: `-m zipapp` and `-m build` ignore TERM, as a busy tool may, and write their output after
# a while (zipapp the file after -o, build a wheel into the directory after --outdir); anything else is the real
# interpreter.
SLOW_TOOL = """#!/bin/sh
if [ "$1 $2" = "-m zipapp" ] || [ "$1 $2" = "-m build" ]; then
  trap '' TERM
  : > "$TOOL_STARTED"
  sleep 2
  while [ "$#" -gt 0 ]; do
    if [ "$1" = -o ]; then printf 'fake pyz' > "$2"; fi
    if [ "$1" = --outdir ]; then printf 'fake wheel' > "$2/progon-0.0.0-py3-none-any.whl"; fi
    shift
  done
  exit 0
fi
exec %s "$@"
"""


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class BuildPyzTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.checkout = self.root / "client"
        for name in ("scripts", "progon", "docs"):
            shutil.copytree(CLIENT / name, self.checkout / name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "_build.py"))
        shutil.rmtree(self.checkout / "progon" / "docs", ignore_errors=True)
        # Outside any work tree, even when the temporary directory is inside one.
        self.env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.root))
        self.env.pop("CDPATH", None)

    def test_an_exported_cdpath_does_not_move_the_build_to_another_directory(self):
        (self.root / "decoy" / "scripts").mkdir(parents=True)
        env = dict(self.env, CDPATH=str(self.root / "decoy"))
        result = subprocess.run(["sh", "scripts/build-pyz.sh", str(self.root / "out.pyz")], cwd=self.checkout,
                                env=env, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        version = subprocess.run([sys.executable, "-I", str(self.root / "out.pyz"), "version"], capture_output=True,
                                 timeout=60)
        self.assertEqual(version.stdout.split()[:1], [b"progon"])

    def interrupted(self, argv, cwd):
        """Run a build with the slow tool, TERM it once the tool began; its exit code."""
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "python3").write_text(SLOW_TOOL % sys.executable)
        (bin_dir / "python3").chmod(0o755)
        started = self.root / "tool-started"
        env = dict(self.env, PATH="%s%s%s" % (bin_dir, os.pathsep, self.env["PATH"]), TOOL_STARTED=str(started))
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: process.poll() is None and (process.kill(), process.wait()))
        deadline = time.monotonic() + 60
        while not started.exists():
            self.assertIsNone(process.poll(), "the build ended before its tool began")
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        return process.wait(timeout=30)

    def test_a_term_ends_the_build_and_leaves_the_output_untouched(self):
        output = self.root / "out" / "progon.pyz"
        output.parent.mkdir()
        self.assertEqual(self.interrupted(["sh", "scripts/build-pyz.sh", str(output)], self.checkout), 143)
        self.assertEqual(list(output.parent.iterdir()), [])  # neither the output nor this build's temporary file

    def test_a_build_leaves_a_file_beside_the_output_alone_whatever_its_name(self):
        output = self.root / "out.pyz"
        other = self.root / "out.pyz.tmp"
        other.mkdir()
        (other / "keep").write_text("another build's or the user's")
        result = subprocess.run(["sh", "scripts/build-pyz.sh", str(output)], cwd=self.checkout, env=self.env,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertEqual((other / "keep").read_text(), "another build's or the user's")
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.name.startswith((".progon", "out"))),
                         ["out.pyz", "out.pyz.tmp"])

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_term_during_the_package_build_leaves_the_output_directory_untouched(self):
        # build-dist.sh takes the tracked files of a git checkout, with the README and LICENSE beside it.
        self.env["GIT_CEILING_DIRECTORIES"] = str(self.root.parent)  # the repository is the temporary directory
        (self.root / "README.md").write_text("readme\n")
        (self.root / "LICENSE").write_text("license\n")
        shutil.copy(CLIENT / "pyproject.toml", self.checkout / "pyproject.toml")
        git = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(git[:3] + ["init", "-q"], check=True, env=self.env)
        subprocess.run(git + ["add", "-A"], check=True, env=self.env)
        subprocess.run(git + ["commit", "-qm", "c"], check=True, env=self.env)
        outdir = self.root / "dist"
        outdir.mkdir()
        (outdir / "progon-0.0.0.tar.gz").write_text("the last release")
        self.assertEqual(self.interrupted(["sh", "scripts/build-dist.sh", str(outdir)], self.checkout), 143)
        self.assertEqual([(p.name, p.read_text()) for p in outdir.iterdir()],
                         [("progon-0.0.0.tar.gz", "the last release")])


if __name__ == "__main__":
    unittest.main()
