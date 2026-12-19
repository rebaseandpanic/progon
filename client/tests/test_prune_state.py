"""Kept tool state reuses only Killed and Timeout results.

The fixtures in fixtures/mutation/state/ are the state files real `--full --baseline` runs of the samples kept
(gomutants v0.7.4 on go-mutation, StrykerJS 10.1.1 on js-stryker, Stryker.NET 5.1.0 on dotnet-mutation, each with a
`twice` function and its test added). Their tools reported Killed and Survived (and Stryker.NET Ignored) only; the
other statuses a tool writes are added to a copy as entries of the same shape, so the allowlist meets each of them.
"""

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.adapters.stryker_net import StrykerNetAdapter

STATE = Path(__file__).parent / "fixtures" / "mutation" / "state"


def identity(entry):
    return (entry["rel_file"], entry["line"], entry["col"], entry["type"], entry["replacement"])


class PruneCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)

    def copy(self, name, document):
        path = self.directory / name
        path.write_text(json.dumps(document))
        return path


class GomutantsCacheTest(PruneCase):
    def document(self):
        document = json.loads((STATE / "gomutants-cache.json").read_text())
        killed = next(e for e in document["entries"] if e["status"] == "KILLED")
        extra = []
        for status, column in (("TIMED OUT", 90), ("NOT VIABLE", 91), ("EQUIVALENT", 92), ("PENDING", 93)):
            entry = dict(copy.deepcopy(killed), status=status, col=column)
            extra.append(entry)
        document["entries"] += extra
        return document

    def test_only_killed_and_timed_out_outcomes_stay_and_the_rest_of_the_cache_is_kept(self):
        document = self.document()
        self.assertEqual(sum(e["status"] == "LIVED" for e in document["entries"]), 12)  # the run's survivors
        path = self.copy("gomutants-cache.json", document)
        dropped = GomutantsAdapter().prune_state("gomutants-cache.json", path)
        after = json.loads(path.read_text())
        self.assertEqual(dropped, 12 + 3)  # 12 LIVED, NOT VIABLE, EQUIVALENT, PENDING
        self.assertEqual(sorted({e["status"] for e in after["entries"]}), ["KILLED", "TIMED OUT"])
        self.assertEqual(len(after["entries"]), 25 + 1)
        ids = {identity(e) for e in after["entries"]}
        self.assertIn(("calc.go", 5, 7, "CONDITIONALS_NEGATION", ">="), ids)  # KILLED in the run
        self.assertNotIn(("calc.go", 5, 7, "CONDITIONALS_BOUNDARY", "<="), ids)  # LIVED in the run
        for key in ("schema_version", "go_module", "tool_version", "go_toolchain", "coverage_key", "coverage_profile"):
            self.assertEqual(after[key], document[key], key)

    def test_a_cache_of_a_format_progon_does_not_read_is_not_reused(self):
        # (progon-356) its statuses are not known to mean what progon keeps: the run starts without it, and a run's
        # cache of that format is not kept for the next run either
        for change in (lambda e: e.update(status="DETECTED"), lambda e: e.pop("rel_file")):
            document = self.document()
            change(document["entries"][0])
            path = self.copy("gomutants-cache.json", document)
            self.assertEqual(GomutantsAdapter().prune_state("gomutants-cache.json", path), 0)
            self.assertFalse(path.exists())
            path = self.copy("gomutants-cache.json", document)
            pending = [{"status": "Pending", "file": "calc.go", "location": {"start": {"line": 5, "column": 7}},
                        "replacement": "<="}]
            self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path, pending),
                             "failed")

    def test_another_entry_of_the_state_is_left_alone(self):
        path = self.copy("other.json", self.document())
        before = path.read_bytes()
        self.assertEqual(GomutantsAdapter().prune_state("other.json", path), 0)
        self.assertEqual(path.read_bytes(), before)


class GomutantsDropUnmeasuredTest(PruneCase):
    """A --full --baseline run keeps no cache entry of a mutant it did not measure (Pending)."""

    def test_only_the_entries_of_pending_mutants_go(self):
        source = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"
        document = json.loads((source / "gomutants-run-cache.json").read_text())
        path = self.copy("gomutants-cache.json", document)
        report = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, report)
        shutil.copyfile(source / "stream.log", report / "stream.log")
        shutil.copyfile(source / "gomutants-run-cache.json", report / "gomutants-run-cache.json")
        mutants = GomutantsAdapter().collect(report, {}, {"targets": []})[2]["mutants"]
        unmeasured = mutants[0]
        unmeasured.update(status="Pending", pendingReason="signal")
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path, mutants), "ok")
        kept = json.loads(path.read_text())["entries"]
        self.assertEqual(len(kept), len(document["entries"]) - 1)
        start = unmeasured["location"]["start"]
        self.assertNotIn((start["line"], start["column"], unmeasured["replacement"]),
                         [(e["line"], e["col"], e["replacement"]) for e in kept])

    def test_a_place_of_two_mutants_loses_only_the_pending_one_s_entry_or_nothing_is_kept(self):
        source = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"
        document = json.loads((source / "gomutants-run-cache.json").read_text())
        at_5_7 = sorted(e["replacement"] for e in document["entries"] if (e["line"], e["col"]) == (5, 7))
        self.assertEqual(at_5_7, ["<=", ">="])
        place = {"file": "calc/calc.go", "location": {"start": {"line": 5, "column": 7}}, "status": "Pending",
                 "mutatorName": "CONDITIONALS_BOUNDARY"}
        path = self.copy("gomutants-cache.json", document)
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path,
                                                                  [dict(place, replacement="<=")]), "ok")
        left = sorted(e["replacement"] for e in json.loads(path.read_text())["entries"]
                      if (e["line"], e["col"]) == (5, 7))
        self.assertEqual(left, [">="])
        # a Pending mutant of that place without its edit cannot be told from the other: nothing is kept
        path = self.copy("gomutants-cache.json", document)
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path, [place]), "failed")

    def test_the_mutant_s_type_picks_its_entry_and_an_unknown_type_fits_any(self):
        # two entries of one place and edit, of other types: the Pending mutant's type picks its own; a mutant whose
        # type is not known ("?") fits its place and edit alone, here one entry
        source = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"
        document = json.loads((source / "gomutants-run-cache.json").read_text())
        entry = next(e for e in document["entries"] if (e["line"], e["col"], e["replacement"]) == (5, 7, "<="))
        twin = dict(copy.deepcopy(entry), type="OTHER_TYPE", original="<x")
        document["entries"].append(twin)
        place = {"file": "calc/calc.go", "location": {"start": {"line": 5, "column": 7}}, "status": "Pending",
                 "replacement": "<="}
        path = self.copy("gomutants-cache.json", document)
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state(
            "gomutants-cache.json", path, [dict(place, mutatorName=entry["type"])]), "ok")
        left = [e["type"] for e in json.loads(path.read_text())["entries"]
                if (e["line"], e["col"], e["replacement"]) == (5, 7, "<=")]
        self.assertEqual(left, ["OTHER_TYPE"])
        document["entries"].remove(twin)
        path = self.copy("gomutants-cache.json", document)
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state(
            "gomutants-cache.json", path, [dict(place, mutatorName="?")]), "ok")
        self.assertNotIn((5, 7, "<="), [(e["line"], e["col"], e["replacement"])
                                        for e in json.loads(path.read_text())["entries"]])

    def test_a_pending_mutant_without_its_place_keeps_nothing(self):
        # gomutants.json named the mutant but not its place: no cache entry can be found to be dropped
        source = Path(__file__).parent / "fixtures" / "mutation" / "gomutants-sigterm"
        path = self.copy("gomutants-cache.json", json.loads((source / "gomutants-run-cache.json").read_text()))
        placeless = {"id": "calc/calc.go:Clamp:CONDITIONALS_BOUNDARY#1", "file": "calc/calc.go", "status": "Pending",
                     "location": {"start": {"line": 0}}, "replacement": "<=", "mutatorName": "CONDITIONALS_BOUNDARY"}
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path, [placeless]),
                         "failed")

    def test_a_cache_that_cannot_be_rewritten_is_not_kept(self):
        path = self.copy("gomutants-cache.json", {"entries": "not a list"})
        pending = [{"status": "Pending", "file": "calc/calc.go", "location": {"start": {"line": 5, "column": 7}}}]
        self.assertEqual(GomutantsAdapter().drop_unmeasured_state("gomutants-cache.json", path, pending), "failed")


class StrykerJsDropUnmeasuredTest(PruneCase):
    def test_only_the_pending_mutants_leave_the_kept_incremental_file(self):
        from progon.adapters.mutation import mte_mutants
        source = Path(__file__).parent / "fixtures" / "mutation" / "stryker-js-events" / "cancel" / "incremental.json"
        document = json.loads(source.read_text())
        mutants = mte_mutants(json.loads(source.read_text()), "incremental")[0]  # the run's: as it measured them
        pending = mutants[0]
        pending.update(status="Pending", pendingReason="signal")
        path = self.copy("stryker-incremental.json", document)
        self.assertEqual(StrykerJsAdapter().drop_unmeasured_state("stryker-incremental.json", path, mutants), "ok")
        kept = [m["id"] for f in json.loads(path.read_text())["files"].values() for m in f["mutants"]]
        self.assertEqual(sorted(kept), sorted(m["id"] for m in mutants[1:]))
        path = self.copy("stryker-incremental.json", {"files": []})
        self.assertEqual(StrykerJsAdapter().drop_unmeasured_state("stryker-incremental.json", path, mutants), "failed")


class StrykerJsKeepsOnlyWhatTheRunEstablishedTest(PruneCase):
    """The kept incremental file: a record the run did not establish, of no id, or that disagrees, is not reused."""

    SOURCE = Path(__file__).parent / "fixtures" / "mutation" / "stryker-js-events" / "acts-1runner" / "mutation.json"

    def report_mutants(self):
        from progon.adapters.mutation import parse_mte
        return parse_mte(self.SOURCE)[0]

    def test_a_record_the_run_did_not_establish_is_dropped(self):
        document = json.loads(self.SOURCE.read_text())
        entry = next(iter(document["files"].values()))
        entry["mutants"].append(dict(entry["mutants"][0], id="extra", status="Killed"))
        path = self.copy("stryker-incremental.json", document)
        self.assertEqual(StrykerJsAdapter().drop_unmeasured_state("stryker-incremental.json", path,
                                                                  self.report_mutants()), "ok")
        kept = [m["id"] for f in json.loads(path.read_text())["files"].values() for m in f["mutants"]]
        self.assertNotIn("extra", kept)
        self.assertEqual(len(kept), 27)

    def test_a_record_of_no_id_or_that_disagrees_keeps_nothing(self):
        for change in ({"id": None}, {"status": "Survived"}):
            with self.subTest(change=change):
                document = json.loads(self.SOURCE.read_text())
                entry = next(iter(document["files"].values()))
                killed = next(m for m in entry["mutants"] if m["status"] == "Killed")
                killed.update(change)
                path = self.copy("stryker-incremental.json", document)
                self.assertEqual(StrykerJsAdapter().drop_unmeasured_state("stryker-incremental.json", path,
                                                                          self.report_mutants()), "failed")


class MteRecordWithoutIdTest(PruneCase):
    def test_a_killed_record_of_no_id_is_not_reused(self):
        path = self.copy("stryker-incremental.json", {"files": {"src/a.js": {"mutants": [
            {"id": "1", "status": "Killed"}, {"status": "Killed"}, {"id": "", "status": "Timeout"}]}}})
        StrykerJsAdapter().prune_state("stryker-incremental.json", path)
        kept = json.loads(path.read_text())["files"]["src/a.js"]["mutants"]
        self.assertEqual(kept, [{"id": "1", "status": "Killed"}])


class MteStateTest(PruneCase):
    CASES = (
        # adapter, kept file, a Killed (file, id), a Survived (file, id), Killed and Survived in the run, and the file
        # keys after the prune (Stryker.NET's relative to its projectRoot, see test_stryker_net_keys...)
        (StrykerJsAdapter(), "stryker-incremental.json", ("src/extra.js", "0"), ("src/numbers.js", "5"), 20, 5,
         {"src/extra.js": "src/extra.js", "src/numbers.js": "src/numbers.js"}),
        (StrykerNetAdapter(), "stryker-net-baseline.json", ("/work/repo/Calc/Extra.cs", "1"),
         ("/work/repo/Calc/Numbers.cs", "4"), 13, 4,
         {"/work/repo/Calc/Extra.cs": "Extra.cs", "/work/repo/Calc/Numbers.cs": "Numbers.cs"}),
    )

    def test_only_killed_and_timeout_results_stay(self):
        for adapter, name, killed, survived, killed_count, survived_count, keys in self.CASES:
            with self.subTest(adapter=adapter.name):
                document = json.loads((STATE / name).read_text())
                statuses = [m["status"] for f in document["files"].values() for m in f["mutants"]]
                self.assertEqual((statuses.count("Killed"), statuses.count("Survived")), (killed_count, survived_count))
                mutants = document["files"][killed[0]]["mutants"]
                template = next(m for m in mutants if m["id"] == killed[1])
                for status in ("Timeout", "NoCoverage", "RuntimeError", "CompileError", "Ignored", "Pending"):
                    mutants.append(dict(copy.deepcopy(template), id="extra-" + status, status=status))
                path = self.copy(name, document)
                others = len(statuses) - killed_count + 5  # everything else, and the five added non-Timeout ones
                self.assertEqual(adapter.prune_state(name, path), others)
                after = json.loads(path.read_text())
                kept = {(f, m["id"]): m["status"] for f, info in after["files"].items() for m in info["mutants"]}
                self.assertEqual(sorted(set(kept.values())), ["Killed", "Timeout"])
                self.assertEqual(len(kept), killed_count + 1)
                self.assertEqual(kept[(keys[killed[0]], killed[1])], "Killed")
                self.assertEqual(kept[(keys[killed[0]], "extra-Timeout")], "Timeout")
                self.assertNotIn((keys[survived[0]], survived[1]), kept)
                self.assertEqual(after["schemaVersion"], document["schemaVersion"])
                self.assertEqual(sorted(after["files"]), sorted(keys.values()))

    def test_a_file_that_is_not_json_is_not_sent(self):
        for adapter, name, *_ in self.CASES + ((GomutantsAdapter(), "gomutants-cache.json", None, None, 0, 0, {}),):
            with self.subTest(adapter=adapter.name):
                path = self.directory / name
                path.write_text('{"files": {"cut off')
                self.assertEqual(adapter.prune_state(name, path), 0)
                self.assertFalse(path.exists())

    def test_json_of_another_shape_is_not_sent(self):
        shapes = {"stryker-incremental.json": (b'{"files": [{}]}', b'[]', b'{"files": {"a.js": {"mutants": {}}}}'),
                  "stryker-net-baseline.json": (b'{"files": [{}]}', b'"text"'),
                  "gomutants-cache.json": (b'{"entries": {"a": 1}}', b'[{}]', b'{"schema_version": 12}')}
        adapters = {"stryker-incremental.json": StrykerJsAdapter(), "stryker-net-baseline.json": StrykerNetAdapter(),
                    "gomutants-cache.json": GomutantsAdapter()}
        for name, contents in shapes.items():
            for data in contents:
                with self.subTest(file=name, data=data):
                    path = self.directory / name
                    path.write_bytes(data)
                    self.assertEqual(adapters[name].prune_state(name, path), 0)
                    self.assertFalse(path.exists())

    def test_a_file_with_nothing_to_drop_or_rekey_is_not_rewritten(self):
        for adapter, name, *_, keys in self.CASES:
            with self.subTest(adapter=adapter.name):
                document = json.loads((STATE / name).read_text())
                document["files"] = {keys[key]: info for key, info in document["files"].items()}
                for info in document["files"].values():
                    info["mutants"] = [m for m in info["mutants"] if m["status"] == "Killed"]
                path = self.copy(name, document)
                before = path.read_bytes()
                self.assertEqual(adapter.prune_state(name, path), 0)
                self.assertEqual(path.read_bytes(), before)


    def test_stryker_net_keys_its_files_as_its_baseline_filter_looks_them_up(self):
        # Stryker.NET 5.1.0 saves the report keyed by full path and looks a file up by its path relative to the project
        # under test, the report's projectRoot; a key outside it (another project) stays and matches nothing.
        document = json.loads((STATE / "stryker-net-baseline.json").read_text())
        self.assertEqual(document["projectRoot"], "/work/repo/Calc")
        document["files"]["/work/repo/Other/X.cs"] = {"language": "cs", "source": "", "mutants": []}
        path = self.copy("stryker-net-baseline.json", document)
        StrykerNetAdapter().prune_state("stryker-net-baseline.json", path)
        self.assertEqual(sorted(json.loads(path.read_text())["files"]), ["/work/repo/Other/X.cs", "Extra.cs",
                                                                        "Numbers.cs"])


if __name__ == "__main__":
    unittest.main()
