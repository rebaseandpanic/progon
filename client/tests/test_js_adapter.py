"""JS adapter: real reports of tests/samples/js-vitest (vitest 2.1.9) and js-jest (jest 29.7, Node 22)."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import model
from progon.adapters.js import JsAdapter
from progon.errors import UsageError
from progon.script import _progress_function
from progon.summary import skip_reason

FIXTURES = Path(__file__).parent / "fixtures" / "js"


def collect(runner):
    tests, _, _ = JsAdapter().collect(FIXTURES / runner, {"runner": runner}, {})
    return {(t["suite"][0], t["name"]): t for t in tests}


class VitestTest(unittest.TestCase):
    def test_outcomes_and_locations(self):
        tests = collect("vitest")
        self.assertEqual({key: t["status"] for key, t in tests.items()}, {
            ("src/math.test.js", "add > adds"): model.PASSED,
            ("src/math.test.js", "add > is wrong on purpose"): model.FAILED,
            ("src/math.test.js", "add > is skipped"): model.SKIPPED,
            ("src/other.test.js", "throws"): model.FAILED,
            ("src/other.test.js", "passes"): model.PASSED,
        })
        wrong = tests[("src/math.test.js", "add > is wrong on purpose")]
        self.assertEqual(wrong["message"], "expected 4 to be 5 // Object.is equality")
        self.assertEqual((wrong["filePath"], wrong["line"]), ("src/math.test.js", 11))
        self.assertEqual(tests[("src/other.test.js", "throws")]["line"], 4)
        # vitest writes a bare <skipped/>: no reason to show.
        self.assertEqual(skip_reason(tests[("src/math.test.js", "add > is skipped")]), "no reason recorded")


class JestTest(unittest.TestCase):
    def test_outcomes_and_file_failure(self):
        tests = collect("jest")
        self.assertEqual({key: t["status"] for key, t in tests.items()}, {
            ("src/math.test.js", "add > adds"): model.PASSED,
            ("src/math.test.js", "add > is wrong on purpose"): model.FAILED,
            ("src/math.test.js", "add > is skipped"): model.SKIPPED,
            ("src/broken.test.js", "(file)"): model.FAILED,
        })
        self.assertEqual(tests[("src/math.test.js", "add > is wrong on purpose")]["line"], 9)
        # Jest's JSON report has no skip reason.
        self.assertEqual(skip_reason(tests[("src/math.test.js", "add > is skipped")]), "no reason recorded")
        broken = tests[("src/broken.test.js", "(file)")]
        self.assertTrue(broken["message"].startswith("Cannot find module './module-that-does-not-exist'"))


class NarrowingTest(unittest.TestCase):
    class Profile:
        selection = {"default": [], "allow": ["files", "-t"]}

    def test_files_and_name_pattern(self):
        selection = JsAdapter().parse_narrowing(["src/lib/", "-t", "renders"], self.Profile())
        self.assertEqual(selection, {"files": ["src/lib/"], "pattern": "renders"})

    def test_unknown_flag(self):
        with self.assertRaises(UsageError):
            JsAdapter().parse_narrowing(["--watch"], self.Profile())


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class JsProgressTest(unittest.TestCase):
    def run_filter(self, runner):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(JsAdapter()) + ["progon_progress"])
        data = (FIXTURES / runner / "stream.log").read_bytes()
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        counts = sorted(tuple(l.split("\t")) for l in (directory / "counts.tsv").read_text().splitlines())
        failures = sorted((directory / "failures.tsv").read_text().splitlines())
        return counts, failures

    def test_vitest_verbose_lines(self):
        counts, failures = self.run_filter("vitest")
        # vitest's verbose reporter does not print skipped tests; they appear only in the JUnit report.
        self.assertEqual(counts, [("src/math.test.js", "1", "1", "0", "-"), ("src/other.test.js", "1", "1", "0", "-")])
        self.assertEqual(failures, ["src/math.test.js\tadd > is wrong on purpose", "src/other.test.js\tthrows"])

    def test_jest_verbose_lines(self):
        counts, failures = self.run_filter("jest")
        self.assertEqual(counts, [("src/math.test.js", "1", "1", "1", "-")])
        self.assertEqual(failures, ["src/math.test.js\tis wrong on purpose"])


if __name__ == "__main__":
    unittest.main()
