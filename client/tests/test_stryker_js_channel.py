"""StrykerJS's event channel in the runner: the generated fragment in sh, with stand-ins for `node` (which answers the
version of @stryker-mutator/core with $STUB_VERSION) and `npx` (which records the arguments it got)."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import script, state
from progon.adapters.base import STATE_FAILED, STATE_OK, Export
from progon.adapters.stryker_js import (
    BUDGET_REPORT, INCREMENTAL, SOURCE_MISMATCH, TIMING_REPORT, StrykerJsAdapter, VERSION_FILE,
)


class BudgetAndResumeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write_budget(self, version="10.1.1", **changes):
        (self.root / VERSION_FILE).write_text(version)
        value = {
            "count": 1, "seconds": 150, "projected": 150, "rate": 150, "parts": 0, "remaining": 60,
            "mutants": [{"id": "0", "fileName": "/work/repo/src/x.js", "status": "Pending",
                         "location": {"start": {"line": 0, "column": 4}, "end": {"line": 1, "column": 1}}}],
        }
        (self.root / BUDGET_REPORT).write_text(json.dumps(dict(value, **changes), ensure_ascii=False), encoding="utf-8")

    def test_budget_refusal_carries_a_machine_cause_and_a_plan_without_started_mutants(self):
        self.write_budget()
        _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []})
        self.assertEqual(failures[0]["cause"], "mutation_budget_exceeded")
        self.assertIn("60 s left", failures[0]["reason"])
        self.assertIn("increase timeout_seconds", failures[0]["reason"])
        self.assertRegex(failures[0]["reason"], r"\b150\b")
        self.assertEqual(mutation["plan_size"], 1)
        self.assertEqual(mutation["budget_remaining_seconds"], 60)
        self.assertEqual(mutation["budget_mutants"], 1)
        self.assertEqual(mutation["budget_recommended_parts"], 0)
        self.assertEqual(mutation["mutants"][0]["file"], "src/x.js")
        self.assertEqual(mutation["mutants"][0]["pendingReason"], "not reached")
        self.assertEqual(mutation["mutants"][0]["location"]["end"]["line"], 2)

    def test_unverified_budget_reports_cannot_refuse_the_run(self):
        for fields, selection in (
            ({"version": "11.0.0"}, {"budget_plugins": []}),
            ({}, {}),
            ({"count": 0}, {"budget_plugins": []}),
            ({"parts": -1}, {"budget_plugins": []}),
            ({"remaining": 150}, {"budget_plugins": []}),
            ({"rate": 0}, {"budget_plugins": []}),
            ({"rate": float("inf")}, {"budget_plugins": []}),
        ):
            with self.subTest(fields=fields, selection=selection):
                self.write_budget(**fields)
                _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, selection)
                self.assertEqual(failures, [])
                self.assertIsNone(mutation)

    def test_budget_refusal_preserves_subsecond_rates_and_the_workdir_relative_plan(self):
        statuses = ["Pending", "Pending", "Pending", "NoCoverage", "Ignored"]
        mutants = [
            {"id": str(index), "fileName": "/work/repo/web/src/módulo.js", "status": status,
             "location": {"start": {"line": index}, "end": {"line": index}}}
            for index, status in enumerate(statuses)
        ]
        self.write_budget(count=3, seconds=0.25, projected=0.75, rate=0.25, parts=2, remaining=0.7, mutants=mutants)

        with mock.patch("io.text_encoding", side_effect=lambda encoding, *_: encoding or "ascii"):
            _, stages, mutation = StrykerJsAdapter().collect(
                self.root, {}, {"budget_plugins": [], "workdir_prefix": "web/"})

        self.assertEqual([(stage["name"], stage["status"], stage["cause"]) for stage in stages],
                         [("test", "fail", "mutation_budget_exceeded")])
        self.assertEqual((mutation["tool"], mutation["completeness"]), ("stryker-js", "partial"))
        self.assertEqual((mutation["budget_mutants"], mutation["plan_size"]), (3, 4))
        self.assertEqual(mutation["seconds_per_mutant_estimate"], 0.25)
        self.assertEqual(mutation["budget_remaining_seconds"], 0.7)
        self.assertEqual(mutation["budget_recommended_parts"], 2)
        # Only the advisory contains the number of parts. Its wording is presentation.
        self.assertRegex(stages[0]["reason"], r"\b2\b")
        self.assertEqual(mutation["incomplete_reason"], stages[0]["reason"])
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"src/módulo.js"})
        self.assertEqual([(m["status"], m.get("pendingReason")) for m in mutation["mutants"]],
                         [("Pending", "not reached")] * 3 + [("NoCoverage", None), ("Ignored", None)])

    def test_budget_refusal_can_record_that_no_time_remains(self):
        self.write_budget(remaining=0)
        _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []})
        self.assertEqual(failures[0]["cause"], "mutation_budget_exceeded")
        self.assertEqual(mutation["budget_remaining_seconds"], 0)

    def test_a_budget_report_that_changed_during_collection_cannot_refuse_the_run(self):
        self.write_budget()
        export = Export(sent=True, marker={"changed": ["results/" + self.root.name + "/" + BUDGET_REPORT]})

        _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []}, export)

        self.assertEqual(failures, [])
        self.assertIsNone(mutation)

    def test_a_source_change_keeps_the_budget_refusal_out_of_split_history(self):
        self.write_budget()
        (self.root / SOURCE_MISMATCH).write_text("src/x.js\n")

        _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []})

        self.assertEqual(failures[0]["cause"], "mutation_budget_exceeded")
        self.assertIs(mutation["work_comparable"], False)

    def test_budget_config_reads_utf8_plugin_names_in_an_ascii_locale(self):
        plugin = "./módulo.mjs"
        (self.root / "stryker.config.json").write_text(json.dumps({"plugins": [plugin]}, ensure_ascii=False),
                                                      encoding="utf-8")
        adapter = StrykerJsAdapter()
        options = adapter.validate_options({}, lambda key, message: self.fail(message))
        profile = type("P", (), {"workdir": ".", "options": options})()
        selection = {}

        with mock.patch("io.text_encoding", side_effect=lambda encoding, *_: encoding or "ascii"):
            adapter.snapshot_extras(profile, selection, self.root)

        self.assertEqual(selection["budget_plugins"], [plugin])

    def test_completed_report_keeps_verified_setup_and_mutation_execution_times(self):
        fixture = Path(__file__).parent / "fixtures/mutation/stryker-js/mutation.json"
        shutil.copyfile(fixture, self.root / "mutation.json")
        for version, timing, expected in (
            ("10.1.1", {"setup": 800, "execution": 525}, (800, 525)),
            ("10.1.1", {"setup": 0, "execution": 0.5}, (0, 0.5)),
            ("10.1.1", {"setup": 800, "execution": "525"}, (None, None)),
            ("10.1.1", {"setup": -1, "execution": 525}, (None, None)),
            ("10.1.1", {"setup": 800, "execution": 0}, (None, None)),
            ("10.1.1", {"setup": 800, "execution": float("inf")}, (None, None)),
            ("10.1.1", {"setup": False, "execution": 525}, (None, None)),
            ("11.0.0", {"setup": 800, "execution": 525}, (None, None)),
        ):
            with self.subTest(version=version, timing=timing):
                (self.root / VERSION_FILE).write_text(version)
                (self.root / TIMING_REPORT).write_text(json.dumps(timing))
                _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []})
                self.assertEqual(failures, [])
                self.assertEqual((mutation.get("mutation_setup_seconds"), mutation.get("mutation_execution_seconds")),
                                 expected)

    def test_completed_report_omits_timing_that_changed_during_collection(self):
        fixture = Path(__file__).parent / "fixtures/mutation/stryker-js/mutation.json"
        shutil.copyfile(fixture, self.root / "mutation.json")
        (self.root / VERSION_FILE).write_text("10.1.1")
        (self.root / TIMING_REPORT).write_text('{"setup": 800, "execution": 525}')
        export = Export(sent=True, marker={"changed": ["results/" + self.root.name + "/" + TIMING_REPORT]})

        _, failures, mutation = StrykerJsAdapter().collect(self.root, {}, {"budget_plugins": []}, export)

        self.assertEqual(failures, [])
        self.assertNotIn("mutation_execution_seconds", mutation)
        self.assertNotIn("mutation_setup_seconds", mutation)

    def test_repartitioned_part_gets_verified_outcomes_inside_its_new_span(self):
        documents = []
        for index, records in enumerate((((2, 2, "Killed"), (4, 6, "Killed")),
                                         ((3, 3, "Survived"), (2, 2, "Survived"), (8, 8, "Killed")))):
            path = self.root / str(index)
            path.mkdir()
            documents.append(path)
            mutants = [{"id": str(i), "mutatorName": "m", "replacement": "0", "status": status, "location": {
                "start": {"line": first, "column": 1}, "end": {"line": last, "column": 2},
            }} for i, (first, last, status) in enumerate(records)]
            (path / INCREMENTAL).write_text(json.dumps({"files": {"app.js": {"source": "app", "mutants": mutants}}}))
        output = self.root / "output"
        self.assertEqual(StrykerJsAdapter().combine_resume(documents, output, {"targets": ["app.js:1-5"]}, None),
                         [INCREMENTAL])
        report = json.loads((output / INCREMENTAL).read_text())
        kept = report["files"]["app.js"]["mutants"]
        self.assertEqual([(m["location"]["start"]["line"], m["status"]) for m in kept], [(3, "Survived")])

    def test_exact_resume_keeps_only_verified_results_and_refuses_empty_state(self):
        adapter = StrykerJsAdapter()
        path = self.root / INCREMENTAL
        records = [{"id": "0", "status": "Survived"}, {"id": "1", "status": "Killed"}]
        path.write_text(json.dumps({"files": {"app.js": {"mutants": records}}}), encoding="utf-8")
        measured = [{"file": "app.js", **records[0]}, {"file": "app.js", "id": "1", "status": "Pending"}]
        self.assertEqual(adapter.filter_resume(INCREMENTAL, path, measured), STATE_OK)
        kept = json.loads(path.read_text(encoding="utf-8"))["files"]["app.js"]["mutants"]
        self.assertEqual(kept, records[:1])
        self.assertEqual(adapter.filter_resume(INCREMENTAL, path, []), STATE_FAILED)

    def test_repartitioning_drops_checkpoints_with_incompatible_sources(self):
        checkpoints = []
        for index, (test_source, mutant_source) in enumerate((("same", "old"), ("same", "new"), ("changed", "old"))):
            path = self.root / str(index)
            path.mkdir()
            checkpoints.append(path)
            mutant = {"id": str(index), "mutatorName": "m", "replacement": "0", "status": "Killed", "location": {
                "start": {"line": index + 1, "column": 1}, "end": {"line": index + 1, "column": 2},
            }}
            report = {"schemaVersion": "1", "testFiles": {"app.test.js": {"source": test_source}}, "files": {
                "app.js": {"source": "same", "mutants": [mutant]},
                "other.js": {"source": mutant_source, "mutants": [mutant]},
            }}
            (path / INCREMENTAL).write_text(json.dumps(report), encoding="utf-8")
        adapter = StrykerJsAdapter()
        output = self.root / "output"
        selection = {"targets": ["app.js", "other.js"]}
        self.assertEqual(adapter.combine_resume(checkpoints, output, selection, None), [INCREMENTAL])
        files = json.loads((output / INCREMENTAL).read_text(encoding="utf-8"))["files"]
        self.assertEqual(list(files), ["app.js"])
        self.assertEqual([mutant["id"] for mutant in files["app.js"]["mutants"]], ["0", "1"])
        target = self.root / "too-large"
        with self.assertRaises(state.TooLarge) as budget:
            adapter.combine_resume(checkpoints, target, selection, 1)
        self.assertEqual(budget.exception.args, ((output / INCREMENTAL).stat().st_size,))
        self.assertFalse(target.exists())


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk") and shutil.which("cksum"), "the fragment runs in sh")
class EventsRunnerTest(unittest.TestCase):
    def run_fragment(self, version="10.1.1", configs=None, prepared=None, made=None, args=(), refused=None,
                     *, snapshot=None, command=None, no_split=False, targets=()):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for name in ("repo", "results/progon", "W", "bin"):
            (directory / name).mkdir(parents=True)
        (directory / "bin" / "node").write_text("#!/bin/sh\nprintf '%s\\n' \"$STUB_VERSION\"\n")
        (directory / "bin" / "npx").write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$STUB_ARGS\"\n"
            "printf '%s\\n' \"${PROGON_STRYKER_TIMING:-}\" > \"$STUB_TIMING\"\necho stub-ran\n")
        for name in ("node", "npx"):
            (directory / "bin" / name).chmod(0o755)
        (directory / "bin" / "custom-stryker").symlink_to("npx")
        self.repo = directory / "repo"
        adapter = StrykerJsAdapter()
        raw_options = {"args": list(args)}
        if command is not None:
            raw_options["command"] = command
        options = adapter.validate_options(raw_options, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": options, "workdir": ".", "cpu": 1, "memory_mib": 2048,
                                 "timeout_seconds": 1800})()
        selection = {"targets": [], "events": {"refused": refused, "dir": "reports/mutation/events",
                                               "configs": configs or {"stryker.config.json": "absent"}}}
        if snapshot is not None:
            for name, content in snapshot.items():
                (self.repo / name).write_text(content)
            selection = {"targets": list(targets), "budget_disabled": no_split}
            adapter.snapshot_extras(profile, selection, self.repo)
        for name, text in (prepared or {}).items():  # what `prepare` left in workdir
            (directory / "repo" / name).parent.mkdir(parents=True, exist_ok=True)
            (directory / "repo" / name).write_text(text)
        if made:
            made(directory / "repo")
        paths = script.Paths(repo=str(directory / "repo"), results=str(directory / "results"),
                             scratch=str(directory / "W"))
        fragment = adapter.test_fragment(profile, selection, script.test_context(profile, "stryker-js", paths))
        text = "\n".join(["set -u", "P=%s" % paths.progon, "W=%s" % paths.scratch, "progon_progress() { cat; }"]
                         + script.PROGON_TOOL + ["cd %s" % paths.repo, fragment])
        env = dict(os.environ, PATH="%s:%s" % (directory / "bin", os.environ.get("PATH", "")), HOME=str(directory),
                   STUB_VERSION=version, STUB_ARGS=str(directory / "args"), STUB_TIMING=str(directory / "timing-env"))
        env.pop("PROGON_STRYKER_TIMING", None)
        subprocess.run(["sh", "-c", text], env=env, capture_output=True, timeout=60)
        report = directory / "results" / "stryker-js"
        self.stream = (report / "stream.log").read_text() if (report / "stream.log").is_file() else ""
        self.argv = (directory / "args").read_text().splitlines()
        self.timing_path = (directory / "timing-env").read_text().strip()
        return self.argv[self.argv.index("--reporters") + 1], (report / "progon-channel.txt").read_text().strip()

    def test_budget_reporter_preserves_the_projects_plugin_options(self):
        project_plugins = ["@stryker-mutator/vitest-runner", "./custom plugin.mjs"]
        snapshot = {"stryker.config.json": json.dumps({"plugins": project_plugins})}
        cli_plugins = "--plugins=./custom=plugin.mjs"
        cases = (
            ("explicit config plugins", {}, True, True),
            ("explicit CLI plugins", {"args": [cli_plugins]}, True, False),
            ("custom command", {"command": ["custom-stryker", "project-arg"]}, False, False),
            ("no split", {"no_split": True}, True, False),
        )
        for case, options, events, budget in cases:
            with self.subTest(case=case):
                reporters, _ = self.run_fragment(snapshot=snapshot, **options)
                self.assertEqual("event-recorder" in reporters.split(","), events)
                self.assertEqual("progon-budget" in reporters.split(","), budget)
                plugin = self.repo.parent / "W/stryker_js_budget.mjs"
                if budget:
                    plugins = self.argv[self.argv.index("--plugins") + 1].split(",")
                    self.assertEqual(plugins, [*project_plugins, str(plugin)])
                else:
                    self.assertNotIn("--plugins", self.argv)
                self.assertEqual([arg for arg in self.argv if arg.startswith("--plugins=")], options.get("args", []))
                if "command" in options:
                    self.assertEqual(self.argv[0], "project-arg")
                self.assertEqual(plugin.is_file(), budget)
                self.assertEqual(self.timing_path, str(self.repo.parent / "results/stryker-js/mutation-timing.json")
                                 if budget else "")

    def test_budget_reporter_uses_default_discovery_and_preserves_unsupported_plugin_lists(self):
        cases = (
            ("no config", {}, True),
            ("config without plugins", {"stryker.config.json": "{}"}, True),
            ("plugin path containing a comma", {"stryker.config.json": '{"plugins":["./plugin,helper.mjs"]}'}, False),
            ("non-string plugin", {"stryker.config.json": '{"plugins":[42]}'}, False),
        )
        for case, snapshot, budget in cases:
            with self.subTest(case=case):
                reporters, _ = self.run_fragment(snapshot=snapshot)
                self.assertIn("event-recorder", reporters.split(","))
                self.assertEqual("progon-budget" in reporters.split(","), budget)
                if budget:
                    plugins = self.argv[self.argv.index("--plugins") + 1].split(",")
                    self.assertIn("@stryker-mutator/*", plugins)
                else:
                    self.assertNotIn("--plugins", self.argv)

    def test_reporters_of_the_profile_run_the_tool_without_the_recorder_and_say_why(self):
        reporters, channel = self.run_fragment(args=["--reporters=clear-text"],
                                               refused="the profile's command line sets --reporters")
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertEqual(channel, "disabled: the profile's command line sets --reporters")
        self.assertIn("stub-ran", self.stream)  # the tool's output reaches the stream the progress reads

    def test_a_known_version_adds_the_event_recorder(self):
        self.assertEqual(self.run_fragment(), ("json,progress-append-only,event-recorder", "enabled"))

    def test_another_version_runs_as_before_and_says_so(self):
        reporters, channel = self.run_fragment(version="11.0.0")
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertTrue(channel.startswith("disabled: @stryker-mutator/core 11.0.0 "))

    def test_anything_at_the_events_directory_after_prepare_turns_the_channel_off(self):
        # StrykerJS cleans eventReporter.baseDir when its recorder starts: progon makes it itself, so whatever prepare
        # left there (a directory with files, an empty one, a file, a link) is never given to it
        for name, made in (("files", lambda r: (r / "reports/mutation/events").mkdir(parents=True) or
                            (r / "reports/mutation/events/keep.txt").write_text("the project's")),
                           ("empty", lambda r: (r / "reports/mutation/events").mkdir(parents=True)),
                           ("a file", lambda r: (r / "reports/mutation").mkdir(parents=True) or
                            (r / "reports/mutation/events").write_text("x")),
                           ("a link", lambda r: (r / "reports/mutation").mkdir(parents=True) or
                            (r / "reports/mutation/events").symlink_to(r / "elsewhere"))):
            with self.subTest(case=name):
                reporters, channel = self.run_fragment(made=made)
                self.assertEqual(reporters, "json,progress-append-only")
                self.assertTrue(channel.startswith("disabled: eventReporter.baseDir reports/mutation/events exists"))

    def test_the_events_directory_is_made_fresh_when_the_channel_is_on(self):
        reporters, channel = self.run_fragment()
        self.assertEqual(channel, "enabled")
        self.assertTrue(self.repo.joinpath("reports/mutation/events").is_dir())

    def test_a_config_prepare_wrote_or_changed_turns_the_channel_off(self):
        reporters, channel = self.run_fragment(prepared={"stryker.config.json": '{"eventReporter": {"baseDir": "x"}}'})
        self.assertEqual(reporters, "json,progress-append-only")
        self.assertTrue(channel.startswith("disabled: the config stryker.config.json changed in prepare"))

    def test_only_literal_selections_check_source_changes_for_split_history(self):
        fixture = Path(__file__).parent / "fixtures/mutation/stryker-js/mutation.json"
        snapshot = {"app.js": "x++;\n", "other.js": "y++;\n"}
        for target, comparable in (("other.js", False), ("other*.js", None)):
            with self.subTest(target=target):
                self.run_fragment(snapshot=snapshot, targets=["app.js", target], prepared={"app.js": "x--;\n"})
                report_dir = self.repo.parent / "results/stryker-js"
                shutil.copyfile(fixture, report_dir / "mutation.json")

                _, failures, mutation = StrykerJsAdapter().collect(report_dir, {}, {})

                self.assertEqual(failures, [])
                self.assertIsNotNone(mutation)
                self.assertIs(mutation.get("work_comparable"), comparable)


if __name__ == "__main__":
    unittest.main()
