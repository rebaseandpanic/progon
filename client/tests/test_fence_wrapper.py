"""The mutmut `wrapper` under the broker's end-of-run fence: argv, the finalize stage and its verdicts."""

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon.adapters.base import FENCE_FINALIZE, TestContext
from progon.adapters.mutmut import MutmutAdapter
from progon.errors import ProgonError
from progon.profile import load_profile
from progon.script import PROGON_BOUNDED, generate

PROFILE = """
schema = 1
[defaults]
adapter = "mutmut"
image = "python:3.12"
cpu = 2
memory_mib = 2048
timeout_seconds = 900
test_timeout_seconds = 300
%s
[kind.mutation]
[kind.mutation.options]
wrapper = ["sh", "scripts/guard.sh"]
[kind.mutation.selection]
default = ["pkg.mod.x_*"]
"""


class WrapperTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def profile(self, defaults='broker = true\nnetwork = "grant"'):
        path = self.directory / "demo.toml"
        path.write_text(textwrap.dedent(PROFILE % defaults))
        return load_profile(path, "mutation")

    def test_the_wrapper_gets_the_unchanged_tool_argv_after_the_double_dash(self):
        profile = self.profile()
        ctx = TestContext("/work/repo", "/work/results/mutmut", "/work/results/progon/test-exit", "/work/.progon",
                          "/work/results", 2, repo_dir="/work/repo")
        fragment = MutmutAdapter().test_fragment(profile, {"targets": ["pkg.mod.x_*"]}, ctx)
        self.assertIn("sh scripts/guard.sh -- mutmut run --max-children", fragment)

    def test_a_run_with_a_wrapper_has_a_finalize_stage_and_one_without_has_none(self):
        profile = self.profile()
        script = generate(profile, MutmutAdapter(), {"targets": ["pkg.mod.x_*"]}, "run-1", "mutmut")
        self.assertIn("stage_begin finalize", script)
        self.assertLess(script.index("stage_begin test"), script.index("stage_begin finalize"))
        path = self.directory / "plain.toml"
        path.write_text(textwrap.dedent(PROFILE % "broker = true").replace('wrapper = ["sh", "scripts/guard.sh"]', ""))
        without = load_profile(path, "mutation")
        self.assertNotIn("stage_begin finalize",
                         generate(without, MutmutAdapter(), {"targets": ["pkg.mod.x_*"]}, "run-1", "mutmut"))

    def test_the_wrapper_needs_the_broker(self):
        with self.assertRaises(ProgonError) as caught:
            self.profile(defaults="")
        self.assertIn("broker = true", caught.exception.reason)

    def test_a_fixture_brings_the_broker_the_wrapper_needs(self):
        path = self.directory / "demo.toml"
        path.write_text(textwrap.dedent(PROFILE % "") + '[[kind.mutation.fixture]]\nname = "pg"\n'
                        'image = "postgres:17-alpine"\ncpu = 1\nmemory_mib = 512\n')
        profile = load_profile(path, "mutation")
        self.assertEqual((profile.broker, profile.uses_broker), (False, True))
        script = generate(profile, MutmutAdapter(), {"targets": ["pkg.mod.x_*"]}, "run-1", "mutmut")
        self.assertIn("stage_begin finalize", script)

    def test_the_wrapper_is_a_non_empty_command(self):
        path = self.directory / "bad.toml"
        path.write_text(textwrap.dedent(PROFILE % "broker = true").replace('["sh", "scripts/guard.sh"]', "[]"))
        with self.assertRaises(ProgonError) as caught:
            load_profile(path, "mutation")
        self.assertIn("non-empty command", caught.exception.reason)


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class FinalizeStageTest(unittest.TestCase):
    """The finalize shell lines, run by sh with a stand-in `progon-quiesce`."""

    GOOD = ('{"closed_at": "2026-11-20T1", "uncertain": null, "verified_at": "2026-11-20T2", '
            '"waited_ok_at": "2026-11-20T3"}')

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        stub = self.directory / "progon-quiesce"
        stub.write_text('#!/bin/sh\nif [ "$STATUS" = FAIL ]; then exit 1; fi\nprintf "%s\\n" "$STATUS"\n')
        stub.chmod(0o755)

    def run_finalize(self, test_exit, status):
        script = ("P=%s\nW=%s\nstage_begin() { :; }\nstage_ok() { echo STAGE_OK; }\n"
                  "stage_fail() { echo \"STAGE_FAIL $1\"; exit 90; }\ntest_exit=%s\n%s\n%s\n"
                  % (self.directory, self.directory, test_exit, "\n".join(PROGON_BOUNDED), "\n".join(FENCE_FINALIZE)))
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True,
                                env=dict(os.environ, PATH=str(self.directory) + os.pathsep + os.environ["PATH"],
                                         STATUS=status))
        log = (self.directory / "finalize.log").read_text() if (self.directory / "finalize.log").exists() else ""
        return result.stdout.strip(), log

    def test_a_completed_fence_passes(self):
        self.assertEqual(self.run_finalize("0", self.GOOD)[0], "STAGE_OK")
        self.assertEqual(self.run_finalize("1", self.GOOD)[0], "STAGE_OK")  # mutmut's own code does not matter here

    def test_the_wrappers_codes_70_and_71_fail_the_stage_even_with_a_complete_fence(self):
        out, log = self.run_finalize("70", self.GOOD)
        self.assertEqual(out, "STAGE_FAIL 70")
        self.assertIn("fatal guard", log)
        out, log = self.run_finalize("71", self.GOOD)
        self.assertEqual(out, "STAGE_FAIL 71")
        self.assertIn("final verification", log)

    def test_a_missing_timestamp_an_uncertain_fence_or_no_answer_fail_the_stage(self):
        for label, status, text in (
                ("no verified", self.GOOD.replace('"2026-11-20T2"', "null"), "verified_at is missing"),
                ("no close", self.GOOD.replace('"closed_at": "2026-11-20T1"', '"closed_at": null'), "closed_at is missing"),
                ("uncertain", self.GOOD.replace('"uncertain": null', '"uncertain": "relay ended"'), "uncertain"),
                ("no answer", "FAIL", "status failed")):
            with self.subTest(label):
                out, log = self.run_finalize("0", status)
                self.assertEqual(out, "STAGE_FAIL 1")
                self.assertIn(text, log)


if __name__ == "__main__":
    unittest.main()
