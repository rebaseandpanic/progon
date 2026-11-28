"""`progon help [topic]`: the user documentation, from the checkout and from a built pyz."""

import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from progon import cli, help as help_topics
from progon.errors import EXIT_USAGE

CHECKOUT = Path(__file__).resolve().parent.parent
# A stable heading of each topic's document, not its full text.
HEADINGS = {"start": "## 6. Tell the project's other agents", "setup": "## What goes into `.progon/`", "profiles": "## Minimal profiles", "configuration": "# Configuration", "adapters": "# Writing an adapter"}


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CheckoutHelpTest(unittest.TestCase):
    def test_help_profiles_prints_the_profiles_doc(self):
        code, out, _ = run_main(["help", "profiles"])
        self.assertEqual(code, 0)
        self.assertIn("\n## Minimal profiles\n", out)
        self.assertIn('adapter = "dotnet"', out)

    def test_every_topic_reads_its_doc(self):
        for topic, heading in HEADINGS.items():
            with self.subTest(topic=topic):
                self.assertIn(heading + "\n", help_topics.topic_text(topic))

    def test_help_alone_lists_topics_and_commands(self):
        code, out, _ = run_main(["help"])
        self.assertEqual(code, 0)
        for topic in HEADINGS:
            self.assertIn("\n  %s " % topic, out)
        self.assertIn("progon check <project> <kind>", out)
        self.assertNotIn("Run options", out)

    def test_unknown_topic_is_a_usage_error(self):
        code, out, err = run_main(["help", "profile"])
        self.assertEqual((code, out), (EXIT_USAGE, ""))
        self.assertIn("unknown help topic 'profile'; topics: start, setup, profiles, configuration, adapters", err)

    def test_the_usage_names_every_help_topic(self):
        code, out, _ = run_main(["--help"])
        line = next(l for l in out.splitlines() if l.strip().startswith("progon help ["))
        named = line.split("[", 1)[1].split("]", 1)[0].replace("|", " ").split()
        self.assertEqual((code, named), (0, list(help_topics.TOPICS)))

    def test_two_topics_are_a_usage_error(self):
        self.assertEqual(run_main(["help", "profiles", "adapters"])[0], EXIT_USAGE)

    def test_dash_help_still_prints_the_full_usage(self):
        code, out, _ = run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Run options", out)


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class PyzHelpTest(unittest.TestCase):
    """The docs are inside the built pyz: it is run from a directory with no checkout."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.pyz = cls.tmp / "progon.pyz"
        subprocess.run(["sh", str(CHECKOUT / "scripts" / "build-pyz.sh"), str(cls.pyz)],
                       check=True, capture_output=True, timeout=120)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def run_pyz(self, *args):
        return subprocess.run([sys.executable, "-I", str(self.pyz), *args], cwd=self.tmp,
                              capture_output=True, text=True, timeout=60)

    def test_help_profiles_from_the_pyz(self):
        result = self.run_pyz("help", "profiles")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\n## Minimal profiles\n", result.stdout)

    def test_every_topic_is_shipped(self):
        for topic, heading in HEADINGS.items():
            with self.subTest(topic=topic):
                result = self.run_pyz("help", topic)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(heading + "\n", result.stdout)


if __name__ == "__main__":
    unittest.main()
