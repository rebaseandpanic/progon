"""Cosmic Ray adapter: real output of Cosmic Ray 8.9.0 over tests/samples/python-cosmic-ray (pytest 8.3, Python 3.12).

- `cosmic-ray/`: a fresh run of the sample: `dump.jsonl`, `baseline.jsonl`, `stream.log`, the live
  `survivors.tsv`, and the kept session with its `cosmic-ray-files.json`.
- `cosmic-ray-reused/`: the next run without a change (the kept session reused).
- `cosmic-ray-stale/`: a run after a test was added (the kept session not reused).
- `cosmic-ray-since/`: `--since HEAD~1` after `return 0` in `sign` became `return 0 * v` (line 14).
- `initial-run/cosmic-ray/`: the baseline after `clamp(5, 0, 3) == 3` became `== 4` in the test.

The sample never checks `sign(0)`, the boundaries of `clamp` and `over`, or a negative `countdown`, so the
mutants of those lines survive; mutating `n -= 1` in `countdown` makes the loop endless (Cosmic Ray's timeout).
"""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon.adapters import cosmic_ray_run
from progon.adapters.base import TestContext
from progon.adapters.base import Export
from progon.adapters.cosmic_ray import CosmicRayAdapter, initial_failures, parse_dump, python_glob_match
from progon import model
from progon.errors import NothingToMutate, ProgonError, UsageError
from progon.profile import load_profile
from progon.script import PROGON_TOOL

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
SAMPLE = Path(__file__).parent / "samples" / "python-cosmic-ray"
# The lines of the sample whose mutants the tests cannot kill (see the module docstring).
SURVIVING_LINES = {2, 4, 10, 12, 14, 19, 30}
ENDLESS_LOOP_LINE = 20

PROFILE = """
schema = 1
root = "repo"
[defaults]
adapter = "cosmic-ray"
image = "python:3.12"
timeout_seconds = 900
test_timeout_seconds = 300
[kind.mutation]
%s
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   check=True, capture_output=True)


class DumpTest(unittest.TestCase):
    def test_survivors_timeout_and_killed_mutants_of_the_sample(self):
        mutants, filtered = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl")
        self.assertEqual(filtered, 0)
        self.assertEqual({m["location"]["start"]["line"] for m in mutants if m["status"] == "Survived"},
                         SURVIVING_LINES)
        timeouts = [m for m in mutants if m["status"] == "Timeout"]
        self.assertEqual([(m["file"], m["location"]["start"]["line"]) for m in timeouts],
                         [("calc/core.py", ENDLESS_LOOP_LINE)])
        self.assertEqual({m["status"] for m in mutants}, {"Killed", "Survived", "Timeout"})

    def test_a_survivor_has_its_operator_column_replacement_and_source_line(self):
        mutants, _ = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl")
        survivor = next(m for m in mutants if m["status"] == "Survived" and m["location"]["start"]["line"] == 4)
        self.assertEqual((survivor["mutatorName"], survivor["location"]["start"]["column"], survivor["replacement"],
                          survivor["sourceLine"]),
                         ("core/ReplaceComparisonOperator_Gt_GtE", 10, "if v >= hi:", "if v > hi:"))

    def test_paths_are_repository_relative_with_the_workdir_prefix(self):
        mutants, _ = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl", "lib/")
        self.assertEqual({m["file"] for m in mutants}, {"lib/calc/core.py"})

    def test_since_leaves_out_the_mutants_cr_filter_git_skipped(self):
        _, _, mutation = CosmicRayAdapter().collect(FIXTURES / "cosmic-ray-since", {},
                                                    {"targets": ["calc/core.py"], "since": {"ref": "HEAD~1"}})
        self.assertEqual({m["location"]["start"]["line"] for m in mutation["mutants"]}, {14})
        self.assertIn("outside them left out (cr-filter-git)", mutation["notes"][0])

    def test_other_outcomes(self):
        lines = [
            [{"job_id": "a", "mutations": [_mutation(3)]}, None],
            [{"job_id": "b", "mutations": [_mutation(4)]}, {"worker_outcome": "exception", "output": "Trace\nOSError: x",
                                                           "test_outcome": "incompetent", "diff": None}],
            [{"job_id": "c", "mutations": [_mutation(5)]}, {"worker_outcome": "no-test", "output": None,
                                                           "test_outcome": None, "diff": None}],
            [{"job_id": "d", "mutations": [_mutation(6)]}, {"worker_outcome": "skipped", "output": "Filtered pragma",
                                                           "test_outcome": None, "diff": None}],
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dump.jsonl"
            path.write_text("".join(json.dumps(line) + "\n" for line in lines))
            mutants, filtered = parse_dump(path)
        self.assertEqual(filtered, 0)
        self.assertEqual([(m["id"], m["status"]) for m in mutants],
                         [("a", "Pending"), ("b", "RuntimeError"), ("c", "Ignored"), ("d", "Ignored")])
        self.assertIn("OSError: x", mutants[1]["statusReason"])


def _mutation(row):
    return {"module_path": "calc/core.py", "operator_name": "core/NumberReplacer", "occurrence": 0,
            "start_pos": [row, 4], "end_pos": [row, 5], "operator_args": {}, "definition_name": "f"}


class FingerprintOfAMutantTest(unittest.TestCase):
    """SC-006 for Cosmic Ray: the hunk of a mutant's diff, the area of the function its start lies in, the path from
    the snapshot's root. Mutants without a fingerprint, with the reason: a diff of more than one hunk (below)."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)

    def snapshot(self, workdir="lib", extra=""):
        """A snapshot with the sample at `workdir` (its `calc/core.py`, `extra` appended)."""
        shutil.copytree(SAMPLE, self.root / workdir, ignore=shutil.ignore_patterns("__pycache__"))
        core = self.root / workdir / "calc" / "core.py"
        core.write_text(core.read_text() + extra)
        from progon.adapters import place
        return place.Snapshot(str(self.root), workdir)

    def fingerprinted(self, mutants, snapshot):
        mutation = {"mutants": mutants}
        CosmicRayAdapter().fingerprint(mutation, snapshot)
        return mutation["mutants"]

    def one(self, diff, start, snapshot, status="survived"):
        """The mutant of one work item of `diff`, its mutation at `start` ([row, column]), as `cosmic-ray dump`
        writes it, fingerprinted over `snapshot`."""
        item = {"job_id": "j1", "mutations": [{"module_path": "calc/core.py", "operator_name": "core/Op",
                                               "occurrence": 0, "start_pos": start, "operator_args": {}}]}
        result = {"worker_outcome": "normal", "test_outcome": status, "output": "", "diff": diff}
        dump = self.root / "dump.jsonl"
        dump.write_text(json.dumps([item, result]) + "\n")
        mutants, _ = parse_dump(dump, "lib/")
        [mutant] = self.fingerprinted(mutants, snapshot)
        return mutant.get("fingerprint")

    def test_every_survivor_of_the_sample_has_a_fingerprint_its_path_from_the_snapshots_root(self):
        mutants, _ = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl", "lib/")
        mutants = self.fingerprinted(mutants, self.snapshot())
        survivors = [m for m in mutants if m["status"] == "Survived"]
        self.assertTrue(survivors)
        self.assertEqual([m["id"] for m in survivors if "fingerprint" not in m], [])
        self.assertEqual({m["fingerprint"]["tree"] for m in survivors}, {"lib/calc/core.py"})
        self.assertEqual({m["fingerprint"]["area"]["kind"] for m in survivors}, {"function"})
        over = next(m["fingerprint"] for m in survivors if m["location"]["start"]["line"] == 30)
        self.assertEqual(over["area"]["path"], [{"kind": "class", "header": ["Meter"], "branch": "body"}])
        clamp = next(m["fingerprint"] for m in survivors if m["location"]["start"]["line"] == 4)
        self.assertEqual((clamp["area"]["path"], clamp["fragment"], clamp["replacement"], clamp["position"]),
                         ([], "    if v > hi:", "    if v >= hi:", {"line": 3, "whole_lines": True}))
        self.assertEqual((over["scope"], clamp["scope"]), ("over", "clamp"))  # Cosmic Ray's definition_name

    def test_the_scope_of_the_session_is_the_dumps(self):
        from progon.adapters.cosmic_ray import read_session
        dumped, _ = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl", "lib/")
        kept, _ = read_session(FIXTURES / "cosmic-ray" / "cosmic-ray-session.sqlite", "lib/")
        snapshot = self.snapshot()
        prints = [{m["id"]: m["fingerprint"] for m in self.fingerprinted(mutants, snapshot) if "fingerprint" in m}
                  for mutants in (dumped, kept)]
        scopes = [{j: f["scope"] for j, f in found.items()} for found in prints]
        common = set(scopes[0]) & set(scopes[1])
        self.assertTrue(common)
        self.assertEqual({j: scopes[0][j] for j in common}, {j: scopes[1][j] for j in common})
        self.assertEqual(set(scopes[1].values()), {"clamp", "sign", "countdown", "over"})
        # the operator is the dump's: the session keeps its arguments as a JSON string of their JSON text ('"{}"')
        operators = [{m["id"]: m["mutatorName"] for m in mutants} for mutants in (dumped, kept)]
        both = set(operators[0]) & set(operators[1])
        self.assertTrue(both)
        self.assertEqual({j: operators[1][j] for j in both}, {j: operators[0][j] for j in both})
        self.assertFalse([name for name in operators[1].values() if name.endswith('"{}"')])
        self.assertEqual({j: prints[1][j] for j in common}, {j: prints[0][j] for j in common})
        # a session without the column of the scope (SESSION_SCHEMA does not need it): the same mutants, no scope
        bare = self.root / "bare.sqlite"
        shutil.copyfile(FIXTURES / "cosmic-ray" / "cosmic-ray-session.sqlite", bare)
        connection = sqlite3.connect(bare)
        connection.execute("ALTER TABLE mutation_specs DROP COLUMN definition_name")
        connection.commit()
        connection.close()
        without, _ = read_session(bare, "lib/")
        self.assertEqual([(m["id"], m["status"]) for m in without], [(m["id"], m["status"]) for m in kept])
        self.assertEqual({m["_place"]["scope"] for m in without if "_place" in m}, {None})
        self.assertTrue([m for m in without if "_place" in m])

    def test_a_removed_line_is_an_empty_replacement_and_an_empty_line_in_its_place_has_none(self):
        snapshot = self.snapshot()
        removed = self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n@@ -10,3 +10,2 @@\n"
                           "     if v > 0:\n-        return 1\n     if v < 0:", [11, 15], snapshot)
        self.assertEqual((removed["fragment"], removed["replacement"]), ("        return 1", ""))
        self.assertIsNone(self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n"
                                   "@@ -10,3 +10,3 @@\n     if v > 0:\n-        return 1\n+\n     if v < 0:", [11, 15],
                                   snapshot))
        # each mutant without a fingerprint leaves the ones after it as they are: no diff, a hunk whose lines are not
        # the snapshot's, a start outside the changed lines, an empty line in place of one; then the removal, its
        # mutator Cosmic Ray's operator
        removal = ("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n@@ -10,3 +10,2 @@\n"
                   "     if v > 0:\n-        return 1\n     if v < 0:")
        cases = [(None, [11, 15]), (removal.replace("return 1", "return 9"), [11, 15]), (removal, [12, 4]),
                 (removal.replace("-10,3 +10,2", "-10,3 +10,3").replace("return 1\n", "return 1\n+\n"), [11, 15]),
                 (removal, [11, 15])]
        dump = self.root / "dump.jsonl"
        dump.write_text("".join(json.dumps([
            {"job_id": "j%d" % n, "mutations": [{"module_path": "calc/core.py", "operator_name": "core/Op",
                                                  "occurrence": 0, "start_pos": start, "operator_args": {}}]},
            {"worker_outcome": "normal", "test_outcome": "survived", "output": "", "diff": diff}]) + "\n"
            for n, (diff, start) in enumerate(cases)))
        mutants, _ = parse_dump(dump, "lib/")
        found = {m["id"]: m.get("fingerprint") for m in self.fingerprinted(mutants, snapshot)}
        self.assertEqual([j for j, f in found.items() if f is not None], ["j4"])
        self.assertEqual((found["j4"]["fragment"], found["j4"]["mutator"]), ("        return 1", "core/Op"))

    def test_a_module_level_mutation_has_the_file_as_its_area(self):
        snapshot = self.snapshot(extra="\n\nLIMIT = 10\n")  # line 33
        found = self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n@@ -31,3 +31,3 @@\n"
                         " \n \n-LIMIT = 10\n+LIMIT = 11", [33, 8], snapshot)
        self.assertEqual(found["area"]["kind"], "file")
        self.assertNotIn("path", found["area"])
        self.assertEqual((found["fragment"], found["replacement"], found["position"]),
                         ("LIMIT = 10", "LIMIT = 11", {"line": 32, "whole_lines": True}))
        # an empty scope is none the tool knows: null, as with no definition_name (adapters.md, the fingerprint)
        for name, extra in (("no definition_name", {}), ("an empty one", {"definition_name": ""})):
            with self.subTest(name):
                item = {"job_id": "j1", "mutations": [dict({
                    "module_path": "calc/core.py", "operator_name": "core/Op", "occurrence": 0, "start_pos": [33, 8],
                    "operator_args": {}}, **extra)]}
                result = {"worker_outcome": "normal", "test_outcome": "survived", "output": "",
                          "diff": "--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n@@ -33,1 +33,1 @@\n"
                                  "-LIMIT = 10\n+LIMIT = 11"}
                dump = self.root / "dump.jsonl"
                dump.write_text(json.dumps([item, result]) + "\n")
                mutants, _ = parse_dump(dump, "lib/")
                [mutant] = self.fingerprinted(mutants, snapshot)
                self.assertIsNone(mutant["fingerprint"]["scope"])

    def test_a_hunk_of_two_changed_pieces_is_whole_with_its_gap_and_two_hunks_have_none(self):
        snapshot = self.snapshot()
        found = self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n@@ -9,5 +9,5 @@\n"
                         " def sign(v):\n-    if v > 0:\n+    if v >= 0:\n         return 1\n-    if v < 0:\n"
                         "+    if v <= 0:\n         return -1", [10, 9], snapshot)
        self.assertEqual(found["fragment"], "    if v > 0:\n        return 1\n    if v < 0:")
        self.assertEqual(found["gaps"], [1])
        self.assertEqual(found["replacement"], "    if v >= 0:\n        return 1\n    if v <= 0:")
        # the reasons a mutant has none: its diff is two hunks, or has fewer lines than its header says
        self.assertIsNone(self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n"
                                   "@@ -9,5 +9,5 @@\n def sign(v):\n-    if v > 0:\n+    if v >= 0:", [10, 9], snapshot))
        self.assertIsNone(self.one("--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n"
                                   "@@ -10,1 +10,1 @@\n-    if v > 0:\n+    if v >= 0:\n"
                                   "@@ -12,1 +12,1 @@\n-    if v < 0:\n+    if v <= 0:", [10, 9], snapshot))
        head = "--- mutation diff ---\n--- a/calc/core.py\n+++ b/calc/core.py\n"
        # a one-line range has no count in its header (`@@ -11 +11 @@`, as difflib writes it): one line
        one_line = self.one(head + "@@ -11 +11 @@\n-        return 1\n+        return 2", [11, 15], snapshot)
        self.assertEqual((one_line["fragment"], one_line["replacement"]), ("        return 1", "        return 2"))
        # none for a diff cut short on one side only, or one whose added lines lie apart from its removed ones
        for name, diff, start in (
                ("its new side cut short", "@@ -11,1 +11,2 @@\n-        return 1\n+        return 2", [11, 15]),
                ("a removal, a line, then an addition",
                 "@@ -11,2 +11,2 @@\n-        return 1\n     if v < 0:\n+    if v <= 0:", [11, 15]),
                ("an addition, a line, then a removal",
                 "@@ -11,2 +11,2 @@\n+        return 0\n         return 1\n-    if v < 0:", [12, 4]),
                ("a line of no unified diff's prefix",
                 "@@ -11,2 +11,2 @@\n-        return 1\n+        return 2\nX    if v < 0:", [11, 15])):
            with self.subTest(name):
                self.assertIsNone(self.one(head + diff, start, snapshot))


class BaselineTest(unittest.TestCase):
    def test_a_red_suite_stops_the_run_and_its_failure_is_named(self):
        tests = initial_failures(FIXTURES / "initial-run" / "cosmic-ray" / "baseline.jsonl")
        self.assertEqual([(t["suite"], t["name"], t["message"], t["rawStatus"]) for t in tests],
                         [(["tests/test_core.py"], "test_clamp", "assert 3 == 4", "initial-run")])
        tests, _, mutation = CosmicRayAdapter().collect(FIXTURES / "initial-run" / "cosmic-ray", {}, {"targets": []})
        self.assertEqual(len(tests), 1)
        self.assertIsNone(mutation)

    def test_a_green_baseline_is_no_failure(self):
        self.assertEqual(initial_failures(FIXTURES / "cosmic-ray" / "baseline.jsonl"), [])


class KeptSessionTest(unittest.TestCase):
    """`carry` against the real kept session: a new session holds the same mutations under new job ids, as
    `cosmic-ray init` makes them, without results."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.kept = self.directory / "kept.sqlite"
        shutil.copyfile(FIXTURES / "cosmic-ray" / "cosmic-ray-session.sqlite", self.kept)
        self.session = self.directory / "session.sqlite"
        shutil.copyfile(self.kept, self.session)
        connection = sqlite3.connect(self.session)
        with connection:
            connection.execute("delete from work_results")
            for (job,) in connection.execute("select job_id from work_items").fetchall():
                connection.execute("update mutation_specs set job_id = ? where job_id = ?", ("new-" + job, job))
                connection.execute("update work_items set job_id = ? where job_id = ?", ("new-" + job, job))
        connection.close()
        self.files = json.loads((FIXTURES / "cosmic-ray" / "cosmic-ray-files.json").read_text())

    def carry(self, files, mode=""):
        (self.directory / "kept-files.json").write_text(json.dumps(self.files))
        (self.directory / "files.json").write_text(json.dumps(files))
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            cosmic_ray_run.carry(str(self.kept), str(self.session), str(self.directory / "kept-files.json"),
                                 str(self.directory / "files.json"), str(self.directory / "reused.txt"), mode)
        self.printed = printed.getvalue()
        connection = sqlite3.connect(self.session)
        rows = connection.execute("select s.start_pos_row, s.operator_name, r.test_outcome from work_results r "
                                  "join mutation_specs s on s.job_id = r.job_id").fetchall()
        connection.close()
        return rows

    def kept_killed(self):
        connection = sqlite3.connect(self.kept)
        rows = connection.execute("select s.start_pos_row, s.operator_name, r.test_outcome from work_results r "
                                  "join mutation_specs s on s.job_id = r.job_id where r.test_outcome = 'KILLED'"
                                  ).fetchall()
        connection.close()
        return rows

    def test_an_unchanged_fingerprint_reuses_the_killed_results_and_tests_survivors_again(self):
        rows = self.carry(dict(self.files))
        self.assertEqual(sorted(rows), sorted(self.kept_killed()))
        self.assertNotIn("SURVIVED", {r[2] for r in rows})
        self.assertEqual((self.directory / "reused.txt").read_text().strip(), str(len(rows)))

    def test_exact_carry_reuses_survivors_only_with_matching_inputs(self):
        changed = dict(self.files, **{"tests/test_core.py": "0" * 64})
        self.assertEqual(self.carry(changed, "exact"), [])

        with contextlib.closing(sqlite3.connect(self.kept)) as connection:
            expected = connection.execute(
                "select s.start_pos_row, s.operator_name, r.test_outcome from work_results r "
                "join mutation_specs s on s.job_id = r.job_id where r.test_outcome = 'SURVIVED'"
            ).fetchall()
        self.assertTrue(expected)
        rows = self.carry(dict(self.files), "exact")
        self.assertCountEqual(rows, self.kept_killed() + expected)
        self.assertEqual(int((self.directory / "reused.txt").read_text()), len(rows))

    def test_any_change_reuses_nothing(self):
        # Another module the mutated one may import, a test, the mutated module, a mode, a setting.
        self.files["calc/shape.py"] = "1" * 64 + " 644"
        changes = {"calc/shape.py": "2" * 64 + " 644", "tests/test_core.py": "0" * 64,
                   "calc/core.py": "0" * 64, "\0settings": "{}"}
        for name, value in changes.items():
            with self.subTest(changed=name):
                self.assertEqual(self.carry(dict(self.files, **{name: value})), [])
                self.assertIn("kept state not reused", self.printed)
                self.assertIn(name.replace("\0", ""), self.printed)

    def test_a_link_out_of_the_tree_reuses_nothing(self):
        files = dict(self.files, **{"\0uncomparable": "data/outside"})
        self.files = dict(files)
        self.assertEqual(self.carry(files), [])
        self.assertIn("data/outside is a link that leads out of the tree", self.printed)

    def test_the_summary_names_the_reuse(self):
        _, _, mutation = CosmicRayAdapter().collect(FIXTURES / "cosmic-ray-reused", {}, {"targets": []})
        self.assertIn("48 killed result(s) reused from the kept session", mutation["notes"][0])
        _, _, stale = CosmicRayAdapter().collect(FIXTURES / "cosmic-ray-stale", {}, {"targets": []})
        self.assertNotIn("notes", stale)


class FingerprintTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.root = self.directory / "repo"
        for name in ("calc/core.py", ".progon-run/x", ".git/HEAD", "data/.hidden", "data/a.txt", "data/b.txt"):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(name)
        self.settings = self.directory / "settings.json"
        self.settings.write_text('{"env": {"API_TOKEN": "s3cret"}}')
        self.env = self.directory / "prepare.env"
        self.env.write_text("MODE=fast\n")

    def fingerprint(self):
        out = self.directory / "out.json"
        cosmic_ray_run.fingerprint(str(self.root), str(self.settings), str(self.env), str(out))
        self.text = out.read_text()
        return json.loads(self.text)

    def test_files_modes_and_settings_without_the_tooling_and_git(self):
        first = self.fingerprint()
        self.assertEqual(sorted(k for k in first if not k.startswith("\0")),
                         ["calc/core.py", "data/.hidden", "data/a.txt", "data/b.txt"])
        os.chmod(self.root / "calc/core.py", 0o755)
        self.assertNotEqual(self.fingerprint()["calc/core.py"], first["calc/core.py"])

    def test_values_are_kept_as_digests_only(self):
        self.fingerprint()
        self.assertNotIn("s3cret", self.text)
        self.assertNotIn("fast", self.text)

    def test_what_prepare_exported_is_an_input(self):
        first = self.fingerprint()
        self.env.write_text("MODE=slow\n")
        self.assertNotEqual(self.fingerprint()["\0prepare-env"], first["\0prepare-env"])

    def test_a_link_is_its_text_and_one_out_of_the_tree_cannot_be_compared(self):
        os.symlink("a.txt", self.root / "data/current")
        first = self.fingerprint()
        self.assertEqual(first["data/current"], "link a.txt")
        self.assertNotIn("\0uncomparable", first)
        os.symlink("b.txt", self.root / "data/next")
        os.replace(self.root / "data/next", self.root / "data/current")
        self.assertNotEqual(self.fingerprint()["data/current"], first["data/current"])
        os.symlink("/etc", self.root / "data/outside")
        self.assertEqual(self.fingerprint()["\0uncomparable"], "data/outside")


class BaselineCheckTest(unittest.TestCase):
    def check(self, lines):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.jsonl"
            if lines is not None:
                path.write_text("".join(json.dumps(line) + "\n" for line in lines))
            with contextlib.redirect_stdout(io.StringIO()):
                return cosmic_ray_run.baseline_check(str(path))

    def test_only_one_passed_baseline_lets_the_run_go_on(self):
        passed = json.loads((FIXTURES / "cosmic-ray" / "baseline.jsonl").read_text())
        failed = json.loads((FIXTURES / "initial-run" / "cosmic-ray" / "baseline.jsonl").read_text())
        incompetent = [passed[0], {"worker_outcome": "normal", "output": "FileNotFoundError: pytest",
                                   "test_outcome": "incompetent", "diff": None}]
        exception = [passed[0], {"worker_outcome": "exception", "output": "Traceback", "test_outcome": "incompetent",
                                 "diff": None}]
        self.assertEqual(self.check([passed]), 0)
        for name, lines in {"failed": [failed], "incompetent": [incompetent], "exception": [exception],
                            "empty": [], "two": [passed, passed], "no result": [[passed[0], None]],
                            "missing": None}.items():
            with self.subTest(name):
                self.assertEqual(self.check(lines), 1)

    def test_an_incompetent_baseline_is_a_failure_of_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "baseline.jsonl").write_text(json.dumps(
                [{"job_id": "baseline", "mutations": []}, {"worker_outcome": "normal", "test_outcome": "incompetent",
                                                           "output": "Traceback\nFileNotFoundError: pytest",
                                                           "diff": None}]) + "\n")
            tests, _, mutation = CosmicRayAdapter().collect(directory, {}, {"targets": []})
        self.assertEqual([(t["name"], t["rawStatus"]) for t in tests], [("(baseline)", "initial-run")])
        self.assertIn("FileNotFoundError: pytest", tests[0]["message"])
        self.assertIsNone(mutation)


PARTIAL = FIXTURES / "cosmic-ray-partial"
# The fixtures' facts (Cosmic Ray 8.9.0 over the sample, 63 work items, with progon's attempt wrapper): in
# signal-and-timeout an external SIGKILL hit the test process of SIGKILLED and the endless loop of TIMED_OUT ran into
# Cosmic Ray's own timeout; in unbound the wrapper of UNBOUND was killed with its test process (no end, output not
# `timeout`); carry reused 48 killed results of a kept session, its attempts are the survivors' only.
SIGKILLED = "ddafdf33787e40d2a471da3e4a4a0e19"
TIMED_OUT = "bad46b1137f44478b8543434cae84ce2"
UNBOUND = "59f0ac828d524b568afcb7678e06c3a9"


class PartialCase(unittest.TestCase):
    def report(self, case, without=(), sql=None, channel="enabled", version="8.9.0"):
        """A copy of a fixture's report directory without the files `without`, its session changed by `sql`; the
        channel decision and the version the helper wrote (the fixtures' runs: Cosmic Ray 8.9.0, followed)."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "cosmic-ray"
        shutil.copytree(PARTIAL / case, report)
        if channel is not None:
            (report / "progon-channel.txt").write_text(channel + "\n")
        if version is not None:
            (report / "cosmic-ray-version.txt").write_text(version + "\n")
        for name in without:
            (report / name).unlink()
        if sql:
            with sqlite3.connect(report / "cosmic-ray-session.sqlite") as connection:
                connection.execute(sql)
        return report

    def collect(self, report, export=None, selection=None):
        return CosmicRayAdapter().collect(report, {}, selection or {"targets": []}, export)[2]

    @staticmethod
    def by_status(mutation):
        counts = {}
        for mutant in mutation["mutants"]:
            counts[mutant["status"]] = counts.get(mutant["status"], 0) + 1
        return counts


class SessionCollectTest(PartialCase):
    """The dump, else the session: what a run that died before its dump left (D1, a run that died)."""

    def test_the_dump_goes_before_the_session(self):
        # the session lost results the dump has: the dump is the tool's final report
        mutation = self.collect(self.report("signal-and-timeout", without=["attempts.jsonl"],
                                            sql="delete from work_results"))
        self.assertEqual((mutation["source"], mutation["completeness"]), ("final", "complete"))
        self.assertEqual(self.by_status(mutation), {"Killed": 47, "Survived": 15, "Timeout": 1})

    def test_the_part_s_fields_on_complete_data_and_on_no_data(self):
        report = self.report("signal-and-timeout", without=["attempts.jsonl"], sql="delete from work_results")
        mutation = self.collect(report)
        self.assertEqual((mutation["tool"], mutation.get("incomplete_reason"), mutation["reused"]),
                         ("cosmic-ray", None, 0))
        # --baseline without carry's count: R is not known
        self.assertIsNone(self.collect(report, selection={"targets": [], "baseline": True})["reused"])
        nothing = self.collect(self.report("signal-and-timeout", channel="disabled: a version progon does not follow",
                                           without=["attempts.jsonl", "dump.jsonl", "cosmic-ray-session.sqlite"]))
        self.assertEqual((nothing["tool"], nothing["completeness"]), ("cosmic-ray", "none"))

    def test_a_mutant_the_journal_binds_says_why(self):
        mutation = self.collect(self.report("signal-and-timeout", without=["dump.jsonl"]))
        killed = next(m for m in mutation["mutants"] if m["id"] == SIGKILLED)
        self.assertEqual((killed["status"], killed["pendingReason"]), ("Pending", "signal"))
        self.assertTrue(killed.get("statusReason"))

    def test_without_the_dump_the_session_s_results_are_read(self):
        mutation = self.collect(self.report("signal-and-timeout", without=["attempts.jsonl", "dump.jsonl"],
                                            sql="delete from work_results where job_id in "
                                                "(select job_id from work_results limit 3)"))
        counts = model.measured_counts(mutation)
        self.assertEqual((mutation["source"], counts["completeness"]), ("per-mutant", "partial"))
        self.assertEqual((counts["measured"], counts["not_measured"], counts["plan_size"]), (60, 3, 63))
        # no journal of the runs: nothing shows theirs did not start
        self.assertEqual(counts["pending_reasons"], {"result lost": 3})

    def test_a_pending_work_item_of_a_journal_with_no_run_of_it_is_not_reached(self):
        report = self.report("signal-and-timeout", without=["dump.jsonl"])
        with sqlite3.connect(report / "cosmic-ray-session.sqlite") as connection:
            survivors = [job for (job,) in connection.execute(
                "select job_id from work_results where test_outcome = 'SURVIVED' limit 2")]
            connection.executemany("delete from work_results where job_id = ?", [(j,) for j in survivors])
        lines = (report / "attempts.jsonl").read_text().splitlines(keepends=True)
        (report / "attempts.jsonl").write_text("".join(l for l in lines if not any(j in l for j in survivors)))
        statuses = {m["id"]: m.get("pendingReason") for m in self.collect(report)["mutants"]}
        self.assertEqual([statuses[j] for j in survivors], ["not reached", "not reached"])

    def test_a_signal_proven_before_cosmic_ray_wrote_the_result_is_pending_signal(self):
        # the journal has the run's end by SIGKILL; the session has no result of it yet (the run died in between)
        report = self.report("signal-and-timeout", without=["dump.jsonl"],
                             sql="delete from work_results where job_id = '%s'" % SIGKILLED)
        mutant = next(m for m in self.collect(report)["mutants"] if m["id"] == SIGKILLED)
        self.assertEqual((mutant["status"], mutant["pendingReason"]), ("Pending", "signal"))

    def test_a_run_that_died_before_its_first_attempt_measured_none_of_a_known_plan(self):
        mutation = self.collect(self.report("signal-and-timeout", without=["attempts.jsonl", "dump.jsonl"],
                                            sql="delete from work_results"))
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["measured"], counts["plan_size"]), (0, 63))

    def test_the_reused_results_are_r(self):
        self.assertEqual(self.collect(self.report("carry"))["reused"], 48)

    def test_a_session_of_another_schema_gives_no_mutant(self):
        report = self.report("signal-and-timeout", without=["attempts.jsonl", "dump.jsonl"])
        with sqlite3.connect(report / "cosmic-ray-session.sqlite") as connection:
            connection.execute("alter table work_results rename to results_of_another_version")
        mutation = self.collect(report)
        self.assertEqual((mutation["mutants"], mutation["completeness"]), ([], "none"))
        self.assertTrue(mutation["incomplete_reason"])

    def test_a_session_that_cannot_be_read_gives_rows_only_for_jobs_known_otherwise(self):
        for broken in ("truncated.sqlite", "not-a-database.sqlite"):
            with self.subTest(session=broken):
                # without another source: no mutant, only why
                report = self.report("signal-and-timeout", without=["attempts.jsonl", "dump.jsonl"])
                shutil.copyfile(PARTIAL / "broken-session" / broken, report / "cosmic-ray-session.sqlite")
                mutation = self.collect(report)
                self.assertEqual((mutation["mutants"], mutation["completeness"]), ([], "none"))
                # the attempts name the work items that ran: result lost, but the one their records prove killed
                shutil.copyfile(PARTIAL / "signal-and-timeout" / "attempts.jsonl", report / "attempts.jsonl")
                mutation = self.collect(report)
                statuses = {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}
                self.assertEqual(statuses.pop(SIGKILLED), ("Pending", "signal"))
                self.assertEqual(set(statuses.values()), {("Pending", "result lost")})

    def test_a_dump_or_attempts_that_changed_while_the_server_read_them_are_partial(self):
        for name in ("dump.jsonl", "attempts.jsonl"):
            with self.subTest(changed=name):
                report = self.report("carry")
                marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                          "changed": ["results/cosmic-ray/" + name]}
                self.assertEqual(self.collect(report)["completeness"], "complete")
                mutation = self.collect(report, Export(sent=True, marker=marker))
                self.assertEqual(mutation["completeness"], "partial")
                self.assertIn(name, mutation["incomplete_reason"])

    def test_attempts_without_a_session_name_their_work_items_and_no_plan(self):
        # the session missing (not only unreadable): the attempts still name the runs that started
        mutation = self.collect(self.report("signal-and-timeout", without=["dump.jsonl", "cosmic-ray-session.sqlite"]))
        self.assertIn(SIGKILLED, {m["id"] for m in mutation["mutants"]})
        self.assertIsNone(mutation["plan_size"])  # started runs are not the plan
        self.assertEqual(mutation["completeness"], "partial")

    def test_an_unreadable_session_with_attempts_leaves_m_unknown(self):
        report = self.report("signal-and-timeout", without=["dump.jsonl"])
        shutil.copyfile(PARTIAL / "broken-session" / "truncated.sqlite", report / "cosmic-ray-session.sqlite")
        self.assertIsNone(self.collect(report)["plan_size"])

    def test_an_empty_reused_note_of_a_baseline_run_is_r_unknown(self):
        report = self.report("carry")
        (report / "reused.txt").write_text("")  # the run died before carry wrote its count
        mutation = CosmicRayAdapter().collect(report, {}, {"targets": [], "baseline": True})[2]
        self.assertIsNone(mutation["reused"])

    def test_the_session_of_a_version_progon_did_not_check_is_not_read(self):
        # the version as the helper recorded it, never read out of a reason's words
        for channel, version in (("disabled: cosmic-ray 8.10.0 is not a version progon reads on the way (8.9.0)",
                                  "8.10.0"), ("enabled", None), ("disabled: cosmic-ray 8.9.0 sounds right", "")):
            with self.subTest(channel=channel, version=version):
                mutation = self.collect(self.report("signal-and-timeout", without=["dump.jsonl", "attempts.jsonl"],
                                                    channel=channel, version=version))
                self.assertEqual((mutation["mutants"], mutation["completeness"]), ([], "none"))
                self.assertIn("did not check", mutation["incomplete_reason"])
        # 8.9.0 with a test-command progon cannot wrap: the session is read, no run followed
        mutation = self.collect(self.report("signal-and-timeout", without=["dump.jsonl", "attempts.jsonl"],
                                            channel="disabled: the test-command of x is not a string progon can wrap"))
        self.assertEqual(len(mutation["mutants"]), 63)

    def test_a_decision_cut_after_disabled_does_not_stop_the_collection(self):
        mutation = self.collect(self.report("carry", channel="disabled:"))
        self.assertEqual(len(mutation["mutants"]), 63)
        # and with nothing else left, the decision is the reason given
        mutation = self.collect(self.report("carry", without=["dump.jsonl", "attempts.jsonl",
                                                              "cosmic-ray-session.sqlite"],
                                            channel="disabled: cosmic-ray 8.10.0 is not a version progon reads"))
        self.assertEqual(mutation["completeness"], "none")
        self.assertIn("8.10.0", mutation["incomplete_reason"])

    def test_a_session_not_used_that_changed_leaves_the_dump_whole(self):
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/cosmic-ray/cosmic-ray-session.sqlite"]}
        mutation = self.collect(self.report("carry"), Export(sent=True, marker=marker))
        self.assertEqual(mutation["completeness"], "complete")

    def test_a_reused_count_that_changed_while_read_is_claimed_nowhere(self):
        marker = {"declared": [], "exported": 0, "skipped": [], "limit_hit": None, "failed": None,
                  "changed": ["results/cosmic-ray/reused.txt"]}
        mutation = CosmicRayAdapter().collect(self.report("carry"), {}, {"targets": [], "baseline": True},
                                              Export(sent=True, marker=marker))[2]
        self.assertIsNone(mutation["reused"])
        self.assertFalse([n for n in mutation.get("notes") or [] if "reused" in n])

    def test_a_session_that_changed_while_the_server_read_it_is_partial(self):
        report = self.report("signal-and-timeout", without=["attempts.jsonl", "dump.jsonl"])
        marker = {"declared": [], "exported": 0, "skipped": [], "changed": ["results/cosmic-ray/cosmic-ray-session.sqlite"],
                  "limit_hit": None, "failed": None}
        mutation = self.collect(report, Export(sent=True, marker=marker))
        self.assertEqual(mutation["completeness"], "partial")
        self.assertEqual(self.collect(report)["completeness"], "complete")


class AttemptsTest(PartialCase):
    """Each test run bound to its work item (US-2 (a), (d); only bound evidence)."""

    def statuses(self, mutation):
        return {m["id"]: (m["status"], m.get("pendingReason")) for m in mutation["mutants"]}

    def test_an_external_sigkill_is_pending_signal_and_the_tool_s_own_timeout_stays(self):
        mutation = self.collect(self.report("signal-and-timeout"))
        statuses = self.statuses(mutation)
        self.assertEqual(statuses[SIGKILLED], ("Pending", "signal"))
        self.assertEqual(statuses[TIMED_OUT], ("Timeout", None))
        self.assertEqual(self.by_status(mutation), {"Killed": 46, "Survived": 15, "Timeout": 1, "Pending": 1})
        self.assertFalse(mutation["unbound_signal"])
        self.assertEqual(mutation["bound_kernel_oom"], 0)  # a kill for memory is not proven of any attempt

    def test_a_wrapper_killed_with_its_test_process_keeps_the_status_unbound(self):
        mutation = self.collect(self.report("unbound"))
        self.assertEqual(self.statuses(mutation)[UNBOUND], ("Killed", None))
        self.assertTrue(mutation["unbound_signal"])

    def test_carried_results_and_the_baseline_are_no_attempts(self):
        without = self.collect(self.report("carry", without=["attempts.jsonl"]))
        with_attempts = self.collect(self.report("carry"))
        self.assertEqual(self.statuses(with_attempts), self.statuses(without))

    def test_records_that_disagree_or_are_cut_lose_the_result(self):
        report = self.report("signal-and-timeout")
        survivor = next(m["id"] for m in self.collect(report)["mutants"] if m["status"] == "Survived")
        killed = next(m["id"] for m in self.collect(report)["mutants"]
                      if m["status"] == "Killed" and m["id"] != SIGKILLED)
        with open(report / "attempts.jsonl", "a") as handle:
            handle.write(json.dumps({"event": "end", "job": survivor, "returncode": -9}) + "\n")  # a second end
            handle.write('{"event": "end", "job": "%s", "returnc' % killed + "\n")  # cut, its job named
            handle.write('{"event": "end", "jo' + "\n")  # cut before its job: unreadable
        mutation = self.collect(report)
        statuses = self.statuses(mutation)
        self.assertEqual(statuses[survivor], ("Pending", "result lost"))
        self.assertEqual(statuses[killed], ("Pending", "result lost"))
        self.assertEqual(mutation["unreadable"], 1)

    def test_a_record_without_its_job_rules_out_nothing(self):
        # the carry run: every status measured; one record cut before its job id
        report = self.report("carry")
        with open(report / "attempts.jsonl", "a") as handle:
            handle.write('{"event": "end", "jo\n')
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["unbound_signal"]), ("partial", True))
        # a Pending work item with no run in such a journal: its run may be the record not read
        report = self.report("signal-and-timeout", without=["dump.jsonl"],
                             sql="delete from work_results where job_id = '%s'" % TIMED_OUT)
        lines = (report / "attempts.jsonl").read_text().splitlines(keepends=True)
        (report / "attempts.jsonl").write_text("".join(l for l in lines if TIMED_OUT not in l) + '{"event": "st\n')
        mutant = next(m for m in self.collect(report)["mutants"] if m["id"] == TIMED_OUT)
        self.assertEqual(mutant["pendingReason"], "result lost")

    def test_a_signal_of_another_work_item_changes_nothing_here(self):
        mutation = self.collect(self.report("signal-and-timeout"))
        others = [m for m in mutation["mutants"] if m["id"] not in (SIGKILLED,)]
        self.assertFalse([m for m in others if m["status"] == "Pending"])

    def test_test_runs_without_kills_change_no_status_of_the_dump(self):
        # nothing changes without a kill: the carry fixture's runs ended by themselves
        dump = {m["id"]: m["status"] for m in parse_dump(PARTIAL / "carry" / "dump.jsonl")[0]}
        self.assertEqual({k: v[0] for k, v in self.statuses(self.collect(self.report("carry"))).items()}, dump)


class DropUnmeasuredStateTest(PartialCase):
    def test_a_bundle_without_its_fingerprints_cannot_be_kept(self):
        bundle = self.report("carry")
        for fingerprint in (None, '{"cut off":', "[]"):
            with self.subTest(fingerprint=fingerprint):
                if fingerprint is not None:
                    (bundle / "cosmic-ray-files.json").write_text(fingerprint)
                self.assertEqual(CosmicRayAdapter().drop_unmeasured_state("cosmic-ray-state/", bundle, []), "failed")

    def test_only_the_pending_mutants_leave_the_kept_session(self):
        report = self.report("signal-and-timeout")
        mutation = self.collect(report)
        session = report / "cosmic-ray-session.sqlite"
        result = CosmicRayAdapter().drop_unmeasured_state("cosmic-ray-session.sqlite", session, mutation["mutants"])
        self.assertEqual(result, "ok")
        with sqlite3.connect(session) as connection:
            left = {job for (job,) in connection.execute("select job_id from work_results")}
        self.assertNotIn(SIGKILLED, left)
        self.assertEqual(len(left), 62)

    def test_a_session_that_cannot_be_changed_is_not_kept(self):
        report = self.report("signal-and-timeout")
        broken = report / "not.sqlite"
        shutil.copyfile(PARTIAL / "broken-session" / "not-a-database.sqlite", broken)
        mutation = self.collect(report)
        self.assertEqual(CosmicRayAdapter().drop_unmeasured_state("cosmic-ray-session.sqlite", broken,
                                                                  mutation["mutants"]), "failed")


class ChannelTest(unittest.TestCase):
    """only bound evidence0, SC-010: the wrapper only for a version progon knows and a test-command it can wrap."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        (self.directory / "lib" / "cosmic_ray").mkdir(parents=True)
        (self.directory / "lib" / "cosmic_ray" / "__init__.py").write_text("")
        (self.directory / "lib" / "cosmic_ray" / "config.py").write_text(FAKE_CONFIG)

    def config(self, version, command):
        if version:
            info = self.directory / "lib" / ("cosmic_ray-%s.dist-info" % version)
            info.mkdir()
            (info / "METADATA").write_text("Metadata-Version: 2.1\nName: cosmic-ray\nVersion: %s\n" % version)
        source = self.directory / "project.toml"
        source.write_text('[cosmic-ray]\nmodule-path = "calc"\ntimeout = 10.0\ntest-command = %s\n'
                          % json.dumps(command))
        # alone, as the runner puts it in $W: next to the adapters, `cosmic_ray` would be adapters/cosmic_ray.py
        helper = self.directory / "cosmic_ray_run.py"
        shutil.copyfile(cosmic_ray_run.__file__, helper)
        out, channel, attempts = (self.directory / n for n in ("run.toml", "channel.txt", "attempts.jsonl"))
        subprocess.run(["python3", str(helper), "config", str(source), str(out), "--channel", str(channel),
                        "--attempts", str(attempts)], env=dict(os.environ, PYTHONPATH=str(self.directory / "lib")),
                       check=True, capture_output=True, timeout=60)
        return json.loads(out.read_text())["test-command"], channel.read_text().strip()

    def test_a_known_version_and_a_string_command_run_through_the_wrapper(self):
        command, decision = self.config("8.9.0", "python3 -m pytest -x tests")
        self.assertEqual(decision, "enabled")
        self.assertEqual((self.directory / "cosmic-ray-version.txt").read_text().strip(), "8.9.0")
        self.assertIn(" attempt ", command)
        self.assertTrue(command.endswith("python3 -m pytest -x tests"))

    def test_another_version_or_command_runs_as_before_and_says_so(self):
        for version, original in (("8.8.0", "python3 -m pytest"), (None, "python3 -m pytest"),
                                  ("8.9.0", ["python3", "-m", "pytest"])):
            with self.subTest(version=version, command=original):
                self.setUp()
                command, decision = self.config(version, original)
                self.assertEqual(command, original)
                self.assertTrue(decision.startswith("disabled: "))

    def test_collect_says_in_one_line_that_runs_are_not_followed_and_keeps_the_whole_result(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(PARTIAL / "carry", directory / "cosmic-ray")
        (directory / "cosmic-ray" / "attempts.jsonl").unlink()
        (directory / "cosmic-ray" / "progon-channel.txt").write_text("disabled: cosmic-ray 8.8.0 is not known\n")
        mutation = CosmicRayAdapter().collect(directory / "cosmic-ray", {}, {"targets": []})[2]
        self.assertEqual((mutation["completeness"], len(mutation["mutants"])), ("complete", 63))
        self.assertEqual(len([n for n in mutation.get("notes") or [] if "8.8.0" in n]), 1)


FAKE_CONFIG = """import json, tomllib


def load_config(path):
    with open(path, "rb") as handle:
        return tomllib.load(handle)["cosmic-ray"]


def serialize_config(config):
    return json.dumps(config)
"""

# `cosmic-ray`: records its subcommand; `dump` of the baseline session prints $STUB_BASELINE (or fails when unset);
# `dump` of any other session copies $STUB_STATUS (the runner's status file) as it is then to $STUB_LOG.at-dump;
# `exec` with STUB_EXEC=kill dies of SIGKILL.
STUB = """#!/bin/sh
while [ "${1#-}" != "$1" ]; do shift; done
echo "$1" >> "$STUB_LOG"
case "$1" in
  dump) case "$2" in
          *baseline*) [ -n "${STUB_BASELINE:-}" ] || exit 1; printf '%s\\n' "$STUB_BASELINE" ;;
          *) if [ -n "${STUB_STATUS:-}" ]; then cat "$STUB_STATUS" > "$STUB_LOG.at-dump"; fi ;;
        esac ;;
  exec) if [ "${STUB_EXEC:-}" = kill ]; then kill -KILL $$; fi ;;
esac
exit 0
"""


@unittest.skipUnless(shutil.which("sh"), "sh is not installed in this environment")
class RunnerTest(unittest.TestCase):
    """The generated fragment in sh, with stubs for `cosmic-ray` and Cosmic Ray's config module."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        for name in ("W", "P", "report", "state", "bin", "lib/cosmic_ray", "repo/.progon-run"):
            (self.directory / name).mkdir(parents=True)
        (self.directory / "lib/cosmic_ray/__init__.py").write_text("")
        (self.directory / "lib/cosmic_ray/config.py").write_text(FAKE_CONFIG)
        (self.directory / "bin/cosmic-ray").write_text(STUB)
        os.chmod(self.directory / "bin/cosmic-ray", 0o755)
        shutil.copyfile(SAMPLE / "cosmic-ray.toml", self.directory / "repo/cosmic-ray.toml")
        (self.directory / "repo/.progon-run/cosmic-ray-settings.json").write_text("{}")
        self.kept = self.directory / "state" / "cosmic-ray-session.sqlite"
        self.kept.write_text("the kept session")

    def run_fragment(self, baseline, state=True, extra_env=None, options=""):
        path = self.directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % options))
        profile = load_profile(path, "mutation")
        ctx = TestContext(str(self.directory / "repo"), str(self.directory / "report"), str(self.directory / "exit"),
                          str(self.directory / "W"), str(self.directory), 1, repo_dir=str(self.directory / "repo"),
                          state_dir=str(self.directory / "state") if state else None)
        # the runner's own functions the fragment uses: progon_tool
        script = "\n".join(["set -u", "W=%s" % (self.directory / "W"), "P=%s" % (self.directory / "P")]
                           + PROGON_TOOL + ["cd %s" % (self.directory / "repo"),
                                            CosmicRayAdapter().test_fragment(profile, {"targets": []}, ctx)])
        env = dict(os.environ, PATH="%s:%s" % (self.directory / "bin", os.environ.get("PATH", "")),
                   PYTHONPATH=str(self.directory / "lib"), STUB_LOG=str(self.directory / "log"),
                   STUB_STATUS=str(self.directory / "exit.status"))
        env.update(extra_env or {})
        if baseline is not None:
            env["STUB_BASELINE"] = json.dumps(baseline)
        subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=True, timeout=60)
        log = (self.directory / "log").read_text().split() if (self.directory / "log").is_file() else []
        return log, (self.directory / "exit").read_text().strip()

    def test_an_interpreter_path_with_a_space_runs_exec_through_the_helper(self):
        # Cosmic Ray 8.9.0 as far as the helper's `cosmic-ray` needs it: its cli records the subcommand it was given
        lib = self.directory / "lib"
        (lib / "cosmic_ray-8.9.0.dist-info").mkdir()
        (lib / "cosmic_ray-8.9.0.dist-info" / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: cosmic-ray\nVersion: 8.9.0\n")
        (lib / "cosmic_ray" / "distribution").mkdir()
        (lib / "cosmic_ray" / "distribution" / "__init__.py").write_text("")
        (lib / "cosmic_ray" / "distribution" / "local.py").write_text("class LocalDistributor:\n    pass\n")
        (lib / "cosmic_ray" / "mutating.py").write_text("def mutate_and_test(**kwargs):\n    return None\n")
        (lib / "cosmic_ray" / "cli.py").write_text(textwrap.dedent("""\
            import os, sys


            def main():
                with open(os.environ["STUB_LOG"], "a") as handle:
                    handle.write("helper-" + sys.argv[1] + "\\n")
                return 0
            """))
        interpreter = self.directory / "py thon" / "python3"
        interpreter.parent.mkdir()
        interpreter.symlink_to(shutil.which("python3"))
        baseline = json.loads((FIXTURES / "cosmic-ray" / "baseline.jsonl").read_text())
        log, code = self.run_fragment(baseline, state=False, options='options = { python = "%s" }' % interpreter)
        self.assertEqual((log, code), (["baseline", "dump", "init", "helper-exec", "dump"], "0"))
        self.assertEqual((self.directory / "report" / "progon-channel.txt").read_text().strip(), "enabled")

    def test_an_incompetent_baseline_stops_the_run_and_keeps_the_state(self):
        baseline = [{"job_id": "baseline", "mutations": []},
                    {"worker_outcome": "normal", "test_outcome": "incompetent", "output": "no pytest", "diff": None}]
        log, code = self.run_fragment(baseline)
        self.assertEqual((log, code), (["baseline", "dump"], "1"))
        self.assertEqual(self.kept.read_text(), "the kept session")
        self.assertIn("the baseline did not pass", (self.directory / "report" / "stream.log").read_text())

    def test_a_baseline_that_cannot_be_dumped_stops_the_run(self):
        log, code = self.run_fragment(None)
        self.assertEqual((log, code), (["baseline", "dump"], "1"))
        self.assertEqual(self.kept.read_text(), "the kept session")

    def test_a_passed_baseline_lets_the_mutants_run(self):
        baseline = json.loads((FIXTURES / "cosmic-ray" / "baseline.jsonl").read_text())
        log, code = self.run_fragment(baseline, state=False)
        self.assertEqual((log, code), (["baseline", "dump", "init", "exec", "dump"], "0"))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "the status is read from /proc")
    def test_the_status_of_baseline_and_exec_is_recorded_apart_before_the_dump(self):
        # exec dies of SIGKILL: the session's status says so, the baseline's says exit 0, both before the session's
        # dump; the function's own exit (137) and the dumps add no line.
        baseline = json.loads((FIXTURES / "cosmic-ray" / "baseline.jsonl").read_text())
        log, code = self.run_fragment(baseline, state=False, extra_env={"STUB_EXEC": "kill"})
        self.assertEqual((log, code), (["baseline", "dump", "init", "exec", "dump"], "137"))
        status = [line.split("\t")[:3] for line in (self.directory / "exit.status").read_text().splitlines()]
        self.assertEqual(status, [["baseline", "exit", "0"], ["main", "signal", "9"]])
        at_dump = [line.split("\t")[:3] for line in (self.directory / "log.at-dump").read_text().splitlines()]
        self.assertEqual(at_dump, status)


class ProgressTest(unittest.TestCase):
    def test_done_total_and_survivors_from_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            seen = set()
            session = str(FIXTURES / "cosmic-ray" / "cosmic-ray-session.sqlite")
            self.assertTrue(cosmic_ray_run.progress_once(session, directory, "", seen))
            self.assertTrue(cosmic_ray_run.progress_once(session, directory, "", seen))
            mutants = (Path(directory) / "mutants.tsv").read_text()
            rows = [line.split("\t") for line in (Path(directory) / "survivors.tsv").read_text().splitlines()]
        dumped, _ = parse_dump(FIXTURES / "cosmic-ray" / "dump.jsonl")
        survived = sum(1 for m in dumped if m["status"] == "Survived")
        self.assertEqual(mutants, "%d\t%d\t%d\n" % (len(dumped), len(dumped), survived))
        self.assertEqual(len(rows), survived)  # each once, though read twice
        self.assertIn(["calc/core.py", "4", "core/ReplaceComparisonOperator_Gt_GtE", "if v >= hi:"], rows)
        self.assertEqual({int(r[1]) for r in rows}, SURVIVING_LINES)

    def test_a_session_that_cannot_be_read_is_no_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertFalse(cosmic_ray_run.progress_once(directory + "/missing.sqlite", directory, "", set()))


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        self.repo = self.directory / "repo"
        shutil.copytree(SAMPLE, self.repo, ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "calc" / "shape.py").write_text("def area(w, h):\n    return w * h\n")
        (self.repo / "calc" / "generated.py").write_text("X = 1\n")
        os.symlink("shape.py", self.repo / "calc" / "alias.py")  # a tracked link to a module: no module of its own
        config = (self.repo / "cosmic-ray.toml").read_text()
        (self.repo / "cosmic-ray.toml").write_text(config.replace("excluded-modules = []",
                                                                  'excluded-modules = ["calc/gen*.py"]'))
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "sample")

    def profile(self, kind=""):
        path = self.directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % kind))
        return load_profile(path, "mutation")

    def files(self):
        from progon.snapshot import snapshot_files
        return snapshot_files(self.profile().sources)

    def test_targets_are_module_paths(self):
        profile = self.profile()
        selection, _ = CosmicRayAdapter().check_targets({"targets": ["calc/core.py", "./calc"]}, profile,
                                                        self.files(), {})
        self.assertEqual(selection["targets"], ["calc/core.py", "calc"])
        for target in ("calc/nope.py", "calc/core.py:3-9", "calc/*.py", "nope/", "calc/alias.py"):
            with self.subTest(target=target), self.assertRaises(UsageError):
                CosmicRayAdapter().check_targets({"targets": [target]}, profile, self.files(), {})

    def test_split_units_are_the_modules_of_the_config_less_exclusions_and_empty_files(self):
        units = CosmicRayAdapter().enumerate_units({"targets": []}, self.profile(), self.files())
        self.assertEqual([name for name, _ in units], ["calc/core.py", "calc/shape.py"])
        self.assertEqual(dict(units)["calc/shape.py"], 2)

    def test_named_paths_split_into_their_modules_each_once(self):
        profile = self.profile()
        units = CosmicRayAdapter().split_units({"targets": ["calc", "calc/core.py"]}, profile, True, None, self.files())
        self.assertEqual([name for name, _ in units], ["calc/core.py", "calc/shape.py"])
        units = CosmicRayAdapter().split_units({"targets": ["calc/shape.py"]}, profile, True, None, self.files())
        self.assertEqual(units, [("calc/shape.py", 2)])

    def test_since_targets_the_changed_modules_only(self):
        since = {"ref": "main", "base": "abc", "changes": {"calc/core.py": [[14, 14]], "tests/test_core.py": [[1, 2]],
                                                           "calc/generated.py": [[1, 1]]}}
        selection = CosmicRayAdapter().apply_since({"targets": [], "since": None}, since, self.profile())
        self.assertEqual(selection["targets"], ["calc/core.py"])
        self.assertEqual(selection["since"]["lines"], {"calc/core.py": [[14, 14]]})
        self.assertTrue(selection["since"]["needs_patch"])
        units = CosmicRayAdapter().split_units(selection, self.profile(), False, since, self.files())
        self.assertEqual(units, [("calc/core.py", 1)])

    def test_since_refuses_a_module_path_cr_filter_git_cannot_read(self):
        since = {"ref": "main", "base": "abc", "changes": {"calc/my module.py": [[1, 1]]}}
        (self.repo / "calc" / "my module.py").write_text("def f():\n    return 1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "space")
        with self.assertRaises(UsageError):
            CosmicRayAdapter().apply_since({"targets": [], "since": None}, since, self.profile())

    def test_since_without_a_changed_module_is_refused(self):
        since = {"ref": "main", "base": "abc", "changes": {"tests/test_core.py": [[1, 2]]}}
        with self.assertRaises(NothingToMutate):
            CosmicRayAdapter().apply_since({"targets": [], "since": None}, since, self.profile())

    def test_a_missing_config_is_refused(self):
        profile = self.profile('[kind.mutation.options]\nconfig = "other.toml"')
        with self.assertRaises(UsageError):
            CosmicRayAdapter().enumerate_units({"targets": []}, profile, self.files())

    def test_workers_are_refused(self):
        with self.assertRaises(ProgonError):
            self.profile("[kind.mutation.options]\nworkers = 2")


class ExclusionGlobTest(unittest.TestCase):
    def test_excluded_modules_match_as_python_glob_does(self):
        cases = [
            ("calc/{left,right}.py", "calc/left.py", False),  # braces are literal in glob.glob
            ("calc/{left,right}.py", "calc/{left,right}.py", True),
            ("calc/[lr]*.py", "calc/left.py", True),
            ("calc/*.py", "calc/sub/x.py", False),
            ("calc/**/*.py", "calc/x.py", True),
            ("calc/**/*.py", "calc/sub/deep/x.py", True),
            ("calc/**", "calc/sub/x.py", True),
            ("**/*.py", "calc/.hidden/x.py", False),  # wildcards skip names starting with "."
            ("calc/*.py", "calc/.x.py", False),
            ("calc/.*.py", "calc/.x.py", True),
            ("./calc/x.py", "calc/x.py", True),
            ("calc", "calc/x.py", False),  # a directory is not its files: glob lists the directory itself
            ("calc/x.py/", "calc/x.py", False),  # a trailing slash lists directories only
        ]
        for pattern, path, expected in cases:
            with self.subTest(pattern=pattern, path=path):
                self.assertEqual(python_glob_match(pattern, path), expected)


class FragmentTest(unittest.TestCase):
    def fragment(self, selection, state_dir=None):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % ""))
        profile = load_profile(path, "mutation")
        ctx = TestContext("/work/repo", "/work/results/cosmic-ray", "/work/results/progon/test-exit", "/work/.progon",
                          "/work/results", 2, repo_dir="/work/repo", state_dir=state_dir)
        text = CosmicRayAdapter().test_fragment(profile, selection, ctx)
        return text[text.index("progon_cosmic_ray() {"):]  # the steps, without the helper's source

    def test_since_runs_cr_filter_git_against_the_base_of_the_change(self):
        text = self.fragment({"targets": ["calc/core.py"], "since": {"ref": "main"}})
        self.assertIn("--module-path calc/core.py --git-branch progon-since-base", text)
        self.assertIn('cr-filter-git --config "$W/cosmic-ray.toml"', text)
        self.assertIn("git config core.quotePath false", text)
        self.assertNotIn(" carry ", text)

    def test_kept_state_is_carried_into_a_new_session(self):
        text = self.fragment({"targets": []}, state_dir="/work/results/progon/state")
        self.assertIn('cosmic-ray init "$W/cosmic-ray.toml" '
                      '"/work/results/progon/state/cosmic-ray-state/cosmic-ray-session.sqlite"', text)
        self.assertIn(' carry "$W/kept-state/cosmic-ray-session.sqlite" ', text)
        self.assertIn(" fingerprint /work/repo ", text)
        self.assertNotIn("cr-filter-git", text)

    def test_every_target_is_a_module_path_of_the_run(self):
        self.assertIn("--module-path calc/a.py --module-path calc/b.py",
                      self.fragment({"targets": ["calc/a.py", "calc/b.py"]}))

    def test_the_progress_monitor_names_files_under_the_workdir(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "sample.toml"
        path.write_text(textwrap.dedent(PROFILE % 'workdir = "py"'))
        profile = load_profile(path, "mutation")
        ctx = TestContext("/work/repo/py", "/work/results/cosmic-ray", "/work/results/progon/test-exit",
                          "/work/.progon", "/work/results", 2, repo_dir="/work/repo")
        text = CosmicRayAdapter().test_fragment(profile, {"targets": []}, ctx)
        self.assertIn(' progress "/work/results/cosmic-ray/cosmic-ray-session.sqlite" "$P" py/ &', text)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', text)


class ApplyAttemptsTest(unittest.TestCase):
    """What the test runs of one work item prove of its mutant, through collect: a dump of the one work item and the
    journal of its test runs as the helper's `attempt` writes it."""

    PENDING, KILLED, TIMEOUT = (None, "normal", ""), ("normal", "killed", ""), ("normal", "killed", "timeout")

    def collect(self, result, journal=(), channel="enabled"):
        """((status, pending reason, whether it says why), unbound signal) of work item `job`; `journal`: its
        records, None for no journal file."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        report = directory / "cosmic-ray"
        report.mkdir()
        (report / "progon-channel.txt").write_text(channel + "\n")
        (report / "cosmic-ray-version.txt").write_text("8.9.0\n")
        worker, test, output = result
        (report / "dump.jsonl").write_text(dump_line("job", worker, test, output) + "\n")
        if journal is not None:
            (report / "attempts.jsonl").write_text("".join(line + "\n" for line in journal))
        mutation = CosmicRayAdapter().collect(report, {}, {"targets": []})[2]
        mutant = next(m for m in mutation["mutants"] if m["id"] == "job")
        return ((mutant["status"], mutant.get("pendingReason"), bool(mutant.get("statusReason"))),
                mutation["unbound_signal"])

    @staticmethod
    def start():
        return json.dumps({"event": "start", "job": "job"})

    @staticmethod
    def end(code):
        return json.dumps({"event": "end", "job": "job", "returncode": code})

    CUT = '{"event": "end", "job": "job", "returnc'

    def test_a_pending_mutant_whose_record_is_cut_or_contradictory_lost_its_result(self):
        for journal in ([self.start(), self.CUT], [self.start(), self.end(0), self.end(1)]):
            with self.subTest(journal=journal):
                self.assertEqual(self.collect(self.PENDING, journal), (("Pending", "result lost", True), False))

    def test_a_pending_mutant_whose_run_a_signal_ended_is_pending_signal(self):
        self.assertEqual(self.collect(self.PENDING, [self.start(), self.end(-9)]),
                         (("Pending", "signal", True), False))

    def test_a_pending_mutant_without_a_run_is_not_reached_only_in_a_journal_of_every_run(self):
        self.assertEqual(self.collect(self.PENDING, [])[0], ("Pending", "not reached", False))
        for journal, channel in (([], "disabled: off"), (None, "enabled"), ([self.start(), self.end(0)], "enabled")):
            with self.subTest(journal=journal, channel=channel):
                self.assertEqual(self.collect(self.PENDING, journal, channel)[0], ("Pending", "result lost", False))

    def test_a_measured_mutant_keeps_its_status_unless_its_record_is_cut_contradictory_or_a_signal(self):
        cases = (([self.start(), self.CUT], ("Pending", "result lost", True)),
                 ([self.end(0), self.end(1)], ("Pending", "result lost", True)),
                 ([self.start(), self.end(-9)], ("Pending", "signal", True)),
                 ([self.end(1), self.end(1)], ("Killed", None, False)),
                 ([], ("Killed", None, False)))
        for journal, expected in cases:
            with self.subTest(expected=expected, journal=journal):
                self.assertEqual(self.collect(self.KILLED, journal), (expected, False))

    def test_a_run_that_started_and_never_ended_is_an_unbound_kill_unless_the_tool_timed_it_out(self):
        self.assertEqual(self.collect(self.KILLED, [self.start()]), (("Killed", None, False), True))
        self.assertEqual(self.collect(self.TIMEOUT, [self.start()]), (("Timeout", None, False), False))


class ReadAttemptsTest(unittest.TestCase):
    """The journal of the test runs the helper's `attempt` wrote, line by line."""

    def read(self, data):
        from progon.adapters.cosmic_ray import read_attempts
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "attempts.jsonl").write_bytes(data)
        return read_attempts(directory / "attempts.jsonl")

    def test_records_after_a_blank_line_and_beside_bytes_that_are_no_utf8_are_read(self):
        attempts = self.read(b'\n{"event": "start", "job": "a\xff"}\n{"event": "end", "job": "b", "returncode": 1}\n')
        self.assertEqual((attempts.jobs, attempts.ends), (["a�", "b"], {"b": [1]}))

    def test_each_line_that_cannot_be_read_is_counted(self):
        self.assertEqual(self.read(b"garbage\nmore garbage\n").unreadable, 2)

    def test_the_baseline_s_runs_and_records_without_a_job_are_no_attempts(self):
        attempts = self.read(b'{"event": "start", "job": "baseline"}\n'
                             b'{"event": "end", "job": "baseline", "returncode": 0}\n'
                             b'{"event": "start"}\n{"event": "end", "job": "", "returncode": 0}\n')
        self.assertEqual((attempts.jobs, attempts.unreadable), ([], 0))

    def test_an_end_without_a_return_code_is_a_record_cut_off(self):
        self.assertEqual(self.read(b'{"event": "end", "job": "a", "returncode": "x"}\n').cut, {"a"})


def dump_line(job, worker="normal", test="survived", output="", mutation=None, args=None):
    """One line of a Cosmic Ray dump: a work item of one mutation and its result (None: no result)."""
    mutation = mutation if mutation is not None else {
        "module_path": "calc/core.py", "operator_name": "core/Op", "start_pos": [2, 9], "operator_args": args or {}}
    result = None if worker is None else {"worker_outcome": worker, "test_outcome": test, "output": output}
    return json.dumps([{"job_id": job, "mutations": [mutation]}, result])


class DumpLinesTest(unittest.TestCase):
    """parse_dump, line by line: the outcomes, the operator, a mutation without its place."""

    def parse(self, *lines):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "dump.jsonl").write_text("\n".join(lines) + "\n")
        return parse_dump(directory / "dump.jsonl")

    def test_lines_after_a_blank_one_are_read_and_each_item_cr_filter_git_left_out_is_counted(self):
        mutants, filtered = self.parse(dump_line("a"), "",
                                       dump_line("b", "skipped", None, "Filtered git: not changed"),
                                       dump_line("c", "skipped", None, "Filtered git: not changed"),
                                       dump_line("d", "normal", "killed"))
        self.assertEqual(([m["id"] for m in mutants], filtered), (["a", "d"], 2))

    def test_a_line_that_is_no_dump_line_is_a_value_error(self):
        with self.assertRaises(ValueError):
            self.parse(dump_line("a"), "not json")

    def test_the_outcomes_of_a_work_item(self):
        cases = {("exception", "killed", "Traceback"): "RuntimeError", ("normal", "incompetent", "x"): "RuntimeError",
                 ("normal", "killed", "timeout"): "Timeout", ("normal", "killed", "F"): "Killed",
                 ("no-test", None, ""): "Ignored"}
        for (worker, test, output), status in cases.items():
            with self.subTest(worker=worker, test=test, output=output):
                (mutant,), _ = self.parse(dump_line("a", worker, test, output))
                self.assertEqual(mutant["status"], status)

    def test_operator_args_are_part_of_the_operator_with_their_keys_sorted(self):
        (with_args,), _ = self.parse(dump_line("a", args={"b": 1, "a": 2}))
        (without,), _ = self.parse(dump_line("a"))
        self.assertEqual((with_args["mutatorName"], without["mutatorName"]), ('core/Op {"a": 2, "b": 1}', "core/Op"))

    def test_a_mutation_without_its_module_or_its_place(self):
        for mutation, start in (({"operator_name": "core/Op"}, {"line": 0, "column": 1}),
                                ({"operator_name": "core/Op", "start_pos": [None, None]}, {"line": 0})):
            with self.subTest(mutation=mutation):
                (mutant,), _ = self.parse(dump_line("a", mutation=mutation))
                self.assertEqual((mutant["file"], mutant["location"]["start"]), ("?", start))


class SessionReadTest(unittest.TestCase):
    """read_session over a copy of a real session (the carry fixture's), changed by SQL."""

    def session(self, *sql):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "cosmic-ray-session.sqlite"
        shutil.copyfile(PARTIAL / "carry" / "cosmic-ray-session.sqlite", path)
        with sqlite3.connect(path) as connection:
            for statement in sql:
                connection.execute(statement)
        connection.close()
        return path

    @staticmethod
    def read(path):
        from progon.adapters.cosmic_ray import read_session
        return read_session(path)

    @staticmethod
    def first_job(path):
        connection = sqlite3.connect(path)
        try:
            return connection.execute("SELECT job_id FROM work_items ORDER BY rowid LIMIT 2").fetchall()
        finally:
            connection.close()

    def test_a_table_without_a_column_progon_reads_is_not_of_its_schema(self):
        from progon.adapters.cosmic_ray import SessionError
        with self.assertRaises(SessionError):
            self.read(self.session("ALTER TABLE work_results DROP COLUMN diff"))

    def test_operator_args_kept_as_json_text_of_json_text_are_the_dump_s(self):
        path = self.session()
        (job,), _ = self.first_job(path)
        path = self.session("UPDATE mutation_specs SET operator_args = '%s' WHERE job_id = '%s'"
                            % (json.dumps(json.dumps({"b": 1})).replace("'", "''"), job))
        mutant = next(m for m in self.read(path)[0] if m["id"] == job)
        self.assertTrue(mutant["mutatorName"].endswith(' {"b": 1}'), mutant["mutatorName"])

    def test_a_work_item_without_its_mutation_is_no_mutant(self):
        (job,), _ = self.first_job(self.session())
        mutants, _ = self.read(self.session("DELETE FROM mutation_specs WHERE job_id = '%s'" % job))
        self.assertEqual((len(mutants), job in {m["id"] for m in mutants}), (62, False))

    def test_items_cr_filter_git_left_out_are_counted_and_a_timed_out_run_read(self):
        (first,), (second,) = self.first_job(self.session())
        path = self.session("UPDATE work_results SET worker_outcome = 'SKIPPED', output = 'Filtered git: x' "
                            "WHERE job_id IN ('%s', '%s')" % (first, second))
        mutants, filtered = self.read(path)
        self.assertEqual((len(mutants), filtered), (61, 2))
        path = self.session("UPDATE work_results SET worker_outcome = 'NORMAL', test_outcome = 'KILLED', "
                            "output = 'timeout' WHERE job_id = '%s'" % first)
        self.assertEqual(next(m["status"] for m in self.read(path)[0] if m["id"] == first), "Timeout")

    def test_a_transaction_the_tool_did_not_finish_is_rolled_back_from_its_journal(self):
        clean = self.session()
        live = self.session()
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        copy = directory / live.name
        connection = sqlite3.connect(live, isolation_level=None)
        try:
            # a small page cache: the changes reach the database file before the commit, the old pages the journal
            connection.execute("PRAGMA cache_size = 1")
            connection.execute("BEGIN")
            connection.execute("UPDATE work_results SET test_outcome = 'SURVIVED', output = ?", ("x" * 5000,))
            shutil.copyfile(live, copy)
            shutil.copyfile(live.with_name(live.name + "-journal"), copy.with_name(copy.name + "-journal"))
            connection.execute("ROLLBACK")
        finally:
            connection.close()
        self.assertNotEqual(copy.read_bytes(), clean.read_bytes())  # the unfinished change is in the file
        statuses = {m["id"]: m["status"] for m in self.read(copy)[0]}
        self.assertEqual(statuses, {m["id"]: m["status"] for m in self.read(clean)[0]})


class CollectSourcesTest(PartialCase):
    """Which input collect reads, under the project's workdir, and when an input changed while it was read."""

    def export(self, changed=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        return Export(sent=True, root=directory, marker={
            "declared": [], "exported": 0, "skipped": [], "changed": list(changed), "limit_hit": None,
            "failed": None})

    def test_files_are_named_under_the_workdir_from_the_dump_and_from_the_session(self):
        selection = {"targets": [], "workdir_prefix": "py/"}
        for without in ((), ("dump.jsonl",)):
            with self.subTest(without=without):
                mutation = self.collect(self.report("carry", without=without), selection=selection)
                self.assertEqual({m["file"] for m in mutation["mutants"]}, {"py/calc/core.py"})

    def test_a_dump_that_cannot_be_read_gives_way_to_the_session(self):
        report = self.report("carry")
        (report / "dump.jsonl").write_text("not json\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["source"], mutation["completeness"], len(mutation["mutants"])),
                         ("per-mutant", "partial", 63))

    def test_a_whole_session_is_complete_unless_an_input_it_was_read_from_changed_while_read(self):
        report = self.report("carry", without=["dump.jsonl"])
        mutation = self.collect(report, self.export(["results/cosmic-ray/dump.jsonl"]))
        self.assertEqual((mutation["source"], mutation["completeness"]), ("per-mutant", "complete"))
        self.assertIn("incomplete_reason", mutation)  # read from the session, not from the tool's final dump
        for name in ("cosmic-ray-session.sqlite", "cosmic-ray-session.sqlite-journal"):
            with self.subTest(name=name):
                self.assertEqual(self.collect(report, self.export(["results/cosmic-ray/" + name]))["completeness"],
                                 "partial")

    def test_a_kept_session_that_changed_while_read_is_partial(self):
        report = self.report("carry", without=["dump.jsonl"])
        kept = report.parent / "progon" / "state"
        kept.mkdir(parents=True)
        shutil.move(report / "cosmic-ray-session.sqlite", kept / "cosmic-ray-session.sqlite")
        self.assertEqual(self.collect(report, self.export())["completeness"], "complete")
        changed = self.export(["results/progon/state/cosmic-ray-session.sqlite"])
        self.assertEqual(self.collect(report, changed)["completeness"], "partial")

    def test_a_session_whose_version_changed_while_read_is_not_read(self):
        report = self.report("carry", without=["dump.jsonl"])
        mutation = self.collect(report, self.export(["results/cosmic-ray/cosmic-ray-version.txt"]))
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"?"})  # known only by their test runs

    def test_a_session_with_a_pending_or_an_ignored_item(self):
        (job,), _ = SessionReadTest.first_job(PARTIAL / "carry" / "cosmic-ray-session.sqlite")
        pending = self.collect(self.report("carry", without=["dump.jsonl"],
                                           sql="DELETE FROM work_results WHERE job_id = '%s'" % job))
        self.assertEqual(pending["completeness"], "partial")
        ignored = self.collect(self.report("carry", without=["dump.jsonl"],
                                           sql="UPDATE work_results SET worker_outcome = 'SKIPPED', output = 'x' "
                                               "WHERE job_id = '%s'" % job))
        self.assertEqual((ignored["completeness"], ignored["plan_size"]), ("complete", 62))

    def test_work_items_known_only_by_their_test_runs(self):
        mutation = self.collect(self.report("carry", without=["dump.jsonl", "cosmic-ray-session.sqlite"]))
        self.assertTrue(mutation["mutants"])
        self.assertEqual({(m["file"], m["mutatorName"], m["location"]["start"]["line"]) for m in mutation["mutants"]},
                         {("?", "?", 0)})

    def test_no_identity_and_only_unreadable_records_count_them(self):
        report = self.report("carry", without=["dump.jsonl", "cosmic-ray-session.sqlite"], channel="disabled: why")
        (report / "attempts.jsonl").write_text("garbage\n")
        mutation = self.collect(report)
        self.assertEqual((mutation["completeness"], mutation["unreadable"]), ("none", 1))


if __name__ == "__main__":
    unittest.main()
