"""Independent runs ordered by a single CLI invocation."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, group, images, model, orchestrate, resume, retention, state, store
from progon.adapters.stryker_js import INCREMENTAL, StrykerJsAdapter
from progon.config import Config
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_TIMEOUT, ProgonError
from tests.test_mutation_modes import git


class GroupCommandTest(unittest.TestCase):
    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        profiles = root / "profiles"
        profiles.mkdir()
        self.root = root
        for project, kind in (("api", "unit"), ("service", "unit"), ("main", "integration")):
            source = root / project
            source.mkdir()
            subprocess.run(["git", "-C", str(source), "init", "-q"], check=True, capture_output=True)
            for name in ("run.sh", "focused.sh"):
                (source / name).write_text("exit 0\n")
            (profiles / (project + ".toml")).write_text(
                'schema = 1\nroot = "../%s"\n[defaults]\nadapter = "shell"\n'
                'image = "python:3.12"\n[kind.%s.selection]\ndefault = ["run.sh"]\n' % (project, kind))
        self.config = Config(["tester@vm"], "/srv/progon", None, "tester", root / "cache", [profiles], None,
                             "environment")
        for name, value in (("progon.cli.load_config", self.config), ("progon.server.local_transport", object()),
                            ("progon.cli.auto_update", None), ("progon.cli._settle_debts", None)):
            patch = mock.patch(name, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        # The launch doubles finish synchronously or leave a state for a nonblocking view to inspect.
        clock = mock.Mock(wraps=time)
        clock.sleep.side_effect = AssertionError("waited for a supervisor that the test did not start")
        patch = mock.patch.object(cli, "time", clock)
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_group_keeps_filters_quota_and_results_separate(self):
        started = {}
        profiles = self.root / "alternate"
        profiles.mkdir()
        alternate = profiles / "main.toml"
        alternate.write_text('schema = 1\nroot = "../main"\n[defaults]\nadapter = "shell"\n'
                             'image = "python:3.12"\n[kind.integration.selection]\ndefault = ["focused.sh"]\n')

        def finish(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            spec = store.read_json(run_dir / "run.json")
            project = plan["project"]
            target, = plan["selection"]["targets"]
            started[project] = (target, spec["quota_wait_seconds"], plan["keep"])
            result = model.new_report(dict(run_id=run_dir.name, project=project, kind=plan["kind"]))
            status = model.FAILED if project == "service" else model.PASSED
            message = "service assertion failed" if status == model.FAILED else None
            result["results"]["tests"].append(model.new_test(target, status, ["scripts"], message=message))
            model.write_report(run_dir / "report.json", result)
            store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish):
            code, out, err = self.run_cli("--group", "--quota-wait", "120", "--part", "api", "unit", "focused.sh",
                                          "--part", "service", "unit", "run.sh", "--part", "main", "integration",
                                          "--profile", str(alternate), "--keep", "--quota-wait=0")
        self.assertEqual(code, 1, out + err)
        self.assertEqual(started, {"api": ("focused.sh", 120, False), "service": ("run.sh", 120, False),
                                   "main": ("focused.sh", 0, True)})
        self.assertIn("1 passed, 0 failed", out)
        self.assertIn("0 passed, 1 failed", out)
        self.assertIn("service assertion failed", out)

        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertEqual(status["exit"], 1)
        group_id = status["group_id"]
        self.assertEqual([(p["part"], p["project"], p["kind"], p["exit"]) for p in status["parts"]],
                         [(1, "api", "unit", 0), (2, "service", "unit", 1), (3, "main", "integration", 0)])
        self.assertEqual([p["run_id"] for p in status["parts"]], [group_id + suffix for suffix in ("-p1", "-p2", "-p3")])
        code, out, err = self.run_cli("show", group_id, "--failed", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual([(t["part"], t["name"]) for t in json.loads(out)["tests"]], [(2, "run.sh")])
        code, out, err = self.run_cli("wait", group_id)
        self.assertEqual(code, 1, out + err)
        for view in ("--survived", "--timeouts", "--errors", "--accepted"):
            with self.subTest(view=view):
                code, out, err = self.run_cli("show", group_id, view, "--json")
                self.assertEqual(code, 64, out + err)

    def test_bad_part_leaves_no_runs(self):
        invalid = [(), ("--part", "api"), ("--keep", "--part", "api", "unit"),
                   ("unexpected", "--part", "api", "unit"),
                   ("--part", "api", "unit", "--background"),
                   ("--part", "api", "unit", "--split", "2"),
                   ("--quota-wait", "-1", "--part", "api", "unit", "--quota-wait", "0"),
                   ("--quota-wait", "86401", "--part", "api", "unit", "--quota-wait", "0"),
                   ("--part", "api", "unit", "--baseline-without", str(self.root / "missing.patch")),
                   ("--part", "api", "unit", "--part", "main", "unknown")]
        for args in invalid:
            with self.subTest(args=args), mock.patch("progon.orchestrate.start_background",
                                                    side_effect=AssertionError("started an invalid group")) as start:
                code, out, err = self.run_cli("--group", *args)
                self.assertEqual(code, 64, out + err)
                self.assertFalse(self.config.groups_dir.exists())
                start.assert_not_called()

    def test_group_accepts_the_maximum_quota_wait_and_still_allows_a_part_override(self):
        started = []

        def capture(config, run_dir):
            started.append(store.read_json(run_dir / "run.json")["quota_wait_seconds"])

        with mock.patch("progon.orchestrate.start_background", side_effect=capture):
            code, out, err = self.run_cli("--group", "--background", "--quota-wait", "86400",
                                          "--part", "api", "unit", "--part", "main", "integration", "--quota-wait=0")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(started, [86400, 0])

    def test_an_escaped_part_marker_stays_in_the_adapters_selection(self):
        (self.root / "profiles" / "search.toml").write_text(
            'schema = 1\nroot = "../api"\n[defaults]\nadapter = "python"\nimage = "python:3.12"\n'
            '[kind.unit.options]\nmode = "pytest"\n')
        with mock.patch("progon.orchestrate.start_background", return_value=42):
            code, out, err = self.run_cli("--group", "--background", "--part", "search", "unit",
                                          "--", "-k", r"\--part", r"\\--part", r"\unchanged", r"\X--part",
                                          "--part", "main", "integration")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual([(p["project"], p["selection"]) for p in json.loads(out)["parts"]],
                         [("search", r"\--part \unchanged \X--part -k --part"), ("main", "run.sh")])

    def test_group_help_does_not_read_config(self):
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag), \
                    mock.patch("progon.cli.load_config", side_effect=AssertionError("read config for help")):
                code, out, err = self.run_cli("--group", flag)
            self.assertEqual(code, 0, out + err)
            self.assertIn("--part", out)

    def test_a_mutation_part_keeps_its_single_run_when_the_estimate_exceeds_the_timeout(self):
        source = self.root / "api"
        (source / "sample.py").write_text("def first():\n    return 1\n\ndef second():\n    return 2\n")
        (source / "setup.cfg").write_text("[mutmut]\npaths_to_mutate=sample.py\n")
        (self.root / "profiles" / "mutation.toml").write_text(
            'schema = 1\nroot = "../api"\n[defaults]\nadapter = "mutmut"\nimage = "python:3.12"\n[kind.mutation]\n')
        targets = ["sample.x_first__mutmut_*", "sample.x_second__mutmut_*"]
        launched = []

        with mock.patch("progon.orchestrate.start_background",
                        side_effect=AssertionError("started a group part with --split")) as start:
            code, out, err = self.run_cli("--group", "--part", "mutation", "mutation", "--split", "2", *targets)
        self.assertEqual(code, 64, out + err)
        start.assert_not_called()
        self.assertFalse(self.config.groups_dir.exists())

        def finish(config, run_dir):
            launched.append(store.read_json(run_dir / "plan.json"))
            report = model.new_report(dict(run_id=run_dir.name, project="mutation", kind="mutation"))
            report["mutation"] = model.new_mutation("mutmut", [
                model.new_mutant("first", "sample.py", "replace", "Killed", 2),
                model.new_mutant("second", "sample.py", "replace", "Survived", 5),
            ], model.COMPLETE, "final")
            report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
            model.write_report(run_dir / "report.json", report)
            store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish), \
                mock.patch("progon.estimate.speed", return_value=(10000, 1)):
            code, out, err = self.run_cli("--group", "--part", "mutation", "mutation", *targets)
        self.assertEqual(code, 0, out + err)
        plan, = launched
        self.assertEqual(plan["selection"]["targets"], targets)
        self.assertTrue(plan["selection"]["budget_disabled"])
        self.assertIsNone(plan["context"]["group"])
        self.assertEqual(plan["work"]["weight"], 4)
        for count in ("1 passed", "1 killed", "1 survived"):
            self.assertIn(count, out)

    def test_a_diff_part_plans_the_changed_lines_and_reuses_a_split_checkpoints_scope(self):
        source = self.root / "api"
        (self.root / "profiles" / "mutation.toml").write_text(
            'schema = 1\nroot = "../api"\n[defaults]\nadapter = "stryker-js"\nimage = "node:24"\n'
            '[kind.mutation.options]\nsince = "compare-here"\n')
        for name in ("left.js", "right.js"):
            (source / name).write_text("1;\nexport {};\n")
        git(source, "add", "-A")
        git(source, "commit", "-qm", "base")
        git(source, "branch", "compare-here")
        base = subprocess.check_output(["git", "-C", str(source), "rev-parse", "compare-here"], text=True).strip()
        for name in ("left.js", "right.js"):
            (source / name).write_text("2;\nexport {};\n")

        image = "sha256:" + "a" * 64
        adapter = StrykerJsAdapter()
        saved = []

        def finish_split_part(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            selection, = plan["selection"]["targets"]
            name, _ = selection.split(":")
            report = model.new_report({"project": "mutation", "kind": "mutation"})
            report["stages"].append(dict(model.new_stage("test", "fail"), timeout=True))
            report["mutation"] = model.new_mutation(adapter.name, [
                model.new_mutant("1", name, "NumberLiteral", "Killed", 1),
            ], model.PARTIAL, "incremental")
            results = run_dir / "results"
            native = results / state.RESULTS_DIR / INCREMENTAL
            native.parent.mkdir(parents=True)
            marker = results / state.MANIFEST_DIR / (INCREMENTAL + ".txt")
            marker.parent.mkdir(parents=True)
            marker.write_text("file\n")
            mutant = {"id": "1", "status": "Killed", "mutatorName": "NumberLiteral", "replacement": "0",
                      "location": {"start": {"line": 1, "column": 1}, "end": {"line": 1, "column": 2}}}
            store.write_json(native, {"files": {name: {"source": (source / name).read_text(), "mutants": [mutant]}}})
            resume.keep(report, run_dir, plan, adapter, {"results_whole": True, "resume_image": image})
            model.write_report(run_dir / "report.json", report)
            store.update_state(run_dir, status="finished")
            saved.append(name)

        with mock.patch("progon.orchestrate.start_background", side_effect=finish_split_part):
            code, out, err = self.run_cli("mutation", "mutation", "--background", "--split", "2")
        self.assertEqual(code, 0, out + err)
        self.assertCountEqual(saved, ["left.js", "right.js"])

        started = []
        with mock.patch("progon.orchestrate.start_background", side_effect=lambda config, run: started.append(run)):
            code, out, err = self.run_cli("--group", "--background", "--part", "mutation", "mutation")
        self.assertEqual(code, 0, out + err)
        self.assertRegex(out, r"(?m)^part 1: .*\b%s\b.*\bcompare-here\b" % base[:12])
        retry, = started
        plan = store.read_json(retry / "plan.json")
        self.assertEqual(plan["selection"]["targets"], ["left.js:1-1", "right.js:1-1"])
        self.assertEqual((plan["work"]["basis"], plan["work"]["weight"]), ("since", 2))
        target = retry / "restored"
        self.assertEqual(resume.restore(retry, plan, image, target, adapter=adapter), [INCREMENTAL])
        restored = store.read_json(target / INCREMENTAL)["files"]
        self.assertEqual({name: row["mutants"][0]["status"] for name, row in restored.items()},
                         {"left.js": "Killed", "right.js": "Killed"})

    def test_parts_with_different_project_images_ship_their_own_build_inputs(self):
        profiles = self.root / "profiles"
        subprocess.run(["git", "-C", str(profiles), "init", "-q"], check=True, capture_output=True)
        for project in ("api", "service"):
            folder = profiles / "images" / project
            folder.mkdir(parents=True)
            (folder / "Dockerfile").write_text('FROM python:3.12\nLABEL example.project="%s"\n' % project)
            (profiles / (project + ".toml")).write_text(
                'schema = 1\nroot = "../%s"\n[defaults]\nadapter = "shell"\n[kind.unit]\n'
                'image_build = "%s"\n[kind.unit.selection]\ndefault = ["run.sh"]\n' % (project, project))
        shipped = {}

        def capture(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            build = plan["images"]
            folder, = build["folders"]
            archive = images.archive_path(build["dir"], folder["tree"])
            shipped[plan["project"]] = (folder["name"], archive.is_file())

        with mock.patch("progon.orchestrate.start_background", side_effect=capture):
            code, out, err = self.run_cli("--group", "--background", "--part", "api", "unit",
                                          "--part", "service", "unit")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(shipped, {"api": ("api", True), "service": ("service", True)})

    def test_quota_failure_does_not_hide_the_other_parts(self):
        log = self.root / "quota.log"
        log.write_text("pool still busy\n")

        def finish(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            project = plan["project"]
            report = model.new_report(dict(run_id=run_dir.name, project=project, kind=plan["kind"]))
            if project == "api":
                report["stages"].append(model.new_stage("quota", "fail", "pool still busy", log))
            else:
                report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
            model.write_report(run_dir / "report.json", report)
            store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish):
            code, out, err = self.run_cli("--group", "--background", "--part", "api", "unit",
                                          "--part", "main", "integration")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertEqual([p["exit"] for p in status["parts"]], [2, 0])
        code, out, err = self.run_cli("show", status["group_id"], "--failed", "--json")
        self.assertEqual(code, 0, err)
        failure, = json.loads(out)["stages"]
        self.assertEqual((failure["part"], failure["name"], failure["reason"], failure["log"]),
                         (1, "quota", "pool still busy", str(log)))
        code, out, err = self.run_cli("wait", status["group_id"])
        self.assertEqual(code, 2, out + err)
        self.assertIn("pool still busy", out)

    def test_group_preflight_preserves_the_failing_parts_stage_exit_and_log(self):
        profile = self.root / "profiles" / "main.toml"
        profile.write_text('schema = 1\nroot = "../main"\n[defaults]\nadapter = "shell"\nimage_build = "project"\n'
                           '[kind.integration.selection]\ndefault = ["run.sh"]\n')
        log = self.root / "image-check.log"
        diagnostic = "image description timed out"
        log.write_text(diagnostic + "\n")
        with mock.patch.object(images, "describe", side_effect=ProgonError("snapshot", diagnostic,
                                                                          exit_code=EXIT_TIMEOUT, log=log)), \
                self.assertRaises(ProgonError) as caught:
            cli.cmd_group(self.config, ["--part", "api", "unit", "--part", "main", "integration"])
        error = caught.exception
        self.assertEqual((error.stage, error.exit_code, error.log), ("snapshot", EXIT_TIMEOUT, log))
        self.assertIn(diagnostic, error.reason)
        self.assertRegex(error.reason, r"\b2 \(main integration\)")
        self.assertFalse(self.config.groups_dir.exists())

    def test_nothing_to_mutate_ends_with_a_report_and_no_grant(self):
        source = self.root / "api"
        for args in (["add", "."], ["-c", "user.name=test", "-c", "user.email=test@example.invalid",
                                    "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True)
        head = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
        (self.root / "profiles" / "mutation.toml").write_text(
            'schema = 1\nroot = "../api"\n[defaults]\nadapter = "mutmut"\nimage = "python:3.12"\n[kind.mutation]\n')
        older = store.create_run_dir(self.config.runs_dir, "earlier-mutation")
        store.write_json(older / "plan.json", {"project": "mutation", "kind": "mutation"})
        store.update_state(older, status="finished", finished=1, results_disk_bytes=42)
        notified = self.record_notifications()
        with mock.patch("progon.orchestrate.start_background") as start:
            code, out, err = self.run_cli("--group", "--part", "mutation", "mutation", "--since", "HEAD")
        self.assertEqual(code, 1, out + err)
        start.assert_not_called()
        code, out, err = self.run_cli("show", "last", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        part, = status["parts"]
        self.assertEqual((part["project"], part["kind"]), ("mutation", "mutation"))
        self.assertEqual(part["exit"], 1)
        self.assertEqual(status["label"], "NOT GREEN (nothing to mutate)")
        self.assertIn(head[:12], part["report"]["meta"]["nothing_to_mutate"])
        self.assertEqual(notified.read_text().splitlines(), [status["group_id"] + " 1"])
        self.assertEqual(retention.results_bytes(self.config, "mutation", "mutation"), (42, older.name))
        code, out, err = self.run_cli("wait", part["run_id"])
        self.assertEqual(code, 1, out + err)
        code, out, err = self.run_cli("show", part["run_id"])
        self.assertEqual(code, 0, err)
        self.assertIn("NOT GREEN (nothing to mutate)", out)

    def test_a_launch_failure_leaves_the_other_part_running(self):
        def finish(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            if plan["project"] == "api":
                raise OSError("cannot create process")
            report = model.new_report(dict(run_id=run_dir.name, project=plan["project"], kind=plan["kind"]))
            report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
            model.write_report(run_dir / "report.json", report)
            store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish):
            code, out, err = self.run_cli("--group", "--part", "api", "unit", "--part", "main", "integration")
        self.assertEqual(code, 2, out + err)
        self.assertIn("cannot create process", out)
        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertEqual([(p["project"], p["exit"]) for p in status["parts"]], [("api", 2), ("main", 0)])
        code, out, err = self.run_cli("show", status["group_id"], "--failed", "--json")
        self.assertEqual(code, 0, out + err)
        failure, = json.loads(out)["stages"]
        self.assertEqual(failure["reason_code"], "supervisor_not_started")

    def record_notifications(self):
        destination = self.root / "notifications"
        script = self.root / "notify.py"
        script.write_text(
            "import os, sys\n"
            "with open(sys.argv[1], 'a') as log:\n"
            "    log.write(os.environ['PROGON_RUN_ID'] + ' ' + os.environ['PROGON_EXIT'] + '\\n')\n")
        self.config.notify_command = [sys.executable, str(script), str(destination)]
        return destination

    def test_a_group_whose_supervisors_fail_to_start_notifies_once(self):
        notified = self.record_notifications()
        with mock.patch("progon.orchestrate.start_background", side_effect=OSError("cannot create process")):
            code, out, err = self.run_cli("--group", "--part", "api", "unit", "--part", "main", "integration")
        self.assertEqual(code, 2, out + err)
        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, out + err)
        status = json.loads(out)
        self.assertEqual([part["exit"] for part in status["parts"]], [2, 2])
        self.assertEqual(notified.read_text().splitlines(), [status["group_id"] + " 2"])

    def test_prepared_part_becomes_a_collection_failure_if_its_supervisor_never_starts(self):
        def finish_first_part(config, run_dir):
            plan = store.read_json(run_dir / "plan.json")
            if plan["project"] == "api":
                report = model.new_report({})
                report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
                model.write_report(run_dir / "report.json", report)
                store.update_state(run_dir, status="finished")

        with mock.patch("progon.orchestrate.start_background", side_effect=finish_first_part):
            code, out, err = self.run_cli("--group", "--background", "--part", "api", "unit",
                                          "--part", "main", "integration")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli("status", "last", "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertEqual(status["status"], "running")
        self.assertEqual([(part["status"], part["exit"]) for part in status["parts"]],
                         [("finished", 0), ("starting", None)])
        group_id = status["group_id"]
        second = self.config.runs_dir / status["parts"][1]["run_id"]
        plan_path = second / "plan.json"
        plan = store.read_json(plan_path)
        plan.pop("launcher")  # model an earlier client's plan, whose abandonment is decided by its age
        store.write_json(plan_path, plan)
        aged = time.time() - store.START_GRACE_SECONDS - 1
        os.utime(plan_path, (aged, aged))

        for state_file in ("prepared", "missing"):
            with self.subTest(state_file=state_file):
                if state_file == "missing":
                    (second / "state.json").rename(second / "old-state.json")
                code, out, err = self.run_cli("status", group_id, "--json")
                self.assertEqual(code, 0, err)
                status = json.loads(out)
                self.assertEqual((status["status"], status["exit"]), ("finished", EXIT_INFRASTRUCTURE))
                self.assertEqual([(part["status"], part["exit"]) for part in status["parts"]],
                                 [("finished", 0), ("lost", EXIT_INFRASTRUCTURE)])
                code, out, err = self.run_cli("show", group_id, "--failed", "--json")
                self.assertEqual(code, 0, err)
                failure, = json.loads(out)["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["status"]), (2, "collection", "fail"))
                self.assertEqual(failure["reason_code"], "supervisor_not_started")
                self.assertEqual(failure["log"], str(second / "progress.log"))

    def test_a_finished_part_without_a_readable_report_preserves_the_siblings_result(self):
        malformed = model.new_report({})
        malformed["mutation"] = []
        for damaged_report in (None, "{", json.dumps({"schema": model.SCHEMA}), json.dumps(malformed)):
            with self.subTest(damaged_report=damaged_report):
                def finish(config, run_dir):
                    plan = store.read_json(run_dir / "plan.json")
                    if plan["project"] == "main":
                        report = model.new_report({"run_id": run_dir.name, "project": "main", "kind": "integration"})
                        report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
                        model.write_report(run_dir / "report.json", report)
                    elif damaged_report is not None:
                        (run_dir / "report.json").write_text(damaged_report)
                    store.update_state(run_dir, status="finished")

                with mock.patch("progon.orchestrate.start_background", side_effect=finish), \
                        mock.patch("progon.cli.time.sleep", side_effect=AssertionError("waited for a finished part")):
                    code, out, err = self.run_cli("--group", "--part", "api", "unit", "--part", "main", "integration")
                self.assertEqual(code, 2, out + err)
                code, out, err = self.run_cli("status", "last", "--json")
                self.assertEqual(code, 0, out + err)
                status = json.loads(out)
                self.assertEqual([part["exit"] for part in status["parts"]], [2, 0])
                code, out, err = self.run_cli("show", status["group_id"], "--failed", "--json")
                self.assertEqual(code, 0, out + err)
                failure, = json.loads(out)["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["status"]), (1, "collection", "fail"))

    def test_a_group_with_a_structurally_damaged_report_notifies_with_both_results(self):
        notified = self.record_notifications()
        cases = ({"results": None}, {"stages": [None]}, {"stages": [{"status": "fail"}]},
                 {"mutation": {"mutants": [{}]}},
                 {"mutation": {"mutants": [], "unlisted": float("inf")}},
                 {"mutation": {"mutants": [], "unreadable": float("inf")}},
                 {"mutation": {"completeness": "complete", "mutants": [{"id": 1, "status": "Killed"}]}},
                 {"mutation": {"completeness": "complete", "mutants": [{"id": "1", "status": "invalid"}]}})
        for damage in cases:
            with self.subTest(damage=damage):
                notified.write_text("")

                def finish(config, run_dir):
                    plan = store.read_json(run_dir / "plan.json")
                    report = model.new_report({"run_id": run_dir.name})
                    if plan["project"] == "api":
                        report.update(damage)
                    else:
                        report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
                    model.write_report(run_dir / "report.json", report)
                    store.update_state(run_dir, status="finished")
                    if plan["project"] == "main":
                        orchestrate._notify(config, run_dir, plan, 0)

                with mock.patch("progon.orchestrate.start_background", side_effect=finish):
                    code, out, err = self.run_cli("--group", "--background", "--part", "api", "unit",
                                                  "--part", "main", "integration")
                self.assertEqual(code, 0, out + err)
                code, out, err = self.run_cli("status", "last", "--json")
                self.assertEqual(code, 0, out + err)
                status = json.loads(out)
                group_id = status["group_id"]
                self.assertEqual(notified.read_text().splitlines(), [group_id + " 2"])
                self.assertEqual([part["exit"] for part in status["parts"]], [2, 0])
                code, out, err = self.run_cli("wait", group_id)
                self.assertEqual(code, 2, out + err)
                code, out, err = self.run_cli("show", group_id, "--failed", "--json")
                self.assertEqual(code, 0, out + err)
                failure, = json.loads(out)["stages"]
                self.assertEqual((failure["part"], failure["name"], failure["status"]), (1, "collection", "fail"))

    def test_interrupted_group_skips_a_legacy_report_with_an_overflowing_count(self):
        group_id = "group-run-resume"
        runs = self.config.runs_dir
        first = store.create_run_dir(runs, group_id + "-p1") / "report.json"
        second = store.create_run_dir(runs, group_id + "-p2") / "report.json"
        report = model.new_report({})
        timeout = dict(report, stages=[dict(model.new_stage("test", "fail"), timeout=True)])
        for field in ("unlisted", "unreadable"):
            for damaged, sibling in ((first, second), (second, first)):
                with self.subTest(field=field, part=damaged.parent.name):
                    broken = dict(report, mutation={"mutants": [], field: 1e99})
                    damaged.write_text(json.dumps(broken).replace("1e+99", "1e999"))
                    model.write_report(sibling, report)
                    self.assertFalse(resume.group_interrupted(runs, group_id))

                    model.write_report(sibling, timeout)
                    self.assertTrue(resume.group_interrupted(runs, group_id))

    def cached_wait_group(self, second_state):
        group_id = "group-run-cached"
        directory = self.config.groups_dir / group_id
        directory.mkdir(parents=True)
        parts = []
        for number, (project, status) in enumerate((("api", {"status": "finished"}), ("service", second_state)), 1):
            run = store.create_run_dir(self.config.runs_dir, "%s-p%d" % (group_id, number))
            parts.append({"part": number, "run_id": run.name, "project": project,
                          "kind": "unit", "selection_text": ""})
            store.update_state(run, **status)
            if status["status"] == "finished":
                report = model.new_report({})
                report["results"]["tests"].append(model.new_test("ran", model.PASSED, []))
                model.write_report(run / "report.json", report)
        store.write_json(directory / group.GROUP_FILE, {"group_id": group_id, "parts": parts, "independent": True})
        return directory

    def test_probe_denied_for_a_finished_part_preserves_the_sibling_result(self):
        directory = self.cached_wait_group({"status": "finished"})
        denied = self.config.runs_dir / (directory.name + "-p2") / "report.json"
        is_file = Path.is_file

        def stat_report(path):
            if path == denied:
                raise PermissionError(path)
            return is_file(path)

        with mock.patch.object(Path, "is_file", stat_report):
            code, out, err = self.run_cli("status", directory.name, "--json")
            self.assertEqual(code, 0, out + err)
            self.assertEqual([part["exit"] for part in json.loads(out)["parts"]], [0, EXIT_INFRASTRUCTURE])
            code, out, err = self.run_cli("show", directory.name, "--failed", "--json")
            self.assertEqual(code, 0, out + err)
            failure, = json.loads(out)["stages"]
            self.assertEqual((failure["part"], failure["name"], failure["status"]), (2, "collection", "fail"))

    def test_collection_details_distinguish_an_unreadable_report_from_a_lost_supervisor(self):
        directory = self.cached_wait_group({"status": "running"})
        finished_report = self.config.runs_dir / (directory.name + "-p1") / "report.json"
        finished_report.write_text("{")
        code, out, err = self.run_cli("show", directory.name, "--failed", "--json")
        self.assertEqual(code, 0, out + err)
        stages = json.loads(out)["stages"]
        self.assertEqual([(stage["part"], stage["name"], stage["reason_code"])
                          for stage in stages],
                         [(1, "collection", "unreadable_report"), (2, "collection", "supervisor_lost")])
        self.assertTrue(stages[0]["reason"])
        self.assertEqual(stages[0]["log"], str(finished_report.with_name("progress.log")))

    def test_wait_discards_finished_parts_when_the_group_leaves_the_cache(self):
        directory = self.cached_wait_group({"status": "finished"})
        settled_state = store.settled_state

        def retire_group(run_dir):
            if run_dir.name.endswith("-p2"):
                directory.rename(directory.with_name(".retired"))
            return settled_state(run_dir)

        with mock.patch.object(store, "settled_state", side_effect=retire_group), \
                mock.patch("progon.cli.time.sleep", side_effect=AssertionError("waited for a retired group")):
            code, out, err = self.run_cli("wait", directory.name)
        self.assertEqual(code, EXIT_INFRASTRUCTURE, out + err)
        line, = out.splitlines()
        self.assertIn(directory.name, line)
        self.assertIn("stage=collection", line)
        self.assertEqual(err, "")

    def test_wait_cannot_report_a_verdict_for_a_group_with_an_unidentified_supervisor(self):
        pid = os.getpid()
        directory = self.cached_wait_group({"status": "running", "pid": pid})
        part_id = directory.name + "-p2"
        with mock.patch("progon.cli.time.sleep", side_effect=AssertionError("waited for an unidentified process")):
            code, out, err = self.run_cli("wait", directory.name)
        self.assertEqual(code, EXIT_INFRASTRUCTURE, out + err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        self.assertIn(part_id, lines[0])
        self.assertIn(str(pid), lines[0])
        code, out, err = self.run_cli("status", directory.name, "--json")
        self.assertEqual(code, 0, err)
        status = json.loads(out)
        self.assertIsNone(status["exit"])
        self.assertEqual(status["status"], "unknown")
        self.assertEqual([part["exit"] for part in status["parts"]], [0, None])
        code, out, err = self.run_cli("show", directory.name, "--failed", "--json")
        self.assertEqual(code, 0, err)
        failure, = json.loads(out)["stages"]
        self.assertEqual((failure["part"], failure["name"], failure["status"]), (2, "collection", "fail"))
        self.assertIn(str(pid), failure["reason"])
        self.assertEqual(failure["log"], str(self.config.runs_dir / part_id / "progress.log"))

    def test_cache_keeps_a_group_that_holds_a_projects_latest_result(self):
        def finish_group(name, when, keys):
            directory = self.config.groups_dir / name
            directory.mkdir(parents=True)
            members = []
            for number, (project, kind) in enumerate(keys, 1):
                part = store.create_run_dir(self.config.runs_dir, "%s-p%d" % (name, number))
                store.write_json(part / "plan.json", {"project": project, "kind": kind, "group": {"id": name}})
                store.update_state(part, status="finished", finished=when)
                members.append({"run_id": part.name})
            store.write_json(directory / "group.json", {"independent": True, "parts": members})
            return directory

        finish_group("api-mixed", 100, [("api", "unit"), ("main", "integration")])
        old_main = finish_group("old-main", 110, [("main", "integration")])
        for n in range(retention.KEEP_NEWEST):
            finish_group("main-%d" % n, 200 + n, [("main", "integration")])
        # The group manifests' own mtimes also contribute to their age.
        for manifest in self.config.groups_dir.glob("*/group.json"):
            os.utime(manifest, (1, 1))
        whole, _ = retention.due(retention.units(self.config), 3 * retention.DAY, 1, 1)
        self.assertEqual([unit.path for unit in whole], [old_main])

    def test_expired_no_work_groups_do_not_displace_a_measured_run(self):
        project, kind = "api", "mutation"
        measured = store.create_run_dir(self.config.runs_dir, "measured")
        store.write_json(measured / "plan.json", {"project": project, "kind": kind})
        report = model.new_report({"run_id": measured.name, "project": project, "kind": kind})
        report["mutation"] = model.new_mutation("mutmut", [
            model.new_mutant("first", "sample.py", "replace", "Killed", 2),
        ], model.COMPLETE, "final")
        model.write_report(measured / "report.json", report)
        store.update_state(measured, status="finished", finished=1)

        no_work = set()
        for _ in range(5):  # five newer groups would take every protected slot
            directory = group.create_independent(self.config, [group.EmptyMutation(project, kind, "no changes")])
            no_work.add(directory)

        # Both the measured run and the newer groups are past the age limit.
        whole, _ = retention.due(retention.units(self.config), time.time() + 2 * retention.DAY, 1, 1)
        self.assertEqual({unit.path for unit in whole}, no_work)
