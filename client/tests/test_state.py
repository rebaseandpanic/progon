"""Incremental state kept per (project, kind): into the next snapshot, and back after a run with a report.

The core treats a state file as opaque bytes, so the files here are plain
bytes; the mutation report is the real gomutants report of tests/samples/go-mutation.
"""

import errno
import fcntl
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, group, images, model, resume, script, state, store
from progon.adapters.base import STATE_FAILED, STATE_OK, Adapter
from progon.adapters.cosmic_ray import STATE_TREE, CosmicRayAdapter
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.stryker_js import INCREMENTAL, StrykerJsAdapter
from progon.config import Config
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_USAGE, ProgonError
from progon.orchestrate import _keep_state, prepare
from progon.profile import load_profile
from progon.snapshot import copy_checked, refuse_secret, secret_of

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"

def _killed_cache():
    """A real gomutants cache (fixtures/mutation/state) with only its KILLED outcomes: what the client sends of it
    unchanged (nothing to drop), so the bytes that reach the snapshot are these."""
    document = json.loads((FIXTURES / "state" / "gomutants-cache.json").read_text())
    document["entries"] = [e for e in document["entries"] if e["status"] == "KILLED"]
    return json.dumps(document).encode()


CACHE = _killed_cache()

PROFILE = """
schema = 1
root = "repo"

[defaults]
adapter = "gomutants"
image = "golang:1.27"

[kind.mutation]

[kind.plain]
incremental = false

[kind.history]
incremental = false
git_history = true
"""


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def assert_context(test, run_dir, tool):
    """A mutation run's context and snapshot-files.json: the source's one file, never the restored state (it is put
    into the snapshot by the run, not copied from a source)."""
    plan = store.read_json(run_dir / "plan.json")
    test.assertEqual((plan["context"]["kind"], plan["context"]["tool"]), ("mutation", tool))
    test.assertEqual(store.read_json(run_dir / "snapshot-files.json"), {"go.mod": [[0, "go.mod"]]})


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        repo = self.directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "go.mod").write_text("module example.com/demo\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        self.profile_file = self.directory / "demo.toml"
        self.profile_file.write_text(textwrap.dedent(PROFILE))
        self.config = Config([], None, None, "owner", self.directory / "home", [], None, "environment")
        kept = state.directory(self.config.home, "demo", "mutation")
        kept.mkdir(parents=True)
        (kept / "gomutants-cache.json").write_bytes(CACHE)

    def prepare(self, kind, baseline=True, **options):
        """A full run with --baseline (the one kind of run that uses state), or with baseline=False any other."""
        profile = load_profile(self.profile_file, kind)
        adapter = GomutantsAdapter()
        selection = dict(adapter.parse_narrowing([], profile), **({"baseline": True} if baseline else {}))
        run_dir = prepare(self.config, profile, adapter, selection, options)
        return run_dir, (run_dir / "src" / script.SCRIPT_DIR / state.SNAPSHOT_DIR / "gomutants-cache.json")

    def test_kept_state_goes_into_the_snapshot(self):
        run_dir, placed = self.prepare("mutation")
        self.assertEqual(placed.read_bytes(), CACHE)
        plan = store.read_json(run_dir / "plan.json")
        self.assertEqual(plan["state"]["restored"], ["gomutants-cache.json"])
        assert_context(self, run_dir, "gomutants")

    def test_fresh_run_leaves_kept_state_out(self):
        run_dir, placed = self.prepare("mutation", fresh=True)
        self.assertFalse(placed.exists())
        plan = store.read_json(run_dir / "plan.json")
        self.assertEqual((plan["state"]["files"], plan["state"]["restored"]), (["gomutants-cache.json"], []))
        assert_context(self, run_dir, "gomutants")  # nothing restored

    def test_a_run_without_baseline_keeps_no_state(self):
        run_dir, placed = self.prepare("mutation", baseline=False)
        self.assertFalse(placed.exists())
        self.assertEqual(store.read_json(run_dir / "plan.json")["state"]["files"], [])

    def test_interrupted_diff_restores_only_supported_results_for_the_same_execution(self):
        source, _ = self.prepare("mutation", baseline=False)
        plan = store.read_json(source / "plan.json")
        filename = "gomutants-cache.json"
        adapter = GomutantsAdapter()
        results = source / "results"
        native = results / state.RESULTS_DIR / filename
        native.parent.mkdir(parents=True)
        document = json.loads((FIXTURES / "state" / filename).read_text())
        native.write_text(json.dumps(document))
        manifest = results / state.MANIFEST_DIR / (filename + ".txt")
        manifest.parent.mkdir(parents=True)
        manifest.write_text("file\n")
        from progon.adapters.gomutants import read_cache
        mutants = read_cache(native, "")["mutants"]
        survivor = next(m for m in mutants if m["status"] == "Survived")
        report = model.new_report({})
        stage = model.new_stage("test", "fail", "timeout")
        stage["timeout"] = True
        report["stages"].append(stage)
        report["mutation"] = model.new_mutation("gomutants", [survivor], model.PARTIAL, "per-mutant")
        image = "sha256:" + "a" * 64
        outcome = {"results_whole": True, "resume_image": image}
        for field, value in (("results_whole", False), ("resume_image", None)):
            with self.subTest(unverified=field):
                resume.keep(report, source, plan, adapter, dict(outcome, **{field: value}))
                self.assertNotIn("resume", report["meta"])
        for field, value in (("unreadable", 1), ("unbound_signal", True), ("unbound_oom", True)):
            with self.subTest(unverified=field):
                unverified = dict(report, mutation=dict(report["mutation"], **{field: value}))
                resume.keep(unverified, source, plan, adapter, outcome)
                self.assertNotIn("resume", report["meta"])
        self.assertFalse((results / resume.DIRECTORY).exists())
        resume.keep(report, source, plan, adapter, outcome)
        model.write_report(source / "report.json", report)

        same, _ = self.prepare("mutation", baseline=False, timeout=3600)
        target = same / "retry"
        retry = store.read_json(same / "plan.json")
        self.assertEqual(resume.restore(same, retry, image, target), [filename])
        self.assertEqual([m["id"] for m in read_cache(target / filename, "")["mutants"]], [survivor["id"]])
        self.assertEqual(resume.restore(same, retry, "sha256:" + "b" * 64, same / "other-image"), [])
        fresh, _ = self.prepare("mutation", baseline=False, fresh=True)
        self.assertEqual(resume.restore(fresh, store.read_json(fresh / "plan.json"), image, fresh / "retry"), [])
        narrowed, _ = self.prepare("mutation", baseline=False, narrowing=["./..."])
        self.assertEqual(resume.restore(narrowed, store.read_json(narrowed / "plan.json"), image, narrowed / "retry"),
                         [])
        (self.directory / "repo" / "go.mod").write_text("module example.com/changed\n")
        changed, _ = self.prepare("mutation", baseline=False)
        self.assertEqual(resume.restore(changed, store.read_json(changed / "plan.json"), image, changed / "retry"), [])

    def test_exact_checkpoint_distinguishes_each_selection_input(self):
        profile = load_profile(self.profile_file, "mutation")
        run, _ = self.prepare("mutation", baseline=False)
        src = run / "src"
        selection = {"mode": "diff", "targets": ["./a"], "lines": {"a/a.go": [[2, 4]]},
                     "since": {"ref": "main", "base": "previous"}}
        exact, scope, _ = resume.source_keys(src, profile, selection, (), selection)
        for field, value in (("mode", "full"), ("targets", ["./b"]), ("lines", {"a/a.go": [[2, 3]]}),
                             ("since", {"ref": "main", "base": "different"})):
            with self.subTest(field=field):
                changed = dict(selection, **{field: value})
                changed_key, same_scope, _ = resume.source_keys(src, profile, changed, (), selection)
                self.assertNotEqual(changed_key, exact)
                self.assertEqual(same_scope, scope)

    def test_exact_retry_skips_oversized_and_unreadable_checkpoints(self):
        run, _ = self.prepare("mutation", baseline=False)
        plan = store.read_json(run / "plan.json")
        filename = "gomutants-cache.json"
        image = "sha256:" + "a" * 64

        def candidate(name, measured):
            previous = store.create_run_dir(self.config.runs_dir, name)
            checkpoint = previous / "results" / resume.DIRECTORY
            checkpoint.mkdir(parents=True)
            report = model.new_report({})
            report["meta"]["resume"] = {"key": [plan["resume"]["source"], image], "measured": measured}
            model.write_report(previous / "report.json", report)
            return checkpoint / filename

        candidate("valid", 1).write_bytes(CACHE)
        candidate("oversized", 2).write_bytes(CACHE + b"\n")
        candidate("unreadable", 3).symlink_to("missing-file")

        rename = Path.rename

        def rename_within_run_mount(source, destination):
            if not source.is_relative_to(run):
                raise OSError(errno.EXDEV, "the run directory is on a different filesystem")
            return rename(source, destination)

        target = run / "retry"
        with mock.patch.object(tempfile, "tempdir", str(self.directory)), \
                mock.patch.object(Path, "rename", rename_within_run_mount):
            self.assertEqual(resume.restore(run, plan, image, target, max_bytes=len(CACHE)), [filename])
        self.assertEqual((target / filename).read_bytes(), CACHE)

        no_room = run / "no-room"
        with self.assertRaises(state.TooLarge):
            resume.restore(run, plan, image, no_room, max_bytes=len(CACHE) - 1)
        self.assertFalse(no_room.exists())

        credentials = self.directory / "credentials"
        credentials.write_text("test data")
        os.link(credentials, candidate("configured-secret", 4))
        refused = run / "refused"
        with self.assertRaises(ProgonError) as error:
            resume.restore(run, plan, image, refused, secret=secret_of(credentials, "run.netrc_file"))
        self.assertEqual(error.exception.stage, "config")
        self.assertFalse(refused.exists())

    def test_repartitioned_retry_distinguishes_staging_and_merged_size_from_no_match(self):
        run = store.create_run_dir(self.config.runs_dir, "retry")
        image = "sha256:" + "a" * 64
        plan = {"resume": {"fresh": False, "source": "retry", "scope": "all", "files": [INCREMENTAL]},
                "selection": {"targets": ["app.js"]}}
        adapter = StrykerJsAdapter()

        def candidate(key, line):
            previous = store.create_run_dir(self.config.runs_dir, "%s-%d" % (key, line))
            checkpoint = previous / "results" / resume.DIRECTORY
            checkpoint.mkdir(parents=True)
            mutant = {"id": str(line), "status": "Killed", "mutatorName": "NumberLiteral", "replacement": "0",
                      "location": {"start": {"line": line, "column": 1}, "end": {"line": line, "column": 2}}}
            contents = json.dumps({"files": {"app.js": {"source": "1;\n2;\n", "mutants": [mutant]}}}).encode()
            (checkpoint / INCREMENTAL).write_bytes(contents)
            report = model.new_report({"resume": {"key": [key, image], "scope": ["all", image], "measured": 1}})
            model.write_report(previous / "report.json", report)
            return contents

        left, right = candidate("left", 1), candidate("right", 2)
        default_tmp = self.directory / "default-tmp"
        default_tmp.mkdir()
        mkdir = os.mkdir

        def mkdir_with_full_default_mount(path, *args, **kwargs):
            if Path(path).parent == default_tmp:
                raise OSError(errno.ENOSPC, "no space on the default temporary filesystem")
            return mkdir(path, *args, **kwargs)

        merged = run / "merged"
        with mock.patch.object(tempfile, "tempdir", str(default_tmp)), \
                mock.patch.object(os, "mkdir", side_effect=mkdir_with_full_default_mount):
            self.assertEqual(resume.restore(run, plan, image, merged, adapter=adapter), [INCREMENTAL])
        mutants = json.loads((merged / INCREMENTAL).read_bytes())["files"]["app.js"]["mutants"]
        self.assertEqual({mutant["location"]["start"]["line"] for mutant in mutants}, {1, 2})

        for room in (min(len(left), len(right)) - 1, max(len(left), len(right))):
            with self.subTest(room=room):
                target = run / "refused"
                with self.assertRaises(state.TooLarge):
                    resume.restore(run, plan, image, target, max_bytes=room, adapter=adapter)
                self.assertFalse(target.exists())

        target = run / "unselected"
        unselected = dict(plan, selection={"targets": ["other.js"]})
        self.assertEqual(resume.restore(run, unselected, image, target, max_bytes=max(len(left), len(right)),
                                        adapter=adapter), [])
        self.assertFalse(target.exists())

        exact = candidate("retry", 1)
        fallback = run / "fallback"
        self.assertEqual(resume.restore(run, plan, image, fallback, max_bytes=len(exact), adapter=adapter),
                         [INCREMENTAL])
        self.assertEqual((fallback / INCREMENTAL).read_bytes(), exact)

        blocked = store.create_run_dir(self.config.runs_dir, "blocked")
        (blocked / INCREMENTAL).write_bytes(left)
        report = model.new_report({"resume": {"key": ["previous", image], "scope": ["blocked", image],
                                             "measured": 1}})
        model.write_report(blocked / "report.json", report)
        stat_path = Path.stat

        def search(path, *args, **kwargs):
            if path == blocked / "results" / resume.DIRECTORY:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return stat_path(path, *args, **kwargs)

        blocked_plan = dict(plan, resume=dict(plan["resume"], scope="blocked", source="new-part"))
        with mock.patch.object(Path, "stat", search), self.assertRaises(resume.UnreadableCheckpoint):
            resume.restore(run, blocked_plan, image, run / "blocked", adapter=adapter)
        self.assertFalse((run / "blocked").exists())

    def test_retry_skips_a_checkpoint_with_a_read_error_and_surfaces_a_destination_error(self):
        run, _ = self.prepare("mutation", baseline=False)
        plan = store.read_json(run / "plan.json")
        filename = "gomutants-cache.json"
        image = "sha256:" + "a" * 64
        read_failure = OSError(errno.EIO, "read failed")

        def candidate(key, measured):
            previous = store.create_run_dir(self.config.runs_dir, key)
            checkpoint = previous / "results" / resume.DIRECTORY
            checkpoint.mkdir(parents=True)
            native = checkpoint / filename
            native.write_bytes(CACHE)
            report = model.new_report({"resume": {"key": [plan["resume"]["source"], image], "measured": measured}})
            model.write_report(previous / "report.json", report)
            return native

        candidate("usable", 1)
        unreadable_path = candidate("read-failure", 2)
        unreadable = unreadable_path.stat().st_ino
        fdopen = os.fdopen

        def open_source(fd, mode, *args, **kwargs):
            handle = fdopen(fd, mode, *args, **kwargs)
            if mode == "rb" and os.fstat(fd).st_ino == unreadable:
                handle.read = mock.Mock(side_effect=read_failure)
            return handle

        target = run / "retry"
        with mock.patch.object(os, "fdopen", side_effect=open_source):
            with self.assertRaises(ProgonError) as error:
                copy_checked(unreadable_path, run / "copy", None, "is a checkpoint source")
            self.assertEqual(error.exception.stage, "snapshot")
            self.assertIn(str(unreadable_path), error.exception.reason)
            self.assertEqual(resume.restore(run, plan, image, target), [filename])
        self.assertEqual((target / filename).read_bytes(), CACHE)

        os_open = os.open
        write_failure = PermissionError(errno.EACCES, "destination is not writable")

        def open_destination(path, flags, *args, **kwargs):
            if flags & os.O_WRONLY and Path(path).name == filename:
                raise write_failure
            return os_open(path, flags, *args, **kwargs)

        target = run / "destination-failure"
        with mock.patch.object(os, "open", side_effect=open_destination), self.assertRaises(PermissionError) as error:
            resume.restore(run, plan, image, target)
        self.assertIs(error.exception, write_failure)
        self.assertFalse(target.exists())

    def test_unreadable_checkpoint_is_reported_only_for_a_matching_execution(self):
        run, _ = self.prepare("mutation", baseline=False)
        plan = store.read_json(run / "plan.json")
        previous = store.create_run_dir(self.config.runs_dir, "unreadable")
        checkpoint = previous / "results" / resume.DIRECTORY
        checkpoint.mkdir(parents=True)
        (checkpoint / "gomutants-cache.json").symlink_to("missing-file")
        image = "sha256:" + "a" * 64
        report = model.new_report({"resume": {"key": [plan["resume"]["source"], image], "measured": 1}})
        model.write_report(previous / "report.json", report)
        target = run / "retry"
        changed_image = "sha256:" + "b" * 64
        self.assertEqual(resume.restore(run, plan, changed_image, target), [])

        with self.assertRaises(ProgonError) as unreadable:
            resume.restore(run, plan, image, target)
        self.assertIsInstance(unreadable.exception, resume.UnreadableCheckpoint)
        self.assertFalse(target.exists())

        stat_path, is_dir = Path.stat, Path.is_dir

        def search(path, *args, **kwargs):
            if path == checkpoint:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return stat_path(path, *args, **kwargs)

        # Python 3.14's type predicate hides the same permission error that stat reports.
        def is_dir_314(path, *args, **kwargs):
            return path != checkpoint and is_dir(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", search), mock.patch.object(Path, "is_dir", is_dir_314):
            self.assertEqual(resume.restore(run, plan, changed_image, target), [])
            with self.assertRaises(resume.UnreadableCheckpoint):
                resume.restore(run, plan, image, target)
        self.assertFalse(target.exists())

    def test_retry_ignores_damaged_metadata_and_uses_the_most_measured_eligible_checkpoint(self):
        run = store.create_run_dir(self.config.runs_dir, "retry")
        filename = "cache.json"
        image = "sha256:" + "a" * 64
        plan = {"resume": {"fresh": False, "source": "retry", "files": [filename]}}

        def candidate(key, data):
            previous = store.create_run_dir(self.config.runs_dir, key)
            checkpoint = previous / "results" / resume.DIRECTORY
            checkpoint.mkdir(parents=True)
            (checkpoint / filename).write_text(key)
            (previous / "report.json").write_text(data)
            return previous

        def metadata(source="retry", **fields):
            return {"resume": dict(key=[source, image], **fields)}

        bad_json = candidate("bad-json", "{")
        bad_group = candidate("bad-group", json.dumps(model.new_report(metadata(measured=90, group=["invalid"]))))
        # This part kept a checkpoint before its report lost its result sections. Its retry metadata still
        # identifies the interruption, so the finished sibling's checkpoint is eligible.
        partial = candidate("group-p1", json.dumps({"schema": model.SCHEMA, "meta": metadata(
            source="other-part", measured=1, group="group", complete=False)}))
        complete = candidate("group-p2", json.dumps(model.new_report(metadata(
            measured=4, group="group", complete=True))))
        fewer_results = candidate("other", json.dumps(model.new_report(metadata(measured=2))))
        iterdir = Path.iterdir

        def ordered(path):
            if path == self.config.runs_dir:
                return iter((run, bad_json, bad_group, partial, fewer_results, complete))
            return iterdir(path)

        target = run / "restored"
        with mock.patch.object(Path, "iterdir", ordered):
            self.assertEqual(resume.restore(run, plan, image, target), [filename])
            # A shared scope alone does not require the merge path when the eligible checkpoints are exact.
            scoped_plan = dict(plan, resume=dict(plan["resume"], scope="pool"))
            scoped_target = run / "restored-with-scope"
            self.assertEqual(resume.restore(run, scoped_plan, image, scoped_target, adapter=StrykerJsAdapter()),
                             [filename])
        self.assertEqual((target / filename).read_text(), complete.name)
        self.assertEqual((scoped_target / filename).read_text(), complete.name)

    def test_completed_part_is_restored_only_if_its_group_was_interrupted(self):
        from progon.adapters.gomutants import read_cache

        complete, _ = self.prepare("mutation", baseline=False)
        next_run, _ = self.prepare("mutation", baseline=False)
        plan = store.read_json(next_run / "plan.json")
        filename = "gomutants-cache.json"
        image = "sha256:" + "a" * 64
        completed_plan = store.read_json(complete / "plan.json")
        completed_plan["group"] = {"id": "group", "part": 1, "parts": 2}
        native = complete / "results" / state.RESULTS_DIR / filename
        native.parent.mkdir(parents=True)
        native.write_bytes(CACHE)
        manifest = complete / "results" / state.MANIFEST_DIR / (filename + ".txt")
        manifest.parent.mkdir(parents=True)
        manifest.write_text("file\n")
        report = model.new_report({})
        report["mutation"] = model.new_mutation("gomutants", read_cache(native, "")["mutants"],
                                               model.COMPLETE, "per-mutant")
        resume.keep(report, complete, completed_plan, GomutantsAdapter(),
                    {"results_whole": True, "resume_image": image})
        self.assertTrue(report["meta"]["resume"]["complete"])
        self.assertEqual(report["meta"]["resume"]["parts"], 2)
        model.write_report(complete / "report.json", report)
        self.assertEqual(resume.restore(next_run, plan, image, next_run / "retry-finished"), [])

        interrupted = self.config.runs_dir / "group-p2"
        interrupted.mkdir()
        for field, value in (("timeout", True), ("cancelled", True), ("cause", "mutation_budget_exceeded")):
            with self.subTest(field=field):
                stage = model.new_stage("test", "fail", "interrupted")
                stage[field] = value
                sibling = model.new_report({})
                sibling["stages"].append(stage)
                model.write_report(interrupted / "report.json", sibling)
                target = next_run / ("retry-" + field)
                self.assertEqual(resume.restore(next_run, plan, image, target), [filename])
                self.assertEqual((target / filename).read_bytes(), CACHE)

    def test_independent_mutation_retries_restore_only_the_interrupted_parts_checkpoint(self):
        from progon.adapters.gomutants import read_cache

        other_repo = self.directory / "other-repo"
        other_repo.mkdir()
        git(other_repo, "init", "-q")
        (other_repo / "go.mod").write_text("module example.com/other\n")
        other_profile = self.directory / "other.toml"
        other_profile.write_text(PROFILE.replace('root = "repo"', 'root = "other-repo"'))
        adapter = GomutantsAdapter()
        filename = "gomutants-cache.json"
        image = "sha256:" + "a" * 64

        def part(profile_path):
            profile = load_profile(profile_path, "mutation")
            return group.RunSpec(profile, adapter, adapter.parse_narrowing([], profile), {})

        def finish(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            results = run_dir / "results"
            native = results / state.RESULTS_DIR / filename
            native.parent.mkdir(parents=True)
            native.write_bytes(CACHE)
            manifest = results / state.MANIFEST_DIR / (filename + ".txt")
            manifest.parent.mkdir(parents=True)
            manifest.write_text("file\n")
            report = model.new_report({"project": plan["project"], "kind": plan["kind"]})
            interrupted = plan["project"] == "demo"
            if interrupted:
                report["stages"].append(dict(model.new_stage("test", "fail"), timeout=True))
            report["mutation"] = model.new_mutation("gomutants", read_cache(native, "")["mutants"],
                                                   model.PARTIAL if interrupted else model.COMPLETE, "per-mutant")
            resume.keep(report, run_dir, plan, adapter, {"results_whole": True, "resume_image": image})
            model.write_report(run_dir / "report.json", report)
            store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish):
            group.create_independent(self.config, [part(self.profile_file), part(other_profile)])

        restored = {}

        def retry(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            target = run_dir / "checkpoint"
            restored[plan["project"]] = {name: (target / name).read_bytes() for name in
                                         resume.restore(run_dir, plan, image, target, adapter=adapter)}

        with mock.patch("progon.orchestrate.start_background", side_effect=retry):
            group.create_independent(self.config, [part(other_profile), part(self.profile_file)])

        self.assertEqual(restored, {"demo": {filename: CACHE}, "other": {}})

    def test_exact_gomutants_retry_preserves_its_checkpoint_before_implicit_splitting(self):
        project = self.directory / "repo"
        for package in ("a", "b", "c"):
            directory = project / package
            directory.mkdir()
            (directory / "calc.go").write_text("package " + package + "\n")
        previous, _ = self.prepare("mutation", baseline=False, work={"basis": "default", "weight": 2})
        original = store.read_json(previous / "plan.json")
        checkpoint = previous / "results" / resume.DIRECTORY
        checkpoint.mkdir(parents=True)
        (checkpoint / "gomutants-cache.json").write_bytes(CACHE)
        report = model.new_report({"project": "demo", "kind": "mutation", "seconds": 900})
        report["meta"]["resume"] = {"planning": original["resume"]["planning"]}
        stage = model.new_stage("test", "fail", "timeout")
        stage["timeout"] = True
        report["stages"].append(stage)
        report["mutation"] = model.new_mutation("gomutants", [
            model.new_mutant("a", "a/calc.go", "m", "Killed", 1),
        ], model.PARTIAL, "per-mutant", plan_size=4, unlisted=3)
        model.write_report(previous / "report.json", report)
        profile = load_profile(self.profile_file, "mutation")
        adapter = GomutantsAdapter()

        def plan(options):
            selection = adapter.parse_narrowing([], profile)
            return cli._plan(self.config, profile, adapter, selection, options, [], None)

        self.assertFalse(plan({}).grouped)
        self.assertEqual(len(plan({"split": "auto"}).selections), 3)
        self.assertTrue(plan({"fresh": True}).grouped)
        report["meta"]["resume"]["parts"] = 2
        model.write_report(previous / "report.json", report)
        self.assertEqual(len(plan({}).selections), 2)
        (project / "a" / "calc.go").write_text("package a // changed\n")
        self.assertTrue(plan({}).grouped)

    def completed_checkpoint(self, profile, group_id="saved"):
        from progon.adapters.gomutants import read_cache

        adapter = GomutantsAdapter()
        scope = adapter.parse_narrowing([], profile)
        group = {"id": group_id, "part": 1, "parts": 2}
        (Path(self.config.groups_dir) / group["id"]).mkdir(parents=True)
        part = prepare(
            self.config, profile, adapter, dict(scope, targets=["./a"]), {"resume_scope": scope},
            run_id=group_id + "-p1", group=group)
        native = part / "results" / state.RESULTS_DIR / "gomutants-cache.json"
        native.parent.mkdir(parents=True)
        native.write_bytes(CACHE)
        manifest = part / "results" / state.MANIFEST_DIR / (native.name + ".txt")
        manifest.parent.mkdir(parents=True)
        manifest.write_text("file\n")
        plan = store.read_json(part / "plan.json")
        report = model.new_report({"project": "demo", "kind": "mutation"})
        report["mutation"] = model.new_mutation("gomutants", read_cache(native, "")["mutants"],
                                               model.COMPLETE, "per-mutant")
        image = "sha256:" + "a" * 64
        resume.keep(report, part, plan, adapter, {"results_whole": True, "resume_image": image})
        model.write_report(part / "report.json", report)
        self.assertTrue((part / resume.COMPLETED_PART / native.name).is_file())
        return scope, plan, image

    def test_completed_checkpoint_preserves_partition_after_a_sibling_fails_before_measuring(self):
        for package in ("a", "b", "c"):
            directory = self.directory / "repo" / package
            directory.mkdir()
            (directory / "calc.go").write_text("package " + package + "\n")
        profile = load_profile(self.profile_file, "mutation")
        scope, saved_plan, image = self.completed_checkpoint(profile)
        adapter = GomutantsAdapter()

        def plan(options):
            return cli._plan(self.config, profile, adapter, dict(scope), options, [], None)

        sibling = self.config.runs_dir / "saved-p2"
        sibling.mkdir()
        self.assertFalse(plan({}).grouped)
        for stage in (dict(model.new_stage("test", "fail"), timeout=True),
                      model.new_stage("upload", "fail")):
            with self.subTest(stage=stage["name"]):
                report = model.new_report({})
                report["stages"].append(stage)
                model.write_report(sibling / "report.json", report)
                self.assertEqual(len(plan({}).selections), 2)
                self.assertFalse(plan({"fresh": True}).grouped)
                retry = store.create_run_dir(self.config.runs_dir, "retry-" + stage["name"])
                self.assertEqual(resume.restore(retry, saved_plan, image, retry / "kept"), ["gomutants-cache.json"])

    def test_planning_and_restore_can_use_a_completed_checkpoint_with_unsearchable_results(self):
        from progon.snapshot import snapshot_files

        profile = load_profile(self.profile_file, "mutation")
        scope, saved_plan, image = self.completed_checkpoint(profile)
        sibling = store.create_run_dir(self.config.runs_dir, "saved-p2")
        failed = model.new_report({})
        failed["stages"].append(model.new_stage("test", "fail"))
        model.write_report(sibling / "report.json", failed)
        unrelated = store.create_run_dir(self.config.runs_dir, "zzz-unsearchable") / "results" / resume.DIRECTORY
        completed = self.config.runs_dir / "saved-p1" / "results" / resume.DIRECTORY
        stat_path = Path.stat

        def search(path, *args, **kwargs):
            if path in (unrelated, completed):
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return stat_path(path, *args, **kwargs)

        retry = store.create_run_dir(self.config.runs_dir, "retry-unsearchable")
        target = retry / "kept"
        with mock.patch.object(Path, "stat", search):
            self.assertEqual(resume.previous_partition(self.config, profile, scope, snapshot_files(profile.sources),
                                                       []), 2)
            self.assertEqual(resume.restore(retry, saved_plan, image, target), ["gomutants-cache.json"])
        self.assertEqual((target / "gomutants-cache.json").read_bytes(), CACHE)

    def test_planning_and_restore_skip_a_deeply_nested_cached_report(self):
        from progon.snapshot import snapshot_files

        profile = load_profile(self.profile_file, "mutation")
        scope, saved_plan, image = self.completed_checkpoint(profile)
        sibling = store.create_run_dir(self.config.runs_dir, "saved-p2")
        failed = model.new_report({})
        failed["stages"].append(dict(model.new_stage("test", "fail"), timeout=True))
        model.write_report(sibling / "report.json", failed)
        healthy = self.config.runs_dir / "saved-p1" / "report.json"
        store.write_json(healthy, {"meta": model.read_report(healthy)["meta"]})
        damaged = store.create_run_dir(self.config.runs_dir, "zzz-damaged")
        (damaged / "results" / resume.DIRECTORY).mkdir(parents=True)
        (damaged / "report.json").write_text('{"meta":' + "[" * 10000 + "0" + "]" * 10000 + "}")
        retry = store.create_run_dir(self.config.runs_dir, "retry")
        target = retry / "kept"

        with self.subTest(operation="keep partition"):
            self.assertEqual(resume.previous_partition(self.config, profile, scope, snapshot_files(profile.sources),
                                                       []), 2)
        with self.subTest(operation="restore checkpoint"):
            self.assertEqual(resume.restore(retry, saved_plan, image, target), ["gomutants-cache.json"])
            self.assertEqual((target / "gomutants-cache.json").read_bytes(), CACHE)

    def test_partition_skips_checkpoints_with_different_build_inputs_or_git_history(self):
        from progon.snapshot import snapshot_files

        git(self.directory, "init", "-q")
        (self.directory / "repo" / "calc.go").write_text("package demo\n")
        dockerfile = images.directory_of(self.profile_file) / "local" / "Dockerfile"
        dockerfile.parent.mkdir(parents=True)
        original = "FROM golang:1.27\nRUN echo setup\n"
        dockerfile.write_text(original)

        def profile():
            return cli._resolve(self.config, "demo", "mutation", {"profile": str(self.profile_file)}, [])[0]

        variants = {
            "image": PROFILE.replace('image = "golang:1.27"', 'image_build = "local"'),
            "history": PROFILE.replace('[kind.mutation]', '[kind.mutation]\ngit_history = true'),
        }
        for variant, configuration in variants.items():
            with self.subTest(changed=variant):
                self.profile_file.write_text(configuration)
                group = "saved-" + variant
                scope, saved_plan, _ = self.completed_checkpoint(profile(), group)
                sibling = store.create_run_dir(self.config.runs_dir, group + "-p2")
                report = model.new_report({})
                report["stages"].append(dict(model.new_stage("test", "fail"), cancelled=True))
                model.write_report(sibling / "report.json", report)

                current = profile()
                files = snapshot_files(current.sources)
                self.assertEqual(resume.previous_partition(self.config, current, scope, files, []), 2)
                if variant == "image":
                    dockerfile.write_text(original + "RUN echo changed\n")
                else:
                    git(self.directory / "repo", "commit", "--allow-empty", "-qm", "history changed without a source change")
                self.assertIsNone(resume.previous_partition(self.config, profile(), scope, files, []))

                if variant == "history":
                    src = self.config.runs_dir / (group + "-p1") / "src"
                    # The snapshot's planning identity describes the history it carries even after HEAD advances.
                    _, _, planning = resume.source_keys(src, current, saved_plan["selection"], (), scope)
                    self.assertEqual(planning, saved_plan["resume"]["planning"])

    def runs(self):
        return set(self.config.runs_dir.iterdir()) if self.config.runs_dir.exists() else set()

    def refused(self, kind="plain", **options):
        before = self.runs()
        with self.assertRaises(ProgonError) as caught:
            self.prepare(kind, **options)
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), ("config", EXIT_USAGE))
        self.assertEqual(self.runs(), before)  # nothing of the refused run is left
        return caught.exception.reason

    def test_the_configured_netrc_file_never_goes_into_the_snapshot(self):
        # The netrc goes to the VM as a secret only; a copy in the sources would bypass that, under any name.
        repo = self.directory / "repo"
        (repo / "secrets").mkdir()
        (repo / "secrets" / "ci.netrc").write_text("machine git.example login ci password tracked\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a tracked netrc")
        (repo / "credentials.netrc").write_text("machine git.example login me password untracked\n")
        (self.directory / "alias").symlink_to(repo, target_is_directory=True)
        outside = self.directory / "outside.netrc"
        outside.write_text("machine git.example login me password linked\n")
        os.link(outside, repo / "notes.txt")  # the same file under a name nobody would take for a netrc
        for netrc, name in ((repo / "credentials.netrc", "credentials.netrc"),
                            (repo / "secrets" / "ci.netrc", "secrets/ci.netrc"),
                            (self.directory / "alias" / "credentials.netrc", "credentials.netrc"),
                            (outside, "notes.txt")):
            with self.subTest(netrc=netrc):
                self.config.netrc_file = str(netrc)
                self.assertEqual(self.refused(), "run.netrc_file %s is the file %s of the source tree %s, so it would "
                                                 "be uploaded with the snapshot; move it out of the tree, or git-ignore "
                                                 "or exclude it" % (netrc, name, repo))
                # The early check of a run and of `progon check` finds the same file.
                profile = load_profile(self.profile_file, "plain")
                with self.assertRaises(ProgonError):
                    refuse_secret(profile.sources, secret_of(str(netrc), "run.netrc_file"))

    def test_a_netrc_file_the_snapshot_does_not_take_is_accepted(self):
        repo = self.directory / "repo"
        (repo / ".gitignore").write_text("ignored.netrc\n")
        secret = b"machine git.example login me password never-uploaded\n"
        for netrc in (repo / "ignored.netrc", self.directory / "outside.netrc"):
            with self.subTest(netrc=netrc):
                Path(netrc).write_bytes(secret)
                self.config.netrc_file = str(netrc)
                run_dir, _ = self.prepare("plain")
                uploaded = [p for p in (run_dir / "src").rglob("*") if p.is_file() and secret in p.read_bytes()]
                self.assertEqual(uploaded, [])

    def test_a_netrc_file_in_the_history_is_refused_with_git_history_only(self):
        repo = self.directory / "repo"
        (repo / "ci.netrc").write_text("machine git.example login ci password committed-once\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "a netrc, by mistake")
        (repo / ".gitignore").write_text("ci.netrc\n")
        git(repo, "rm", "-q", "--cached", "ci.netrc")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "ignore it")
        copy = self.directory / "copy.netrc"  # the committed content, outside the tree
        copy.write_bytes((repo / "ci.netrc").read_bytes())
        # New credentials at the committed path, now ignored: the snapshot does not take it, the bundle has the path.
        (repo / "ci.netrc").write_text("machine git.example login ci password rotated\n")
        self.config.netrc_file = str(repo / "ci.netrc")
        self.prepare("plain")
        self.assertIn("is in the git history of %s (git_history = true sends that history)" % repo.resolve(),
                      self.refused("history"))
        self.config.netrc_file = str(copy)  # the same content as a commit's blob: the bundle still holds it
        self.assertIn("has its content in the git history of %s" % repo.resolve(), self.refused("history"))
        other = self.directory / "other.netrc"
        other.write_text("machine git.example login ci password never-committed\n")
        self.config.netrc_file = str(other)
        run_dir, _ = self.prepare("history")
        self.assertTrue((run_dir / "src" / script.SCRIPT_DIR / "history.bundle").is_file())

    def test_kept_state_that_is_the_netrc_file_is_refused(self):
        # The kept state goes into the snapshot too: a state file that is the netrc (a hard link) must not.
        kept = state.directory(self.config.home, "demo", "mutation") / "gomutants-cache.json"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        kept.unlink()
        os.link(netrc, kept)
        self.config.netrc_file = str(netrc)
        self.assertIn("is the kept state file %s" % kept, self.refused("mutation"))

    def test_a_netrc_file_whose_identity_cannot_be_read_is_a_configuration_error(self):
        with mock.patch("progon.snapshot.os.stat", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(ProgonError) as caught:
                secret_of(str(self.directory / "netrc"), "run.netrc_file")
        self.assertEqual((caught.exception.stage, caught.exception.reason),
                         ("config", "run.netrc_file %s cannot be checked: Permission denied" % (self.directory / "netrc")))
        self.assertIsNone(secret_of(str(self.directory / "missing"), "run.netrc_file"))  # nothing there to copy

    def test_content_only_in_the_trees_of_merge_commits_is_refused(self):
        # An "evil" merge adds the file, another removes it: no plain commit's diff shows the blob, the bundle has it.
        repo = self.directory / "repo"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login ci password in-a-merge\n")
        git(repo, "branch", "-M", "main")
        for side in ("one", "two"):
            git(repo, "checkout", "-qb", side, "main")
            (repo / ("%s.txt" % side)).write_text(side)
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", side)
        git(repo, "checkout", "-q", "main")
        git(repo, "merge", "-q", "--no-ff", "--no-commit", "one")
        (repo / "creds.txt").write_bytes(netrc.read_bytes())
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "merge one")
        git(repo, "merge", "-q", "--no-ff", "--no-commit", "two")
        git(repo, "rm", "-q", "creds.txt")
        git(repo, "commit", "-qm", "merge two")
        self.config.netrc_file = str(netrc)
        self.assertIn("has its content in the git history of %s" % repo.resolve(), self.refused("history"))

    def test_a_baseline_patch_named_through_a_symlink_is_copied_from_its_target(self):
        patch = self.directory / "change.patch"
        patch.write_text("--- a/go.mod\n+++ b/go.mod\n")
        (self.directory / "link.patch").symlink_to(patch)
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        (self.directory / "netrc-link.patch").symlink_to(netrc)
        self.config.netrc_file = str(netrc)
        run_dir, _ = self.prepare("plain", baseline_without=str(self.directory / "link.patch"))
        self.assertEqual((run_dir / "src" / script.SCRIPT_DIR / "baseline.patch").read_bytes(), patch.read_bytes())
        self.assertIn("is the --baseline-without patch",
                      self.refused(baseline_without=str(self.directory / "netrc-link.patch")))

    def test_since_checks_the_patch_it_sends_not_one_a_line_selection_replaces(self):
        # A base version of a deleted file has the netrc's content. gomutants with a line range gets a synthetic
        # patch made from the checked snapshot, so that run goes on; without the range the git patch, which carries
        # those bytes, would be sent, and the run is refused.
        from progon.cli import _resolve
        repo = self.directory / "repo"
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password in-the-base\n")
        (repo / "calc").mkdir()
        (repo / "calc" / "calc.go").write_text("package calc\n\nfunc A() int { return 1 }\n\n"
                                              "func B() int { return 2 }\n")
        (repo / "creds.txt").write_bytes(netrc.read_bytes())
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        git(repo, "branch", "-M", "main")
        git(repo, "checkout", "-qb", "work")
        (repo / "creds.txt").unlink()
        (repo / "calc" / "calc.go").write_text("package calc\n\nfunc A() int { return 10 }\n\n"
                                              "func B() int { return 20 }\n")
        self.config.netrc_file = str(netrc)
        options = {"since": "main", "profile": str(self.profile_file)}
        _, _, selection, _ = _resolve(self.config, "demo", "mutation", dict(options), ["calc/calc.go:3-3"])
        self.assertTrue(selection.get("lines"))
        with self.assertRaises(ProgonError) as caught:
            _resolve(self.config, "demo", "mutation", dict(options), [])
        self.assertEqual(caught.exception.exit_code, EXIT_USAGE)
        self.assertIn("has its content in creds.txt at the base of --since", caught.exception.reason)

    def test_the_netrc_file_as_the_baseline_patch_is_refused(self):
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        self.config.netrc_file = str(netrc)
        self.assertIn("is the --baseline-without patch", self.refused(baseline_without=str(netrc)))


class DirectoryStateAdapter(GomutantsAdapter):
    """A tool whose incremental state is a directory, as cargo-mutants keeps `mutants.out/`."""

    def state_files(self, profile):
        return ["mutants.out/", "cache.json"]


def tree(directory):
    """{relative path: bytes} of the regular files under `directory`."""
    directory = Path(directory)
    return {p.relative_to(directory).as_posix(): p.read_bytes() for p in sorted(directory.rglob("*")) if p.is_file()}


KEPT_TREE = {"mutants.out/outcomes.json": b'{"outcomes": []}\n', "mutants.out/log/1.log": b"caught\n",
             "cache.json": CACHE}


def write_tree(directory, files):
    for name, data in files.items():
        (Path(directory) / name).parent.mkdir(parents=True, exist_ok=True)
        (Path(directory) / name).write_bytes(data)


def generation(kept, name="mutants.out"):
    """The current generation of a kept directory, as the pointer names it."""
    store = Path(kept) / (name + ".d")
    return store / (store / "current").read_text().split()[0]


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class DirectoryStateTest(unittest.TestCase):
    """A state entry named `name/` is a directory: kept, checked, limited and restored as a tree."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        repo = self.directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "go.mod").write_text("module example.com/demo\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "init")
        self.profile_file = self.directory / "demo.toml"
        self.profile_file.write_text(textwrap.dedent(PROFILE))
        self.config = Config([], None, None, "owner", self.directory / "home", [], None, "environment")
        self.kept = state.directory(self.config.home, "demo", "mutation")
        exported = self.directory / "exported"
        write_tree(exported, KEPT_TREE)
        self.assertEqual(state.save(exported, ["mutants.out/", "cache.json"], self.kept), ["mutants.out/", "cache.json"])

    def prepare(self, **options):
        profile = load_profile(self.profile_file, "mutation")
        adapter = DirectoryStateAdapter()
        run_dir = prepare(self.config, profile, adapter, dict(adapter.parse_narrowing([], profile), baseline=True),
                          options)
        return run_dir, run_dir / "src" / script.SCRIPT_DIR / state.SNAPSHOT_DIR

    def refused(self, stage="config"):
        with self.assertRaises(ProgonError) as caught:
            self.prepare()
        expected = EXIT_USAGE if stage == "config" else EXIT_INFRASTRUCTURE
        self.assertEqual((caught.exception.stage, caught.exception.exit_code), (stage, expected))
        self.assertEqual(list(self.config.runs_dir.iterdir()) if self.config.runs_dir.exists() else [], [])
        return caught.exception.reason

    def save_tree(self, files, refused=None):
        exported = Path(tempfile.mkdtemp(dir=self.directory))
        write_tree(exported, files)
        return state.save(exported, ["mutants.out/"], self.kept, refused)

    def test_a_kept_directory_goes_into_the_snapshot_as_a_tree(self):
        run_dir, placed = self.prepare()
        self.assertEqual(tree(placed), KEPT_TREE)
        plan = store.read_json(run_dir / "plan.json")
        self.assertEqual(plan["state"]["restored"], ["mutants.out/", "cache.json"])
        assert_context(self, run_dir, DirectoryStateAdapter.name)

    def test_restore_keeps_missing_entries_quiet_but_reports_source_probe_failures(self):
        target = self.directory / "restored"
        self.assertEqual(state.restore(self.kept, ["missing.json", "missing/"], target), [])
        self.assertFalse(target.exists())

        lstat, stat = os.lstat, os.stat
        fallback = self.directory / "fallback"
        state.save(self.directory / "exported", ["cache.json", "mutants.out/"], fallback)
        probes = {"cache.json": self.kept / "cache.json", "mutants.out/": self.kept / "mutants.out.d"}
        for name, source in probes.items():
            with self.subTest(name=name):
                def deny_probe(probe):
                    def check(path, *args, **kwargs):
                        if path in (source, str(source)):
                            raise PermissionError(errno.EACCES, "permission denied", str(path))
                        return probe(path, *args, **kwargs)
                    return check

                refused = self.directory / ("restore-" + source.name)
                with mock.patch.object(os, "lstat", side_effect=deny_probe(lstat)), \
                        mock.patch.object(os, "stat", side_effect=deny_probe(stat)):
                    with self.assertRaises(ProgonError) as error:
                        state.restore(self.kept, [name], refused)
                    copied, origins = state.restore_first([self.kept, fallback], [name], target)
                self.assertEqual(error.exception.stage, "snapshot")
                self.assertIn(name.rstrip("/"), error.exception.reason)
                self.assertFalse(refused.exists())
                self.assertEqual(copied, [name])
                self.assertEqual(origins[name], fallback)

    def test_directory_restore_identifies_where_listing_and_stat_fail(self):
        source = generation(self.kept)
        inode = source.stat().st_ino
        listdir, stat = os.listdir, os.stat

        def list_entries(path):
            if isinstance(path, int) and os.fstat(path).st_ino == inode:
                raise OSError(errno.EIO, "cannot list source")
            return listdir(path)

        def stat_entry(path, *args, **kwargs):
            if path == "outcomes.json" and kwargs.get("dir_fd") is not None:
                raise OSError(errno.EIO, "cannot stat entry")
            return stat(path, *args, **kwargs)

        for operation, call, path in (("listdir", list_entries, source),
                                      ("stat", stat_entry, source / "outcomes.json")):
            with self.subTest(operation=operation):
                with mock.patch.object(os, operation, side_effect=call), self.assertRaises(ProgonError) as error:
                    state.restore(self.kept, ["mutants.out/"], self.directory / operation)
                self.assertEqual(error.exception.stage, "snapshot")
                self.assertIn(str(path), error.exception.reason)

    def test_restore_keeps_later_entries_when_an_entry_is_missing_or_disappears(self):
        partial = self.directory / "partial"
        self.assertEqual(state.restore(self.kept, ["missing.json", "cache.json"], partial), ["cache.json"])
        self.assertEqual((partial / "cache.json").read_bytes(), CACHE)

        stat = os.stat

        def disappeared(path, *args, **kwargs):
            if path == "cache.json" and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError(errno.ENOENT, "no such file", path)
            return stat(path, *args, **kwargs)

        restored = self.directory / "restored"
        with mock.patch.object(os, "stat", side_effect=disappeared):
            self.assertEqual(state.restore(self.kept, ["cache.json", "mutants.out/"], restored), ["mutants.out/"])
        self.assertEqual(tree(restored), {name: data for name, data in KEPT_TREE.items() if name != "cache.json"})

    def test_restore_reports_a_source_stat_error_after_an_entry_was_found(self):
        stat = os.stat

        def denied(path, *args, **kwargs):
            if path == "cache.json" and kwargs.get("dir_fd") is not None:
                raise PermissionError(errno.EACCES, "permission denied", path)
            return stat(path, *args, **kwargs)

        with mock.patch.object(os, "stat", side_effect=denied), self.assertRaises(ProgonError) as error:
            state.restore(self.kept, ["cache.json"], self.directory / "refused")
        self.assertEqual(error.exception.stage, "snapshot")
        self.assertIn(str(self.kept / "cache.json"), error.exception.reason)

    def test_restore_reports_a_generation_lookup_failure_under_the_read_lock(self):
        pointer = self.kept / "mutants.out.d" / "current"
        flock, read_text = fcntl.flock, Path.read_text
        read_locked = False

        def lock(fd, operation):
            nonlocal read_locked
            flock(fd, operation)
            if operation == fcntl.LOCK_SH:
                read_locked = True

        def denied(path, *args, **kwargs):
            if path == pointer and read_locked:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return read_text(path, *args, **kwargs)

        with mock.patch.object(fcntl, "flock", side_effect=lock), mock.patch.object(Path, "read_text", denied), \
                self.assertRaises(ProgonError) as error:
            state.restore(self.kept, ["mutants.out/"], self.directory / "refused")
        self.assertEqual(error.exception.stage, "snapshot")
        self.assertIn(str(pointer.parent), error.exception.reason)

    def test_restore_reports_a_failure_opening_the_source_lock(self):
        source_lock = self.kept / "mutants.out.d" / "lock"
        os_open = os.open

        def denied(path, *args, **kwargs):
            if path == source_lock:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return os_open(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=denied), self.assertRaises(ProgonError) as error:
            state.restore(self.kept, ["mutants.out/"], self.directory / "refused")
        self.assertEqual(error.exception.stage, "snapshot")
        self.assertIn(str(source_lock.parent), error.exception.reason)

    def test_the_snapshot_with_a_kept_directory_survives_the_upload_archive(self):
        from progon import archive
        import io
        run_dir, placed = self.prepare()
        packed = io.BytesIO()
        archive.pack(run_dir / "src", packed)
        packed.seek(0)
        archive.unpack(packed, self.directory / "unpacked")
        self.assertEqual(tree(self.directory / "unpacked" / script.SCRIPT_DIR / state.SNAPSHOT_DIR), KEPT_TREE)

    def test_a_file_inside_a_kept_directory_that_is_the_netrc_is_refused(self):
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        inner = generation(self.kept) / "log" / "2.log"
        os.link(netrc, inner)
        self.config.netrc_file = str(netrc)
        self.assertIn("is the kept state file %s" % inner, self.refused())

    def test_a_link_inside_a_kept_directory_is_refused(self):
        netrc = self.directory / "outside.netrc"
        netrc.write_text("machine git.example login me password x\n")
        for link in (generation(self.kept) / "log" / "2.log", generation(self.kept) / "elsewhere"):
            with self.subTest(link=link.name):
                link.symlink_to(netrc if link.name == "2.log" else self.directory, target_is_directory=True)
                reason = self.refused("snapshot")
                self.assertIn("%s is not a regular file or directory" % link, reason)
                self.assertIn("--fresh", reason)
                link.unlink()

    def test_a_kept_file_that_is_a_link_is_refused_not_followed(self):
        kept_file = self.kept / "cache.json"
        inner = self.kept / "inner.json"
        inner.write_bytes(b"{}")
        outside = self.directory / "outside.netrc"
        outside.write_text("machine git.example login me password x\n")
        for target in (inner, outside):
            with self.subTest(target=target.name):
                kept_file.unlink()
                kept_file.symlink_to(target)
                reason = self.refused("snapshot")
                self.assertIn("%s is not a regular file or directory" % kept_file, reason)
        kept_file.unlink()
        kept_file.symlink_to(self.directory / "no-such-file")  # dangling: refused too, not passed over
        self.assertIn(str(kept_file), self.refused("snapshot"))

    def test_a_kept_state_directory_that_is_a_link_is_refused_for_its_files_too(self):
        elsewhere = self.directory / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "cache.json").write_bytes(b"not kept by progon")
        moved = self.directory / "kept-moved"
        os.rename(self.kept, moved)
        self.kept.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(ProgonError) as caught:
            state.restore(self.kept, ["cache.json"], self.directory / "target")
        self.assertIn(str(self.kept), caught.exception.reason)
        self.assertFalse((self.directory / "target" / "cache.json").exists())

    def test_a_link_in_place_of_the_kept_generation_is_refused(self):
        current = generation(self.kept)
        moved = self.directory / "moved"
        os.rename(current, moved)
        current.symlink_to(moved, target_is_directory=True)
        self.assertIn("%s is not a regular file or directory" % current, self.refused("snapshot"))

    def test_kept_state_counts_toward_the_snapshot_limit_and_its_copy_stops_there(self):
        self.profile_file.write_text(textwrap.dedent(PROFILE) + "\n[snapshot]\nmax_mib = 1\n")
        self.save_tree({"mutants.out/a.bin": b"\0" * (700 * 1024), "mutants.out/b.bin": b"\0" * (700 * 1024),
                        "mutants.out/c.bin": b"\0" * (700 * 1024)})
        reason = self.refused("snapshot")
        self.assertIn("snapshot.max_mib=1", reason)
        self.assertIn("kept state", reason)
        target = self.directory / "copy"
        with self.assertRaises(state.TooLarge):
            state.restore(self.kept, ["mutants.out/"], target, max_bytes=1024 * 1024)
        self.assertLessEqual(state.size(target), 1024 * 1024)  # it stopped at the file that went over
        run_dir, placed = self.prepare(fresh=True)  # --fresh sends none of it
        self.assertFalse(placed.exists())

    def test_a_finished_run_replaces_the_whole_kept_directory(self):
        self.assertEqual(self.save_tree({"mutants.out/outcomes.json": b"rewritten\n"}), ["mutants.out/"])
        target = self.directory / "restored"
        self.assertEqual(state.restore(self.kept, ["mutants.out/", "cache.json"], target), ["mutants.out/", "cache.json"])
        # The log of the earlier run is gone with its generation; the file the run did not write stays as it was.
        self.assertEqual(tree(target), {"mutants.out/outcomes.json": b"rewritten\n", "cache.json": CACHE})

    def test_a_save_can_replace_an_unreadable_generation_pointer(self):
        pointer = self.kept / "mutants.out.d" / "current"
        read_text = Path.read_text

        def denied(path, *args, **kwargs):
            if path == pointer:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
            return read_text(path, *args, **kwargs)

        updated = {"mutants.out/outcomes.json": b'{"outcomes": ["new"]}\n'}
        with mock.patch.object(Path, "read_text", denied):
            self.assertEqual(self.save_tree(updated), ["mutants.out/"])
        target = self.directory / "restored"
        self.assertEqual(state.restore(self.kept, ["mutants.out/"], target), ["mutants.out/"])
        self.assertEqual(tree(target), updated)

    def test_the_previous_generation_stays_for_a_reader_and_the_one_before_it_goes(self):
        first = generation(self.kept)
        self.save_tree({"mutants.out/outcomes.json": b"second\n"})
        second = generation(self.kept)
        self.assertTrue(first.is_dir())  # a restore that began before the switch still reads a whole tree
        self.save_tree({"mutants.out/outcomes.json": b"third\n"})
        self.assertFalse(first.exists())
        self.assertEqual(sorted(p.name for p in (self.kept / "mutants.out.d").iterdir()),
                         sorted(["current", state.LOCK, second.name, generation(self.kept).name]))

    def test_no_generation_is_removed_while_a_run_reads_one(self):
        import fcntl
        import threading
        reading = generation(self.kept)
        reader = state._locked(self.kept / "mutants.out.d", fcntl.LOCK_SH)  # a restore in the middle of its copy
        done = threading.Event()

        def publish_twice():
            self.save_tree({"mutants.out/outcomes.json": b"second\n"})
            self.save_tree({"mutants.out/outcomes.json": b"third\n"})
            done.set()

        worker = threading.Thread(target=publish_twice)
        worker.start()
        self.assertFalse(done.wait(1))  # the second publish waits to remove the generation being read
        self.assertTrue((reading / "log" / "1.log").is_file())
        os.close(reader)
        worker.join(30)
        self.assertTrue(done.is_set())
        self.assertFalse(reading.exists())

    def test_a_failed_save_leaves_the_kept_directory_as_it_was(self):
        before = generation(self.kept)
        with mock.patch("progon.state.shutil.copyfileobj", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                self.save_tree({"mutants.out/outcomes.json": b"new\n", "mutants.out/more.json": b"more\n"})
        self.assertEqual(generation(self.kept), before)
        self.assertEqual(sorted(p.name for p in (self.kept / "mutants.out.d").iterdir()), sorted(["current", before.name]))
        target = self.directory / "restored"
        state.restore(self.kept, ["mutants.out/"], target)
        self.assertEqual(tree(target), {k: v for k, v in KEPT_TREE.items() if k != "cache.json"})

    def test_an_exported_tree_with_a_link_is_not_kept(self):
        exported = self.directory / "exported-link"
        write_tree(exported, {"mutants.out/outcomes.json": b"new\n"})
        (exported / "mutants.out" / "link").symlink_to(self.directory / "outside")
        before = generation(self.kept)
        refused = []
        self.assertEqual(state.save(exported, ["mutants.out/"], self.kept, refused), [])
        self.assertEqual(generation(self.kept), before)
        self.assertEqual(len(refused), 1)
        self.assertIn("mutants.out/: %s is not a regular file or directory" % (exported / "mutants.out" / "link"),
                      refused[0])

    def test_a_part_without_its_own_directory_starts_from_the_unsplit_one(self):
        part = state.part_directory(self.kept, {"targets": ["./calc"]})
        copied, source = state.restore_first([part, self.kept], ["mutants.out/"], self.directory / "t")
        self.assertEqual((copied, source), (["mutants.out/"], {"mutants.out/": self.kept}))
        self.assertEqual(tree(self.directory / "t"), {k: v for k, v in KEPT_TREE.items() if k != "cache.json"})

    def test_each_entry_comes_from_the_first_source_that_holds_it(self):
        # A part kept its own cache.json but no directory (refused, or never written): the unsplit one is used for it.
        part = state.part_directory(self.kept, {"targets": ["./calc"]})
        part.mkdir(parents=True)
        (part / "cache.json").write_bytes(b"the part's own\n")
        target = self.directory / "t"
        copied, source = state.restore_first([part, self.kept], ["mutants.out/", "cache.json"], target)
        self.assertEqual((sorted(copied), source), (["cache.json", "mutants.out/"],
                                                    {"mutants.out/": self.kept, "cache.json": part}))
        self.assertEqual(state.describe_origins(source), "mutants.out/ from %s; cache.json from %s" % (self.kept, part))
        self.assertEqual(tree(target), dict({k: v for k, v in KEPT_TREE.items() if k != "cache.json"},
                                            **{"cache.json": b"the part's own\n"}))

    def test_state_names_are_plain_files_or_plain_directories(self):
        profile = load_profile(self.profile_file, "mutation")
        for good in (["mutants.out/"], ["cache.json", "out/"]):
            with self.subTest(good):
                adapter = DirectoryStateAdapter()
                adapter.state_files = lambda p, names=good: names
                self.assertEqual(state.files(adapter, profile, {"baseline": True}), good)
        for bad in ("a/b", "a/b/", "/", "./", "../", "", "a//"):
            with self.subTest(bad):
                adapter = DirectoryStateAdapter()
                adapter.state_files = lambda p, name=bad: [name]
                with self.assertRaises(ValueError):
                    state.files(adapter, profile, {"baseline": True})


class KeepDirectoryStateTest(unittest.TestCase):
    """After the run: a state directory is kept only when all the runner listed of it arrived with the results."""

    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        self.kept = self.run_dir / "home-state"
        self.results = self.run_dir / "results"
        write_tree(self.results / state.RESULTS_DIR, {"mutants.out/outcomes.json": b"from this run\n",
                                                      "other.out/a.json": b"a\n"})
        (self.results / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t0\t2\n")
        self.plan = {"state": {"files": ["mutants.out/", "other.out/", "cache.json"], "dir": str(self.kept),
                               "restored": [], "fresh": False}}
        (self.results / state.RESULTS_DIR / "cache.json").write_bytes(CACHE)
        self.note("cache.json", "file")
        self.listing("mutants.out", ["mutants.out", "mutants.out/outcomes.json"])
        self.listing("other.out", ["other.out", "other.out/a.json"])

    def note(self, name, kind):
        """What the runner writes of a state file it found (state.FILE_TYPES)."""
        manifest = self.results / state.MANIFEST_DIR
        manifest.mkdir(parents=True, exist_ok=True)
        (manifest / (name + ".txt")).write_text(kind + "\n" if kind else "")

    def test_a_state_file_the_run_left_as_a_link_keeps_the_earlier_one_and_says_so_once(self):
        from progon.summary import summary_lines
        self.kept.mkdir()
        (self.kept / "cache.json").write_bytes(b"the earlier cache\n")
        (self.results / state.RESULTS_DIR / "cache.json").unlink()  # the export leaves a link out
        self.note("cache.json", "link")
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        report["mutation"] = {"tool": "t", "mutants": []}
        _keep_state(report, self.run_dir, self.plan, Adapter(), True)
        meta = report["meta"]
        self.assertEqual(meta["state"]["saved"], ["mutants.out/", "other.out/"])
        self.assertEqual(len(meta["state"]["refused"]), 1)
        self.assertIn("cache.json", meta["state"]["refused"][0])
        self.assertIn("symlink", meta["state"]["refused"][0])
        self.assertEqual((self.kept / "cache.json").read_bytes(), b"the earlier cache\n")
        report["meta"].update({"vm": "vm1", "seconds": 1})
        warned = [l for l in summary_lines(report)[0] if l.startswith("WARNING") and "cache.json" in l]
        self.assertEqual(len(warned), 1, warned)

    def test_a_state_file_the_run_did_not_make_is_no_refusal(self):
        (self.results / state.RESULTS_DIR / "cache.json").unlink()
        self.note("cache.json", "")
        meta = self.keep()
        self.assertEqual(meta["state"]["saved"], ["mutants.out/", "other.out/"])
        self.assertNotIn("refused", meta["state"])

    def test_a_state_file_the_export_left_out_or_the_runner_did_not_note_is_refused(self):
        for case, kind in (("left out", "file"), ("not noted", None)):
            with self.subTest(case):
                cache = self.results / state.RESULTS_DIR / "cache.json"
                if case == "left out":
                    cache.unlink(missing_ok=True)
                    self.note("cache.json", kind)
                else:
                    cache.write_bytes(CACHE)
                    (self.results / state.MANIFEST_DIR / "cache.json.txt").unlink()
                meta = self.keep()
                self.assertNotIn("cache.json", meta["state"]["saved"])
                self.assertIn("cache.json", meta["state"]["refused"][0])

    def listing(self, name, lines, errors=""):
        manifest = self.results / state.MANIFEST_DIR
        manifest.mkdir(parents=True, exist_ok=True)
        (manifest / (name + ".txt")).write_bytes(b"".join(os.fsencode(l) + b"\0" for l in lines))
        (manifest / (name + ".err")).write_text(errors)

    def keep(self, stages=(), results_whole=True):
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        report["mutation"] = {"tool": "t", "mutants": []}
        report["stages"] += list(stages)
        _keep_state(report, self.run_dir, self.plan, Adapter(), results_whole)
        return report["meta"]

    def test_a_name_with_a_line_break_the_export_dropped_is_seen(self):
        # `item` and `item<LF>`: one line-based list would show the same lines whether the second arrived or not.
        (self.results / state.RESULTS_DIR / "mutants.out" / "item").write_bytes(b"x")
        self.listing("mutants.out", ["mutants.out", "mutants.out/outcomes.json", "mutants.out/item",
                                     "mutants.out/item\n"])
        meta = self.keep()
        self.assertNotIn("mutants.out/", meta["state"]["saved"])
        self.assertIn("left out 1 of its 4 entries", meta["state"]["refused"][0])
        (self.results / state.RESULTS_DIR / "mutants.out" / "item\n").write_bytes(b"y")
        self.assertIn("mutants.out/", self.keep()["state"]["saved"])

    def test_a_list_cut_off_is_not_trusted(self):
        manifest = self.results / state.MANIFEST_DIR / "mutants.out.txt"
        manifest.write_bytes(manifest.read_bytes() + b"mutants.out/half")
        self.assertIn("cut off", self.keep()["state"]["refused"][0])

    def test_nothing_is_kept_from_results_not_unpacked_whole_or_after_a_timeout_or_a_cancel(self):
        # The unpack may have stopped inside a state file: cache.json is then a part of a file.
        stage = model.new_stage("test", "fail", "run exceeded timeout_seconds=60")
        stage["timeout"] = True
        cancelled = model.new_stage("test", "fail", "cancelled")
        cancelled["cancelled"] = True
        for label, stages, whole in (("not unpacked whole", [], False), ("timeout", [stage], True),
                                     ("cancelled", [cancelled], True)):
            with self.subTest(label):
                meta = self.keep(stages, whole)
                self.assertEqual(meta["state"]["saved"], [])
                self.assertEqual(len(meta["state"]["refused"]), 3)
                self.assertFalse(self.kept.exists())

    def test_trees_that_arrived_whole_are_kept(self):
        meta = self.keep()
        self.assertEqual(meta["state"]["saved"], ["mutants.out/", "other.out/", "cache.json"])
        self.assertNotIn("warnings", meta)

    def test_a_tree_the_export_left_incomplete_is_not_kept_and_the_others_are(self):
        # What the runner saw that the export dropped: a link, a `.netrc`, a file only the runner's uid could read.
        for case, lines, errors in (
                ("dropped", ["mutants.out", "mutants.out/outcomes.json", "mutants.out/link"], ""),
                ("listing failed", ["mutants.out"], "find: 'mutants.out/x': Permission denied\n"),
                ("not listed", None, None)):
            with self.subTest(case):
                if lines is None:
                    for suffix in (".txt", ".err"):
                        (self.results / state.MANIFEST_DIR / ("mutants.out" + suffix)).unlink()
                else:
                    self.listing("mutants.out", lines, errors)
                meta = self.keep()
                self.assertEqual(meta["state"]["saved"], ["other.out/", "cache.json"])
                self.assertEqual(len(meta["state"]["refused"]), 1)
                self.assertTrue(meta["warnings"][-1].startswith("incremental state mutants.out/: not kept"))
                self.assertFalse((self.kept / "mutants.out.d").exists())

    def test_nothing_is_kept_after_a_failed_collection(self):
        meta = self.keep([model.new_stage("collection", "fail", "results: cannot extract the archive")])
        self.assertEqual(meta["state"]["saved"], [])
        self.assertEqual(len(meta["state"]["refused"]), 3)
        self.assertFalse(self.kept.exists())


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class GitHistoryTest(unittest.TestCase):
    def test_bundle_restores_the_history_without_a_git_directory(self):
        from progon import orchestrate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        repo = directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "go.mod").write_text("module example.com/demo\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "first")
        first = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        (repo / "a.txt").write_text("a\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "second")
        bundle = directory / "history.bundle"
        orchestrate.history_bundle(repo, bundle)
        scratch = directory / "scratch"
        scratch.mkdir()
        git(scratch, "init", "-q")
        git(scratch, "fetch", "-q", str(bundle), "HEAD")
        git(scratch, "merge-base", "--is-ancestor", first, "FETCH_HEAD")

    def test_a_link_in_the_history_keeps_its_mode_and_text(self):
        # the bundle holds git objects as they are: a link of a commit is a link (120000) with its text there
        from progon import orchestrate
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        repo = directory / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "a.txt").write_text("a\n")
        os.symlink("a.txt", repo / "alias")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "with a link")
        os.unlink(repo / "alias")
        git(repo, "commit", "-qam", "link gone")
        bundle = directory / "history.bundle"
        orchestrate.history_bundle(repo, bundle)
        scratch = directory / "scratch"
        scratch.mkdir()
        git(scratch, "init", "-q")
        git(scratch, "fetch", "-q", str(bundle), "HEAD")
        listed = subprocess.run(["git", "-C", str(scratch), "ls-tree", "FETCH_HEAD~1", "alias"], capture_output=True,
                                text=True, check=True).stdout
        self.assertEqual(listed.split()[0], "120000")
        text = subprocess.run(["git", "-C", str(scratch), "cat-file", "blob", "FETCH_HEAD~1:alias"],
                              capture_output=True, text=True, check=True).stdout
        self.assertEqual(text, "a.txt")


class KeepStateTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        self.kept = self.run_dir / "home-state"
        self.kept.mkdir()
        (self.kept / "gomutants-cache.json").write_bytes(CACHE)
        progon = self.run_dir / "results" / "progon"
        (progon / "state").mkdir(parents=True)
        (progon / "state" / "gomutants-cache.json").write_bytes(b"cache rewritten by this run\n")
        (progon / "state-manifest").mkdir()
        (progon / "state-manifest" / "gomutants-cache.json.txt").write_text("file\n")  # the runner's note
        self.plan = {"state": {"files": ["gomutants-cache.json"], "dir": str(self.kept),
                               "restored": ["gomutants-cache.json"], "fresh": False}}

    def report(self, test_status, with_report):
        (self.run_dir / "results" / "progon" / "stages.tsv").write_text(
            "test\tstart\t\t1\ntest\t%s\t0\t2\n" % test_status)
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        if with_report:
            report["mutation"] = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})[2]
        return report

    def test_finished_run_with_a_report_replaces_kept_state(self):
        report = self.report("done", with_report=True)
        _keep_state(report, self.run_dir, self.plan, Adapter(), True)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), b"cache rewritten by this run\n")
        self.assertEqual(report["meta"]["state"], {"restored": ["gomutants-cache.json"], "dropped": 0,
                                                   "saved": ["gomutants-cache.json"]})

    def test_run_without_a_report_keeps_the_earlier_state(self):
        report = self.report("done", with_report=False)
        _keep_state(report, self.run_dir, self.plan, Adapter(), True)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), CACHE)
        self.assertEqual(report["meta"]["state"]["saved"], [])

    def test_unfinished_test_stage_keeps_the_earlier_state(self):
        report = self.report("fail", with_report=True)
        _keep_state(report, self.run_dir, self.plan, Adapter(), True)
        self.assertEqual((self.kept / "gomutants-cache.json").read_bytes(), CACHE)

    def test_a_failed_cosmic_ray_baseline_leaves_the_previous_state_without_a_warning(self):
        adapter = CosmicRayAdapter()
        bundle = STATE_TREE + "/"
        earlier = self.run_dir / "earlier"
        shutil.copytree(FIXTURES / "cosmic-ray", earlier / STATE_TREE)
        self.assertEqual(state.save(earlier, [bundle], self.kept), [bundle])
        self.plan["state"].update(files=[bundle], restored=[bundle])

        report = self.report("done", with_report=False)
        tests, _, report["mutation"] = adapter.collect(FIXTURES / "initial-run" / "cosmic-ray", {}, {})
        self.assertTrue(tests)
        report["results"]["tests"] = tests
        _keep_state(report, self.run_dir, self.plan, adapter, True)

        self.assertEqual(report["meta"]["state"]["saved"], [])
        self.assertNotIn("warnings", report["meta"])
        restored = self.run_dir / "restored"
        self.assertEqual(state.restore(self.kept, [bundle], restored), [bundle])
        session = Path(STATE_TREE) / "cosmic-ray-session.sqlite"
        self.assertEqual((restored / session).read_bytes(), (earlier / session).read_bytes())


class DroppingAdapter(Adapter):
    """A mutation adapter whose state file is `{"results": {id: status}}`: drop_unmeasured_state answers `answer`
    and, when that is ok, keeps only the results of mutants this run measured."""
    kind = "mutation"

    def __init__(self, answer=STATE_OK):
        self.answer = answer
        self.calls = []

    def drop_unmeasured_state(self, name, path, mutants):
        self.calls.append(name)
        if self.answer == "raise":
            raise ValueError("unreadable state")
        if self.answer == STATE_OK:
            pending = {m["id"] for m in mutants if m["status"] == "Pending"}
            document = json.loads(Path(path).read_text())
            document["results"] = {k: v for k, v in document["results"].items() if k not in pending}
            Path(path).write_text(json.dumps(document))
        return self.answer


STATE_NAME = "results.json"
EARLIER = {"results": {"a": "Killed"}}  # the state an earlier run kept


class StateAfterKillsCase(unittest.TestCase):
    """A run of a mutation adapter with state, finished, its state file and memory journal in the results."""

    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        self.kept = self.run_dir / "home-state"
        self.kept.mkdir()
        (self.kept / STATE_NAME).write_text(json.dumps(EARLIER))
        self.results = self.run_dir / "results"
        progon = self.results / "progon"
        (progon / "state").mkdir(parents=True)
        (progon / "state-manifest").mkdir()
        (progon / "state-manifest" / (STATE_NAME + ".txt")).write_text("file\n")
        (progon / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t0\t2\n")
        (progon / "state" / STATE_NAME).write_text(json.dumps(
            {"results": {"a": "Killed", "b": "Survived", "c": "Pending", "d": "Pending"}}))
        self.plan = {"state": {"files": [STATE_NAME], "dir": str(self.kept), "restored": [STATE_NAME],
                               "fresh": False}}

    def mutants(self):
        return [model.new_mutant("a", "x.py", "M", "Killed", 1), model.new_mutant("b", "x.py", "M", "Survived", 2),
                model.new_mutant("c", "x.py", "M", "Pending", 3, pending_reason="memory"),
                model.new_mutant("d", "x.py", "M", "Pending", 4, pending_reason="result lost")]

    def journal(self, prepare_kills, test_kills):
        """The runner's journal: `prepare_kills` kernel OOM kills in the preparation, `test_kills` in the tests."""
        rows = [("phase\tpreparation\tbegin", 0), ("phase\tpreparation\tend", prepare_kills),
                ("phase\ttest\tbegin", prepare_kills), ("phase\ttest\tend", prepare_kills + test_kills),
                ("final", prepare_kills + test_kills)]
        (self.results / "progon" / "memory.tsv").write_text("cgroup\tv2\n" + "".join(
            "%s\t1700000000\t100\t4000\t%d\t%d\n" % (label, kills, kills) for label, kills in rows))

    def finish(self, mutation, adapter=None):
        """The core's steps after collect: the journal read back, then the state kept."""
        from progon import memory
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation", "vm": "vm1",
                                   "seconds": 1})
        report["mutation"] = mutation
        memory.apply(report, self.results)
        _keep_state(report, self.run_dir, self.plan, adapter or DroppingAdapter(), True)
        return report

    def kept_results(self):
        return json.loads((self.kept / STATE_NAME).read_text())


class UnboundOomStateTest(StateAfterKillsCase):
    """A kernel OOM kill during the mutations is explained only by evidence the adapter bound to an attempt
    (bound_kernel_oom, one kill each); otherwise the run is incomplete and keeps no state."""

    def measured(self, bound):
        mutants = [m for m in self.mutants() if m["status"] != "Pending"]
        return model.new_mutation("t", mutants, model.COMPLETE, "final", plan_size=2, bound_kernel_oom=bound)

    def test_each_kill_explained_by_bound_evidence_is_no_unbound_kill_and_the_state_is_kept(self):
        self.journal(0, 1)
        report = self.finish(self.measured(1))
        self.assertIs(report["mutation"]["unbound_oom"], False)
        self.assertEqual(report["meta"]["state"]["saved"], [STATE_NAME])

    def test_an_unexplained_kill_keeps_the_statuses_fails_the_verdict_and_keeps_no_state(self):
        from progon.summary import summary_lines, verdict
        # managed-heap evidence is no kernel kill (bound 0); two kills against one evidence
        for bound, kills in ((0, 1), (1, 2)):
            with self.subTest(bound=bound, kills=kills):
                self.setUp()
                self.journal(0, kills)
                report = self.finish(self.measured(bound))
                self.assertIs(report["mutation"]["unbound_oom"], True)
                self.assertEqual(verdict(report), (1, "NOT GREEN (incomplete mutants)"))
                self.assertEqual([m["status"] for m in report["mutation"]["mutants"]], ["Killed", "Survived"])
                self.assertTrue(any("memory kills" in l for l in summary_lines(report)[0]))
                self.assertEqual(report["meta"]["state"]["saved"], [])
                self.assertIn(STATE_NAME, report["meta"]["state"]["refused"][0])
                self.assertEqual(self.kept_results(), EARLIER)  # the next run gets the earlier state

    def test_kills_count_by_attempt_not_by_mutant_records(self):
        # two records of one retried attempt, bound once, against one kill: explained; the same against two kills: not
        retried = self.mutants()[:2] + [model.new_mutant("c", "x.py", "M", "Pending", 3, pending_reason="memory")] * 2
        for kills, unbound in ((1, False), (2, True)):
            with self.subTest(kills=kills):
                self.setUp()
                self.journal(0, kills)
                mutation = model.new_mutation("t", retried, model.PARTIAL, "per-mutant", plan_size=3,
                                              bound_kernel_oom=1)
                self.assertIs(self.finish(mutation)["mutation"]["unbound_oom"], unbound)

    def test_kills_only_in_the_preparation_are_not_unbound(self):
        self.journal(2, 0)
        report = self.finish(self.measured(0))
        self.assertIs(report["mutation"]["unbound_oom"], False)
        self.assertEqual(report["meta"]["state"]["saved"], [STATE_NAME])


class UnboundSignalStateTest(StateAfterKillsCase):
    """A signal kill no evidence binds to an attempt (Cosmic Ray's test process killed with its wrapper, a VSTest
    test host crash): the statuses stay, but no result of that run is kept for the next run to reuse."""

    def test_the_next_run_gets_the_state_kept_before(self):
        self.journal(0, 0)
        mutants = [m for m in self.mutants() if m["status"] != "Pending"]
        first = self.finish(model.new_mutation("t", mutants, model.COMPLETE, "final", plan_size=2,
                                               unbound_signal=True))
        self.assertEqual(first["meta"]["state"]["saved"], [])
        self.assertIn("killed by a signal", first["meta"]["state"]["refused"][0])
        self.assertEqual(self.kept_results(), EARLIER)  # a second run without --fresh restores this, not "b"
        # the same run without the unbound kill keeps its measured results
        self.setUp()
        self.journal(0, 0)
        second = self.finish(model.new_mutation("t", mutants, model.COMPLETE, "final", plan_size=2))
        self.assertEqual(second["meta"]["state"]["saved"], [STATE_NAME])


class UnidentifiedMutantsStateTest(StateAfterKillsCase):
    """Mutants the report could not identify or read: their entries cannot be dropped, so nothing is kept."""

    def test_an_unlisted_or_unreadable_mutant_keeps_the_earlier_state(self):
        self.journal(0, 0)
        mutants = [m for m in self.mutants() if m["status"] != "Pending"]
        for extra in ({"unlisted": 1}, {"unreadable": 1}):
            with self.subTest(**extra):
                self.setUp()
                self.journal(0, 0)
                report = self.finish(model.new_mutation("t", mutants, model.PARTIAL, "final", plan_size=3, **extra))
                self.assertEqual(report["meta"]["state"]["saved"], [])
                self.assertEqual(self.kept_results(), EARLIER)  # what the next run without --fresh restores


class DropUnmeasuredStateTest(StateAfterKillsCase):
    """No Pending mutant is kept as measured: each state file goes through the adapter's drop_unmeasured_state."""

    def partial(self):
        return model.new_mutation("t", self.mutants(), model.PARTIAL, "per-mutant", plan_size=4)

    def test_a_file_the_adapter_cleaned_is_kept_with_the_measured_results_only(self):
        adapter = DroppingAdapter()
        report = self.finish(self.partial(), adapter)
        self.assertEqual(adapter.calls, [STATE_NAME])
        self.assertEqual(report["meta"]["state"]["saved"], [STATE_NAME])
        self.assertEqual(self.kept_results(), {"results": {"a": "Killed", "b": "Survived"}})

    def test_a_file_the_adapter_could_not_clean_is_not_kept(self):
        for answer in (STATE_FAILED, "raise"):
            with self.subTest(answer=answer):
                self.setUp()
                report = self.finish(self.partial(), DroppingAdapter(answer))
                self.assertEqual(report["meta"]["state"]["saved"], [])
                self.assertIn(STATE_NAME, report["meta"]["state"]["refused"][0])
                self.assertEqual(self.kept_results(), EARLIER)

    def test_an_adapter_that_cannot_drop_keeps_no_state_with_a_pending_mutant(self):
        # the base contract drops nothing: with a Pending mutant the entry is not kept, never kept as measured
        report = self.finish(self.partial(), Adapter())
        self.assertEqual(report["meta"]["state"]["saved"], [])
        self.assertEqual(self.kept_results(), EARLIER)
        # without one there is nothing to drop
        measured = model.new_mutation("t", [m for m in self.mutants() if m["status"] != "Pending"], model.COMPLETE,
                                      "final", plan_size=2)
        self.setUp()
        self.assertEqual(self.finish(measured, Adapter())["meta"]["state"]["saved"], [STATE_NAME])

    def test_a_run_with_test_records_only_keeps_no_state_after_unbound_kills(self):
        # no mutation part (the tool's initial test run failed): the kernel's kills during the tests still count
        self.journal(0, 1)
        from progon import memory
        report = model.new_report({"run_id": "demo-mutation-1", "project": "demo", "kind": "mutation"})
        report["results"]["tests"] = [model.new_test("test_a", model.FAILED, ["t"], rawStatus="initial-run")]
        memory.apply(report, self.results)
        _keep_state(report, self.run_dir, self.plan, Adapter(), True)
        self.assertEqual(report["meta"]["state"]["saved"], [])
        self.assertEqual(self.kept_results(), EARLIER)


class Profile:
    workdir = "."
    cpu = 2
    memory_mib = 4096
    incremental = True

    def __init__(self, options):
        self.options = dict({"workers": None, "worker_memory_mib": 512, "args": [], "install": ""}, **options)


def command(fragment, program):
    """The argv of the line in `fragment` that runs `program`."""
    for line in fragment.splitlines():
        words = shlex.split(line.strip("{} ;"))
        if words and words[0] == "progon_tool":  # the runner's launcher: `progon_tool <status file> <phase> argv...`
            words = words[3:]
        if words and words[0].endswith(program):
            return words
    raise AssertionError("%s is not run by:\n%s" % (program, fragment))


class AdapterStateTest(unittest.TestCase):
    STATE = "/work/results/progon/state"

    def ctx(self, state_dir):
        profile = Profile({})
        return script.test_context(profile, "tool", script.Paths(), state_dir=state_dir)

    def test_gomutants_uses_the_kept_cache_or_none(self):
        adapter = GomutantsAdapter()
        profile = Profile({"version": "v0.7.3"})
        selection = {"targets": ["./..."], "since": None}
        fragment = adapter.test_fragment(profile, selection, self.ctx(self.STATE))
        run = next(line for line in fragment.splitlines() if "progon_tool" in line)  # not the version probe
        self.assertIn("--cache=%s/gomutants-cache.json" % self.STATE, run)
        # without state: the run's own cache in its results, whatever the version (GomutantsChannelTest)
        fragment = adapter.test_fragment(profile, selection, self.ctx(None))
        run = next(line for line in fragment.splitlines() if "progon_tool" in line)  # not the version probe
        self.assertIn("--cache=/work/results/tool/gomutants-run-cache.json", run)
        self.assertNotIn(self.STATE, fragment)

    def test_stryker_js_runs_incrementally_only_with_state(self):
        adapter = StrykerJsAdapter()
        profile = Profile({"command": ["npx", "--no-install", "stryker", "run"], "config": None, "report": "reports/mutation/mutation.json", "force": False})
        selection = {"targets": [], "since": None}
        argv = command(adapter.test_fragment(profile, selection, self.ctx(self.STATE)), "npx")
        index = argv.index("--incrementalFile")
        self.assertIn("--incremental", argv)
        self.assertEqual(argv[index + 1], self.STATE + "/stryker-incremental.json")
        fragment = adapter.test_fragment(profile, selection, self.ctx(None))
        argv = command(fragment, "npx")
        self.assertNotIn("--incremental", argv)
        # A project config with `incremental: true` would read its own file: StrykerJS is given a new one in the
        # scratch directory instead, removed before the tool starts, never under the snapshot or the state.
        isolated = argv[argv.index("--incrementalFile") + 1]
        self.assertTrue(isolated.startswith(script.Paths().scratch + "/"), isolated)
        self.assertIn("rm -f %s" % isolated, fragment)
        self.assertLess(fragment.index("rm -f %s" % isolated), fragment.index("npx"))


if __name__ == "__main__":
    unittest.main()
