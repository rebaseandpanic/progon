"""Accepted survivors: the identity of a mutant and the predicates of the core (`progon.acceptance`).

`Runs` builds the run directories these tests and the later ones of the module stand on: a home with `runs/` and
`groups/`, each run with `plan.json` (its context), `state.json`, `report.json` and `snapshot-files.json`, and a
profile in a git repository with its registry beside it.
"""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from progon import acceptance, cli, model, registry, store
from progon.errors import UsageError

AREA_DIGEST = "sha256:" + "a1" * 32


def place(**changes):
    """The adapter's part of a mutant's fingerprint (`place.fingerprint`), with `changes` applied to it."""
    found = {"format": 1, "scope": "calc.core", "mutator": "Boundary",
             "area": {"kind": "function", "digest": AREA_DIGEST, "path": [["class", "Calc"]]},
             "position": {"line": 2, "start": 8, "end": 14}, "fragment": "v > hi", "gaps": [],
             "replacement": "v >= hi", "tree": "app/calc/core.py"}
    for key, value in changes.items():
        if key in ("area", "position"):
            found[key] = dict(found[key], **value)
        else:
            found[key] = value
    return found


def mutant(number, status="Survived", file="calc/core.py", **changes):
    return {"id": str(number), "status": status, "file": file, "location": {"start": {"line": 3}},
            "fingerprint": place(**changes)}


def context(**changes):
    found = {"format": 1, "project": "demo", "kind": "mutation", "profile": "/home/me/repo/.progon/demo.toml",
             "workdir": "app", "mode": "full", "tool": "mutmut", "group": None,
             "sources": [{"index": 0, "dest": "", "repo": "..", "exclude": []},
                         {"index": 1, "dest": "app/calc", "repo": "../../calc", "exclude": []}]}
    found.update(changes)
    return found


ORIGINS = {"app/calc/core.py": [[0, "app/calc/core.py"]]}


class Runs:
    """The shared fixture of the module's tests: a home of runs and groups, and a profile with its registry in a git
    repository.

    `run(...)` and `group(...)` write what a finished, running, lost or unidentified run leaves; `config` has the
    `runs_dir` and `groups_dir` the commands read.
    """

    def __init__(self, test):
        self.test = test
        self.root = Path(tempfile.mkdtemp()).resolve()
        test.addCleanup(shutil.rmtree, self.root)
        self.home = self.root / "home"
        self.config = SimpleNamespace(runs_dir=self.home / "runs", groups_dir=self.home / "groups", home=self.home)
        self.config.runs_dir.mkdir(parents=True)
        self.config.groups_dir.mkdir(parents=True)

    def state(self, status):
        """What state.json holds for `status`: `finished`; `running` (this process, identified); `lost` (running,
        but no process has its pid); `unknown` (running, a live pid without an identity)."""
        if status == "finished":
            return {"status": "finished", "started": time.time() - 60, "finished": time.time()}
        if status == "running":
            return {"status": "running", "started": time.time(), "pid": os.getpid(),
                    "pid_identity": store.process_identity(os.getpid())}
        if status == "lost":
            return {"status": "running", "started": time.time() - 60, "pid": self.gone_pid(),
                    "pid_identity": "proc:gone:1"}
        if status == "unknown":
            return {"status": "running", "started": time.time(), "pid": os.getpid(), "pid_identity": None}
        raise ValueError(status)

    @staticmethod
    def gone_pid():
        process = subprocess.Popen(["true"])
        process.wait()
        return process.pid

    def run(self, run_id, status="finished", mutants=(), run_context=None, origins=None, group=None,
            with_context=True):
        run_dir = self.config.runs_dir / run_id
        run_dir.mkdir()
        plan = {"run_id": run_id, "project": "demo", "kind": "mutation", "created": time.time()}
        if with_context:
            plan["context"] = run_context if run_context is not None else context()
        if group is not None:
            plan["group"] = group
        store.write_json(run_dir / "plan.json", plan)
        store.write_json(run_dir / "state.json", self.state(status))
        store.write_json(run_dir / acceptance.SNAPSHOT_FILES, ORIGINS if origins is None else origins)
        if status == "finished":
            report = model.new_report({"run_id": run_id})
            report["mutation"] = model.new_mutation("mutmut", list(mutants), model.COMPLETE, "final")
            model.write_report(run_dir / "report.json", report)
        return run_dir

    def group(self, group_id, parts, independent=False):
        """A group of `parts`, each (status, mutants, mode): its parts are runs `<group_id>-p<n>`."""
        infos = []
        for number, (status, mutants, mode) in enumerate(parts, 1):
            run_id = "%s-p%d" % (group_id, number)
            membership = {"id": group_id, "part": number, "parts": len(parts)}
            if independent:
                membership["independent"] = True
            self.run(run_id, status, mutants, context(mode=mode, group=None if independent else group_id), group=membership)
            infos.append({"part": number, "run_id": run_id, "selection_text": "part %d" % number})
        directory = self.config.groups_dir / group_id
        directory.mkdir()
        info = {"group_id": group_id, "project": "demo", "kind": "mutation", "adapter": "mutmut", "parts": infos,
                "created": time.time()}
        if independent:
            info["independent"] = True
        store.write_json(directory / "group.json", info)
        return directory

    def repository(self, entries=()):
        """A git repository with the profile `.progon/demo.toml` and, with `entries`, its registry committed."""
        if not shutil.which("git"):
            self.test.skipTest("git is not installed in this environment")
        repo = self.root / "repo"
        (repo / ".progon").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        profile = repo / ".progon" / "demo.toml"
        profile.write_text("schema = 1\n")
        if entries:
            registry.apply(profile, "demo", add=entries, cwd=repo)
        return repo, profile


def digest(changed=None, **changes):
    """The digest of a mutant whose fingerprint has `changes`, in the context `changed` (or the default)."""
    return acceptance.digest(mutant(1, **changes), changed or context(), ORIGINS)


class FullFingerprintTest(unittest.TestCase):
    """Row 16: every part of the full fingerprint is in its digest; nothing else is."""

    def test_any_one_part_changes_the_digest(self):
        base = digest()
        cases = {
            "kind": acceptance.digest(mutant(1), context(kind="mutation-slow"), ORIGINS),
            "workdir": acceptance.digest(mutant(1), context(workdir="lib"), ORIGINS),
            "tool": acceptance.digest(mutant(1), context(tool="cosmic-ray"), ORIGINS),
            "file, as the tool gave it": acceptance.digest(mutant(1, file="./calc/core.py"), context(), ORIGINS),
            "tree": acceptance.digest(mutant(1, tree="app/calc/other.py"), context(),
                                      {"app/calc/other.py": [[0, "app/calc/other.py"]]}),
            "dest": acceptance.digest(mutant(1), context(sources=[dict(context()["sources"][0], dest="app")]),
                                      ORIGINS),
            "scope": digest(scope="calc.other"),
            "mutator": digest(mutator="Negate"),
            "replacement": digest(replacement="v < hi"),
            "position": digest(position={"start": 9}),
            "position line": digest(position={"line": 3}),
            "fragment": digest(fragment="v  > hi"),
            "area text": digest(area={"digest": "sha256:" + "b2" * 32}),
            "path around the function": digest(area={"path": [["class", "Other"]]}),
            "format of the adapter's part": digest(format=2),
            "the source's repository": acceptance.digest(
                mutant(1), context(sources=[dict(context()["sources"][0], repo="../fork")]), ORIGINS),
        }
        for name, value in cases.items():
            with self.subTest(name):
                self.assertIsNotNone(value)
                self.assertNotEqual(value, base)
        self.assertEqual(len(set(cases.values())), len(cases))

    def test_nothing_changed_is_the_same_digest(self):
        self.assertEqual(digest(), digest())
        # what is not a part: the mutant's id and status, the run's project path, mode and group
        other = dict(mutant(99, status="Killed"), location={"start": {"line": 40}})
        self.assertEqual(acceptance.digest(other, context(profile="/elsewhere/demo.toml", mode="diff",
                                                          group="g1"), ORIGINS), digest())

    def test_the_same_fragment_and_area_in_another_file(self):
        origins = dict(ORIGINS, **{"app/calc/copy.py": [[0, "app/calc/copy.py"]]})
        self.assertNotEqual(acceptance.digest(mutant(1, file="calc/copy.py", tree="app/calc/copy.py"), context(),
                                              origins), acceptance.digest(mutant(1), context(), origins))

    def test_another_repository_puts_the_file_under_the_same_longer_dest(self):
        """The file's source is the one snapshot-files.json names, not the one with the longest `dest`."""
        tree = "app/calc/core.py"
        from_root = acceptance.digest(mutant(1), context(), {tree: [[0, "app/calc/core.py"]]})
        from_calc = acceptance.digest(mutant(1), context(), {tree: [[1, "core.py"]]})
        self.assertIsNotNone(from_root)
        self.assertIsNotNone(from_calc)
        self.assertNotEqual(from_root, from_calc)
        swapped = context(sources=[context()["sources"][0], dict(context()["sources"][1], repo="../../calc-fork")])
        self.assertNotEqual(acceptance.digest(mutant(1), swapped, {tree: [[1, "core.py"]]}), from_calc)

    def test_two_claimants_or_none_is_no_complete_fingerprint(self):
        tree = "app/calc/core.py"
        cases = {"two sources": {tree: [[0, "app/calc/core.py"], [1, "core.py"]]},
                 "no entry": {"app/calc/other.py": [[0, "app/calc/other.py"]]},
                 "no snapshot-files.json": None,
                 "an index past the sources": {tree: [[5, "core.py"]]},
                 "an index one past the last source": {tree: [[2, "core.py"]]}}
        for name, origins in cases.items():
            with self.subTest(name):
                self.assertIsNone(acceptance.digest(mutant(1), context(), origins))
        self.assertIsNone(acceptance.digest(dict(mutant(1), fingerprint=None), context(), ORIGINS))
        self.assertIsNone(acceptance.digest(mutant(1), None, ORIGINS))

    def test_a_stored_fingerprint_missing_a_part_is_not_complete(self):
        """A report.json read back: an adapter part without one of its parts, or of another type, gives no digest."""
        def without(key):
            found = place()
            del found[key]
            return dict(mutant(1), fingerprint=found)

        cases = {
            "no replacement": without("replacement"),
            "an unknown replacement (null)": mutant(1, replacement=None),
            "no fragment": without("fragment"),
            "no area": without("area"),
            "an area without its digest": mutant(1, area={"digest": None}),
            "a function's area without its path": dict(mutant(1), fingerprint=dict(
                place(), area={"kind": "function", "digest": AREA_DIGEST})),
            "no position": without("position"),
            "a position without its columns": dict(mutant(1), fingerprint=dict(place(), position={"line": 2})),
            "no tree": without("tree"),
            "no mutator": without("mutator"),
            "a format that is no number": mutant(1, format="1"),
            "gaps that are no list": mutant(1, gaps=None),
            "an empty fingerprint": dict(mutant(1), fingerprint={}),
            "a scope that is no text": mutant(1, scope=7),
            "an area digest that is no sha256": mutant(1, area={"digest": "a1" * 32}),
            "an area path that is no list": mutant(1, area={"path": "Calc"}),
            "a negative line": mutant(1, position={"line": -1}),
            "a line that is text": mutant(1, position={"line": "2"}),
            "a position with its start only": dict(mutant(1), fingerprint=dict(place(), position={"line": 2,
                                                                                                  "start": 8})),
            "a position with its end only": dict(mutant(1), fingerprint=dict(place(), position={"line": 2,
                                                                                                "end": 14})),
            "columns left out without whole lines": dict(mutant(1), fingerprint=dict(
                place(), position={"line": 2, "whole_lines": False})),
            "gaps that are no numbers": mutant(1, gaps=["1"]),
            "an empty file": mutant(1, file=""),
            "no file": {key: value for key, value in mutant(1).items() if key != "file"},
        }
        for name, item in cases.items():
            with self.subTest(name):
                self.assertIsNone(acceptance.digest(item, context(), ORIGINS))
        self.assertIsNotNone(acceptance.digest(mutant(1, replacement=""), context(), ORIGINS))  # a known deletion
        self.assertIsNotNone(acceptance.digest(dict(mutant(1), fingerprint=dict(  # a file's area needs no path
            place(), area={"kind": "file", "digest": AREA_DIGEST})), context(), ORIGINS))
        # what a whole fingerprint may be (place.fingerprint): the area's first line is line 0; a hunk's position is
        # its whole lines, without columns; the unchanged lines between its changed ones are its gaps
        complete = {
            "the area's first line": mutant(1, position={"line": 0}),
            "whole lines": dict(mutant(1), fingerprint=dict(place(), position={"line": 2, "whole_lines": True})),
            "gaps": mutant(1, gaps=[1]),
        }
        for name, item in complete.items():
            with self.subTest(name):
                self.assertIsNotNone(acceptance.digest(item, context(), ORIGINS))

    def test_a_registry_form_of_another_format_is_not_complete(self):
        form = acceptance.canonical(mutant(1), context(), ORIGINS)
        self.assertTrue(acceptance.complete_form(form))  # the control
        for name, other in {"format 2": dict(form, format=2), "format as text": dict(form, format="1"),
                            "no object": None}.items():
            with self.subTest(name):
                self.assertFalse(acceptance.complete_form(other))

    def test_a_context_missing_a_part_is_not_complete(self):
        cases = {"no tool": {"tool": None}, "no kind": {"kind": None}, "no workdir": {"workdir": None},
                 "no sources": {"sources": None},
                 "a source without its repository": {"sources": [{"index": 0, "dest": ""}]},
                 "a source that is no object": {"sources": ["x"]}}
        for name, changes in cases.items():
            with self.subTest(name):
                self.assertIsNone(acceptance.digest(mutant(1), context(**changes), ORIGINS))

    def test_origins_not_of_their_form_are_no_source_and_no_error(self):
        tree = "app/calc/core.py"
        cases = {"a claim that is no pair": {tree: [[0]]}, "a claim of three": {tree: [[0, "a", 1]]},
                 "an index that is text": {tree: [["0", "app/calc/core.py"]]},
                 "an index that is true": {tree: [[True, "app/calc/core.py"]]},
                 "a name that is no text": {tree: [[0, 7]]}, "a claim that is an object": {tree: [{"0": "x"}]},
                 "claims that are no list": {tree: "app/calc/core.py"}, "origins that are a list": [tree]}
        for name, origins in cases.items():
            with self.subTest(name):
                self.assertIsNone(acceptance.digest(mutant(1), context(), origins))

    def test_the_digest_is_a_sha256_and_an_entry_id_is_never_a_handle(self):
        value = digest()
        self.assertRegex(value, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(acceptance.entry_id(value), "r" + value[len("sha256:"):])
        self.assertTrue(acceptance.is_entry_id(acceptance.entry_id(value)))
        handle = acceptance.handles([(None, "1")])[(None, "1")]
        self.assertFalse(acceptance.is_entry_id(handle))
        # the bytes hashed (model.md): sorted keys, no spaces, characters outside ASCII as they are, UTF-8
        form = {"scope": "naïve", "fragment": "v → w", "gaps": [], "position": {"line": 2, "whole_lines": True}}
        written = '{"fragment":"v → w","gaps":[],"position":{"line":2,"whole_lines":true},"scope":"naïve"}'
        self.assertEqual(acceptance.digest_of(form),
                         "sha256:" + hashlib.sha256(written.encode("utf-8")).hexdigest())


class RunContextTest(unittest.TestCase):
    """Row 17: a run is matched in its own context, whatever the profile became since."""

    def setUp(self):
        self.runs = Runs(self)

    def digests(self, run_dir):
        plan = store.read_json(run_dir / "plan.json")
        mutants = model.read_report(run_dir / "report.json")["mutation"]["mutants"]
        return [acceptance.digest(m, plan["context"], acceptance.origins_of(run_dir)) for m in mutants]

    def test_a_moved_profile_and_workdir_change_no_digest_of_the_run(self):
        repo, profile = self.runs.repository()
        run_dir = self.runs.run("demo-old", mutants=[mutant(1)], run_context=context(profile=str(profile)))
        before = self.digests(run_dir)
        (repo / ".progon" / "demo.toml").write_text("schema = 1\n[kind.mutation]\nworkdir = \"lib\"\n")
        os.rename(repo / ".progon", repo / "profiles")
        self.assertEqual(self.digests(run_dir), before)
        self.assertEqual(before, [digest()])

    def test_an_entry_saved_with_the_workdir_as_written_still_matches_after_the_update(self):
        # an entry accepted by a client that put the profile's text (`app/`, `./app`) into the run's context: the
        # context keeps that text, while every path made from the workdir has one spelling
        from progon import orchestrate
        from progon.adapters import get_adapter
        from progon.profile import load_profile
        file = self.runs.root / "written" / ".progon" / "demo.toml"
        file.parent.mkdir(parents=True)
        for written in ("app/", "./app", "app"):
            with self.subTest(workdir=written):
                file.write_text('schema = 1\n[kind.mutation]\nadapter = "mutmut"\nimage = "python:3.12"\n'
                                'workdir = "%s"\n' % written)
                profile = load_profile(file, "mutation")
                self.assertEqual(profile.workdir, "app")
                run = orchestrate.run_context(profile, get_adapter("mutmut", file), {"mode": "full"})
                self.assertEqual(run["workdir"], written)  # plan.json context.workdir, as model.md says
                saved = acceptance.digest(mutant(1), context(workdir=written), ORIGINS)
                found = acceptance.digest(mutant(1), dict(context(), workdir=run["workdir"]), ORIGINS)
                matching = acceptance.match([("1", acceptance.SURVIVED, found)], [entry(saved)])
                self.assertEqual(matching.mutants["1"].cls, acceptance.ACCEPTED)

    def test_entries_of_the_old_workdir_do_not_match_the_new_run(self):
        old = self.runs.run("demo-old", mutants=[mutant(1)])
        new = self.runs.run("demo-new", mutants=[mutant(1, tree="lib/calc/core.py")],
                            run_context=context(workdir="lib"), origins={"lib/calc/core.py": [[0, "lib/calc/core.py"]]})
        [accepted] = self.digests(old)
        [current] = self.digests(new)
        self.assertIsNotNone(current)
        self.assertNotEqual(accepted, current)


class MultiplicityAndHandleTest(unittest.TestCase):
    """Row 18: the multiplicity counts over a whole group; a handle is short, stable and unique."""

    def test_equal_fingerprints_in_two_parts_of_a_group_count_twice(self):
        runs = Runs(self)
        runs.group("demo-g", [("finished", [mutant(1)], "full"), ("finished", [mutant(1), mutant(2, mutator="X")],
                                                                    "full")])
        decision = acceptance.resolve(runs.config, "demo-g")
        digests = []
        for _, run_dir in decision.parts:
            plan = store.read_json(run_dir / "plan.json")
            for item in model.read_report(run_dir / "report.json")["mutation"]["mutants"]:
                digests.append(acceptance.digest(item, plan["context"], acceptance.origins_of(run_dir)))
        counts = acceptance.multiplicity(digests + [None])
        self.assertEqual(counts[digest()], 2)
        self.assertEqual(counts[digest(mutator="X")], 1)
        self.assertNotIn(None, counts)

    def test_a_handle_is_stable_and_unique_with_the_same_ids_in_every_part(self):
        keys = [(part, str(number)) for part in (1, 2, 3) for number in range(1, 200)]
        found = acceptance.handles(keys)
        self.assertEqual(found, acceptance.handles(list(reversed(keys))))
        self.assertEqual(len(set(found.values())), len(keys))
        for handle in found.values():
            self.assertRegex(handle, r"^[0-9a-f]{6,64}$")
        alone = acceptance.handles([(None, "7")])[(None, "7")]
        self.assertEqual(len(alone), acceptance.HANDLE_MIN)
        self.assertNotEqual(alone, acceptance.handles([(1, "7")])[(1, "7")])

    def test_a_forced_collision_lengthens_the_handles(self):
        # sha256("\0" + id) of ids 2082 and 2644 share their first six hex digits: 0676efae... and 0676ef6f...
        self.assertEqual(hashlib.sha256(b"\x002082").hexdigest()[:8], "0676efae")
        self.assertEqual(hashlib.sha256(b"\x002644").hexdigest()[:8], "0676ef6f")
        found = acceptance.handles([(None, "2082"), (None, "2644")])
        self.assertEqual(found, {(None, "2082"): "0676efa", (None, "2644"): "0676ef6"})
        # beside a third key whose hash sorts before both (01773bb0...): the pair still tells itself apart
        self.assertEqual(hashlib.sha256(b"\x0017").hexdigest()[:8], "01773bb0")
        self.assertEqual(acceptance.handles([(None, "2082"), (None, "2644"), (None, "17")]),
                         {(None, "2082"): "0676efa", (None, "2644"): "0676ef6", (None, "17"): "01773b"})
        # digits shared after a first one that differs tell nothing apart: 411db881... and 711db885...
        self.assertEqual(hashlib.sha256(b"\x001776").hexdigest()[:8], "411db881")
        self.assertEqual(hashlib.sha256(b"\x004463").hexdigest()[:8], "711db885")
        self.assertEqual(acceptance.handles([(None, "1776"), (None, "4463")]),
                         {(None, "1776"): "411db8", (None, "4463"): "711db8"})
        # seven digits in common (0cd76024... and 0cd76022...): eight digits each, no more
        self.assertEqual(hashlib.sha256(b"\x0010006").hexdigest()[:10], "0cd7602411")
        self.assertEqual(hashlib.sha256(b"\x0024094").hexdigest()[:10], "0cd760220a")
        self.assertEqual(acceptance.handles([(None, "10006"), (None, "24094")]),
                         {(None, "10006"): "0cd76024", (None, "24094"): "0cd76022"})


class FinishedTest(unittest.TestCase):
    """Row 19: a run, a group and a part by its id, finished only when every part is `finished`."""

    STATUSES = ("finished", "running", "lost", "unknown")

    def setUp(self):
        self.runs = Runs(self)

    def test_a_run(self):
        for status in self.STATUSES:
            with self.subTest(status):
                self.runs.run("demo-" + status, status)
                decision = acceptance.resolve(self.runs.config, "demo-" + status)
                self.assertEqual((decision.kind, decision.id), ("run", "demo-" + status))
                finished, why = acceptance.readiness(decision)
                self.assertEqual(finished, status == "finished")
                if status != "finished":
                    self.assertIn("demo-%s is %s" % (status, status), why)

    def test_a_group_by_its_id_and_by_a_parts_id(self):
        for status in self.STATUSES:
            group_id = "demo-g" + status
            self.runs.group(group_id, [("finished", [mutant(1)], "full"), (status, [mutant(2)], "full")])
            for ref in (group_id, group_id + "-p1", group_id + "-p2"):
                with self.subTest(status=status, ref=ref):
                    decision = acceptance.resolve(self.runs.config, ref)
                    self.assertEqual((decision.kind, decision.id), ("group", group_id))
                    self.assertEqual(decision.asked.name, ref)
                    self.assertEqual([n for n, _ in decision.parts], [1, 2])
                    finished, why = acceptance.readiness(decision)
                    self.assertEqual(finished, status == "finished")
                    if status != "finished":
                        self.assertIn("part 2 (%s-p2) is %s" % (group_id, status), why)
                        self.assertNotIn("part 1", why)

    def test_a_lost_part_is_done_for_the_summary_but_not_finished(self):
        from progon import group as group_module
        self.runs.group("demo-gl", [("finished", [], "full"), ("lost", [], "full")])
        decision = acceptance.resolve(self.runs.config, "demo-gl")
        parts = group_module.parts_of(self.runs.config, group_module.load(decision.directory))
        self.assertTrue(all(part.done for part in parts))  # the control: Part.done holds for a lost part
        self.assertEqual(acceptance.readiness(decision)[0], False)

    def test_accept_refuses_a_group_with_a_damaged_sibling_report(self):
        self.runs.group("demo-damaged", [("finished", [mutant(1)], "full"), ("finished", [], "full")])
        broken = self.runs.config.runs_dir / "demo-damaged-p2" / "report.json"
        report = model.read_report(broken)
        for mutation in ({"mutants": [{}]}, {"completeness": "complete", "mutants": [{}]}):
            with self.subTest(mutation=mutation):
                model.write_report(broken, dict(report, mutation=mutation))
                with self.assertRaises(cli.AcceptRefused) as refused:
                    cli.cmd_accept(self.runs.config, ["demo-damaged", "p1:1", "--reason", "equivalent"])
                self.assertEqual([(arg, code) for arg, code, _ in refused.exception.problems],
                                 [("run", "not-finished")])

    def test_accept_refuses_a_group_if_reading_a_siblings_report_is_denied(self):
        self.runs.group("demo-denied", [("finished", [mutant(1)], "full"), ("finished", [], "full")])
        broken = self.runs.config.runs_dir / "demo-denied-p2" / "report.json"
        is_file = Path.is_file

        def stat_report(path):
            if path == broken:
                raise PermissionError(path)
            return is_file(path)

        with mock.patch.object(Path, "is_file", stat_report), self.assertRaises(cli.AcceptRefused) as refused:
            cli.cmd_accept(self.runs.config, ["demo-denied", "p1:1", "--reason", "equivalent"])
        self.assertEqual([(arg, code) for arg, code, _ in refused.exception.problems], [("run", "not-finished")])

    def test_a_part_whose_group_is_gone(self):
        self.runs.run("demo-gx-p2", group={"id": "demo-gx", "part": 2, "parts": 2})
        with self.assertRaises(UsageError) as caught:
            acceptance.resolve(self.runs.config, "demo-gx-p2")
        self.assertIn("demo-gx", str(caught.exception))
        # the refusal names the part asked for: its number and its id
        self.assertIn("part 2", str(caught.exception))
        self.assertIn("demo-gx-p2", str(caught.exception))


class FullRunAndContextTest(unittest.TestCase):
    """The full run (`--full`, no targets) of a run or of every part, and a run without a context."""

    def setUp(self):
        self.runs = Runs(self)

    def test_full_only_when_every_part_is(self):
        self.runs.run("demo-full")
        self.runs.run("demo-diff", run_context=context(mode="diff"))
        self.runs.run("demo-targets", run_context=context(mode="targets"))
        self.runs.group("demo-gf", [("finished", [], "full"), ("finished", [], "full")])
        self.runs.group("demo-gm", [("finished", [], "full"), ("finished", [], "targets")])
        expected = {"demo-full": True, "demo-diff": False, "demo-targets": False, "demo-gf": True, "demo-gm": False,
                    "demo-gm-p1": False}
        for ref, full in expected.items():
            with self.subTest(ref):
                self.assertEqual(acceptance.full_run(acceptance.resolve(self.runs.config, ref)), full)

    def test_a_run_without_a_context_has_no_fingerprint_and_is_not_full(self):
        run_dir = self.runs.run("demo-old", mutants=[mutant(1)], with_context=False)
        decision = acceptance.resolve(self.runs.config, "demo-old")
        self.assertEqual(acceptance.contexts(decision), {run_dir: None})
        self.assertIsNone(acceptance.digest(mutant(1), acceptance.contexts(decision)[run_dir],
                                            acceptance.origins_of(run_dir)))
        self.assertFalse(acceptance.full_run(decision))

    def test_the_helper_keeps_a_registry_beside_the_profile(self):
        form = acceptance.canonical(mutant(1), context(), ORIGINS)
        found = acceptance.digest_of(form)
        entry = {"id": acceptance.entry_id(found), "digest": found, "fingerprint": copy.deepcopy(form),
                 "readable": {"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                              "mutator": "Boundary"},
                 "reason": "equivalent", "run": "demo-old", "date": "2026-12-02T09:00:00Z"}
        _, profile = self.runs.repository([entry])
        status, entries = registry.load(registry.path(profile, "demo"))
        self.assertEqual((status, entries), (registry.VALID, [entry]))


if __name__ == "__main__":
    unittest.main()


def entry(digest_text, file="calc/core.py"):
    """A registry entry of the fingerprint `digest_text` (only what matching reads)."""
    return {"id": acceptance.entry_id(digest_text), "digest": digest_text, "readable": {"file": file}}


def d(n):
    """A digest of its own for each number."""
    return "sha256:%064x" % n


class ClassesTest(unittest.TestCase):
    """Row 37: every Survived mutant in exactly one class, K + A + U = N."""

    def test_each_survivor_in_exactly_one_class(self):
        mutants = [
            ("no-entry", "Survived", d(1)),
            ("no-fingerprint", "Survived", None),
            ("accepted", "Survived", d(2)),
            ("killed-later", "Survived", d(3)),
            ("unverifiable", "Survived", d(4)),
            ("twin-a", "Survived", d(5)), ("twin-b", "Survived", d(5)),  # one entry, two mutants
            ("twin-killed-a", "Survived", d(6)), ("twin-killed-b", "Survived", d(6)),  # and its kill in the history
            ("half-a", "Survived", d(7)), ("half-b", "Killed", d(7)),  # the other match is not a survivor
            ("no-coverage", "NoCoverage", d(8)),  # accepted once (edge 11)
            ("killed", "Killed", d(9)),
        ]
        entries = [entry(d(n)) for n in (2, 3, 4, 5, 6, 7, 8, 9)]
        history = {acceptance.entry_id(d(3)): ("killed", "demo-k"), acceptance.entry_id(d(4)): acceptance.UNVERIFIABLE,
                   acceptance.entry_id(d(6)): ("timeout", "demo-t")}
        found = acceptance.match(mutants, entries, history=history)
        expected = {
            "no-entry": ("review", None, None),
            "no-fingerprint": ("review", None, None),
            "accepted": ("accepted", acceptance.entry_id(d(2)), None),
            "killed-later": ("review", acceptance.entry_id(d(3)), ("killed", "demo-k")),
            "unverifiable": ("review", acceptance.entry_id(d(4)), "history unverifiable"),
            "twin-a": ("ambiguous", acceptance.entry_id(d(5)), None),
            "twin-b": ("ambiguous", acceptance.entry_id(d(5)), None),
            "twin-killed-a": ("ambiguous", acceptance.entry_id(d(6)), ("timeout", "demo-t")),  # U before the kill
            "twin-killed-b": ("ambiguous", acceptance.entry_id(d(6)), ("timeout", "demo-t")),
            "half-a": ("ambiguous", acceptance.entry_id(d(7)), None),
        }
        self.assertEqual({key: tuple(verdict) for key, verdict in found.mutants.items()}, expected)
        rows = [(key, status, "calc/core.py") for key, status, _ in mutants]
        counts = acceptance.tally(found, rows, entries)
        self.assertEqual(tuple(counts), (10, 4, 1, 5, 1, 0))  # N, K, A, U, C, S
        self.assertEqual(counts.review + counts.accepted + counts.ambiguous, counts.survived)

    def test_the_file_filter_narrows_the_counters(self):
        mutants = [("a", "Survived", d(1)), ("b", "Survived", d(2)), ("c", "NoCoverage", None),
                   ("d", "Survived", None)]
        entries = [entry(d(1), "calc/core.py"), entry(d(2), "calc/io.py")]
        found = acceptance.match(mutants, entries)
        rows = [("a", "Survived", "calc/core.py"), ("b", "Survived", "calc/io.py"), ("c", "NoCoverage", "calc/io.py"),
                ("d", "Survived", "calc/io.py")]
        self.assertEqual(tuple(acceptance.tally(found, rows, entries)), (3, 1, 2, 0, 1, 0))
        self.assertEqual(tuple(acceptance.tally(found, rows, entries, "core")), (1, 0, 1, 0, 0, 0))
        self.assertEqual(tuple(acceptance.tally(found, rows, entries, "io.py")), (2, 1, 1, 0, 1, 0))
        # C counts every NoCoverage mutant in the view
        two = rows + [("e", "NoCoverage", "calc/io.py")]
        self.assertEqual(tuple(acceptance.tally(found, two, entries, "io.py")), (2, 1, 1, 0, 2, 0))

    def test_a_mutant_that_is_no_survivor_is_never_hidden_nor_counted_in_n(self):
        mutants = [("k", "Killed", d(1)), ("t", "Timeout", d(2)), ("n", "NoCoverage", d(3))]
        found = acceptance.match(mutants, [entry(d(n)) for n in (1, 2, 3)])
        self.assertEqual(found.mutants, {})
        counts = acceptance.tally(found, [(k, s, "calc/core.py") for k, s, _ in mutants],
                                  [entry(d(n)) for n in (1, 2, 3)])
        self.assertEqual((counts.survived, counts.accepted, counts.no_coverage), (0, 0, 1))


class EntryStateTest(unittest.TestCase):
    """Row 39: matched, ambiguous, stale, not in the run; an entry not in the run hides nothing."""

    def test_each_state(self):
        mutants = [("one", "Survived", d(1)), ("a", "Survived", d(2)), ("b", "Survived", d(2)),
                   ("other", "Survived", d(9))]
        entries = [entry(d(n)) for n in (1, 2, 3, 4)]
        found = acceptance.match(mutants, entries, stale=[acceptance.entry_id(d(3)), acceptance.entry_id(d(1))])
        self.assertEqual(found.entries, {acceptance.entry_id(d(1)): "matched",  # stale only when nothing matched
                                         acceptance.entry_id(d(2)): "ambiguous",
                                         acceptance.entry_id(d(3)): "stale",
                                         acceptance.entry_id(d(4)): "not in run"})
        self.assertEqual(found.mutants["other"], ("review", None, None))  # no entry of the run hides it

    def test_stale_entries_are_counted_in_the_view(self):
        entries = [entry(d(3), "calc/gone.py"), entry(d(4), "calc/kept.py")]
        found = acceptance.match([], entries, stale=[acceptance.entry_id(d(3)), acceptance.entry_id(d(4))])
        self.assertEqual(acceptance.tally(found, [], entries).stale, 2)
        self.assertEqual(acceptance.tally(found, [], entries, "gone").stale, 1)


class TailTest(unittest.TestCase):
    """Row 40: the lines that end the view of survivors and the summary."""

    HINTS = ["2 accepted — reasons: progon show demo-a --accepted",
             'to accept a survivor: progon accept demo-a <handle>... --reason "..."']

    def counts(self, **changes):
        values = dict(survived=4, review=1, accepted=2, ambiguous=1, no_coverage=0, stale=0)
        values.update(changes)
        return acceptance.Counts(**values)

    def test_counters_then_stale_only_when_there_then_the_two_hints(self):
        self.assertEqual(acceptance.tail_lines("demo-a", self.counts()),
                         ["survived 4: to review 1 · accepted 2 · ambiguous 1"] + self.HINTS)
        self.assertEqual(acceptance.tail_lines("demo-a", self.counts(no_coverage=3, stale=2)),
                         ["survived 4: to review 1 · accepted 2 · ambiguous 1 · no coverage 3",
                          "2 stale — progon show demo-a --accepted"] + self.HINTS)

    def test_an_empty_queue_is_told_from_a_full_one_and_from_no_data_by_name(self):
        empty = acceptance.tail_lines("demo-a", self.counts(survived=2, review=0, ambiguous=0))
        self.assertEqual(empty, ["survived 2: to review 0 · accepted 2 · ambiguous 0 · nothing to review"] + self.HINTS)
        for left in (dict(review=1), dict(ambiguous=1), dict(no_coverage=1)):
            with self.subTest(left=left):
                line = acceptance.tail_lines("demo-a", self.counts(**dict(dict(review=0, ambiguous=0), **left)))[0]
                self.assertNotIn("nothing to review", line)
        for completeness in ("counter", "none"):
            with self.subTest(completeness=completeness):
                lines = acceptance.tail_lines("demo-a", None, completeness=completeness)
                self.assertEqual(len(lines), 1)
                self.assertIn("no data per mutant", lines[0])
                self.assertNotIn("nothing to review", lines[0])

    def test_a_run_or_group_not_finished_has_one_line_naming_the_part(self):
        lines = acceptance.tail_lines("demo-g", self.counts(), unfinished="part 2 (demo-g-p2) is running")
        self.assertEqual(lines, ["accepted survivors are hidden once the run is finished "
                                 "(part 2 (demo-g-p2) is running)"])

    def test_warnings_about_the_registry_come_first(self):
        lines = acceptance.tail_lines("demo-a", self.counts(), warnings=["registry: cannot be read"])
        self.assertEqual(lines[0], "registry: cannot be read")
        self.assertEqual(lines[1:], acceptance.tail_lines("demo-a", self.counts()))


class ActualPlaceTest(unittest.TestCase):
    """Row 38, SC-002: pairs of snapshots, fingerprints of the real `place`, one survivor in each snapshot. The entry
    of snapshot A never hides the survivor of snapshot B, unless B moved A's definition whole (the control). The two
    runs record different selections (A by targets, B a diff of a part of a group): a match never depends on them."""

    ACCEPTED_IN = context(mode="targets")
    SHOWN_IN = context(mode="diff", group="demo-g")

    FILE = "calc/core.py"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def survivor(self, text, needle, occurrence=0, number=1, run_context=None):
        """The one Survived mutant of a snapshot holding `text`: `needle` (its `occurrence`) replaced by "X", its
        fingerprint by `place`, its digest in the run's context (`run_context`, else SHOWN_IN)."""
        from progon.adapters import place
        from tests.test_place import span_of
        self.count += 1
        root = Path(self.tmp.name) / ("src%d" % self.count)
        (root / "app" / "calc").mkdir(parents=True)
        (root / "app" / self.FILE).write_text(text, encoding="utf-8")
        found = place.fingerprint(place.Snapshot(str(root), "app"), self.FILE, span_of(text, needle, occurrence), "X",
                                  "M", python=True)
        item = {"id": str(number), "status": "Survived", "file": self.FILE, "fingerprint": found}
        return ("B", "Survived", acceptance.digest(item, run_context or self.SHOWN_IN, ORIGINS)), found

    def verdict(self, accepted_text, accepted_at, shown_text, shown_at):
        (_, _, accepted), _ = self.survivor(accepted_text, *accepted_at, run_context=self.ACCEPTED_IN)
        self.assertIsNotNone(accepted)
        mutant, _ = self.survivor(shown_text, *shown_at)
        found = acceptance.match([mutant], [entry(accepted)])
        return found.mutants["B"], found.entries[acceptance.entry_id(accepted)]

    CASES = [
        ("a whole def moved between if and else",
         "if C:\n    def f(x):\n        return x + 1\nelse:\n    pass\n", ("x + 1",),
         "if C:\n    pass\nelse:\n    def f(x):\n        return x + 1\n", ("x + 1",)),
        ("a method moved to another class",
         "class A:\n    def m(self, x):\n        return x + 1\n\n\nclass B:\n    pass\n", ("x + 1",),
         "class A:\n    pass\n\n\nclass B:\n    def m(self, x):\n        return x + 1\n", ("x + 1",)),
        ("the body of a multi-line fragment changed (edge 4)",
         "def f(x):\n    return g(x,\n             1)\n", ("g(x,\n             1)",),
         "def f(x):\n    return g(x,\n             2)\n", ("g(x,\n             2)",)),
        ("the decorator edited",
         "@one\ndef f(x):\n    return x + 1\n", ("x + 1",),
         "@two\ndef f(x):\n    return x + 1\n", ("x + 1",)),
        ("place A accepted, the other place of the area survives (edge 1)",
         "def f(x):\n    a = x + 1\n    b = x + 1\n", ("x + 1", 0),
         "def f(x):\n    a = x + 1\n    b = x + 1\n", ("x + 1", 1)),
        ("accepted in a run whose targets took one of two equal functions; the other survives (edge 2)",
         "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x + 1\n", ("x + 1", 0),
         "def f(x):\n    return x + 1\n\n\ndef g(x):\n    return x + 1\n", ("x + 1", 1)),
        ("an edit inside the function (edge 3)",
         "def f(x):\n    y = 0\n    return x + 1\n", ("x + 1",),
         "def f(x):\n    y = 5\n    return x + 1\n", ("x + 1",)),
    ]

    def test_an_entry_of_a_never_hides_the_survivor_of_b(self):
        for name, before, at_before, after, at_after in self.CASES:
            with self.subTest(name):
                verdict, state = self.verdict(before, at_before, after, at_after)
                self.assertEqual((verdict.cls, verdict.entry, state), ("review", None, "not in run"))

    def test_a_twin_class_with_the_same_method_appears_in_b(self):
        (_, _, accepted), _ = self.survivor("class A:\n    def m(self, x):\n        return x + 1\n", "x + 1",
                                            run_context=self.ACCEPTED_IN)
        twin = "class A:\n    def m(self, x):\n        return x + 1\n\n\nclass A:\n    def m(self, x):\n" \
               "        return x + 1\n"
        for occurrence in (0, 1):
            with self.subTest(occurrence=occurrence):
                mutant, found = self.survivor(twin, "x + 1", occurrence)
                self.assertEqual((found, mutant[2]), (None, None))  # no area: no fingerprint
                self.assertEqual(acceptance.match([mutant], [entry(accepted)]).mutants["B"], ("review", None, None))

    def test_an_entry_of_the_previous_format_is_not_in_the_run(self):
        # edge 19: the same place, the entry made by an adapter of an earlier form
        text = "def f(x):\n    return x + 1\n"
        mutant, found = self.survivor(text, "x + 1")
        old = acceptance.digest({"id": "1", "status": "Survived", "file": self.FILE,
                                 "fingerprint": dict(found, format=found["format"] - 1)}, self.ACCEPTED_IN,
                                ORIGINS)
        self.assertIsNotNone(old)
        matching = acceptance.match([mutant], [entry(old)])
        self.assertEqual((matching.mutants["B"].cls, matching.entries[acceptance.entry_id(old)]),
                         ("review", "not in run"))

    def test_the_control_an_unchanged_definition_moved_by_an_edit_above_it_is_hidden(self):
        # edge 3, and the run's selection does not count (edge 2): the same place recognised
        verdict, state = self.verdict("def f(x):\n    return x + 1\n", ("x + 1",),
                                      "import os\n\nLIMIT = 3\n\n\ndef f(x):\n    return x + 1\n", ("x + 1",))
        self.assertEqual((verdict.cls, state), ("accepted", "matched"))


T0 = 1800000000  # the date of the first entry of the history tests, in seconds since the epoch


def numbered(number, status="Survived"):
    """A mutant whose fingerprint is its own: its position's line is `number`."""
    return mutant(number, status, position={"line": number})


def dated(number, at):
    """The entry of `numbered(number)`, accepted at `at`."""
    found = acceptance.digest(numbered(number), context(), ORIGINS)
    return {"id": acceptance.entry_id(found), "digest": found, "fingerprint": {"file": "calc/core.py"},
            "readable": {"file": "calc/core.py"}, "date": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))}


class HistoryCase(unittest.TestCase):
    def setUp(self):
        self.runs = Runs(self)

    def finished(self, run_dir, at, started=None):
        """The run finished at `at` (it started at `started`, else a minute before)."""
        store.write_json(run_dir / "state.json", {"status": "finished", "started": at - 60 if started is None
                                                  else started, "finished": at})
        return run_dir

    def finished_run(self, run_id, at, mutants, **changes):
        return self.finished(self.runs.run(run_id, "finished", mutants, **changes), at)

    def marks(self, *entries, skip=()):
        return acceptance.history(self.runs.config, "demo", "mutation", list(entries), skip=skip)


class RunHistoryTest(HistoryCase):
    """Row 41: what later single runs measured of an entry's mutant, by the entry's own date and its full
    fingerprint."""

    def test_a_kill_between_two_dates_disproves_only_the_earlier_entry(self):
        early, late = dated(1, T0), dated(2, T0 + 100)
        self.finished_run("demo-k", T0 + 50, [numbered(1, "Killed"), numbered(2, "Killed")])
        self.assertEqual(self.marks(early, late), {early["id"]: ("killed", "demo-k")})

    def test_comparison_passes_over_a_part_whose_diff_had_nothing_to_mutate(self):
        survivor = dict(numbered(1), mutatorName="Boundary", replacement="v >= hi", sourceLine="v > hi")
        earlier = self.finished_run("demo-earlier", T0, [survivor])
        empty = self.finished_run("demo-empty-p1", T0 + 1, [], with_context=False)
        current = self.finished_run("demo-current", T0 + 2, [survivor])
        plan = store.read_json(empty / "plan.json")
        store.write_json(empty / "plan.json", dict(plan, nothing_to_mutate=True))
        for at, directory in enumerate((earlier, empty, current), T0):
            os.utime(directory / "plan.json", (at, at))
        with mock.patch("progon.cli._emit") as output:
            self.assertEqual(cli.cmd_show(self.runs.config, [current.name, "--survived", "--new", "--json"]), 0)
        result = json.loads(output.call_args.args[0])
        self.assertEqual(result["compared_with"], earlier.name)

    def test_killed_and_timeout_both_disprove(self):
        first, second = dated(1, T0), dated(2, T0)
        self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed"), numbered(2, "Timeout")])
        self.assertEqual(self.marks(first, second), {first["id"]: ("killed", "demo-k"),
                                                     second["id"]: ("timeout", "demo-k")})
        # two runs that killed it: the mark names the one that finished last, whatever their names' order
        for later, earlier in (("demo-a", "demo-b"), ("demo-b", "demo-a")):
            with self.subTest(last=later):
                self.runs = Runs(self)
                self.finished_run(later, T0 + 30, [numbered(1, "Killed")])
                self.finished_run(earlier, T0 + 10, [numbered(1, "Killed")])
                self.assertEqual(self.marks(first), {first["id"]: ("killed", later)})

    def test_killed_then_a_run_without_it_then_survived_again_keeps_the_kill(self):
        # edge 10: the run between that did not have the mutant takes nothing back
        accepted = dated(1, T0)
        self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.finished_run("demo-n", T0 + 20, [numbered(5, "Survived")])
        now = self.finished_run("demo-s", T0 + 30, [numbered(1, "Survived")])
        self.assertEqual(self.marks(accepted, skip=[now]), {accepted["id"]: ("killed", "demo-k")})
        # the run asked about (`skip`) is never read, whatever it measured
        self.runs = Runs(self)
        now = self.finished_run("demo-s", T0 + 30, [numbered(1, "Killed"), dict(numbered(7), fingerprint=None)])
        self.assertEqual(self.marks(accepted, skip=[now]), {})

    def test_a_run_started_before_the_date_and_finished_after_it_is_evidence(self):
        accepted = dated(1, T0)
        self.finished(self.runs.run("demo-k", "finished", [numbered(1, "Killed")]), T0 + 10, started=T0 - 600)
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})

    def test_a_run_finished_before_the_date_is_no_evidence(self):
        accepted = dated(1, T0)
        self.finished_run("demo-k", T0 - 10, [numbered(1, "Killed")])
        self.assertEqual(self.marks(accepted), {})

    def test_mutants_of_the_file_without_fingerprints_make_the_history_unverifiable(self):
        accepted = dated(1, T0)
        bare = dict(numbered(7, "Killed"), fingerprint=None)  # a report of an earlier adapter
        self.finished_run("demo-o", T0 + 10, [bare])
        self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})
        other_file = dict(numbered(8, "Killed"), fingerprint=None, file="calc/io.py")
        self.assertEqual(acceptance.history(self.runs.config, "demo", "mutation", [dated(2, T0 + 20)]), {})
        self.finished_run("demo-p", T0 + 30, [other_file])
        self.assertEqual(self.marks(dated(2, T0 + 20)), {})  # another file says nothing about this one
        # the latest such run counts, whatever the order of the names: demo-a after both entries, demo-b between them
        early, late = dated(1, T0), dated(2, T0 + 20)
        for spoil in ("no fingerprint", "a plan that cannot be read"):
            with self.subTest(spoil=spoil):
                self.runs = Runs(self)
                for run_id, at in (("demo-a", T0 + 30), ("demo-b", T0 + 10)):
                    run_dir = self.finished_run(run_id, at, [bare] if spoil == "no fingerprint" else [numbered(7)])
                    if spoil != "no fingerprint":
                        self.with_meta(run_dir, project="demo", kind="mutation")
                        (run_dir / "plan.json").write_text("{")
                self.assertEqual(self.marks(early, late), {early["id"]: "history unverifiable",
                                                           late["id"]: "history unverifiable"})
        # a run within the second after the later entry's date is later than the earlier entry only
        early, late = dated(1, T0), dated(2, T0 + 100)
        self.runs = Runs(self)
        self.finished_run("demo-o", T0 + 100.5, [bare])
        self.assertEqual(self.marks(early, late), {early["id"]: "history unverifiable"})

    def test_a_kill_comes_before_a_history_that_cannot_be_verified(self):
        accepted = dated(1, T0)
        self.finished_run("demo-o", T0 + 10, [dict(numbered(7, "Killed"), fingerprint=None)])
        self.finished_run("demo-k", T0 + 20, [numbered(1, "Killed")])
        self.finished_run("demo-q", T0 + 30, [dict(numbered(7, "Survived"), fingerprint=None)])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})
        # within one report too: a mutant of the file without a fingerprint before the kill hides nothing
        self.runs = Runs(self)
        self.finished_run("demo-k", T0 + 20, [dict(numbered(7, "Survived"), fingerprint=None), numbered(1, "Killed")])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})

    def test_a_kill_counts_only_from_the_second_after_the_entry(self):
        # the entry's date is whole seconds: accepted at T0 + 0.8, it reads T0, so a kill at T0 + 0.2 is not later
        for run_id, at, marked in (("demo-a", T0 + 0.2, False), ("demo-b", T0 + 0.8, False),
                                   ("demo-c", T0 - 0.2, False), ("demo-d", T0 + 1.0, True)):
            with self.subTest(run=run_id, at=at):
                runs = Runs(self)
                accepted = dated(1, T0)
                self.finished(runs.run(run_id, "finished", [numbered(1, "Killed")]), at)
                found = acceptance.history(runs.config, "demo", "mutation", [accepted])
                self.assertEqual(found, {accepted["id"]: ("killed", run_id)} if marked else {})
        # each entry by its own date: a kill within the second after the later one's date is later than the earlier
        # one only
        early, late = dated(1, T0), dated(2, T0 + 100)
        self.finished_run("demo-k", T0 + 100.5, [numbered(1, "Killed"), numbered(2, "Killed")])
        self.assertEqual(self.marks(early, late), {early["id"]: ("killed", "demo-k")})
        # a run before the entry's second, or within it, is no candidate: not read, so a row of it that cannot be read
        # (a mutant without its id) does not stop the later kill from counting
        self.runs = Runs(self)
        accepted = dated(1, T0)
        for run_id, at in (("demo-o", T0 - 5), ("demo-s", T0 + 0.5)):
            run_dir = self.finished_run(run_id, at, [numbered(1, "Killed")])
            report = model.read_report(run_dir / "report.json")
            del report["mutation"]["mutants"][0]["id"]
            model.write_report(run_dir / "report.json", report)
        self.finished_run("demo-l", T0 + 1, [numbered(1, "Killed")])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-l")})

    def test_a_broken_or_vanished_plan_of_another_run_is_passed_over(self):
        accepted = dated(1, T0)
        broken = self.finished_run("demo-b", T0 + 10, [numbered(1, "Killed")])
        (broken / "plan.json").write_text("{")
        self.assertEqual(self.marks(accepted), {})  # not known to be of the project: no evidence, no failure
        # nor is a run whose plan cannot be read and whose report has no meta object: passed over, the rest read
        bare = self.finished_run("demo-c", T0 + 15, [numbered(1, "Killed")])
        (bare / "plan.json").write_text("{")
        report = model.read_report(bare / "report.json")
        del report["meta"]
        model.write_report(bare / "report.json", report)
        gone = self.finished_run("demo-g", T0 + 20, [numbered(2, "Killed")])
        real = store.read_json

        def read_json(path):
            if Path(path) == gone / "plan.json":
                raise FileNotFoundError(path)  # removed between the listing and the read
            return real(path)
        self.finished_run("demo-k", T0 + 30, [numbered(1, "Killed")])
        with mock.patch("progon.store.read_json", side_effect=read_json):
            self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})
        # a plan, and a group.json, that is no object or not of its form: passed over, the groups after them read
        (self.finished_run("demo-l", T0 + 40, [numbered(1, "Killed")]) / "plan.json").write_text("[]")
        head = '{"group_id": "%s", "project": "demo", "kind": "mutation", "parts": %s}'
        for name, content in (("demo-ga", "{"), ("demo-gb", "[]"), ("demo-gc", head % ("demo-gc", "[]")),
                              ("demo-gd", head % ("demo-gd", '[{"part": 1}]')), ("demo-ge", head % ("demo-ge", "5"))):
            (self.runs.config.groups_dir / name).mkdir()
            (self.runs.config.groups_dir / name / "group.json").write_text(content)
        self.runs.group("demo-gz", [("finished", [numbered(1, "Killed")], "full")])
        self.finished(self.runs.config.runs_dir / "demo-gz-p1", T0 + 50)
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-gz")})

    def test_a_later_run_whose_report_or_state_cannot_be_read_makes_the_history_unverifiable(self):
        accepted, later = dated(1, T0), dated(2, T0 + 100)
        gone = self.finished_run("demo-r", T0 + 10, [numbered(3, "Survived")])
        (gone / "report.json").unlink()
        self.assertEqual(self.marks(accepted, later), {accepted["id"]: "history unverifiable"})
        self.finished_run("demo-k", T0 + 20, [numbered(1, "Killed")])  # a confirmed kill still comes first
        self.assertEqual(self.marks(accepted, later), {accepted["id"]: ("killed", "demo-k")})
        broken = self.finished_run("demo-s", T0 + 30, [numbered(3, "Survived")])
        (broken / "state.json").write_text("{")  # its time: the state file's mtime, after both entries
        os.utime(broken / "state.json", (T0 + 200, T0 + 200))
        self.assertEqual(self.marks(accepted, later), {accepted["id"]: ("killed", "demo-k"),
                                                       later["id"]: "history unverifiable"})
        # a state that reads as an object, then changes under the read of its status: broken as well, by its mtime
        self.runs = Runs(self)
        changed = self.finished_run("demo-c", T0 + 30, [numbered(3, "Survived")])
        os.utime(changed / "state.json", (T0 + 200, T0 + 200))
        with mock.patch.object(acceptance, "run_status", side_effect=ValueError("changed under the read")):
            self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})
        # a run that ended broken without a report.json measured nothing: no evidence; a report.json that is there
        # but cannot be read still marks (model.md, the history)
        for name, report, expected in (("no report", None, {}),
                                       ("a report that cannot be read", "{", {accepted["id"]: "history unverifiable"})):
            with self.subTest(name):
                self.runs = Runs(self)
                cut = self.finished_run("demo-x", T0 + 30, [numbered(3, "Survived")])
                (cut / "state.json").write_text("{")
                os.utime(cut / "state.json", (T0 + 200, T0 + 200))
                if report is None:
                    (cut / "report.json").unlink()
                else:
                    (cut / "report.json").write_text(report)
                self.assertEqual(self.marks(accepted), expected)

    def with_meta(self, run_dir, **meta):
        report = model.read_report(run_dir / "report.json")
        report["meta"] = dict(report["meta"], **meta)
        model.write_report(run_dir / "report.json", report)
        return run_dir

    def test_a_run_whose_plan_cannot_be_read_counts_by_its_report_s_meta(self):
        accepted = dated(1, T0)
        for name, meta, expected in (("demo-m", {"project": "demo", "kind": "mutation"}, "history unverifiable"),
                                     ("other-m", {"project": "other", "kind": "mutation"}, None),
                                     ("demo-u", {"project": "demo", "kind": "unit"}, None)):
            with self.subTest(name=name):
                self.runs = Runs(self)
                run_dir = self.with_meta(self.finished_run(name, T0 + 10, [numbered(1, "Killed")]), **meta)
                (run_dir / "plan.json").write_text("{")  # its fingerprints cannot be read without its context
                self.assertEqual(self.marks(accepted), {accepted["id"]: expected} if expected else {})
                (run_dir / "plan.json").unlink()  # nor without the plan at all
                self.assertEqual(self.marks(accepted), {accepted["id"]: expected} if expected else {})

    def test_a_state_or_report_of_another_form_is_the_candidate_s_own_error(self):
        accepted = dated(1, T0)
        cases = [("a list", lambda d: (d / "state.json").write_text("[]")),
                 ("missing", lambda d: (d / "state.json").unlink()),
                 ("a time of text", lambda d: store.write_json(d / "state.json", {"status": "finished",
                                                                                 "finished": "soon"})),
                 ("an infinite time", lambda d: (d / "state.json").write_text(
                     '{"status": "finished", "finished": 1e999}')),
                 ("a report of null", lambda d: (d / "report.json").write_text("null"))]
        for name, spoil in cases:
            with self.subTest(name=name):
                self.runs = Runs(self)
                run_dir = self.finished_run("demo-x", T0 + 10, [numbered(3, "Survived")])
                spoil(run_dir)
                if (run_dir / "state.json").exists():
                    os.utime(run_dir / "state.json", (T0 + 20, T0 + 20))
                self.finished_run("demo-k", T0 + 30, [numbered(2, "Killed")])  # read whatever the other is
                found = self.marks(accepted, dated(2, T0))
                self.assertEqual(found[accepted["id"]], "history unverifiable")
                self.assertEqual(found[dated(2, T0)["id"]], ("killed", "demo-k"))
        self.runs = Runs(self)  # the control: a broken state whose mtime is before the entry is no evidence
        run_dir = self.finished_run("demo-x", T0 - 10, [numbered(3, "Survived")])
        (run_dir / "state.json").write_text("[]")
        os.utime(run_dir / "state.json", (T0 - 10, T0 - 10))
        self.assertEqual(self.marks(accepted), {})
        # a broken state with a readable report tells only the files of its report: another file's says nothing
        self.runs = Runs(self)
        run_dir = self.finished_run("demo-x", T0 + 10, [dict(numbered(3), file="calc/io.py")])
        (run_dir / "state.json").write_text("[]")
        os.utime(run_dir / "state.json", (T0 + 20, T0 + 20))
        self.assertEqual(self.marks(accepted), {})
        # a broken state without any report sorted before a run that killed the entry: the kill is still read
        self.runs = Runs(self)
        run_dir = self.finished_run("demo-a", T0 + 10, [numbered(3)])
        (run_dir / "report.json").unlink()
        (run_dir / "state.json").write_text("[]")
        os.utime(run_dir / "state.json", (T0 + 20, T0 + 20))
        self.finished_run("demo-k", T0 + 30, [numbered(1, "Killed")])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})
        # a snapshot-files.json that cannot be read: the fingerprints cannot be told, the files of the report can
        for file, expected in (("calc/core.py", {accepted["id"]: "history unverifiable"}), ("calc/io.py", {})):
            with self.subTest(snapshot="{", file=file):
                self.runs = Runs(self)
                run_dir = self.finished_run("demo-s", T0 + 10, [dict(numbered(3), file=file)])
                (run_dir / acceptance.SNAPSHOT_FILES).write_text("{")
                self.assertEqual(self.marks(accepted), expected)

    def test_another_project_or_kind_is_no_evidence(self):
        accepted = dated(1, T0)
        for run_id, changes in (("other-p", {"project": "other"}), ("demo-u", {"kind": "unit"})):
            run_dir = self.finished_run(run_id, T0 + 10, [numbered(1, "Killed")])
            plan = store.read_json(run_dir / "plan.json")
            store.write_json(run_dir / "plan.json", dict(plan, **changes))
        self.assertEqual(self.marks(accepted), {})
        # nor is a group of another project or kind; a group of them after it still is
        for group_id, changes in (("demo-ga", {"project": "other"}), ("demo-gb", {"kind": "unit"})):
            directory = self.runs.group(group_id, [("finished", [numbered(1, "Killed")], "full")])
            self.finished(self.runs.config.runs_dir / (group_id + "-p1"), T0 + 10)
            store.write_json(directory / "group.json", dict(store.read_json(directory / "group.json"), **changes))
        self.assertEqual(self.marks(accepted), {})
        self.runs.group("demo-gz", [("finished", [numbered(1, "Killed")], "full")])
        self.finished(self.runs.config.runs_dir / "demo-gz-p1", T0 + 20)
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-gz")})

    def test_another_full_fingerprint_in_the_same_file_is_no_evidence(self):
        # the control: a key by file, line or mutator would take this kill for the entry's
        accepted = dated(1, T0)
        self.finished_run("demo-k", T0 + 10, [mutant(1, "Killed", position={"line": 1, "start": 9})])
        self.assertEqual(self.marks(accepted), {})

    def test_no_entry_reads_nothing(self):
        self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.assertEqual(self.marks(), {})
        # an entry whose date is not of its form counts every run: none, nothing against it; a kill, its mark
        undated = dict(dated(1, T0), date="soon")
        self.runs = Runs(self)
        self.assertEqual(self.marks(undated), {})
        self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.assertEqual(self.marks(undated), {undated["id"]: ("killed", "demo-k")})


class KeptEvidenceTest(HistoryCase):
    """What the run cache's cleanup keeps of a run or group it removes whole (acceptance.keep_evidence): the history
    marks of accepted mutants read it as they read the run itself."""

    def keep(self, unit_kind, path):
        return acceptance.keep_evidence(self.runs.config, unit_kind, path)

    def evidence_file(self):
        return acceptance.evidence_path(self.runs.home, "demo", "mutation")

    def test_a_damaged_report_marks_a_survivors_history(self):
        survivor = numbered(1)
        form = acceptance.canonical(survivor, context(), ORIGINS)
        accepted = dict(dated(1, T0), fingerprint=form, reason="equivalent", run="demo-now",
                        readable={"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                                  "mutator": "Boundary"})
        _, profile = self.runs.repository([accepted])
        now = self.finished_run("demo-now", T0, [survivor], run_context=context(profile=str(profile)))
        def shown_acceptance():
            with mock.patch("progon.cli._emit") as output:
                self.assertEqual(cli.cmd_show(self.runs.config, [now.name, "--survived", "--json"]), 0)
            row, = json.loads(output.call_args.args[0])["mutants"]
            return row["acceptance"]

        expected = {"status": "history unverifiable", "run": None}
        cases = (({"mutants": [{}]}, "readable"), ({"mutants": [{}]}, "missing"), ({"mutants": [{}]}, "unreadable"),
                 ({"completeness": "complete", "mutants": [{}]}, "readable"),
                 ({"completeness": "complete", "mutants": [{}]}, "missing"))
        # Check each live report before keeping any evidence that could mask a skipped report.
        for number, (mutation, plan) in enumerate(cases, 1):
            with self.subTest(mutation=mutation, plan=plan):
                broken = self.finished_run("demo-later-%d" % number, T0 + number, [])
                path = broken / "report.json"
                report = model.read_report(path)
                report["meta"].update(project="demo", kind="mutation")
                model.write_report(path, dict(report, mutation=mutation))
                if plan == "missing":
                    (broken / "plan.json").rename(broken / "old-plan.json")
                elif plan == "unreadable":
                    (broken / "plan.json").write_text("{")
                shown = shown_acceptance()
                self.assertEqual((shown["entry"], shown["state"], shown["mark"]), (accepted["id"], "review", expected))
                retired = self.runs.root / broken.name
                if "completeness" in mutation:
                    with self.assertRaises(ValueError):
                        self.keep("run", broken)
                    self.assertFalse(self.evidence_file().exists())
                    broken.rename(retired)
                else:
                    self.assertTrue(self.keep("run", broken))
                    broken.rename(retired)
                    self.assertEqual(shown_acceptance()["mark"], expected)
                    self.evidence_file().rename(retired / "evidence.json")

    def test_a_kill_and_an_unverifiable_run_tell_the_same_once_their_runs_are_gone(self):
        killed, unsure = dated(1, T0), dated(2, T0)
        kill = self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        bare = self.finished_run("demo-o", T0 + 20, [dict(numbered(7, "Killed"), fingerprint=None)])
        before = self.marks(killed, unsure)
        self.assertEqual(before, {killed["id"]: ("killed", "demo-k"), unsure["id"]: "history unverifiable"})
        for run_dir in (kill, bare):
            self.assertTrue(self.keep("run", run_dir))
            shutil.rmtree(run_dir)
        self.assertEqual(self.marks(killed, unsure), before)
        self.assertEqual(self.marks(dated(1, T0 + 30)), {})  # a kept run is later than an entry by its time too

    def test_a_group_tells_the_same_once_it_is_gone(self):
        accepted = dated(1, T0)
        directory = self.runs.group("demo-g", [("finished", [numbered(1, "Timeout")], "full"),
                                               ("finished", [numbered(2, "Survived")], "full")])
        for number in (1, 2):
            self.finished(self.runs.config.runs_dir / ("demo-g-p%d" % number), T0 + 10 * number)
        self.assertTrue(self.keep("group", directory))
        shutil.rmtree(directory)
        for number in (1, 2):
            shutil.rmtree(self.runs.config.runs_dir / ("demo-g-p%d" % number))
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("timeout", "demo-g")})

    def test_independent_group_parts_keep_their_own_mutation_history(self):
        first, second = dated(1, T0), dated(2, T0)
        directory = self.runs.group("demo-i", [("finished", [numbered(1, "Timeout")], "full"),
                                               ("finished", [numbered(2, "Killed")], "full")], independent=True)
        parts = [self.runs.config.runs_dir / name for name in ("demo-i-p1", "demo-i-p2")]
        for part in parts:
            self.finished(part, T0 + 10)
        decision = acceptance.resolve(self.runs.config, parts[0].name)
        self.assertEqual((decision.kind, decision.id), ("run", "demo-i-p1"))
        expected = {first["id"]: ("timeout", "demo-i-p1"), second["id"]: ("killed", "demo-i-p2")}
        self.assertEqual(self.marks(first, second), expected)
        self.assertTrue(self.keep("group", directory))
        shutil.rmtree(directory)
        for part in parts:
            shutil.rmtree(part)
        self.assertEqual(self.marks(first, second), expected)

    def test_retiring_an_independent_group_keeps_evidence_from_a_part_with_an_unreadable_plan(self):
        accepted = dated(1, T0)
        group_dir = self.runs.group("independent", [("finished", [numbered(1, "Killed")], "full")], independent=True)
        part = self.finished(self.runs.config.runs_dir / "independent-p1", T0 + 10)
        report_path = part / "report.json"
        report = model.read_report(report_path)
        report["meta"].update(project="demo", kind="mutation")
        model.write_report(report_path, report)
        (part / "plan.json").write_text("{")
        expected = {accepted["id"]: "history unverifiable"}
        self.assertEqual(self.marks(accepted), expected)

        self.assertTrue(self.keep("group", group_dir))
        part.rename(self.runs.root / "retired-part")
        group_dir.rename(self.runs.root / "retired-group")
        self.assertEqual(self.marks(accepted), expected)

    def test_a_run_that_measured_nothing_a_mark_is_made_of_keeps_nothing(self):
        survived = self.finished_run("demo-s", T0 + 10, [numbered(1, "Survived")])
        running = self.runs.run("demo-r", "running")
        self.assertTrue(self.keep("run", survived))
        self.assertTrue(self.keep("run", running))
        self.assertFalse(self.evidence_file().exists())

    def test_a_fingerprint_measured_again_keeps_only_its_latest_run(self):
        accepted = dated(1, T0)
        first = self.finished_run("demo-a", T0 + 10, [numbered(1, "Killed")])
        second = self.finished_run("demo-b", T0 + 20, [numbered(1, "Timeout")])
        for run_dir in (second, first, first):  # in any order, and the same run twice
            self.assertTrue(self.keep("run", run_dir))
            shutil.rmtree(run_dir, ignore_errors=True)
        kept = store.read_json(self.evidence_file())
        self.assertEqual([kill[1:3] for kill in kept["kills"]], [["Timeout", "demo-b"]])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("timeout", "demo-b")})

    def test_projects_and_kinds_whose_names_join_alike_keep_apart(self):
        self.assertNotEqual(acceptance.evidence_path(self.runs.home, "web-api", "mutation"),
                            acceptance.evidence_path(self.runs.home, "web", "api-mutation"))
        accepted = dated(2, T0)
        bare = self.finished_run("demo-o", T0 + 20, [dict(numbered(7, "Killed"), fingerprint=None)])
        self.assertTrue(self.keep("run", bare))
        shutil.rmtree(bare)
        self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})
        self.assertEqual(acceptance.history(self.runs.config, "demo", "unit", [accepted]), {})
        # a file that names another project or kind than its place is no evidence store
        kept = store.read_json(self.evidence_file())
        store.write_json(self.evidence_file(), dict(kept, project="other"))
        self.assertFalse(self.keep("run", self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])))

    def test_a_fingerprint_both_killed_and_timed_out_in_one_run_keeps_its_mark_when_the_run_goes(self):
        accepted = dated(1, T0)
        twice = self.finished_run("demo-k", T0 + 10, [numbered(1, "Timeout"),
                                                      dict(numbered(1, "Killed"), id="99")])
        before = self.marks(accepted)
        self.assertEqual(before, {accepted["id"]: ("killed", "demo-k")})
        self.assertTrue(self.keep("run", twice))
        shutil.rmtree(twice)
        self.assertEqual(self.marks(accepted), before)

    def test_a_report_field_of_another_type_neither_stops_the_cleanup_nor_spoils_the_kept_evidence(self):
        accepted = dated(1, T0)
        kill = self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.assertTrue(self.keep("run", kill))
        shutil.rmtree(kill)
        kept = self.evidence_file().read_text()
        for n, file in enumerate((["calc", "core.py"], 7)):
            odd = self.finished_run("demo-x%d" % n, T0 + 20, [dict(numbered(2, "Survived"), file=file,
                                                                    fingerprint=None)])
            with self.assertRaises(ValueError) as error:
                self.keep("run", odd)
            self.assertIn(str(odd), str(error.exception))
            shutil.rmtree(odd)
        self.assertEqual(self.evidence_file().read_text(), kept)
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})

    def test_a_dry_run_answers_as_the_keeping_would_and_writes_nothing(self):
        kill = self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.assertTrue(acceptance.keep_evidence(self.runs.config, "run", kill, dry_run=True))
        self.assertFalse(self.evidence_file().exists())
        self.evidence_file().parent.mkdir(parents=True)
        self.evidence_file().write_text("not json")
        self.assertFalse(acceptance.keep_evidence(self.runs.config, "run", kill, dry_run=True))
        self.assertEqual(self.evidence_file().read_text(), "not json")

    def test_a_report_whose_mutants_are_not_of_their_form_is_an_error_of_the_read(self):
        broken = self.finished_run("demo-x", T0 + 10, [numbered(1, "Killed")])
        report = model.read_report(broken / "report.json")
        del report["mutation"]["mutants"][0]["id"]
        model.write_report(broken / "report.json", report)
        with self.assertRaises(ValueError):
            self.keep("run", broken)

    def test_a_group_with_a_malformed_report_keeps_its_cache_entry(self):
        prior = self.finished_run("demo-prior", T0 + 1, [numbered(3, "Timeout")])
        self.assertTrue(self.keep("run", prior))
        evidence = self.evidence_file().read_bytes()
        for independent in (False, True):
            with self.subTest(independent=independent):
                group_id = "demo-independent" if independent else "demo-split"
                directory = self.runs.group(group_id, [("finished", [numbered(1, "Killed")], "full"),
                                                        ("finished", [], "full")], independent=independent)
                path = self.runs.config.runs_dir / (group_id + "-p2") / "report.json"
                report = model.read_report(path)
                report["mutation"]["mutants"] = [{}]
                model.write_report(path, report)
                damaged = path.read_bytes()

                with self.assertRaises(ValueError):
                    self.keep("group", directory)

                self.assertTrue((directory / "group.json").is_file())
                self.assertEqual(path.read_bytes(), damaged)
                self.assertEqual(self.evidence_file().read_bytes(), evidence)

    def test_history_keeps_a_healthy_group_parts_kill_with_a_malformed_sibling(self):
        group_id = "demo-split"
        self.runs.group(group_id, [("finished", [numbered(1, "Killed")], "full"), ("finished", [], "full")])
        runs_dir = self.runs.config.runs_dir
        self.finished(runs_dir / (group_id + "-p1"), T0 + 1)
        sibling = self.finished(runs_dir / (group_id + "-p2"), T0 + 2) / "report.json"
        report = model.read_report(sibling)
        report["mutation"]["mutants"] = [{}]
        model.write_report(sibling, report)
        killed, unknown = dated(1, T0), dated(2, T0)

        self.assertEqual(self.marks(killed, unknown), {killed["id"]: ("killed", group_id),
                                                      unknown["id"]: "history unverifiable"})

    def test_a_run_the_cleanup_removes_while_it_is_read_is_left_to_what_was_kept(self):
        accepted = dated(1, T0)
        bare = self.finished_run("demo-o", T0 + 20, [dict(numbered(1, "Survived"), fingerprint=None)])
        real = acceptance._part_evidence

        def read_then_removed(run_dir, status, memo=None, *, retiring=False):
            real(run_dir, status, memo, retiring=retiring)
            shutil.rmtree(run_dir)
            return [], set(), True  # what a read that lost the files meanwhile sees

        with mock.patch.object(acceptance, "_part_evidence", side_effect=read_then_removed):
            self.assertEqual(self.marks(accepted), {})
        self.assertFalse(bare.exists())

    def test_the_run_asked_about_is_not_read_from_what_was_kept_of_it(self):
        accepted = dated(1, T0)
        now = self.finished_run("demo-s", T0 + 30, [numbered(1, "Killed")])
        self.assertTrue(self.keep("run", now))
        self.assertEqual(self.marks(accepted, skip=[now]), {})

    def test_an_evidence_file_that_cannot_be_read_makes_the_history_unverifiable_and_is_not_written_over(self):
        accepted = dated(1, T0)
        self.evidence_file().parent.mkdir(parents=True)
        for text in ("{not json", '{"format": 2, "evidence": []}', '{"format": 1, "evidence": [{"id": "x"}]}'):
            with self.subTest(text=text):
                self.evidence_file().write_text(text)
                self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})
        self.evidence_file().write_text("{not json")
        kill = self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        self.assertFalse(self.keep("run", kill))
        self.assertEqual(self.evidence_file().read_text(), "{not json")

    def test_the_cleanup_removes_the_run_that_disproved_an_entry_and_the_mark_stays(self):
        from progon import retention
        accepted = dated(1, T0)
        self.finished_run("demo-k", T0 + 10, [numbered(1, "Killed")])
        for number in range(5):  # the five newest of the project and kind stay whatever their age
            self.finished_run("demo-n%d" % number, T0 + 100 + number, [numbered(9, "Survived")])
        removed = retention.run(self.runs.config, now=T0 + 30 * 86400, keep_days=14, keep_results_days=2)
        self.assertEqual(removed.runs, 1)
        self.assertFalse((self.runs.config.runs_dir / "demo-k").exists())
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})


class GroupHistoryTest(HistoryCase):
    """Row 42: a group counts as a whole, once all its parts are finished, when its last part finished."""

    def group(self, group_id, parts):
        """A group of `parts`, each (status, mutants, finished at or None)."""
        directory = self.runs.group(group_id, [(status, mutants, "full") for status, mutants, _ in parts])
        for number, (status, _, at) in enumerate(parts, 1):
            if at is not None:
                self.finished(self.runs.config.runs_dir / ("%s-p%d" % (group_id, number)), at)
        return directory

    def test_a_group_started_before_the_date_and_finished_after_it_is_evidence(self):
        accepted = dated(1, T0)
        self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 - 30),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-g")})  # the group, not its part
        # the group asked about (its directory and its parts in `skip`) is never read
        group_dir = self.runs.config.groups_dir / "demo-g"
        parts = [self.runs.config.runs_dir / "demo-g-p1", self.runs.config.runs_dir / "demo-g-p2"]
        self.assertEqual(self.marks(accepted, skip=[group_dir] + parts), {})
        # a directory of groups without group.json sorted before it is passed over
        (self.runs.config.groups_dir / "demo-a").mkdir()
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-g")})
        # a group by when its last part finished: between two entries' dates, later than the earlier one only
        early, late = dated(1, T0), dated(2, T0 + 100)
        self.runs = Runs(self)
        self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 - 30),
                              ("finished", [numbered(2, "Killed")], T0 + 50)])
        self.assertEqual(self.marks(early, late), {early["id"]: ("killed", "demo-g")})
        # a later group whose parts read fine and measured the mutant Survived is nothing against it
        self.runs = Runs(self)
        self.group("demo-s", [("finished", [numbered(1, "Survived")], T0 + 20),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        self.assertEqual(self.marks(accepted), {})

    def test_a_group_finished_before_the_date_is_no_evidence(self):
        accepted = dated(1, T0)
        self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 - 30),
                              ("finished", [numbered(2, "Survived")], T0 - 10)])
        self.assertEqual(self.marks(accepted), {})
        self.group("demo-k", [("finished", [numbered(1, "Killed")], T0 + 20)])  # sorted after it: still read
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-k")})
        # a group before the entry's second, or within it, is not read: a row of it that cannot be read (a mutant
        # without its id) does not stop the later group's kill from counting
        self.runs = Runs(self)
        for group_id, at in (("demo-go", T0 - 5), ("demo-gs", T0 + 0.5)):
            self.group(group_id, [("finished", [numbered(1, "Killed")], at)])
            report_file = self.runs.config.runs_dir / (group_id + "-p1") / "report.json"
            report = model.read_report(report_file)
            del report["mutation"]["mutants"][0]["id"]
            model.write_report(report_file, report)
        self.assertEqual(self.marks(accepted), {})
        self.group("demo-gl", [("finished", [numbered(1, "Killed")], T0 + 1)])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-gl")})

    def test_group_history_uses_the_directory_name_when_the_saved_id_is_missing(self):
        accepted = dated(1, T0)
        directory = self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 + 20)])
        path = directory / "group.json"
        info = store.read_json(path)
        del info["group_id"]
        store.write_json(path, info)

        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-g")})

    def test_a_part_without_a_readable_report_keeps_the_kill_of_the_other(self):
        killed, other = dated(1, T0), dated(5, T0)
        self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 + 20),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        (self.runs.config.runs_dir / "demo-g-p2" / "report.json").unlink()
        self.assertEqual(self.marks(killed, other), {killed["id"]: ("killed", "demo-g"),
                                                     other["id"]: "history unverifiable"})

    def test_a_part_whose_state_is_broken_counts_by_its_mtime(self):
        accepted = dated(1, T0)
        self.group("demo-g", [("finished", [numbered(1, "Killed")], T0 + 20),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        state = self.runs.config.runs_dir / "demo-g-p2" / "state.json"
        state.write_text("[]")
        os.utime(state, (T0 + 40, T0 + 40))
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-g")})
        # the control: a group whose broken part's mtime and other part both come before the entry is no evidence
        self.group("demo-h", [("finished", [numbered(1, "Killed")], T0 - 50),
                              ("finished", [numbered(2, "Survived")], T0 - 30)])
        hstate = self.runs.config.runs_dir / "demo-h-p2" / "state.json"
        hstate.write_text("[]")
        os.utime(hstate, (T0 - 40, T0 - 40))
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-g")})
        # a part without state.json: its time is not known, so later than every entry; the kill of the other stands
        self.runs = Runs(self)
        self.group("demo-n", [("finished", [numbered(1, "Killed")], T0 + 20),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        (self.runs.config.runs_dir / "demo-n-p2" / "state.json").unlink()
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-n")})
        # the first part broken with a mutant of the entry's file, the other read fine and no kill: unverifiable
        self.runs = Runs(self)
        self.group("demo-b", [("finished", [numbered(3, "Survived")], T0 + 20),
                              ("finished", [numbered(2, "Survived")], T0 + 30)])
        bstate = self.runs.config.runs_dir / "demo-b-p1" / "state.json"
        bstate.write_text("[]")
        os.utime(bstate, (T0 + 25, T0 + 25))
        self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})

    def test_a_part_whose_plan_cannot_be_read_counts_only_with_its_group(self):
        # its report's meta names the project and kind, not the group: still a part, never evidence on its own
        accepted = dated(1, T0)
        self.group("demo-g", [("finished", [numbered(3)], T0 + 20), ("running", [], None)])
        part = self.runs.config.runs_dir / "demo-g-p1"
        report = model.read_report(part / "report.json")
        report["meta"] = dict(report["meta"], project="demo", kind="mutation")
        model.write_report(part / "report.json", report)
        (part / "plan.json").write_text("{")
        self.assertEqual(self.marks(accepted), {})  # the group is not finished
        last = self.runs.config.runs_dir / "demo-g-p2"
        model.write_report(last / "report.json", model.new_report({"run_id": "demo-g-p2"}))
        self.finished(last, T0 + 30)
        # the whole group now: the part's fingerprints cannot be told, its file can
        self.assertEqual(self.marks(accepted), {accepted["id"]: "history unverifiable"})

    def test_the_parts_of_a_group_not_finished_are_no_evidence(self):
        accepted = dated(1, T0)
        for status in ("lost", "running"):
            with self.subTest(status=status):
                self.group("demo-" + status, [("finished", [numbered(1, "Killed")], T0 + 30), (status, [], None)])
                self.assertEqual(self.marks(accepted), {})
        # nor is a single run still going, or lost, without its report
        for status in ("lost", "running"):
            with self.subTest(status=status, single=True):
                self.runs.run("demo-r" + status, status)
                self.assertEqual(self.marks(accepted), {})
        # a finished group sorted after them is read
        self.group("demo-z", [("finished", [numbered(1, "Killed")], T0 + 40)])
        self.assertEqual(self.marks(accepted), {accepted["id"]: ("killed", "demo-z")})


class StaleTest(unittest.TestCase):
    """Row 43: an entry is stale only when every condition holds; one taken away, it is not in the run. The entry's
    file lies under the source of `dest` app/calc, the working directory is app: neither is empty."""

    GONE = {"app/calc/gone.py": [[1, "gone.py"]]}  # where the file was when it was accepted

    def setUp(self):
        self.runs = Runs(self)
        form = acceptance.canonical(mutant(1, file="calc/gone.py", tree="app/calc/gone.py"), context(), self.GONE)
        self.assertIsNotNone(form)
        found = acceptance.digest_of(form)
        self.entry = {"id": acceptance.entry_id(found), "digest": found, "fingerprint": form}
        self.count = 0

    def stale(self, complete=True, files=("calc/core.py",), origins=None, **changes):
        self.count += 1
        run_id = "demo-%d" % self.count
        self.runs.run(run_id, "finished", [mutant(2)], context(**changes), origins=origins)
        found = acceptance.stale(acceptance.resolve(self.runs.config, run_id), [self.entry], files, complete)
        return self.entry["id"] in found

    def sources(self, **changes):
        return [{"index": 0, "dest": "", "repo": "..", "exclude": []},
                dict({"index": 1, "dest": "app/calc", "repo": "../../calc", "exclude": []}, **changes)]

    def test_stale_when_every_condition_holds(self):
        self.assertTrue(self.stale())
        # a source at the snapshot's root (`dest` ".", the default of profiles.md): its names are the paths themselves
        root = [{"index": 0, "dest": ".", "repo": "..", "exclude": []}]
        form = acceptance.canonical(mutant(1, file="calc/gone.py", tree="app/calc/gone.py"), context(sources=root),
                                    {"app/calc/gone.py": [[0, "app/calc/gone.py"]]})
        self.assertIsNotNone(form)
        found = acceptance.digest_of(form)
        self.entry = {"id": acceptance.entry_id(found), "digest": found, "fingerprint": form}
        self.assertTrue(self.stale(sources=root))
        # a `dest` ending in "X": the name in the source is the path with exactly `dest` and its "/" taken off
        beside = [{"index": 0, "dest": "", "repo": "..", "exclude": []},
                  {"index": 1, "dest": "app/libX", "repo": "../../lib", "exclude": []}]
        form = acceptance.canonical(mutant(1, file="libX/gone.py", tree="app/libX/gone.py"), context(sources=beside),
                                    {"app/libX/gone.py": [[1, "gone.py"]]})
        self.assertIsNotNone(form)
        found = acceptance.digest_of(form)
        self.entry = {"id": acceptance.entry_id(found), "digest": found, "fingerprint": form}
        self.assertTrue(self.stale(sources=beside))

    def test_equivalent_source_destinations_do_not_hide_a_stale_entry(self):
        for saved, current in (("app/calc", "./app/calc/"), ("./app/calc/", "app/calc"),
                               ("./app/calc/", "./app/calc/")):
            with self.subTest(saved=saved, current=current):
                form = acceptance.canonical(mutant(1, file="calc/gone.py", tree="app/calc/gone.py"),
                                            context(sources=self.sources(dest=saved)), self.GONE)
                self.assertEqual(form["source"]["dest"], saved)
                found = acceptance.digest_of(form)
                self.entry = {"id": acceptance.entry_id(found), "digest": found, "fingerprint": form}
                self.assertTrue(self.stale(sources=self.sources(dest=current)))
                self.assertFalse(self.stale(sources=self.sources(dest=current, exclude=["gone.py"])))

    def test_one_condition_taken_away(self):
        cases = {
            "a diff (edge 6)": dict(mode="diff"),
            "targets (edge 6)": dict(mode="targets"),
            "data not complete (edge 6)": dict(complete=False),
            "another working directory": dict(workdir="other"),
            "another repository at the same dest": dict(sources=self.sources(repo="../../other")),
            "the file still in the snapshot (edge 8)": dict(origins=dict(ORIGINS, **self.GONE)),
            "the file excluded by its name in the source (edge 9)": dict(sources=self.sources(exclude=["gone.py"])),
            "the tool gave a mutant of the file (edge 9)": dict(files=("calc/core.py", "calc/gone.py")),
        }
        for name, changes in cases.items():
            with self.subTest(name):
                self.assertFalse(self.stale(**changes))
        with self.subTest("no snapshot-files.json: the snapshot is not known"):
            self.runs.run("demo-no-origins", "finished", [mutant(2)], context())
            (self.runs.config.runs_dir / "demo-no-origins" / acceptance.SNAPSHOT_FILES).unlink()
            found = acceptance.stale(acceptance.resolve(self.runs.config, "demo-no-origins"), [self.entry],
                                     ("calc/core.py",), True)
            self.assertNotIn(self.entry["id"], found)

    def test_an_exclude_of_the_path_with_its_dest_excludes_nothing(self):
        # the name in the source is the path without `dest`: a pattern of the whole path names no file of it
        self.assertTrue(self.stale(sources=self.sources(exclude=["app/calc/gone.py"])))

    def test_a_group_only_when_every_part_was_full(self):
        for modes, expected in ((("full", "full"), True), (("full", "targets"), False)):
            with self.subTest(modes=modes):
                group_id = "demo-g-" + "-".join(modes)
                self.runs.group(group_id, [("finished", [mutant(2)], mode) for mode in modes])
                found = acceptance.stale(acceptance.resolve(self.runs.config, group_id), [self.entry],
                                         ["calc/core.py"], True)
                self.assertEqual(self.entry["id"] in found, expected)

    def test_a_stale_entry_hides_nothing(self):
        matching = acceptance.match([("2", "Survived", None)], [self.entry], stale=[self.entry["id"]])
        self.assertEqual((matching.entries[self.entry["id"]], matching.mutants["2"].cls), ("stale", "review"))
