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
from progon.errors import EXIT_USAGE, UsageError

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
        self.assertEqual((code, named), (0, ["start", "setup", "profiles", "configuration", "adapters"]))

    def test_two_topics_are_a_usage_error(self):
        self.assertEqual(run_main(["help", "profiles", "adapters"])[0], EXIT_USAGE)

    def test_help_of_help_is_the_overview(self):
        for flag in ("--help", "-h"):
            with self.subTest(flag=flag):
                code, out, _ = run_main(["help", flag])
                self.assertEqual(code, 0)
                self.assertIn("\n  start ", out)  # a topic
                self.assertIn("progon wait <run>... | --all", out)  # a command

    def test_dash_help_still_prints_the_full_usage(self):
        code, out, _ = run_main(["--help"])
        self.assertEqual(code, 0)
        self.assertIn("Run options", out)


def shell_lines(markdown):
    """The lines of the ```sh blocks of a markdown text."""
    lines, inside = [], None
    for line in markdown.splitlines():
        if line.startswith("```"):
            inside = None if inside is not None else line.strip("`").strip()
        elif inside == "sh":
            lines.append(line)
    return lines


# The synopsis each command's help starts with: the command line of the brief, not the help text itself.
SYNOPSES = {
    "show": "progon show <run> [<test> | --failed",
    "status": "progon status <run|group> [--json]",
    "wait": "progon wait <run|group>... | --all",
    "cancel": "progon cancel <run|group>",
    "accept": "progon accept <run|group> <handle>... --reason TEXT",
    "list": "progon list [--limit N]",
    "stats": "progon stats [--full] [--json] [--since P]",
    "top": "progon top [--plain] [--json] [--watch [N]]",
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

    def test_help_command_prints_the_commands_help(self):
        for command, synopsis in SYNOPSES.items():
            with self.subTest(command=command):
                code, out, err = run_main(["help", command])
                self.assertEqual((code, err), (0, ""))
                self.assertTrue(out.startswith(synopsis), out[:200])

    def test_wait_help_names_several_ids_a_group_and_all(self):
        # One wait for several runs, a group or every run; not one id only.
        for argv in (["help", "wait"], ["wait", "--help"]):
            with self.subTest(argv=argv):
                code, out, _ = run_main(argv)
                self.assertEqual(code, 0)
                body = out.split("\n", 1)[1]  # past the synopsis
                commands = [line.split("#")[0].strip() for line in body.splitlines()]
                waits = [c.split()[2:] for c in commands if c.startswith("progon wait ")]
                # an example of one wait for several runs: ids, not options or the synopsis' placeholder
                self.assertTrue(any(len(ids) >= 2 and not any(i.startswith(("-", "<run|")) for i in ids)
                                    for ids in waits), waits)
                for word in ("--all", "group", "--background"):
                    self.assertIn(word, body)

    def test_a_command_help_needs_no_readable_configuration(self):
        self.add_run("20261128-101010-aaaa")
        self.assertEqual(run_main(["status", "last"])[0], 0)  # control: a valid configuration reads the run
        (self.root / "none.toml").write_text("[vm\n")  # not TOML
        self.assertEqual(run_main(["status", "last"])[0], EXIT_USAGE)  # the configuration now stops the command
        code, out, _ = run_main(["status", "--help"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(SYNOPSES["status"]))

    def test_a_reference_that_starts_with_a_dash_never_names_a_run(self):
        # Run directories named like options: a prefix (`--he`) or the exact name would find them in the store.
        for run_id in ("--help-1", "--help", "--bogus"):
            self.add_run(run_id)
        self.add_run("20261128-101010-aaaa")
        self.assertEqual(run_main(["status", "20261128-101010-aaaa"])[0], 0)  # control: the store is readable
        for argv in (["status", "--he"], ["show", "--he"], ["wait", "--he"], ["cancel", "--he"], ["accept", "--he"],
                     ["status", "--bogus"], ["show", "--bogus"], ["wait", "--bogus"], ["cancel", "--bogus"],
                     ["accept", "--bogus"]):
            with self.subTest(argv=argv):
                code, out, _ = run_main(argv)
                self.assertEqual((code, out), (EXIT_USAGE, ""))
        code, out, _ = run_main(["wait", "--help"])
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith(SYNOPSES["wait"]))

    def demo_profile(self):
        (self.root / "repo").mkdir()
        (self.root / "demo.toml").write_text('schema = 1\nroot = "repo"\n[defaults]\n'
                                             'adapter = "python"\nimage = "python:3.13"\n[kind.unit]\n'
                                             '[kind.unit.options]\nmode = "pytest"\n')
        os.environ["PROGON_PROFILE_PATH"] = str(self.root)

    def test_help_after_double_dash_or_as_an_option_value_is_not_progon_help(self):
        self.demo_profile()
        code, out, _ = run_main(["check", "demo", "unit", "--", "-k", "--help"])
        self.assertEqual(code, 0, out)
        self.assertIn("-k --help)", out)  # the selection: the keyword goes to pytest
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        # A profile file named --help is the value of --profile in every form: it is read, and its own error (it is not
        # TOML) is what the command reports, before any VM.
        (self.root / "--help").write_text("[kind\n")
        for argv in (["check", "demo", "unit", "--profile", "--help"], ["check", "demo", "unit", "--profile=", "--help"],
                     ["check", "demo", "unit", "--profile=--help"], ["demo", "unit", "--profile", "--help"]):
            with self.subTest(argv=argv):
                code, out, _ = run_main(argv)
                self.assertEqual(code, EXIT_USAGE)
                self.assertTrue(out.startswith("configuration error: stage=profile"), out)
                self.assertIn(str(self.root / "--help"), out)
        # Another profile, named with `--profile= FILE`, is the one checked: its image says so.
        other = self.root / "other"
        other.mkdir()
        (other / "demo.toml").write_text((self.root / "demo.toml").read_text().replace("python:3.13", "python:3.13-other")
                                         .replace('root = "repo"', 'root = "../repo"'))
        code, out, _ = run_main(["check", "demo", "unit", "--profile=", str(other / "demo.toml"), "--", "-k", "--help"])
        self.assertEqual(code, 0, out)
        self.assertIn("image python:3.13-other", out)
        self.assertIn("-k --help)", out)
        with mock.patch("progon.profile.load_profile") as loader, mock.patch("progon.cli.auto_update") as update:
            for argv in (["check", "demo", "unit", "--profile"], ["demo", "unit", "--profile"]):
                self.assertEqual(run_main(argv)[0], EXIT_USAGE)  # no value: no profile read, no VM asked
        self.assertEqual((loader.call_count, update.call_count), (0, 0))
        # `accept ... --reason TEXT`: the word after --reason is its text, even --help; a --help after the text asks
        code, out, _ = run_main(["accept", "last", "abcdef", "--reason", "--help"])
        self.assertNotEqual(code, 0)
        self.assertFalse(out.startswith(SYNOPSES["accept"]), out[:200])
        code, out, err = run_main(["accept", "last", "--reason", "x", "--help"])
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith(SYNOPSES["accept"]), out[:200])

    def test_dash_h_among_the_narrowing_is_the_tools(self):
        self.demo_profile()
        code, out, _ = run_main(["check", "demo", "unit", "-k", "-h"])
        self.assertEqual(code, 0, out)
        self.assertIn("-k -h)", out)  # the selection: -h is the keyword pytest gets

    def test_a_run_passes_help_after_double_dash_to_the_tool(self):
        self.demo_profile()
        os.environ.update({"PROGON_VM_HOSTS": "u@h1", "PROGON_VM_ROOT": "/srv/progon"})
        prepared = []

        def prepare(config, profile, adapter, selection, options, room=None):
            prepared.append((profile.image, selection["keyword"]))
            raise UsageError("stopped before the VMs")

        other = self.root / "other"
        other.mkdir()
        (other / "demo.toml").write_text((self.root / "demo.toml").read_text().replace("python:3.13", "python:3.13-other")
                                         .replace('root = "repo"', 'root = "../repo"'))
        with mock.patch("progon.cli.auto_update"), mock.patch("progon.server.local_transport"), \
                mock.patch("progon.orchestrate.prepare", side_effect=prepare):
            for argv in (["demo", "unit", "--", "-k", "--help"], ["demo", "unit", "-k", "-h"],
                         ["demo", "unit", "--profile=", str(other / "demo.toml"), "--", "-k", "--help"]):
                code, _, _ = run_main(argv)
                self.assertEqual(code, EXIT_USAGE)
        self.assertEqual(prepared, [("python:3.13", "--help"), ("python:3.13", "-h"), ("python:3.13-other", "--help")])

    def show_report(self):
        run_dir = self.root / "home" / "runs" / "20261128-101010-aaaa"
        self.add_run(run_dir.name)
        report = model.new_report({"run_id": run_dir.name, "project": "demo", "kind": "unit", "seconds": 1})
        report["results"]["tests"] = [
            model.new_test("TestA", model.SKIPPED, ["pkg/x-h"], message="no db"),
            model.new_test("TestB", model.SKIPPED, ["pkg/y"], message="no net"),
            model.new_test("TestC", model.SKIPPED, ["pkg/--slow"], message="slow"),
            model.new_test("TestD", model.SKIPPED, ["pkg/--help"], message="named so"),
            model.new_test("--failed", model.FAILED, ["pkg/odd"], message="a test named like a view"),
            model.new_test("TestE", model.FAILED, ["pkg/z"], message="boom")]
        model.write_report(run_dir / "report.json", report)

    def test_show_takes_a_filter_that_starts_with_a_dash_as_its_value(self):
        self.show_report()
        cases = {  # argv: (shown, not shown)
            ("show", "last", "--skipped", "-h"): ({"TestA", "TestD"}, {"TestB", "TestC"}),  # x-h, --help
            ("show", "last", "--skipped", "--", "-h"): ({"TestA", "TestD"}, {"TestB", "TestC"}),
            ("show", "last", "--skipped", "--", "--slow"): ({"TestC"}, {"TestA", "TestB", "TestD"}),
            ("show", "last", "--skipped", "--", "--help"): ({"TestD"}, {"TestA", "TestB", "TestC"}),
            ("show", "last", "--", "--failed"): ({"a test named like a view"}, {"boom"}),  # the test, not the view
        }
        for argv, (shown, hidden) in cases.items():
            with self.subTest(argv=argv):
                code, out, _ = run_main(list(argv))
                self.assertEqual(code, 0, out)
                self.assertFalse(out.startswith("progon show"))
                for word in shown:
                    self.assertIn(word, out)
                for word in hidden:
                    self.assertNotIn(word, out)

    def test_show_json_keeps_a_filter_value_that_follows_it(self):
        self.show_report()
        code, out, _ = run_main(["show", "last", "--skipped", "--json", "-h"])  # --json in between: -h stays the filter
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(t["name"] for t in json.loads(out)["tests"]), ["TestA", "TestD"])

    def test_show_help_in_an_options_place_with_json(self):
        self.show_report()
        for argv in (["show", "last", "--json", "-h"], ["show", "--json", "last", "--help"],
                     ["show", "last", "--failed", "--help"]):
            with self.subTest(argv=argv):
                code, out, err = run_main(argv)
                self.assertEqual((code, err), (0, ""))
                self.assertTrue(out.startswith(SYNOPSES["show"]), out[:200])

    def test_a_run_prints_the_run_usage(self):
        code, out, _ = run_main(["demo", "unit", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("Run options", out)

    def test_the_overview_names_command_help(self):
        out = run_main(["help"])[1]
        self.assertIn("progon help <command>", out)
        self.assertIn("progon <command> --help", out)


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

    def test_help_start_waits_for_several_runs_with_one_command(self):
        # What the agent reads in `progon help start` (the runbook, from the shipped pyz): the commands it runs.
        result = self.run_pyz("help", "start")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = [line.split("#")[0].strip() for line in shell_lines(result.stdout)]
        waits = [c.split()[2:] for c in commands if c.startswith("progon wait ")]
        self.assertTrue(any(len(ids) >= 2 and not any(i.startswith("-") for i in ids) for ids in waits), waits)
        self.assertIn(["--all"], waits)
        self.assertIn(["<group>"], waits)
        self.assertTrue(any(c.endswith("--background") for c in commands), commands)
        # the one background command an agent that is woken by its end runs: a `progon wait` of several runs, under
        # a comment that names it so
        lines = [line.strip() for line in shell_lines(result.stdout)]
        background = [following.split()[2:] for line, following in zip(lines, lines[1:])
                      if line.startswith("#") and "background command" in line and following.startswith("progon wait ")]
        self.assertTrue(any(len(ids) >= 2 and not any(i.startswith("-") for i in ids) for ids in background), lines)
        for command in commands:
            self.assertNotRegex(command, r"(?<![\w-])(pgrep|sleep)(?![\w-])")  # also `(sleep 15)`, `;sleep`

    def test_every_topic_is_shipped(self):
        for topic, heading in HEADINGS.items():
            with self.subTest(topic=topic):
                result = self.run_pyz("help", topic)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(heading + "\n", result.stdout)


if __name__ == "__main__":
    unittest.main()
