"""The partial-result counts of a mutation run (docs/model.md, "Partial results")."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from progon import model


def mutant(mutant_id, status, reason=None):
    return model.new_mutant(mutant_id, "calc.go", "M", status, 1, pending_reason=reason)


class MeasuredCountsTest(unittest.TestCase):
    # One of each status, two Pending (lost, not reached) and one mutant of the plan without an identity.
    MIXED = [mutant("k", "Killed"), mutant("s", "Survived"), mutant("t", "Timeout"), mutant("n", "NoCoverage"),
             mutant("c", "CompileError"), mutant("r", "RuntimeError"), mutant("p1", "Pending", "result lost"),
             mutant("p2", "Pending", "not reached")]

    def counts(self, mutants, **fields):
        fields.setdefault("completeness", model.PARTIAL)
        fields.setdefault("source", "per-mutant")
        return model.measured_counts(model.new_mutation("tool", mutants, **fields))

    def test_with_m_known_measured_errors_and_not_measured_add_up_to_m(self):
        counts = self.counts(self.MIXED, plan_size=9, unlisted=1)
        self.assertEqual((counts["measured"], counts["errors"], counts["not_measured"]), (4, 2, 3))
        self.assertEqual((counts["killed"], counts["survived"], counts["timeout"], counts["no_coverage"]),
                         (1, 1, 1, 1))
        self.assertEqual(counts["pending_reasons"], {"result lost": 1, "not reached": 1})
        self.assertEqual((counts["plan_size"], counts["consistent"]), (9, True))
        # numbers that do not add up to M say so
        self.assertIs(self.counts(self.MIXED, plan_size=12, unlisted=1)["consistent"], False)

    def test_with_m_unknown_there_is_no_sum_to_check(self):
        counts = self.counts(self.MIXED, plan_size=None)
        self.assertEqual((counts["measured"], counts["errors"], counts["not_measured"]), (4, 2, 2))
        self.assertEqual((counts["plan_size"], counts["consistent"]), (None, None))

    def test_records_of_one_mutant_give_one_result_the_last_reliable_one(self):
        mutants = [mutant("a", "Killed"), mutant("a", "Pending", "result lost"),  # a retry lost: Killed stands
                   mutant("b", "Pending", "result lost"), mutant("b", "Survived"),  # a later result
                   mutant("c", "Killed"), mutant("c", "Survived"),  # two results: the last one
                   mutant("d", "Pending", "not reached"), mutant("d", "Pending", "result lost")]
        counts = self.counts(mutants, plan_size=4)
        self.assertEqual((counts["measured"], counts["killed"], counts["survived"]), (3, 1, 2))
        self.assertEqual((counts["not_measured"], counts["pending_reasons"]), (1, {"result lost": 1}))
        self.assertIs(counts["consistent"], True)

    def test_reused_results_count_in_n_and_are_shown_apart(self):
        # R: three of the measured mutants came from the incremental state
        counts = self.counts([mutant("a", "Killed"), mutant("b", "Killed"), mutant("c", "Timeout"),
                              mutant("d", "Survived")], plan_size=4, reused=3, completeness=model.COMPLETE)
        self.assertEqual((counts["measured"], counts["reused"]), (4, 3))

    def test_mutants_without_an_identity_are_not_measured(self):
        counts = self.counts([mutant("a", "Killed")], plan_size=3, unlisted=2)
        self.assertEqual((counts["not_measured"], counts["unlisted"], counts["consistent"]), (2, 2, True))

    def test_a_counter_gives_done_of_m_and_no_other_number(self):
        counts = model.measured_counts(model.new_mutation("tool", [], model.COUNTER, "counter", plan_size=10,
                                                          done=4))
        self.assertEqual((counts["done"], counts["plan_size"]), (4, 10))
        for key in ("measured", "errors", "not_measured", "killed", "survived"):
            self.assertIsNone(counts[key], key)  # unknown, never 0

    def test_no_data_gives_no_number(self):
        counts = model.measured_counts(model.new_mutation("tool", [], model.NONE, "final"))
        self.assertEqual((counts["completeness"], counts["measured"], counts["done"]), (model.NONE, None, None))


class MutationFieldsTest(unittest.TestCase):
    """The fields of a mutation part, its counts and its export as docs/model.md names them."""

    def test_a_counter_s_counts_have_every_key_with_its_source(self):
        counts = model.measured_counts(model.new_mutation("t", [], model.COUNTER, "counter", plan_size=9, done=3))
        self.assertEqual({k: counts[k] for k in ("completeness", "source", "done", "plan_size", "unlisted",
                                                 "pending_reasons")},
                         {"completeness": "counter", "source": "counter", "done": 3, "plan_size": 9, "unlisted": None,
                          "pending_reasons": None})

    def test_records_without_m_and_unlisted_mutants_make_m(self):
        mutation = {"tool": "t", "mutants": [mutant("a", "Killed"), mutant("b", "Pending", "result lost")],
                    "unlisted": 2, "completeness": "partial"}
        self.assertEqual(model.measured_counts(mutation)["plan_size"], 4)

    def test_unlisted_mutants_make_complete_looking_data_partial(self):
        mutation = model.new_mutation("t", [mutant("a", "Killed")], model.COMPLETE, "per-mutant", plan_size=None,
                                      unlisted=1)  # (no M to fall short of: only the unlisted mutant says partial)
        self.assertEqual(model.completeness(mutation), "partial")

    def test_the_part_s_keys(self):
        mutation = model.new_mutation("t", [], model.PARTIAL, "per-mutant", notes=["n"])
        self.assertEqual((mutation["tool"], mutation["unbound_oom"], mutation["notes"]), ("t", False, ["n"]))
        self.assertNotIn("notes", model.new_mutation("t", [], model.PARTIAL, "per-mutant"))
        self.assertEqual(model.new_export(("repo/a/*",), marker={"exported": 1}),
                         {"declared": ["repo/a/*"], "server_unsupported": False, "marker": {"exported": 1}})

    def test_a_pending_reason_only_on_a_pending_mutant(self):
        with self.assertRaises(ValueError):
            model.new_mutant("a", "f", "m", "Killed", 1, pending_reason="signal")
        self.assertEqual(model.new_mutant("a", "f", "m", "Pending", 1, pending_reason="signal")["pendingReason"],
                         "signal")


class FinalReportPlanTest(unittest.TestCase):
    def test_m_of_a_final_report_leaves_ignored_mutants_out(self):
        # a report of an earlier progon: no plan_size, its records (but Ignored) are the plan
        mutation = {"tool": "tool", "mutants": [mutant("a", "Killed"), mutant("b", "Ignored"), mutant("c", "Survived"),
                                                mutant("c", "Survived")]}
        counts = model.measured_counts(mutation)
        self.assertEqual((counts["plan_size"], counts["measured"], counts["consistent"]), (2, 2, True))

    def test_m_the_adapter_gives_stands(self):
        # a part of a split, or a run narrowed to targets or --since: the adapter's plan of this run, not every
        # mutant the tool listed
        counts = model.measured_counts(model.new_mutation("tool", [mutant("a", "Killed"), mutant("b", "Ignored")],
                                                          model.PARTIAL, "per-mutant", plan_size=3))
        self.assertEqual((counts["plan_size"], counts["not_measured"], counts["consistent"]), (3, 0, False))


class OldReportCompletenessTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def read(self, mutation):
        report = model.new_report({"run_id": "demo-mutation-1"})
        report["mutation"] = mutation
        path = self.directory / "report.json"
        path.write_text(json.dumps(report))
        return model.read_report(path)["mutation"]

    def test_an_old_report_is_partial_with_a_pending_mutant_else_complete(self):
        for mutants, expected in (([{"id": "a", "status": "Killed"}, {"id": "b", "status": "Pending"}], "partial"),
                                  ([{"id": "a", "status": "Killed"}, {"id": "b", "status": "Survived"}], "complete"),
                                  ([], "complete")):
            with self.subTest(expected=expected, mutants=len(mutants)):
                self.assertEqual(self.read({"tool": "t", "mutants": mutants})["completeness"], expected)

    def test_a_record_that_could_not_be_read_is_never_complete_data(self):
        mutation = {"tool": "t", "mutants": [{"id": "a", "status": "Killed", "location": {"start": {"line": 1}}}],
                    "completeness": "complete", "unreadable": 1}
        self.assertEqual(model.completeness(mutation), "partial")
        self.assertEqual(model.completeness(dict(mutation, unreadable=0)), "complete")

    def test_the_field_wins_over_the_rule(self):
        mutation = {"tool": "t", "mutants": [{"id": "a", "status": "Pending"}], "completeness": "counter"}
        self.assertEqual(self.read(mutation)["completeness"], "counter")
        mutation["completeness"] = "complete"
        self.assertEqual(self.read(mutation)["completeness"], "complete")

    def test_bad_report_sections_raise_a_value_error_identifying_the_file(self):
        path = self.directory / "damaged.json"
        for field, value in (("stages", None), ("results", {"tests": {}}), ("mutation", {"mutants": {}})):
            with self.subTest(field=field):
                model.write_report(path, dict(model.new_report({}), **{field: value}))
                with self.assertRaises(ValueError) as error:
                    model.read_report(path)
                self.assertIn(path.name, str(error.exception))


class ImageBuildMetaTest(unittest.TestCase):
    """meta.image_build: each image of the stage and the stage's own time, only added to meta."""

    def test_the_fields_of_each_image_and_of_the_stage(self):
        stage = {"state": "succeeded", "seconds": 640, "image_id": "sha256:" + "c" * 64,
                 "images": [{"folder": "base", "key": "a" * 64, "image_id": "sha256:" + "b" * 64, "result": "built",
                             "seconds": 600, "registry_checked": True, "evicted": {"count": 0}}]}
        logs = [{"folder": "base", "size": 10, "kept": 10, "complete": True, "error": None},
                {"folder": "ci", "size": 10, "kept": 4, "complete": True, "error": "vm1 image-build: ssh_failed (x)"}]
        meta = model.new_image_build("ci", stage, logs)
        self.assertEqual(set(meta), {"final", "state", "seconds", "images", "error", "logs", "log_incomplete"})
        self.assertEqual((meta["final"], meta["state"], meta["seconds"], meta["error"]), ("ci", "succeeded", 640, None))
        self.assertEqual(meta["images"], [{"folder": "base", "key": "a" * 64, "result": "built", "seconds": 600,
                                           "image_id": "sha256:" + "b" * 64, "registry_checked": True}])
        self.assertEqual(meta["logs"], [{"folder": "base", "size": 10, "kept": 10, "complete": True},
                                        {"folder": "ci", "size": 10, "kept": 4, "complete": True}])
        self.assertEqual(meta["log_incomplete"], ["ci"])

    def test_a_failure_keeps_its_code_place_and_bounded_tail(self):
        # the message is a field of meta.image_build.error (model.md): the summary tells a cancel by it
        stage = {"state": "failed", "error": {"code": "image_build_timeout", "message": "m", "details": {
            "folder": "base", "step": 2, "mode": "build", "tail": ["y" * 500] * 30}}}
        error = model.new_image_build("ci", stage, [])["error"]
        self.assertEqual((error["code"], error["message"], error["folder"], error["step"], error["mode"]),
                         ("image_build_timeout", "m", "base", 2, "build"))
        self.assertEqual(len(error["tail"]), 20)
        self.assertEqual(max(len(line) for line in error["tail"]), 200)

    def test_it_is_written_and_read_with_the_report_and_changes_no_other_field(self):
        plain = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        data = model.new_report({"run_id": "demo-unit-1", "project": "demo", "kind": "unit"})
        data["meta"]["image_build"] = model.new_image_build("ci", {"state": "succeeded", "images": []}, [])
        path = Path(tempfile.mkdtemp()) / "report.json"
        self.addCleanup(shutil.rmtree, path.parent)
        model.write_report(path, data)
        read = model.read_report(path)
        self.assertEqual(read["meta"]["image_build"]["final"], "ci")
        self.assertEqual({k: v for k, v in read["meta"].items() if k != "image_build"}, plain["meta"])


if __name__ == "__main__":
    unittest.main()
