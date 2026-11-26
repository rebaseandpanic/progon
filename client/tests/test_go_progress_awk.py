"""The live-progress filter for `go test -json`.

It runs exactly as the runner script runs it: the generated `progon_progress`
shell function, with the real sh and awk of the test image.
"""

import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from progon.adapters.go import GoAdapter
from progon.script import _progress_function

STREAM = Path(__file__).parent / "fixtures" / "go" / "edge-report" / "test.jsonl"
MODULE = "example.com/edge/"


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class GoProgressAwkTest(unittest.TestCase):
    def filter_command(self, directory, suffix=""):
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory,
                            "PROGON_COUNTS_SUFFIX=%s" % suffix] + _progress_function(GoAdapter()) + ["progon_progress"])
        return ["sh", "-c", script]

    def run_filter(self, data, suffix=""):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        result = subprocess.run(self.filter_command(directory, suffix), input=data, capture_output=True, check=True)
        return result.stdout, directory

    def test_copies_input_unchanged(self):
        data = STREAM.read_bytes()
        stdout, _ = self.run_filter(data)
        self.assertEqual(stdout, data)

    def test_counts_per_package_match_the_model_rules(self):
        _, directory = self.run_filter(STREAM.read_bytes())
        rows = {}
        for line in (directory / "counts.tsv").read_text().splitlines():
            package, passed, failed, skipped, done = line.split("\t")
            rows[package.replace(MODULE, "")] = (int(passed), int(failed), int(skipped), done)
        self.assertEqual(rows, {
            "okpkg": (2, 1, 0, "1"),
            "panicpkg": (1, 1, 0, "1"),
            "skippkg": (1, 0, 4, "1"),
            "mainpkg": (1, 1, 0, "1"),
            "timeoutpkg": (1, 1, 0, "1"),
            "buildfail": (0, 1, 0, "1"),
        })

    def test_failures_are_listed_once_each(self):
        _, directory = self.run_filter(STREAM.read_bytes())
        failures = sorted(tuple(l.split("\t")) for l in (directory / "failures.tsv").read_text().splitlines())
        self.assertEqual([(p.replace(MODULE, ""), t) for p, t in failures], [
            ("buildfail", "(package)"),
            ("mainpkg", "(package)"),
            ("okpkg", "TestTable"),
            ("panicpkg", "TestPanic"),
            ("timeoutpkg", "(package)"),
        ])

    def test_suffix_selects_the_baseline_files(self):
        _, directory = self.run_filter(STREAM.read_bytes(), suffix="-baseline")
        self.assertTrue((directory / "counts-baseline.tsv").is_file())
        self.assertFalse((directory / "counts.tsv").exists())

    def test_failure_is_written_before_the_stream_ends(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        process = subprocess.Popen(self.filter_command(directory), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        process.stdin.write(b'{"Action":"fail","Package":"p","Test":"TestX","Elapsed":0}\n')
        process.stdin.flush()
        deadline = 50
        failures = directory / "failures.tsv"
        while deadline and not (failures.is_file() and failures.read_text()):
            time.sleep(0.1)
            deadline -= 1
        seen_while_open = failures.read_text() if failures.is_file() else ""
        process.stdin.close()
        process.wait()
        self.assertEqual(seen_while_open, "p\tTestX\n")


if __name__ == "__main__":
    unittest.main()
