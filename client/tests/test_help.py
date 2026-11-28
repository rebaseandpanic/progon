"""`progon help [topic]`: the user documentation, from the checkout and from a built pyz."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, help as help_topics, model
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


# The synopsis each command's help starts with: the command line of the brief, not the help text itself.
SYNOPSES = {
    "show": "progon show <run|group> [<test> | --failed",
    "status": "progon status <run|group> [--json]",
    "wait": "progon wait <run|group>... | --all",
    "cancel": "progon cancel <run|group>",
    "list": "progon list [--limit N]",
    "check": "progon check <project> <kind>",
    "update": "progon update",
    "version": "progon version",
}


class CommandHelpTest(unittest.TestCase):
    """`progon <command> --help | -h` and `progon help <command>`: a command's help, never a run id."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        environment = mock.patch.dict(os.environ, {"PROGON_CONFIG": str(self.root / "none.toml"),
                                                   "PROGON_HOME": str(self.root / "home"), "PROGON_OWNER": "agent"})
        environment.start()
        self.addCleanup(environment.stop)

    def add_run(self, run_id):
        run_dir = self.root / "home" / "runs" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "project": "demo", "kind": "unit"}))
        (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": 0}))
        (run_dir / "summary.txt").write_text("progon demo unit: GREEN\n")
        model.write_report(run_dir / "report.json", model.new_report({"run_id": run_id, "project": "demo",
                                                                      "kind": "unit", "seconds": 1}))

    def test_every_command_prints_its_help_for_either_flag_anywhere_among_its_arguments(self):
        self.add_run("20261128-101010-aaaa")
        for command, synopsis in SYNOPSES.items():
            for flag in ("--help", "-h"):
                # check takes narrowing for the test tool, which may be -h: only a leading -h is its help
                for before in ([], ["demo", "unit"] if command == "check" else ["last"]):
                    if before and command == "check" and flag == "-h":
                        continue
                    argv = [command, *before, flag]
                    with self.subTest(argv=argv):
                        code, out, err = run_main(argv)
                        self.assertEqual((code, err), (0, ""))
                        self.assertTrue(out.startswith(synopsis), out[:200])

    def test_help_command_is_the_same_text_as_the_flag(self):
        for command in SYNOPSES:
            with self.subTest(command=command):
                by_topic = run_main(["help", command])
                by_flag = run_main([command, "--help"])
                self.assertEqual(by_topic[0], 0)
                self.assertEqual(by_topic, by_flag)

    def test_a_command_help_needs_no_readable_configuration(self):
        (self.root / "none.toml").write_text("[vm\n")  # not TOML
        self.assertEqual(run_main(["status", "last"])[0], EXIT_USAGE)  # the configuration really is broken
        code, out, _ = run_main(["status", "--help"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(SYNOPSES["status"]))

    def test_a_reference_that_starts_with_a_dash_never_names_a_run(self):
        self.add_run("--help-1")  # a directory so named would match `--he` as a prefix
        for argv in (["status", "--he"], ["show", "--he"], ["wait", "--he"], ["cancel", "--he"]):
            with self.subTest(argv=argv):
                code, out, _ = run_main(argv)
                self.assertEqual((code, out), (EXIT_USAGE, ""))

    def test_a_run_prints_the_run_usage_but_help_after_double_dash_is_the_tools(self):
        code, out, _ = run_main(["demo", "unit", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("Run options", out)
        code, out, _ = run_main(["check", "nosuch", "unit", "--", "--help"])
        self.assertEqual(code, EXIT_USAGE)  # the profile is looked for: no help was taken
        self.assertFalse(out.startswith(SYNOPSES["check"]))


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
