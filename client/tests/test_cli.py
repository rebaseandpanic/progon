"""Command-line parsing of run options and narrowing arguments, and the `show --skipped` view."""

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

from progon import model
from progon.cli import _parse_run_args, _show_skipped, cmd_list, cmd_show, cmd_wait, main
from progon.errors import EXIT_INFRASTRUCTURE, EXIT_USAGE, UsageError


class RunArgsTest(unittest.TestCase):
    def test_options_then_narrowing_with_single_dash_flags(self):
        options, narrowing = _parse_run_args(["--keep", "--timeout", "600", "-run", "TestSearch", "./internal/search/"])
        self.assertEqual(options, {"keep": True, "timeout_seconds": 600})
        self.assertEqual(narrowing, ["-run", "TestSearch", "./internal/search/"])

    def test_double_dash_ends_options(self):
        options, narrowing = _parse_run_args(["--background", "--", "--keep"])
        self.assertEqual(options, {"background": True})
        self.assertEqual(narrowing, ["--keep"])

    def test_inline_value(self):
        options, _ = _parse_run_args(["--baseline-without=fix.patch", "--cpu=2.5"])
        self.assertEqual(options, {"baseline_without": "fix.patch", "cpu": 2.5})

    def test_unknown_long_option_is_refused(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--kep"])

    def test_missing_value(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--timeout"])

    def test_invalid_number(self):
        with self.assertRaises(UsageError):
            _parse_run_args(["--memory-mib", "lots"])


class ShowSkippedTest(unittest.TestCase):
    def report(self):
        data = model.new_report({"run_id": "demo-unit-1"})
        data["results"]["tests"] = [
            model.new_test("TestA", model.SKIPPED, ["pkg/a"], message="a_test.go:4: no db"),
            model.new_test("TestB", model.SKIPPED, ["pkg/b"]),
            model.new_test("TestC", model.PASSED, ["pkg/a"]),
        ]
        return data

    def show(self, selector, as_json):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(_show_skipped(self.report(), selector, as_json), 0)
        return out.getvalue()

    def test_json_carries_the_reason_and_honours_the_suite_filter(self):
        rows = json.loads(self.show(["--skipped", "pkg/a"], True))["tests"]
        self.assertEqual([(t["name"], t["reason"]) for t in rows], [("TestA", "a_test.go:4: no db")])
        rows = json.loads(self.show(["--skipped"], True))["tests"]
        self.assertEqual([t["reason"] for t in rows], ["a_test.go:4: no db", "no reason recorded"])

    def test_text(self):
        self.assertEqual(self.show(["--skipped", "pkg/b"], False),
                         "1 skipped test(s) in 1 suite(s)\npkg/b TestB  no reason recorded\n")

    def test_one_filter_at_most(self):
        for selector in (["--skipped", "a", "b"], ["--skipped", "--new"], ["--skipped", "--bogus"]):
            with self.assertRaises(UsageError):
                _show_skipped(self.report(), selector, False)


class Config:
    def __init__(self, root):
        self.runs_dir = root / "runs"
        self.groups_dir = root / "groups"
        self.runs_dir.mkdir()
        self.groups_dir.mkdir()


def finished_run(config, run_id, kind, code, label_tests, seconds, vm):
    run_dir = config.runs_dir / run_id
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "kind": kind}))
    (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": code, "vm": vm}))
    report = model.new_report({"run_id": run_id, "project": "demo", "kind": kind, "seconds": seconds})
    report["results"]["tests"] = label_tests
    model.write_report(run_dir / "report.json", report)
    (run_dir / "summary.txt").write_text("progon demo %s: summary of %s\n" % (kind, run_id))
    return run_dir


class ListAndWaitTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)
        green = [model.new_test("TestA", model.PASSED, ["p"])]
        red = [model.new_test("TestB", model.FAILED, ["p"])]
        import os, time
        for index, (run_id, kind, code, tests) in enumerate([("demo-unit-1", "unit", 0, green),
                                                             ("demo-integ-2", "integ", 1, red),
                                                             ("demo-unit-3", "unit", 0, green)]):
            run_dir = finished_run(self.config, run_id, kind, code, tests, 10 + index, "vm%d" % (index % 2 + 1))
            os.utime(run_dir / "plan.json", (time.time() - 100 + index, time.time() - 100 + index))

    def output(self, command, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = command(self.config, args)
        return code, out.getvalue().splitlines()

    def test_list_is_newest_first_with_kind_verdict_duration_and_vm(self):
        _, lines = self.output(cmd_list, ["--limit", "2"])
        self.assertEqual(lines, ["demo-unit-3  unit  exit=0 GREEN  12s  vm1",
                                 "demo-integ-2  integ  exit=1 FAILED  11s  vm2"])

    def test_wait_for_several_prints_each_summary_and_returns_the_worst_exit(self):
        code, lines = self.output(cmd_wait, ["demo-unit-1", "demo-integ-2"])
        self.assertEqual(code, 1)
        self.assertIn("progon demo unit: summary of demo-unit-1", lines)
        self.assertIn("progon demo integ: summary of demo-integ-2", lines)
        self.assertEqual(lines[-1], "all 2 ended: demo-unit-1 exit=0, demo-integ-2 exit=1")

    def test_wait_all_with_nothing_going(self):
        self.assertEqual(self.output(cmd_wait, ["--all"]), (0, ["no run is going"]))


GOMUTANTS_SIGTERM = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"


def mutant(mutant_id, status, reason=None, source=None, file="a.go"):
    return model.new_mutant(mutant_id, file, "M", status, 1, replacement="r", source_line=source or mutant_id,
                            pending_reason=reason)


def mutation_run(config, run_id, mutation, kind="mutation", age=0):
    """A finished run of project demo with `mutation` as its mutation part; `age` seconds older than now."""
    import time
    run_dir = config.runs_dir / run_id
    run_dir.mkdir()
    (run_dir / "plan.json").write_text(json.dumps({"run_id": run_id, "project": "demo", "kind": kind}))
    (run_dir / "state.json").write_text(json.dumps({"status": "finished", "exit": 0}))
    report = model.new_report({"run_id": run_id, "project": "demo", "kind": kind, "seconds": 1})
    report["mutation"] = mutation
    model.write_report(run_dir / "report.json", report)
    (run_dir / "summary.txt").write_text("summary\n")
    stamp = time.time() - 1000 + age * -1
    os.utime(run_dir / "plan.json", (stamp, stamp))
    return run_dir


class ShowMutationCase(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.config = Config(root)

    def show(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cmd_show(self.config, list(args)), 0)
        return out.getvalue()


def gomutants_after_sigterm():
    """The final report gomutants wrote when it was stopped: Pending mutants it never ran (an old-style mutation part,
    without completeness)."""
    from progon.adapters.gomutants import GomutantsAdapter
    _, _, mutation = GomutantsAdapter().collect(GOMUTANTS_SIGTERM, {}, {})
    return mutation


class ShowIncompleteDataTest(ShowMutationCase):
    """SC-008: --survived, --timeouts, --errors never say "none" for data that is not complete."""

    VIEWS = ("--survived", "--timeouts", "--errors")

    def inputs(self):
        return {
            "partial, empty": model.new_mutation("t", [mutant("p", "Pending", "not reached")], model.PARTIAL,
                                                 "per-mutant", plan_size=1),
            "counter": model.new_mutation("t", [], model.COUNTER, "counter", plan_size=8, done=3),
            "none": model.new_mutation("t", [], model.NONE, "final"),
            "old partial": {"tool": "t", "mutants": [mutant("k", "Killed"), mutant("p", "Pending")]},
        }

    def complete_empty(self, view):
        mutation_run(self.config, "demo-mutation-0", model.new_mutation("t", [mutant("k", "Killed")], model.COMPLETE,
                                                                        "final", plan_size=1))
        return self.show("demo-mutation-0", view)

    def test_text_of_incomplete_data_differs_from_a_complete_empty_list_and_names_the_completeness(self):
        for view in self.VIEWS:
            empty = self.complete_empty(view)
            for number, (name, mutation) in enumerate(self.inputs().items(), 1):
                with self.subTest(view=view, input=name):
                    run_id = "demo-mutation-%d%s" % (number, view.strip("-"))
                    mutation_run(self.config, run_id, mutation)
                    out = self.show(run_id, view)
                    self.assertNotEqual(out, empty)
                    self.assertIn(model.completeness(mutation) if "completeness" in mutation else "partial", out)
            shutil.rmtree(self.config.runs_dir)
            self.config.runs_dir.mkdir()

    def test_a_partial_result_lists_what_it_has(self):
        mutation = model.new_mutation("t", [mutant("s", "Survived"), mutant("t", "Timeout"),
                                            mutant("e", "RuntimeError"), mutant("m", "Pending", "memory")],
                                      model.PARTIAL, "per-mutant", plan_size=4)
        mutation_run(self.config, "demo-mutation-1", mutation)
        rows = {view: [m["id"] for m in json.loads(self.show("demo-mutation-1", view, "--json"))["mutants"]]
                for view in self.VIEWS}
        self.assertEqual(rows, {"--survived": ["s"], "--timeouts": ["t"], "--errors": ["e", "m"]})
        self.assertIn("partial", self.show("demo-mutation-1", "--survived"))

    def test_the_final_report_of_a_stopped_gomutants_run_is_partial(self):
        mutation = gomutants_after_sigterm()
        self.assertTrue(any(m["status"] == "Pending" for m in mutation["mutants"]))
        mutation_run(self.config, "demo-mutation-1", mutation)
        out = self.show("demo-mutation-1", "--survived")
        self.assertIn("partial", out)
        survivors = json.loads(self.show("demo-mutation-1", "--survived", "--json"))
        self.assertEqual(survivors["completeness"], "partial")
        self.assertTrue(survivors["mutants"])

    def test_survivors_of_a_run_still_going_are_the_view_object_of_partial_data(self):
        run_dir = self.config.runs_dir / "demo-mutation-1"
        run_dir.mkdir()
        (run_dir / "plan.json").write_text(json.dumps({"run_id": "demo-mutation-1", "project": "demo",
                                                       "kind": "mutation"}))
        (run_dir / "state.json").write_text(json.dumps({"status": "running"}))
        (run_dir / "live-state.json").write_text(json.dumps({
            "updated": "10:00:00", "mutants": {"done": 3, "total": 8, "survived": 1},
            "survivors": [{"file": "a.go", "line": 3, "mutator": "M", "replacement": "r"}]}))
        document = json.loads(self.show("demo-mutation-1", "--survived", "--json"))
        self.assertEqual((document["completeness"], document["done"], document["plan_size"]), ("partial", 3, 8))
        self.assertEqual([m["file"] for m in document["mutants"]], ["a.go"])

    def test_an_old_complete_report_is_shown_as_before(self):
        mutation_run(self.config, "demo-mutation-1", {"tool": "t", "mutants": [mutant("k", "Killed")]})
        self.assertEqual(self.show("demo-mutation-1", "--survived"), "no survivors\n")
        self.assertEqual(self.show("demo-mutation-1", "--timeouts"), "no mutant timed out\n")

    def test_json_is_an_object_that_tells_the_kinds_of_empty_apart(self):
        cases = dict(self.inputs(), **{"complete, empty": model.new_mutation(
            "t", [mutant("k", "Killed")], model.COMPLETE, "final", plan_size=1)})
        seen = {}
        for number, (name, mutation) in enumerate(cases.items(), 1):
            run_id = "demo-mutation-%d" % number
            mutation_run(self.config, run_id, mutation)
            for view in self.VIEWS:
                document = json.loads(self.show(run_id, view, "--json"))
                self.assertLessEqual({"completeness", "done", "plan_size", "mutants"}, set(document), (name, view))
                seen[(name, view)] = (document["completeness"], document["done"], document["plan_size"])
        for view in self.VIEWS:
            kinds = {seen[(name, view)] for name in ("partial, empty", "counter", "none", "complete, empty")}
            self.assertEqual(len(kinds), 4, view)
        self.assertEqual(seen[("counter", "--survived")], ("counter", 3, 8))


class ShowNewSurvivorsTest(ShowMutationCase):
    """--new: each survivor new, known, or with nothing to compare against the previous finished run."""

    def classify(self, previous, current):
        if previous is not None:
            mutation_run(self.config, "demo-mutation-1", previous, age=10)
        mutation_run(self.config, "demo-mutation-2", current)
        document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))
        return {key: sorted(m["id"] for m in document[key]) for key in ("mutants", "known", "nothing_to_compare")}

    def test_each_case_of_the_previous_run(self):
        now = model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE, "final", plan_size=1)
        complete = lambda *mutants: model.new_mutation("t", list(mutants), model.COMPLETE, "final")
        partial = lambda *mutants: model.new_mutation("t", list(mutants), model.PARTIAL, "per-mutant")
        cases = {
            "killed then": (complete(mutant("x", "Killed", source="x")), "mutants"),
            "absent from complete data": (complete(mutant("y", "Killed", source="y")), "mutants"),
            "a survivor then": (complete(mutant("x", "Survived", source="x")), "known"),
            "absent from incomplete data": (partial(mutant("y", "Killed", source="y")), "nothing_to_compare"),
            "pending then": (partial(mutant("x", "Pending", "not reached", source="x")), "nothing_to_compare"),
            "an error then": (complete(mutant("x", "RuntimeError", source="x")), "nothing_to_compare"),
            "no mutation then": (None, "nothing_to_compare"),
        }
        for name, (previous, expected) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                if name == "no mutation then":
                    mutation_run(self.config, "demo-mutation-1", None, age=10)
                    previous_given = None
                else:
                    previous_given = previous
                result = self.classify(previous_given, now)
                self.assertEqual(result[expected], ["x"], result)

    def test_no_earlier_run_is_nothing_to_compare_not_an_error(self):
        now = model.new_mutation("t", [mutant("x", "Survived")], model.COMPLETE, "final")
        self.assertEqual(self.classify(None, now)["nothing_to_compare"], ["x"])
        self.assertIn("x", self.show("demo-mutation-2", "--survived", "--new"))

    def test_an_earlier_report_this_client_cannot_read_leaves_the_comparison_unavailable(self):
        previous = mutation_run(self.config, "demo-mutation-1", model.new_mutation(
            "t", [mutant("x", "Killed")], model.COMPLETE, "final"), age=10)
        document = json.loads((previous / "report.json").read_text())
        document["schema"] = "progon/99"
        (previous / "report.json").write_text(json.dumps(document))
        mutation_run(self.config, "demo-mutation-2", model.new_mutation("t", [mutant("x", "Survived")],
                                                                        model.COMPLETE, "final"))
        document = json.loads(self.show("demo-mutation-2", "--survived", "--new", "--json"))
        self.assertEqual([m["id"] for m in document["nothing_to_compare"]], ["x"])
        self.assertTrue(document["comparison_unavailable"])
        self.assertIn("x", self.show("demo-mutation-2", "--survived", "--new"))

    def test_an_earlier_record_without_its_source_line_is_no_proof_the_survivor_is_new(self):
        # an earlier report kept no source line of a Pending or failed mutant: the same file, mutator and
        # replacement may be the survivor now
        for status in ("Pending", "RuntimeError"):
            with self.subTest(status=status):
                self.setUp()
                old = model.new_mutant("x", "a.go", "M", status, 1, replacement="r")
                previous = {"tool": "t", "mutants": [old, mutant("k", "Killed", source="k")]}
                now = model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE, "final")
                result = self.classify(previous, now)
                self.assertEqual((result["mutants"], result["nothing_to_compare"]), ([], ["x"]))

    def test_an_identity_two_mutants_share_is_nothing_to_compare(self):
        twins = [mutant("x1", "Survived", source="same"), mutant("x2", "Survived", source="same")]
        previous = model.new_mutation("t", [mutant("x", "Killed", source="same")], model.COMPLETE, "final")
        result = self.classify(previous, model.new_mutation("t", twins, model.COMPLETE, "final"))
        self.assertEqual(result["nothing_to_compare"], ["x1", "x2"])


def group_dir(config, group_id, kind, parts, created):
    """A split group of project demo whose parts are finished runs ({run_id: mutation})."""
    directory = config.groups_dir / group_id
    directory.mkdir()
    rows = []
    for number, (run_id, mutation) in enumerate(parts.items(), 1):
        mutation_run(config, run_id, mutation, kind=kind)
        rows.append({"part": number, "run_id": run_id, "selection_text": "part %d" % number})
    (directory / "group.json").write_text(json.dumps({"group_id": group_id, "project": "demo", "kind": kind,
                                                      "adapter": "t", "parts": rows, "created": created}))
    return directory


class ShowGroupTest(ShowMutationCase):
    def test_json_of_a_group_is_the_same_object_with_its_parts(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("s", "Survived")], model.COMPLETE, "final",
                                                      plan_size=1),
            "demo-mutation-g1-p2": model.new_mutation("t", [], model.COUNTER, "counter", plan_size=4, done=2)}, 100)
        document = json.loads(self.show("demo-mutation-g1", "--survived", "--json"))
        self.assertEqual((document["completeness"], document["done"], document["plan_size"]), ("partial", 2, 5))
        self.assertEqual([m["id"] for m in document["mutants"]], ["s"])
        self.assertEqual(len(document["parts"]), 2)

    def test_new_compares_with_the_previous_group_of_the_same_kind(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("x", "Killed", source="x")], model.COMPLETE,
                                                      "final")}, 100)
        # a newer group of another kind, whose x was a survivor: not the one to compare with
        group_dir(self.config, "demo-other-g2", "other", {
            "demo-other-g2-p1": model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE,
                                                   "final")}, 200)
        group_dir(self.config, "demo-mutation-g3", "mutation", {
            "demo-mutation-g3-p1": model.new_mutation("t", [mutant("x", "Survived", source="x")], model.COMPLETE,
                                                      "final")}, 300)
        document = json.loads(self.show("demo-mutation-g3", "--survived", "--new", "--json"))
        self.assertEqual((document["compared_with"], [m["id"] for m in document["mutants"]]),
                         ("demo-mutation-g1", ["x"]))

    def test_new_without_a_previous_group_is_nothing_to_compare(self):
        group_dir(self.config, "demo-mutation-g1", "mutation", {
            "demo-mutation-g1-p1": model.new_mutation("t", [mutant("x", "Survived")], model.COMPLETE, "final")}, 100)
        document = json.loads(self.show("demo-mutation-g1", "--survived", "--new", "--json"))
        self.assertEqual(([m["id"] for m in document["nothing_to_compare"]], document["compared_with"]), (["x"], None))


TRACEBACK_ENV = "PROGON_TRACEBACK"  # documented in docs/configuration.md


class MainExitCodeTest(unittest.TestCase):
    """Exit 1 means only "tests failed": a bad argument is 64, anything unexpected 2, as one line."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        environment = mock.patch.dict(os.environ, {"PROGON_CONFIG": str(root / "none.toml"),
                                                   "PROGON_HOME": str(root / "home"), "PROGON_OWNER": "agent"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(TRACEBACK_ENV, None)

    def main(self, argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = main(argv)
        return code, err.getvalue()

    def test_a_bad_list_limit_is_a_usage_error(self):
        for value in ("x", "0", "-1", "2.5"):
            with self.subTest(value=value):
                code, err = self.main(["list", "--limit", value])
                self.assertEqual(code, EXIT_USAGE)
                self.assertEqual(err, "progon: list --limit takes a positive integer, not %r\n" % value)

    def test_a_limit_with_more_digits_than_int_converts_is_a_usage_error(self):
        code, err = self.main(["list", "--limit", "1" + "0" * 5000])
        self.assertEqual(code, EXIT_USAGE)
        self.assertTrue(err.startswith("progon: list --limit takes a positive integer, not '1000"))

    def test_an_unknown_home_directory_is_a_configuration_error(self):
        # A uid without a passwd entry and no HOME: pathlib cannot find a home for the default paths.
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "PROGON_CONFIG", "PROGON_HOME"):
            os.environ.pop(name, None)
        out = io.StringIO()
        with mock.patch("pathlib.Path.home", side_effect=RuntimeError("Could not determine home directory.")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["list"])
        self.assertEqual(code, EXIT_USAGE)
        self.assertEqual(out.getvalue(), "configuration error: stage=config reason=cannot determine the home directory "
                                         "(no HOME, and the uid has no passwd entry): set HOME, or set PROGON_CONFIG "
                                         "and PROGON_HOME to absolute paths\n")

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_an_unknown_user_without_an_owner_refuses_a_run_before_any_vm(self):
        root = Path(os.environ["PROGON_HOME"]).parent
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        (repo / "go.mod").write_text("module example.com/demo\n")
        profile = root / "demo.toml"
        profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                           '[kind.unit]\n')
        os.environ.pop("PROGON_OWNER")
        os.environ.update({"PROGON_VM_HOSTS": "tester@vm.invalid", "PROGON_VM_ROOT": "/srv/progon",
                           "PROGON_NO_AUTO_UPDATE": "1"})
        out = io.StringIO()
        with mock.patch("getpass.getuser", side_effect=KeyError("getpwuid(): uid not found: 1000")), \
                mock.patch("progon.server.SshTransport", side_effect=AssertionError("no VM may be contacted")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = main(["demo", "unit", "--profile", str(profile)])
        self.assertEqual(code, EXIT_USAGE)
        self.assertEqual(out.getvalue().splitlines()[-1], "configuration error: stage=config reason=cannot determine "
                                                          "the run owner: set PROGON_OWNER or run.owner")

    def test_a_cpu_that_is_not_a_finite_number_is_a_usage_error(self):
        root = Path(os.environ["PROGON_HOME"]).parent
        (root / "repo").mkdir()
        profile = root / "demo.toml"
        profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                           '[kind.unit]\n')
        for value in ("nan", "inf", "-1", "0.0001"):  # 0.0001 would be sent rounded to 0
            with self.subTest(value=value):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    code = main(["check", "demo", "unit", "--profile", str(profile), "--cpu", value])
                self.assertEqual(code, EXIT_USAGE)
                self.assertIn("reason=--cpu: must be a positive number", out.getvalue())

    def test_an_unexpected_exception_is_one_line_and_exit_two(self):
        with mock.patch("progon.cli.cmd_list", side_effect=RuntimeError("disk\nfull")):
            code, err = self.main(["list"])
            self.assertEqual(code, EXIT_INFRASTRUCTURE)
            self.assertEqual(err, "progon: internal error: RuntimeError: disk full (%s=1 prints the traceback)\n"
                             % TRACEBACK_ENV)
            with mock.patch.dict(os.environ, {TRACEBACK_ENV: "1"}):
                code, err = self.main(["list"])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(err.startswith("Traceback (most recent call last):"))
        self.assertTrue(err.endswith("progon: internal error: RuntimeError: disk full (%s=1 prints the traceback)\n"
                                     % TRACEBACK_ENV))


class QuotaWaitTest(unittest.TestCase):
    def test_option(self):
        options, _ = _parse_run_args(["--quota-wait", "120"])
        self.assertEqual(options["quota_wait_seconds"], 120)


class ClosedOutputTest(unittest.TestCase):
    def test_a_reader_that_goes_away_does_not_stop_the_command(self):
        # `progon ... | head` closes the pipe early; the run must still reach its end (state, cleanup).
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        marker = directory / "reached-the-end"
        program = ("import sys; sys.path.insert(0, %r)\nfrom progon.cli import _emit\n"
                   "for n in range(20000): _emit('line %%d' %% n)\nopen(%r, 'w').write('yes')\n"
                   % (str(Path(__file__).resolve().parents[1]), str(marker)))
        process = subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(process.stdout.readline(), b"line 0\n")
        process.stdout.close()
        _, stderr = process.communicate(timeout=60)
        self.assertEqual((process.returncode, stderr), (0, b""))
        self.assertEqual(marker.read_text(), "yes")


if __name__ == "__main__":
    unittest.main()
