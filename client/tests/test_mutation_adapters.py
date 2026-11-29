"""Mutation adapters: real reports and logs of the samples in tests/samples.

- gomutants 0.7.3 over go-mutation, StrykerJS 10.0 over js-stryker,
  Stryker.NET 5.1 over dotnet-mutation, mutmut 3.8.1 over python-mutation.
- stryker-js/progress-append-only.log holds the progress lines of a longer
  StrykerJS run (the sample finishes before the reporter prints any).

Each sample tests its `sign`/`Sign` function without the zero case and its
clamp boundaries without equal values, so the boundary mutants there survive.
"""

import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutmut import MutmutAdapter
from progon.adapters.mutmut_locate import function_line, locate
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.adapters.stryker_net import StrykerNetAdapter
from progon.errors import NothingToMutate, UsageError
from progon.script import _progress_function

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"
SAMPLES = Path(__file__).parent / "samples"


def survivors(mutation):
    return {(m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"] if m["status"] == "Survived"}


class GomutantsTest(unittest.TestCase):
    def test_report_paths_are_module_relative_and_boundaries_survive(self):
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"calc/calc.go"})
        # Clamp boundaries (lines 5, 8) and Sign around zero (lines 16, 19).
        self.assertTrue({("calc/calc.go", 5), ("calc/calc.go", 8), ("calc/calc.go", 16), ("calc/calc.go", 19)}
                        <= survivors(mutation))

    def test_missing_report_is_no_mutation_result(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        self.assertIsNone(GomutantsAdapter().collect(directory, {}, {})[2])


class StrykerJsTest(unittest.TestCase):
    def test_survivors(self):
        _, _, mutation = StrykerJsAdapter().collect(FIXTURES / "stryker-js", {}, {})
        self.assertTrue({("src/numbers.js", 2), ("src/numbers.js", 5), ("src/numbers.js", 12), ("src/numbers.js", 15)}
                        <= survivors(mutation))
        line2 = [m for m in mutation["mutants"] if m["status"] == "Survived" and m["location"]["start"]["line"] == 2]
        self.assertEqual(line2[0]["sourceLine"], "if (v < lo) {")
        self.assertTrue(all(m["mutatorName"] for m in mutation["mutants"]))

    def test_since_becomes_mutate_ranges_without_test_files(self):
        class Profile:
            workdir = "."
        since = {"ref": "main", "base": "abc", "changes": {"src/a.ts": [[3, 7], [20, 20]], "src/a.test.ts": [[1, 4]],
                                                            "README.md": [[1, 2]]}}
        selection = StrykerJsAdapter().apply_since({"targets": [], "since": None}, since, Profile())
        self.assertEqual(selection["targets"], ["src/a.ts:3-7", "src/a.ts:20-20"])

    def test_since_without_source_changes_is_refused(self):
        class Profile:
            workdir = "."
        with self.assertRaises(NothingToMutate):
            StrykerJsAdapter().apply_since({"targets": []}, {"ref": "main", "base": "a", "changes": {}}, Profile())


class GomutantsSinceFilesTest(unittest.TestCase):
    def test_the_changed_source_files_are_recorded_for_the_summary(self):
        class Profile:
            workdir = "."
            options = {"since_paths": []}
            selection = {"default": ["./..."]}
        since = {"ref": "main", "base": "abc", "changes": {
            "go.mod": [[1, 1]], "svc/a.go": [[1, 9]], "svc/b.go": [[1, 3]], "svc/b_test.go": [[1, 3]],
            "testdata/x.go": [[1, 1]], "README.md": [[1, 2]]}}
        selection = GomutantsAdapter().apply_since({"targets": ["./..."]}, since, Profile())
        self.assertEqual(selection["since"]["files"], ["svc/a.go", "svc/b.go"])


class StrykerNetTest(unittest.TestCase):
    def test_absolute_paths_become_snapshot_relative(self):
        # stryker-net-mtp: Stryker.NET 5.1.0 with `--test-runner mtp` over dotnet-mutation-mtp (the same Calc, its
        # tests in TUnit 1.88.0).
        for fixture in ("stryker-net", "stryker-net-mtp"):
            with self.subTest(fixture):
                _, _, mutation = StrykerNetAdapter().collect(FIXTURES / fixture, {}, {})
                self.assertEqual({m["file"] for m in mutation["mutants"]}, {"Calc/Numbers.cs"})
                # `v < lo` (7), `v > hi` (11), `v > 0` (20), `v < 0` (24): boundary mutants survive.
                self.assertEqual(survivors(mutation), {("Calc/Numbers.cs", 7), ("Calc/Numbers.cs", 11),
                                                       ("Calc/Numbers.cs", 20), ("Calc/Numbers.cs", 24)})


class StrykerNetMutatePatternsTest(unittest.TestCase):
    """Stryker.NET matches `--mutate` against a file's full path or its path relative to the mutated project's
    directory (Stryker.NET 4.16: FilePatternMutantFilter, CsharpProjectComponentsBuilder), never against the
    repository or the workdir."""

    def profile(self, workdir, since_paths=(), files=()):
        """A profile whose single source is a git working tree with `files`, each of 40 lines `x;` (3 characters), a
        project file an empty MSBuild project."""
        adapter = StrykerNetAdapter()
        options = adapter.validate_options({"since_paths": list(since_paths)}, lambda key, msg: self.fail(msg))
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo)
        for name in files:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("<Project />\n" if name.endswith((".csproj", ".fsproj")) else "x;\n" * 40)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        return type("P", (), {"options": options, "workdir": workdir, "cpu": 2, "memory_mib": 4096,
                              "sources": [{"repo": repo, "dest": ".", "exclude": []}]})()

    def mutate_args(self, profile, selection):
        from progon import script
        text = StrykerNetAdapter().test_fragment(profile, selection, script.test_context(profile, "stryker-net",
                                                                                         script.Paths()))
        line = next(line for line in text.splitlines() if " --concurrency " in line)  # the tool's command
        words = shlex.split(line)
        return [words[i + 1] for i, word in enumerate(words) if word == "--mutate"]

    def test_since_paths_hand_the_changed_files_over_as_full_paths(self):
        # The report: workdir ".", the project (Orchestrator.csproj) in src/, since_paths ["src/"].
        profile = self.profile(".", ["src/"], ["src/Controllers/AgentsController.cs", "src/Orchestrator.csproj"])
        since = {"ref": "main", "base": "abc", "changes": {"src/Controllers/AgentsController.cs": [[3, 9]]}}
        selection = StrykerNetAdapter().apply_since({"targets": [], "since": None}, since, profile)
        # lines 3-9 of 3-character lines: characters 6..27
        self.assertEqual(self.mutate_args(profile, selection),
                         ["/work/repo/src/Controllers/AgentsController.cs{6..27}"])

    def test_the_product_next_to_the_test_project_is_a_change_of_the_run(self):
        profile = self.profile("Calc.Tests", ["Calc/"], ["Calc/Numbers.cs", "Calc/Calc.csproj",
                                                         "Calc.Tests/Calc.Tests.csproj"])
        since = {"ref": "main", "base": "abc", "changes": {"Calc/Numbers.cs": [[31, 38]]}}
        selection = StrykerNetAdapter().apply_since({"targets": [], "since": None}, since, profile)
        self.assertEqual(self.mutate_args(profile, selection), ["/work/repo/Calc/Numbers.cs{90..114}"])

    def test_explicit_targets_and_exclusions_become_full_paths(self):
        profile = self.profile("Calc.Tests")
        files = {name: "/local/" + name for name in ("Calc/Numbers.cs", "Calc/Gen.cs", "Calc/Calc.csproj",
                                                     "Calc.Tests/NumbersTests.cs", "Calc.Tests/Calc.Tests.csproj")}
        selection, _ = StrykerNetAdapter().check_targets({"targets": ["Calc/*.cs", "!Calc/Gen.cs", "../Calc/Numbers.cs{1..40}"],
                                                          "since": None}, profile, files, set())
        self.assertEqual(self.mutate_args(profile, selection),
                         ["/work/repo/Calc/*.cs", "!/work/repo/Calc/Gen.cs", "/work/repo/Calc/Numbers.cs{1..40}"])


class StrykerNetUnmatchedPatternsTest(unittest.TestCase):
    """stryker-net-unmatched: Stryker.NET 4.16.0 over dotnet-mutation from the repository root (stryker-config.json
    with project Calc.csproj), handed `--mutate Calc/Numbers.cs` by progon 0.6.7: 25 mutants removed by the mutate
    filter, `0 total mutants will be tested`."""

    def test_a_selection_whose_patterns_match_no_file_is_named_as_the_cause(self):
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {},
                                                     {"targets": ["Calc/Numbers.cs"]})
        self.assertEqual(len(mutation["notes"]), 1)
        self.assertIn("matched no source file", mutation["notes"][0])
        self.assertIn("25 of 25 mutant(s) removed by its mutate filter", mutation["notes"][0])

    def test_a_span_is_named_as_a_cause_and_a_character_span_gets_the_lines_form(self):
        written = {"targets": ["Calc/Numbers.cs{5..16}"], "character_spans": ["Calc/Numbers.cs{5..16}"]}
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {}, written)
        note = mutation["notes"][0]
        self.assertIn("no mutant lies entirely inside a {a..b} span", note)
        self.assertIn("counts characters", note)
        self.assertIn("file.cs:first-last names lines", note)
        converted = {"targets": ["Calc/Numbers.cs{47..254}"]}  # from Calc/Numbers.cs:5-16
        _, _, mutation = StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {}, converted)
        self.assertIn("no mutant lies entirely inside a {a..b} span", mutation["notes"][0])
        self.assertNotIn("counts characters", mutation["notes"][0])

    def test_no_note_without_a_selection_or_when_mutants_were_tested(self):
        self.assertNotIn("notes", StrykerNetAdapter().collect(FIXTURES / "stryker-net-unmatched", {},
                                                              {"targets": []})[2])
        self.assertNotIn("notes", StrykerNetAdapter().collect(FIXTURES / "stryker-net", {},
                                                              {"targets": ["Calc/Numbers.cs"]})[2])


class MutmutTest(unittest.TestCase):
    def test_results_with_located_survivors(self):
        _, _, mutation = MutmutAdapter().collect(FIXTURES / "mutmut", {}, {})
        by_name = {m["id"]: m for m in mutation["mutants"]}
        self.assertEqual(by_name["calc.core.x_sign__mutmut_3"]["status"], "Killed")
        survivor = by_name["calc.core.x_clamp__mutmut_2"]
        self.assertEqual((survivor["status"], survivor["file"], survivor["location"]["start"]["line"],
                          survivor["replacement"]), ("Survived", "calc/core.py", 4, "if v >= hi:"))
        method = by_name["calc.core.xǁMeterǁover__mutmut_1"]
        self.assertEqual((method["status"], method["location"]["start"]["line"]), ("Survived", 22))

    def test_mutants_a_narrowed_run_did_not_select_are_left_out(self):
        # `mutmut run 'calc.core.x_*'` lists the method mutants it did not select as `not checked`.
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_clamp__mutmut_1: killed\n"
                                               "    calc.core.x_sign__mutmut_1: not checked\n"
                                               "    calc.core.xǁMeterǁover__mutmut_1: not checked\n")
        _, _, narrowed = MutmutAdapter().collect(directory, {}, {"targets": ["calc.core.x_*"]})
        self.assertEqual({m["id"]: m["status"] for m in narrowed["mutants"]},
                         {"calc.core.x_clamp__mutmut_1": "Killed", "calc.core.x_sign__mutmut_1": "Pending"})
        _, _, whole = MutmutAdapter().collect(directory, {}, {"targets": []})
        self.assertEqual(len(whole["mutants"]), 3)

    def test_locate_maps_function_relative_hunks_to_file_lines(self):
        source = (SAMPLES / "python-mutation" / "calc" / "core.py").read_text()
        diff = (FIXTURES / "mutmut" / "show" / "calc.core.x_sign__mutmut_1.diff").read_text()
        file, relative, replacement = locate(diff)
        self.assertEqual((file, replacement), ("calc/core.py", "if v >= 0:"))
        self.assertEqual(function_line(source, "sign") + relative - 1, 10)

    def test_locate_finds_methods_by_their_own_name(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(SAMPLES / "python-mutation", directory / "src")
        show = directory / "show"
        show.mkdir()
        (show / "calc.core.xǁMeterǁover__mutmut_1.diff").write_text(
            (FIXTURES / "mutmut" / "method-show.diff.txt").read_text())
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        result = subprocess.run(["python3", "-I", str(helper), str(show)], cwd=directory / "src",
                                capture_output=True, text=True, check=True)
        self.assertIn('"line": 22', result.stdout)
        self.assertIn('"source": "return value > self.limit"', result.stdout)


@unittest.skipUnless(shutil.which("awk"), "awk is not installed in this environment")
class MutationProgressTest(unittest.TestCase):
    def run_filter(self, adapter, data):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(adapter) + ["progon_progress"])
        result = subprocess.run(["sh", "-c", script], input=data, capture_output=True, check=True)
        self.assertEqual(result.stdout, data)
        return (directory / "mutants.tsv").read_text()

    def test_gomutants_file_is_the_full_path_of_the_id_when_the_key_is_cut(self):
        import json
        import tempfile
        document = json.loads((FIXTURES / "gomutants" / "mutation.json").read_text())
        entry = document["files"].pop("calc.go")
        for mutant in entry["mutants"]:
            mutant["id"] = "internal/authz/" + mutant["id"].split("/", 1)[1]
        document["files"] = {"z/calc.go": entry}  # the shared prefix "internal/auth" cut from the key
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "mutation.json").write_text(json.dumps(document))
            _, _, mutation = GomutantsAdapter().collect(directory, {}, {})
        self.assertEqual({m["file"] for m in mutation["mutants"]}, {"internal/authz/calc.go"})

    def test_gomutants_counts_lived_results(self):
        data = (FIXTURES / "gomutants" / "stream.log").read_bytes()
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        tested = sum(1 for m in mutation["mutants"] if m["status"] != "NoCoverage")
        survived = sum(1 for m in mutation["mutants"] if m["status"] == "Survived")
        self.assertEqual(self.run_filter(GomutantsAdapter(), data), "%d\t%d\t%d\n" % (tested, tested, survived))

    def test_gomutants_survivors_are_listed_while_running(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        script = "\n".join(["set -u", "P=%s" % directory, "W=%s" % directory]
                           + _progress_function(GomutantsAdapter()) + ["progon_progress"])
        subprocess.run(["sh", "-c", script], input=(FIXTURES / "gomutants" / "stream.log").read_bytes(),
                       capture_output=True, check=True)
        rows = [l.split("\t") for l in (directory / "survivors.tsv").read_text().splitlines()]
        _, _, mutation = GomutantsAdapter().collect(FIXTURES / "gomutants", {}, {})
        self.assertEqual(len(rows), sum(1 for m in mutation["mutants"] if m["status"] == "Survived"))
        self.assertIn(["calc.go", "5", "", "< \u2192 <="], rows)

    def test_stryker_js_progress_line(self):
        data = (FIXTURES / "stryker-js" / "progress-append-only.log").read_bytes()
        last = data.decode().strip().splitlines()[-1]
        self.assertIn("133/134 tested (18 survived", last)
        self.assertEqual(self.run_filter(StrykerJsAdapter(), data), "133\t134\t18\n")

    def test_mutmut_counter(self):
        data = (FIXTURES / "mutmut" / "stream.log").read_bytes()
        self.assertEqual(self.run_filter(MutmutAdapter(), data), "12\t12\t8\n")

    def test_stryker_net_log_monitor(self):
        program = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "stryker_net_progress.awk"
        # Each log announces 16 mutants to test; on VSTest its 8 finished test runs cover two mutants each, the MTP
        # runner tests one mutant per run.
        for fixture in ("stryker-net", "stryker-net-mtp"):
            with self.subTest(fixture):
                result = subprocess.run(["awk", "-f", str(program), str(FIXTURES / fixture / "stryker" / "logs" / "log.txt")],
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout, "16\t16\t\n")

    def test_stryker_net_log_monitor_counts_a_retested_mutant_once(self):
        program = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "stryker_net_progress.awk"
        log = ("[10:00:00 INF] 3 total mutants will be tested\n"
               '[10:00:01 DBG] Test run for "1: Equality mutation, 2: Equality mutation" is "failed"\n'
               '[10:00:02 DBG] Test run for "2: Equality mutation, 3: Block mutation" is "success"\n'
               '[10:00:03 DBG] Test run for "1: Equality mutation" is "failed"\n')
        result = subprocess.run(["awk", "-f", str(program)], input=log, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "3\t3\t\n")


class InitialTestRunTest(unittest.TestCase):
    """Real output of each tool when a test fails before any mutant runs (the samples plus a failing test).

    tests/fixtures/mutation/initial-run/<tool>/ come from progon runs of the four mutation samples,
    each with a test added that expects clamp(0, 0, 0) to be 600.
    """

    def collect(self, adapter):
        return adapter.collect(FIXTURES / "initial-run" / adapter.name, {}, {"targets": []})

    def test_stryker_js_stops_and_names_the_failed_test(self):
        tests, stages, mutation = self.collect(StrykerJsAdapter())
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["message"], t["rawStatus"]) for t in tests],
                         [(["initial test run"], "zone self-check", "expected +0 to be 600 // Object.is equality",
                           "initial-run")])

    def test_gomutants_coverage_run_failure_names_the_test_and_its_package(self):
        tests, _, mutation = self.collect(GomutantsAdapter())
        self.assertIsNone(mutation)
        self.assertEqual([(t["suite"], t["name"], t["message"], t["filePath"], t["line"]) for t in tests],
                         [(["example.com/mgo/calc"], "TestZoneSelfCheck", "calc_test.go:26: zone self-check: got 0, "
                           "want 600", "calc_test.go", 26)])

    def test_stryker_net_goes_on_but_the_failed_test_is_reported(self):
        tests, _, mutation = self.collect(StrykerNetAdapter())
        self.assertEqual([(t["suite"], t["name"], t["message"]) for t in tests],
                         [(["Calc.Tests.NumbersTests"], "ZoneSelfCheck",
                           "Assert.Equal() Failure: Values differ\nExpected: 600\nActual:   0")])
        self.assertIsNotNone(mutation)

    def test_stryker_net_stops_when_half_of_the_tests_fail_and_both_are_named(self):
        adapter = StrykerNetAdapter()
        tests, _, mutation = adapter.collect(FIXTURES / "initial-run-abort" / adapter.name, {}, {"targets": []})
        self.assertIsNone(mutation)
        self.assertEqual([(t["name"], t["message"].splitlines()[1]) for t in tests],
                         [("ZoneSelfCheck", "Expected: 600"), ("SecondSelfCheck", "Expected: 700")])

    def test_mutmut_stats_run_failure_names_the_pytest_failure(self):
        tests, _, mutation = self.collect(MutmutAdapter())
        self.assertEqual([(t["suite"], t["name"], t["message"]) for t in tests],
                         [(["tests/test_core.py"], "test_zone_self_check", "assert 0 == 600")])
        self.assertTrue(all(m["status"] == "Pending" for m in mutation["mutants"]))

    def test_a_normal_run_has_no_initial_failures(self):
        for adapter in (StrykerJsAdapter(), GomutantsAdapter(), MutmutAdapter(), StrykerNetAdapter()):
            tests, _, _ = adapter.collect(FIXTURES / adapter.name, {}, {"targets": []})
            self.assertEqual(tests, [], adapter.name)


if __name__ == "__main__":
    unittest.main()
