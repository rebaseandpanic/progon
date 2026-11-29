"""Mutation adapters: real reports and logs of the samples in tests/samples.

- gomutants 0.7.3 over go-mutation, StrykerJS 10.0 over js-stryker,
  Stryker.NET 5.1 over dotnet-mutation, mutmut 3.9.0 over python-mutation.
- stryker-js/progress-append-only.log holds the progress lines of a longer
  StrykerJS run (the sample finishes before the reporter prints any).

Each sample tests its `sign`/`Sign` function without the zero case and its
clamp boundaries without equal values, so the boundary mutants there survive.
"""

import os
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutmut import MutmutAdapter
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
    def test_every_measured_mutant_has_its_file_and_line(self):
        # A real mutmut 3.9.0 run over python-mutation: killed and survived, functions and methods.
        _, _, mutation = MutmutAdapter().collect(FIXTURES / "mutmut", {}, {})
        places = {m["id"]: (m["status"], m["file"], m["location"]["start"]["line"]) for m in mutation["mutants"]}
        self.assertEqual(places, {
            "calc.core.x_clamp__mutmut_1": ("Survived", "calc/core.py", 2),
            "calc.core.x_clamp__mutmut_2": ("Survived", "calc/core.py", 4),
            "calc.core.x_sign__mutmut_1": ("Survived", "calc/core.py", 10),
            "calc.core.x_sign__mutmut_2": ("Survived", "calc/core.py", 10),
            "calc.core.x_sign__mutmut_3": ("Killed", "calc/core.py", 11),
            "calc.core.x_sign__mutmut_4": ("Survived", "calc/core.py", 12),
            "calc.core.x_sign__mutmut_5": ("Survived", "calc/core.py", 12),
            "calc.core.x_sign__mutmut_6": ("Killed", "calc/core.py", 13),
            "calc.core.x_sign__mutmut_7": ("Killed", "calc/core.py", 13),
            "calc.core.x_sign__mutmut_8": ("Survived", "calc/core.py", 14),
            "calc.core.xǁMeterǁ__init____mutmut_1": ("Killed", "calc/core.py", 19),
            "calc.core.xǁMeterǁover__mutmut_1": ("Survived", "calc/core.py", 22)})
        survivor = next(m for m in mutation["mutants"] if m["id"] == "calc.core.x_clamp__mutmut_2")
        self.assertEqual(survivor["replacement"], "if v >= hi:")

    def test_a_mutant_without_a_place_points_at_its_module_file(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        (directory / "results.txt").write_text("    calc.core.x_clamp__mutmut_1: killed\n"
                                               "    calc.core.xǁMeterǁ__init____mutmut_1: killed\n"
                                               "    pkg.sub.mod.xǁAǁb__mutmut_2: survived\n")
        _, _, mutation = MutmutAdapter().collect(directory, {}, {})
        self.assertEqual([m["file"] for m in mutation["mutants"]], ["calc/core.py", "calc/core.py", "pkg/sub/mod.py"])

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

    def fake_mutmut(self, directory):
        """A `mutmut` package with the API the helper calls (mutmut 3.8 and 3.9), serving the diffs of the real run."""
        package = directory / "lib" / "mutmut"
        for sub in ("mutation", "utils"):
            (package / sub).mkdir(parents=True)
            (package / sub / "__init__.py").write_text("")
        (package / "__init__.py").write_text("")
        (package / "utils" / "file_utils.py").write_text(
            "from pathlib import Path\n\ndef walk_mutatable_files():\n    yield Path('calc/__init__.py')\n"
            "    yield Path('calc/core.py')\n")
        (package / "mutation" / "data.py").write_text(textwrap.dedent("""\
            import os
            class SourceFileMutationData:
                def __init__(self, path):
                    self.path = path
                def load(self):
                    names = [l.strip().rpartition(": ")[0] for l in open(os.environ["FAKE_RESULTS"]) if l.strip()]
                    self.exit_code_by_key = {n: 1 for n in names} if str(self.path) == "calc/core.py" else {}
            """))
        (package / "mutation" / "diff_apply.py").write_text(textwrap.dedent("""\
            import os
            def get_diff_for_mutant(name, source=None, path=None):
                with open(os.path.join(os.environ["FAKE_SHOW"], name + ".diff"), encoding="utf-8") as handle:
                    return "".join(handle.read().splitlines(True)[1:])  # without `mutmut show`'s heading line
            """))
        return directory / "lib"

    def run_helper(self, source_dir, results, lib=None):
        helper = Path(__file__).resolve().parent.parent / "progon" / "adapters" / "mutmut_locate.py"
        env = dict(os.environ, FAKE_RESULTS=str(results), FAKE_SHOW=str(FIXTURES / "mutmut" / "show"))
        if lib:
            env["PYTHONPATH"] = str(lib)
        else:
            env.pop("PYTHONPATH", None)
        result = subprocess.run(["python3", str(helper), str(results)], cwd=source_dir, capture_output=True,
                                text=True, check=False, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_the_helper_locates_every_mutant_through_mutmuts_own_diffs(self):
        import json
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(SAMPLES / "python-mutation", directory / "src")
        result = self.run_helper(directory / "src", FIXTURES / "mutmut" / "results.txt", self.fake_mutmut(directory))
        self.assertEqual(json.loads(result.stdout), json.loads((FIXTURES / "mutmut" / "located.json").read_text()))
        self.assertEqual(result.stderr, "")

    def test_a_method_is_found_in_its_own_class(self):
        import json
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(SAMPLES / "python-mutation", directory / "src")
        core = directory / "src" / "calc" / "core.py"
        # Another class with an `__init__` of the same lines comes first; Meter's is the mutant's.
        core.write_text("class Gauge:\n    def __init__(self, limit):\n        self.limit = limit\n\n\n"
                        + core.read_text())
        results = directory / "results.txt"
        results.write_text("    calc.core.xǁMeterǁ__init____mutmut_1: killed\n"
                           "    calc.core.x_sign__mutmut_9: not checked\n")
        located = json.loads(self.run_helper(directory / "src", results, self.fake_mutmut(directory)).stdout)
        self.assertEqual(list(located), ["calc.core.xǁMeterǁ__init____mutmut_1"])  # not checked: not measured
        self.assertEqual(located["calc.core.xǁMeterǁ__init____mutmut_1"]["line"], 24)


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
