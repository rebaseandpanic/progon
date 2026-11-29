"""The Rust adapter (cargo-nextest, cargo test) over real runs of tests/samples/rust-workspace and rust-broken.

The fixtures (tests/fixtures/rust/<case>/) are the report directories of runs through progon: cargo-nextest 0.9.152,
Rust 1.100.1 (the image rust:latest with `rustup default stable`), cargo-test-old-layout Rust 1.80.1 (rust:1.80,
cargo's older `deps/` layout). fixtures/rust/streams/ holds consoles captured on a VM without progon: nextest's line for
a test killed by a signal, and a quiet cargo's doctests. The expected results below are the sample's design, read off
its sources.
"""

import contextlib
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from progon import live
from progon.adapters.rust import RustAdapter, Workspace, parse_libtest
from progon.errors import UsageError
from progon.script import Paths, test_context

FIXTURES = Path(__file__).parent / "fixtures" / "rust"
SAMPLES = Path(__file__).parent / "samples"
LIB = "crates/calc/src/lib.rs"
CHECKS = "crates/calc/src/checks.rs"

# (suite, name) → (status, file, line) of a whole run of the sample with nextest: the design of its tests.
NEXTEST_FULL = {
    ("calc", "tests::adds"): ("passed", None, None),
    ("calc", "tests::adds_wrong"): ("failed", LIB, 68),
    ("calc", "tests::explodes"): ("failed", LIB, 73),
    ("calc", "tests::helper_panics"): ("failed", CHECKS, 6),  # the helper's panic, not the call
    ("calc", "tests::returns_err"): ("failed", None, None),  # an Err has no panic and no place
    ("calc", "tests::shared_name"): ("passed", None, None),
    ("calc", "tests::ignored_with_reason"): ("skipped", None, None),
    ("calc", "tests::ignored_without_reason"): ("skipped", None, None),
    ("calc", "tests::flaky"): ("passed", None, None),
    ("calc", "tests::always_fails"): ("failed", LIB, 108),
    # passed its retry, failed by flaky-result = "fail": placed where its first try panicked
    ("calc", "tests::strict_flaky"): ("failed", LIB, 118),
    ("calc", "tests::should_panic_passes"): ("passed", None, None),
    ("calc", "tests::should_panic_fails"): ("failed", LIB, 130),  # the test that did not panic
    ("calc", "tests::mentions_a_place"): ("failed", LIB, 138),  # its panic's place, not the `other.rs:12` it prints
    ("calc", "tests::times_out"): ("failed", None, None),  # stopped by nextest's slow-timeout: no panic
    ("calc", "tests::macro_made"): ("failed", LIB, 147),  # the block given where the macro is used
    ("calc", "tests::async_panics"): ("failed", LIB, 154),  # after the await
    ("words", "tests::short"): ("passed", None, None),
    ("words", "tests::shared_name"): ("failed", "crates/words/src/lib.rs", 24),
    ("words", "tests::length_is_positive"): ("failed", CHECKS, 6),  # in another crate's code
    # the same test path in the words binary: a test of its own, with its own message and place
    ("words::bin/words", "tests::shared_name"): ("failed", "crates/words/src/main.rs", 12),
    ("words::api", "long_is_not_short"): ("passed", None, None),
    ("words::api", "six_letters_are_short"): ("failed", "crates/words/tests/api.rs", 10),
    # two integration targets named api, in calc and words, each with its `works`: two tests, each its own place
    ("calc::api", "works"): ("failed", "crates/calc/tests/api.rs", 5),
    ("words::api", "works"): ("failed", "crates/words/tests/api.rs", 16),
    ("calc (doctests)", "crates/calc/src/lib.rs - add (line 7)"): ("passed", None, None),
    ("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)"): ("failed", LIB, 16),  # the doctest's fence
    ("words (doctests)", "crates/words/src/lib.rs - is_short (line 5)"): ("passed", None, None),
}
# cargo test runs no retry and no timeout: `flaky` and `strict_flaky` fail on their only attempt, at their panic;
# `times_out` sleeps and passes.
CARGO_TEST_FULL = {**NEXTEST_FULL, ("calc", "tests::flaky"): ("failed", LIB, 102),
                   ("calc", "tests::times_out"): ("passed", None, None)}
NONE = {"packages": [], "filtersets": [], "filters": [], "run_ignored": None}


def options(**given):
    return RustAdapter().validate_options(given, lambda key, message: (_ for _ in ()).throw(AssertionError(message)))


class Profile:
    workdir = "."
    cpu = 2
    memory_mib = 4096

    def __init__(self, selection=None, workdir=".", **given):
        self.workdir = workdir
        self.options = options(**given)
        self.selection = RustAdapter().validate_selection(selection or {}, self.fail)

    @staticmethod
    def fail(key, message):
        raise AssertionError("%s: %s" % (key, message))


def places(tests):
    """{(suite, name): (status, file, line)}, asserting each case is there once."""
    found = {}
    for test in tests:
        key = (test["suite"][0], test["name"])
        assert key not in found, "%s twice" % (key,)
        found[key] = (test["status"], test.get("filePath"), test.get("line"))
    return found


def collect(case, runner="nextest", selection=None, directory=None, **given):
    return RustAdapter().collect(directory or FIXTURES / case, options(runner=runner, **given),
                                 dict(NONE, **(selection or {})))


def failed_stages(stages):
    return [s["name"] for s in stages if s["status"] == "fail"]


class CollectNextestTest(unittest.TestCase):
    def copy_of(self, case):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(FIXTURES / case, directory, dirs_exist_ok=True)
        return directory

    def test_a_whole_run_of_the_sample(self):
        tests, stages, mutation = collect("nextest-full")
        self.assertEqual(places(tests), NEXTEST_FULL)
        self.assertEqual((stages, mutation), ([], None))
        by_name = {(t["suite"][0], t["name"]): t for t in tests}
        message = by_name[("calc", "tests::adds_wrong")]["message"]
        self.assertTrue(message.startswith("assertion `left == right` failed"))  # no panic header
        self.assertEqual([line.split(":")[1].strip() for line in message.splitlines()[1:]], ["4", "5"])
        self.assertEqual(by_name[("calc", "tests::returns_err")]["message"], 'Error: Marker("returns-err-marker")')
        self.assertEqual(by_name[("words", "tests::shared_name")]["message"], "shared-name-marker")
        self.assertEqual(by_name[("words::bin/words", "tests::shared_name")]["message"], "bin-shared-name-marker")
        self.assertEqual(by_name[("calc", "tests::times_out")]["message"], "test timeout")
        flaky, always = by_name[("calc", "tests::flaky")], by_name[("calc", "tests::always_fails")]
        self.assertEqual((flaky["extra"]["attempts"], flaky["extra"]["flaky"]), (2, True))
        self.assertEqual((always["extra"]["attempts"], always["message"]), (2, "fails on every attempt"))
        self.assertNotIn("flaky", always.get("extra") or {})
        strict = by_name[("calc", "tests::strict_flaky")]
        self.assertEqual((strict["extra"]["attempts"], strict["extra"]["flaky"]), (2, True))
        self.assertEqual({t["message"] for t in tests if t["status"] == "skipped"}, {"ignored"})

    def test_quiet_cargo_configuration_reads_the_same(self):
        # the project's .cargo/config.toml says `term.quiet = true`
        self.assertEqual(places(collect("nextest-quiet")[0]), NEXTEST_FULL)

    def test_a_workspace_from_a_manifest_path(self):
        # args = ["--manifest-path", "nested/Cargo.toml"]: the workspace is nested/, its paths are made the repository's
        tests, stages, _ = collect("nextest-manifest-path")
        self.assertEqual(places(tests), {key: (status, "nested/" + file if file else None, line)
                                         for key, (status, file, line) in NEXTEST_FULL.items()})
        self.assertEqual(stages, [])

    def test_narrowed_runs_keep_only_what_the_narrowing_takes(self):
        cases = {
            # the name only: the ignored tests do not have it and are not this run's
            "nextest-name": (dict(filters=["shared_name"]),
                             {k: v for k, v in NEXTEST_FULL.items() if k[1] == "tests::shared_name"}),
            # a filterset that takes an ignored test: it is the run's, skipped (and nothing ran)
            "nextest-filterset-ignored": (dict(filtersets=["test(ignored_with_reason)"]),
                                          {("calc", "tests::ignored_with_reason"): ("skipped", None, None)}),
            # a package spec with its version, as cargo takes it
            "nextest-package-spec": (dict(packages=["words@0.1.0"]),
                                     {k: v for k, v in NEXTEST_FULL.items() if k[0].startswith("words")}),
            # the ignored tests run; the others are not this run's
            "nextest-run-ignored-only": (dict(run_ignored="only"),
                                         {("calc", "tests::ignored_with_reason"): ("passed", None, None),
                                          ("calc", "tests::ignored_without_reason"): ("passed", None, None)}),
            "nextest-none": (dict(filters=["no_such_test"]), {}),
        }
        for case, (selection, expected) in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case, selection=selection)
                self.assertEqual(places(tests), expected)
                self.assertEqual(stages, [])

    def test_a_target_selection_and_nextest_arguments(self):
        # args = ["--lib"], nextest_args = ["--retries", "2"]: the libraries' tests, three tries, no doctests
        tests, stages, _ = collect("nextest-lib-retries", args=["--lib"], nextest_args=["--retries", "2"])
        expected = {k: v for k, v in NEXTEST_FULL.items() if k[0] in ("calc", "words")}
        self.assertEqual(places(tests), expected)
        self.assertEqual(stages, [])
        always = next(t for t in tests if t["name"] == "tests::always_fails")
        self.assertEqual(always["extra"]["attempts"], 3)

    def test_two_packages_that_do_not_compile_each_with_its_own_error(self):
        for case, runner in (("nextest-broken", "nextest"), ("cargo-test-broken", "cargo-test")):
            with self.subTest(case=case):
                tests, stages, _ = collect(case, runner=runner)
                self.assertEqual(places(tests), {("numbers", "(build)"): ("failed", "crates/numbers/src/lib.rs", 5),
                                                 ("names", "(build)"): ("failed", "crates/names/src/lib.rs", 5)})
                messages = {t["suite"][0]: t["message"] for t in tests}
                self.assertTrue(messages["numbers"].startswith("error[E0308]"))
                self.assertTrue(messages["names"].startswith("error[E0425]"))
                self.assertEqual(stages, [])

    def test_a_filterset_nextest_cannot_parse_is_a_failed_nextest_stage(self):
        tests, stages, _ = collect("nextest-bad-filterset", selection={"filtersets": ["bad("]})
        self.assertEqual(tests, [])
        self.assertEqual(failed_stages(stages), ["nextest"])
        self.assertIn("exited 94", stages[0]["reason"])
        # the stage points at the log that holds nextest's own diagnostic
        self.assertTrue(stages[0]["log"].endswith("nextest.log"))
        self.assertIn("bad(", Path(stages[0]["log"]).read_text())

    def test_no_nextest_is_a_failed_nextest_stage_and_the_doctests_still_count(self):
        # install = "" on an image without cargo-nextest
        tests, stages, _ = collect("nextest-missing")
        self.assertEqual(failed_stages(stages), ["nextest"])
        self.assertIn("0.9.131", stages[0]["reason"])
        self.assertEqual(sorted(t["suite"][0] for t in tests), ["calc (doctests)"] * 2 + ["words (doctests)"])

    def test_a_report_that_hides_a_failure_is_a_failed_collection(self):
        # the project's per-test override `junit.flaky-fail-status = "success"`: the report says strict_flaky passed
        tests, stages, _ = collect("nextest-junit-override")
        self.assertEqual(failed_stages(stages), ["collection"])
        self.assertTrue(stages[0]["log"].endswith("nextest.log"))  # the summary it is checked against
        self.assertEqual(places(tests)[("calc", "tests::strict_flaky")][0], "passed")

    def test_a_report_nextest_should_have_written(self):
        for exit_code in ("0", "100"):
            for junit in (None, "<testsuites/>"):  # none, or a readable one without the tests
                with self.subTest(exit=exit_code, junit=junit):
                    directory = self.copy_of("nextest-full")
                    (directory / "nextest-exit.txt").write_text(exit_code + "\n")
                    if junit is None:
                        (directory / "junit.xml").unlink()
                    else:
                        (directory / "junit.xml").write_text(junit)
                    tests, stages, _ = collect(None, directory=directory)
                    self.assertEqual(failed_stages(stages), ["collection"])
                    # the doctests are read all the same, and never stand in for nextest's results
                    self.assertTrue(tests and all(t["suite"][0].endswith("(doctests)") for t in tests))
        directory = self.copy_of("nextest-full")
        (directory / "junit.xml").write_text("<testsuites>")
        self.assertEqual(failed_stages(collect(None, directory=directory)[1]), ["collection"])

    def test_a_report_its_summary_does_not_confirm(self):
        # no summary line (a cut log): not known to be whole, with a passing doctest step beside it too
        for exit_code in ("0", "100"):
            with self.subTest(exit=exit_code):
                directory = self.copy_of("nextest-full")
                (directory / "nextest-exit.txt").write_text(exit_code + "\n")
                log = (directory / "nextest.log").read_text()
                (directory / "nextest.log").write_text("".join(l for l in log.splitlines(True) if "Summary [" not in l))
                (directory / "doctests-exit.txt").write_text("0\n")
                _, stages, _ = collect(None, directory=directory)
                self.assertEqual(failed_stages(stages), ["collection"])
        # exit 100 with a report and a summary that have no failed test
        directory = self.copy_of("nextest-run-ignored-only")
        (directory / "nextest-exit.txt").write_text("100\n")
        _, stages, _ = collect(None, directory=directory, selection={"run_ignored": "only"})
        self.assertEqual(failed_stages(stages), ["collection"])

    def test_the_build_is_judged_first(self):
        # the build did not report, or failed without a compiler error of a package: a build stage, nothing else read
        for build_exit, json_text in ((None, None), ("101", "")):
            with self.subTest(build_exit=build_exit):
                directory = self.copy_of("nextest-full")
                if build_exit is None:
                    (directory / "build-exit.txt").unlink()
                else:
                    (directory / "build-exit.txt").write_text(build_exit + "\n")
                    (directory / "build.json").write_text(json_text)
                    (directory / "build.log").write_text("error: failed to get `serde` as a dependency\n")
                tests, stages, _ = collect(None, directory=directory)
                self.assertEqual((tests, failed_stages(stages)), ([], ["build"]))

    def test_each_step_is_judged_on_its_own(self):
        # nextest stopped by a setup script (105) while a doctest failed: the stage says it, the doctest stays
        directory = self.copy_of("nextest-full")
        (directory / "nextest-exit.txt").write_text("105\n")
        tests, stages, _ = collect(None, directory=directory)
        self.assertEqual(failed_stages(stages), ["nextest"])
        self.assertIn(("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)"), places(tests))
        log = (FIXTURES / "nextest-full" / "doctests.log").read_text()
        cases = {
            # a failed doctest, then cargo stopped by a signal: the doctest stays, the stage says the exit
            "signal": ("137", log, True),
            # a failed doctest and an error cargo says besides
            "an error besides": ("101", log + "error: failed to write `/work/.progon/target/doc`\n", True),
            # a crate's rustdoc that crashed: cargo says it after its target list
            "a crash besides": ("101", log + "\nCaused by:\n  process didn't exit successfully: `rustdoc --test "
                                "crates/words/src/lib.rs` (signal: 9, SIGKILL: kill)\n", True),
        }
        for case, (code, text, failed) in cases.items():
            with self.subTest(case=case):
                directory = self.copy_of("nextest-full")
                (directory / "doctests-exit.txt").write_text(code + "\n")
                (directory / "doctests.log").write_text(text)
                tests, stages, _ = collect(None, directory=directory)
                self.assertEqual(failed_stages(stages), ["doctests"])
                self.assertEqual((("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)") in places(tests)),
                                 failed)
        # the step was planned and left no exit
        directory = self.copy_of("nextest-full")
        (directory / "doctests-exit.txt").unlink()
        self.assertEqual(failed_stages(collect(None, directory=directory)[1]), ["doctests"])
        # not planned (a filterset): none is asked for
        directory = self.copy_of("nextest-filterset-ignored")
        self.assertEqual(collect(None, directory=directory, selection={"filtersets": ["test(ignored_with_reason)"],
                                                                       "doctest_packages": None})[1], [])

    def test_a_package_without_a_library(self):
        # a real run of a package with a binary only: cargo says there is no library, the metadata agrees
        tests, stages, _ = collect("nextest-no-library")
        self.assertEqual((places(tests), stages), ({("tool::bin/tool", "tests::doubles"): ("passed", None, None)}, []))
        # cargo's line inside a failed doctest's output: the doctest's failure stays, the run is no greener
        directory = self.copy_of("nextest-full")
        log = (directory / "doctests.log").read_text()
        marked = log.replace("assertion `left == right` failed", "error: no library targets found in package `x`\n"
                             "assertion `left == right` failed", 1)
        self.assertNotEqual(marked, log)
        (directory / "doctests.log").write_text(marked)
        tests, stages, _ = collect(None, directory=directory)
        self.assertEqual(places(tests)[("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)")][0], "failed")
        self.assertEqual(stages, [])
        # cargo's refusal where the metadata says calc and words have libraries: their doctests did not report
        (directory / "doctests.log").write_text("progon: cargo test --doc\nerror: no library targets found in "
                                                "packages: calc, words\n")
        self.assertEqual(failed_stages(collect(None, directory=directory)[1]), ["collection"])

    def test_doctests_alone(self):
        # a name only a doctest has: nextest selects none (exit 4), the doctest passes
        tests, stages, _ = collect("nextest-doc-only", selection={"filters": ["is_short"]})
        self.assertEqual((places(tests), stages),
                         ({("words (doctests)", "crates/words/src/lib.rs - is_short (line 5)"): ("passed", None, None)},
                          []))


    def test_a_lost_artifact_is_never_a_whole_report(self):
        # each mutation over a green run with every exit kept: a failed stage, never GREEN
        def without(case, name):
            directory = self.copy_of(case)
            (directory / name).unlink()
            return directory

        def cut_build(case):
            directory = self.copy_of(case)
            text = (directory / "build.json").read_text()
            (directory / "build.json").write_text("".join(l for l in text.splitlines(True) if "build-finished" not in l))
            return directory

        def cut_doctests(case):
            # the first crate's block whole, the second's header and `running` line only
            directory = self.copy_of(case)
            text = (directory / "doctests.log").read_text()
            second = text.index("Doc-tests words")
            (directory / "doctests.log").write_text(text[:second] + "Doc-tests words\n\nrunning 1 test\n")
            return directory

        def drop_doctests_block(case):
            directory = self.copy_of(case)
            text = (directory / "doctests.log").read_text()
            (directory / "doctests.log").write_text(text[:text.index("   Doc-tests words")])
            return directory

        def corrupt_build(case):
            # the first line cut: build-finished and the exits all there
            directory = self.copy_of(case)
            lines = (directory / "build.json").read_text().splitlines(True)
            (directory / "build.json").write_text(lines[0][:len(lines[0]) // 2] + "\n" + "".join(lines[1:]))
            return directory

        def cut_ignored(case):
            directory = self.copy_of(case)
            text = (directory / "ignored.txt").read_text()
            (directory / "ignored.txt").write_text(text.splitlines(True)[0])
            return directory

        def no_metadata(case):
            # without cargo's metadata, and one crate's doctests gone: the crates expected are not known
            directory = drop_doctests_block(case)
            (directory / "metadata.json").unlink()
            return directory

        cases = {"no build JSON": (without("nextest-doc-only", "build.json"), ["build"]),
                 "a build JSON line cut": (corrupt_build("nextest-doc-only"), ["build"]),
                 "a list of the ignored tests cut": (cut_ignored("nextest-full"), ["collection"]),
                 "no metadata": (no_metadata("nextest-doc-only"), ["collection"]),
                 "a build JSON without its end": (cut_build("nextest-doc-only"), ["build"]),
                 "no list of the ignored tests": (without("nextest-full", "ignored.txt"), ["collection"]),
                 "no exit of the list": (without("nextest-full", "ignored-exit.txt"), ["collection"]),
                 "exit 4 without nextest's log": (without("nextest-doc-only", "nextest.log"), ["collection"]),
                 "a crate's doctests cut": (cut_doctests("nextest-doc-only"), ["collection"]),
                 "a crate's doctests gone": (drop_doctests_block("nextest-doc-only"), ["collection"])}
        for case, (directory, expected) in cases.items():
            with self.subTest(case=case):
                stages = collect(None, directory=directory, selection={"filters": ["is_short"]})[1]
                self.assertEqual(failed_stages(stages), expected)
        # the doctests' step without any result of a crate with doctests, or with an error of cargo's only
        for text in ("progon: cargo test --doc\n", "progon: cargo test --doc\nerror: something else went wrong\n"):
            with self.subTest(text=text):
                directory = self.copy_of("nextest-full")
                (directory / "doctests.log").write_text(text)
                self.assertTrue(failed_stages(collect(None, directory=directory)[1]))

    def test_a_package_glob_keeps_the_doctests_expected(self):
        # -p 'cal*' with no filterset: the doctests' crates are what the glob matches, calc; an empty log is not whole
        directory = self.copy_of("nextest-run-ignored-only")
        (directory / "doctests-exit.txt").write_text("0\n")
        (directory / "doctests.log").write_text("progon: cargo test --doc\n")
        selection = {"packages": ["cal*"], "run_ignored": "only", "doctest_packages": ["cal*"]}
        self.assertTrue(failed_stages(collect(None, directory=directory, selection=selection)[1]))

    def test_a_summary_of_a_run_stopped_early(self):
        # nextest's `N/M tests run`: the run stopped before its end, whatever the report holds
        from progon.adapters.rust import _summary_mismatch
        log = "     Summary [   0.310s] 5/21 tests run: 5 passed, 0 skipped\n"
        tests = [{"name": "t%d" % i, "status": "passed"} for i in range(5)]
        self.assertIn("5 of the 21", _summary_mismatch(log, tests, "0"))
        self.assertIsNone(_summary_mismatch("     Summary [   0.310s] 5/5 tests run: 5 passed, 0 skipped\n", tests,
                                            "0"))

    def test_a_package_spec_with_its_version_keeps_the_doctests_expected(self):
        # -p calc:0.1.0 (cargo's spec with a version): calc has doctests, so a doc step without its log is not whole
        directory = self.copy_of("nextest-run-ignored-only")
        (directory / "doctests-exit.txt").write_text("0\n")
        doc_log = directory / "doctests.log"
        if doc_log.exists():
            doc_log.unlink()
        selection = {"packages": ["calc:0.1.0"], "run_ignored": "only", "doctest_packages": ["calc:0.1.0"]}
        self.assertTrue(failed_stages(collect(None, directory=directory, selection=selection)[1]))

    def test_the_nextest_configuration_nextest_cannot_read(self):
        # real runs: a .config/nextest.toml that does not parse, and one whose `profile` is no table
        for case in ("nextest-config-syntax", "nextest-config-not-table"):
            with self.subTest(case=case):
                tests, stages, _ = collect(case)
                self.assertEqual(failed_stages(stages), ["nextest"])
                self.assertIn(".config/nextest.toml", Path(stages[0]["log"]).read_text())  # nextest's own diagnostic

    def test_a_cargo_profile_an_exclusion_and_a_partition(self):
        # args = ["--cargo-profile", "ci"]: the workspace's profile ci, every step built with it
        self.assertEqual(places(collect("nextest-cargo-profile", args=["--cargo-profile", "ci"])[0]), NEXTEST_FULL)
        # args = ["--workspace", "--exclude", "words"], -E package(calc) | package(words): words is in no step
        selection = RustAdapter().parse_narrowing(["-E", "package(calc) | package(words)"],
                                                  Profile(args=["--workspace", "--exclude", "words"]))
        tests, stages, _ = collect("nextest-exclude", selection=selection, args=["--workspace", "--exclude", "words"])
        self.assertEqual((places(tests), stages),
                         ({k: v for k, v in NEXTEST_FULL.items() if k[0].startswith("calc")}, []))
        # two partitions: the first has the doctests, the second none
        for case, part, doctests in (("nextest-partition-1", "count:1/2", True), ("nextest-partition-2", "count:2/2",
                                                                                 False)):
            with self.subTest(case=case):
                profile = Profile(nextest_args=["--partition", part])
                tests, stages, _ = collect(case, selection=RustAdapter().parse_narrowing([], profile),
                                           nextest_args=["--partition", part])
                self.assertEqual(stages, [])
                self.assertEqual(any(t["suite"][0].endswith("(doctests)") for t in tests), doctests)
        both = [places(collect(c, selection=RustAdapter().parse_narrowing([], Profile(nextest_args=["--partition", p])),
                               nextest_args=["--partition", p])[0])
                for c, p in (("nextest-partition-1", "count:1/2"), ("nextest-partition-2", "count:2/2"))]
        nextest_only = {k: v for k, v in NEXTEST_FULL.items() if not k[0].endswith("(doctests)")}
        self.assertEqual({k: v for k, v in {**both[0], **both[1]}.items() if not k[0].endswith("(doctests)")},
                         nextest_only)  # the two partitions are the whole run, each test once


class CollectCargoTestTest(unittest.TestCase):
    def test_the_same_run_with_cargo_test(self):
        # Rust 1.80's libtest says a should_panic test did not panic, not where
        old = {**CARGO_TEST_FULL, ("calc", "tests::should_panic_fails"): ("failed", None, None)}
        for case, expected in (("cargo-test-full", CARGO_TEST_FULL), ("cargo-test-quiet", CARGO_TEST_FULL),
                               ("cargo-test-old-layout", old)):
            with self.subTest(case=case):
                tests, stages, _ = collect(case, runner="cargo-test")
                self.assertEqual(places(tests), expected)
                self.assertEqual(stages, [])
        tests, _, _ = collect("cargo-test-full", runner="cargo-test")
        by_name = {(t["suite"][0], t["name"]): t for t in tests}
        self.assertEqual(by_name[("calc", "tests::ignored_with_reason")]["message"], "needs a network")
        self.assertEqual(by_name[("calc", "tests::ignored_without_reason")]["message"], "ignored")
        self.assertTrue(by_name[("calc", "tests::adds_wrong")]["message"].startswith("assertion `left == right`"))
        self.assertIn("returns-err-marker", by_name[("calc", "tests::returns_err")]["message"])
        self.assertEqual(by_name[("words::bin/words", "tests::shared_name")]["message"], "bin-shared-name-marker")
        self.assertIn("calc-api-marker", by_name[("calc::api", "works")]["message"])
        self.assertIn("words-api-marker", by_name[("words::api", "works")]["message"])

    def test_a_binary_whose_output_is_cut(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(FIXTURES / "cargo-test-none", directory, dirs_exist_ok=True)
        log = (directory / "cargo.log").read_text()
        cases = {"the last binary's result gone": log[:log.rindex("test result:")],
                 "a binary gone": log[:log.index("     Running tests/api.rs")]}
        for case, text in cases.items():
            with self.subTest(case=case):
                (directory / "cargo.log").write_text(text)
                stages = collect(None, runner="cargo-test", directory=directory, selection={"filters": ["no_such_test"]})[1]
                self.assertEqual(failed_stages(stages), ["collection"])

    def test_relative_binary_paths_and_a_cargo_profile(self):
        # rust:1.80, args = ["--target-dir", "target"]: cargo prints `Running tests/api.rs (target/debug/deps/api-...)`
        # with the build in ./target, CARGO_TARGET_DIR (where flaky and strict_flaky keep their marker) is never made:
        # both panic at the unwrap of the marker's write, a line above their own panic
        old = {**CARGO_TEST_FULL, ("calc", "tests::should_panic_fails"): ("failed", None, None),
               ("calc", "tests::flaky"): ("failed", LIB, 101), ("calc", "tests::strict_flaky"): ("failed", LIB, 117)}
        self.assertEqual(places(collect("cargo-test-old-layout-relative", runner="cargo-test",
                                        args=["--target-dir", "target"])[0]), old)
        self.assertEqual(places(collect("cargo-test-cargo-profile", runner="cargo-test",
                                        args=["--cargo-profile", "ci"])[0]), CARGO_TEST_FULL)

    def test_a_manifest_path_and_no_match(self):
        tests, _, _ = collect("cargo-test-manifest-path", runner="cargo-test")
        self.assertEqual(places(tests), {key: (status, "nested/" + file if file else None, line)
                                         for key, (status, file, line) in CARGO_TEST_FULL.items()})
        self.assertEqual(collect("cargo-test-none", runner="cargo-test")[:2], ([], []))

    def test_records_lost_to_a_quiet_output_are_said(self):
        tests, missing, _ = parse_libtest((FIXTURES / "streams" / "doctests-quiet.log").read_text())
        self.assertTrue(missing)
        self.assertEqual(tests, [])

    def test_suites_without_cargos_data(self):
        # the build directory names the package; a binary's unit tests are its; an older layout has the binary only
        tests = parse_libtest((FIXTURES / "cargo-test-full" / "cargo.log").read_text())[0]
        self.assertEqual(sorted({t["suite"][0] for t in tests}),
                         ["calc", "calc (doctests)", "calc::api", "words", "words (doctests)", "words::api",
                          "words::bin/words"])
        tests = parse_libtest((FIXTURES / "cargo-test-old-layout" / "cargo.log").read_text())[0]
        self.assertEqual(sorted({t["suite"][0] for t in tests}),
                         ["api", "calc", "calc (doctests)", "words", "words (doctests)"])


class WorkspaceTest(unittest.TestCase):
    def test_the_crates_whose_doctests_report(self):
        # the package specs and exclusions cargo takes: names, versions, IDs, globs
        workspace = Workspace.read(FIXTURES / "nextest-full" / "metadata.json")
        self.assertEqual(sorted(workspace.doc_crates([])), ["calc", "words"])
        for specs, args, expected in ((["calc:0.1.0"], (), ["calc"]), (["calc@0.1.0"], (), ["calc"]),
                                      (["cal*"], (), ["calc"]), ([], ("--exclude", "word*"), ["calc"]),
                                      ([], ("--exclude", "words@0.1.0"), ["calc"])):
            with self.subTest(specs=specs, args=args):
                self.assertEqual(workspace.doc_crates(specs, args), expected)

    def test_places_from_the_workspace_root(self):
        nested = Workspace.read(FIXTURES / "nextest-manifest-path" / "metadata.json")
        self.assertEqual(nested.place("crates/calc/src/lib.rs", 3), ("nested/crates/calc/src/lib.rs", 3))
        self.assertEqual(nested.place("/work/repo/nested/build.rs", 4), ("nested/build.rs", 4))
        self.assertIsNone(nested.place("/work/.progon/cargo/registry/src/x/lib.rs", 5))  # not the repository's
        self.assertEqual(Workspace.read(FIXTURES / "absent.json").place("a.rs", 1), ("a.rs", 1))

    def test_build_errors_belong_to_their_package_by_cargo_not_by_path(self):
        # the real build's JSON, its paths made absolute: each package keeps its own error and place
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(FIXTURES / "nextest-broken", directory, dirs_exist_ok=True)
        text = (directory / "build.json").read_text()
        absolute = text.replace('"file_name":"crates/', '"file_name":"/work/repo/crates/')
        self.assertNotEqual(absolute, text)
        (directory / "build.json").write_text(absolute)
        tests, stages, _ = collect(None, directory=directory)
        self.assertEqual(places(tests), {("numbers", "(build)"): ("failed", "crates/numbers/src/lib.rs", 5),
                                         ("names", "(build)"): ("failed", "crates/names/src/lib.rs", 5)})


class OptionsAndNarrowingTest(unittest.TestCase):
    @staticmethod
    def refused(adapter_call, given):
        failures = []
        adapter_call(given, lambda key, message: failures.append(key))
        return failures

    def test_defaults(self):
        self.assertEqual({k: v for k, v in options().items() if k != "install"},
                         {"runner": "nextest", "args": [], "nextest_args": [], "doctests": True})
        self.assertEqual(options(runner="cargo-test")["install"], "")

    def test_refusals(self):
        cases = [({"runner": "libtest"}, "runner"), ({"args": ["--profile", "ci"]}, "args"),
                 ({"args": ["-P", "ci"]}, "args"), ({"args": ["--color=always"]}, "args"),
                 ({"args": ["--retries", "2"]}, "args"),  # nextest's: in nextest_args
                 ({"args": ["--", "--quiet"]}, "args"), ({"args": ["-q"]}, "args"),
                 ({"args": ["-E", "all()"]}, "args"), ({"args": ["-p", "calc"]}, "args"),
                 ({"args": "--all-features"}, "args"), ({"nextest_args": ["--no-tests=pass"]}, "nextest_args"),
                 ({"nextest_args": ["--filterset=all()"]}, "nextest_args"),
                 ({"nextest_args": ["--status-level", "all"]}, "nextest_args"),
                 ({"runner": "cargo-test", "nextest_args": ["--retries", "1"]}, "nextest_args"),
                 # a stress run is not one run's report; cargo's flags go to every step, from args
                 ({"nextest_args": ["--stress-count", "2"]}, "nextest_args"),
                 ({"nextest_args": ["--stress-duration=1m"]}, "nextest_args"),
                 ({"nextest_args": ["--manifest-path", "nested/Cargo.toml"]}, "nextest_args"),
                 ({"nextest_args": ["--features", "x"]}, "nextest_args"), ({"nextest_args": ["--lib"]}, "nextest_args"),
                 # a filter in another form, a test name, a run option progon's --no-fail-fast excludes
                 ({"nextest_args": ["--filter-expr=test(adds)"]}, "nextest_args"),
                 ({"nextest_args": ["-Etest(adds)"]}, "nextest_args"), ({"nextest_args": ["adds"]}, "nextest_args"),
                 ({"nextest_args": ["--max-fail", "1"]}, "nextest_args"),
                 ({"nextest_args": ["--retries"]}, "nextest_args"), ({"nextest_args": ["--no-capture=1"]}, "nextest_args"),
                 ({"nextest_args": ["--cargo-profile", "ci"]}, "nextest_args"),
                 ({"doctests": "yes"}, "doctests"), ({"install": 1}, "install"), ({"retries": 2}, "retries")]
        for given, key in cases:
            with self.subTest(given=given):
                self.assertIn(key, self.refused(RustAdapter().validate_options, given))
        self.assertEqual(self.refused(RustAdapter().validate_options,
                                      {"args": ["--lib", "--features", "x", "--cargo-profile", "ci"],
                                       "nextest_args": ["--retries", "2", "-j", "4", "-j4", "--test-threads", "2",
                                                        "--partition=count:1/2", "--no-capture"]}), [])
        for given, key in (({"default": "-p calc"}, "default"), ({"allow": ["--features"]}, "allow"),
                           ({"deny": []}, "deny")):
            with self.subTest(given=given):
                self.assertIn(key, self.refused(RustAdapter().validate_selection, given))

    def test_arguments_of_the_stack(self):
        profile = Profile()
        narrowing = RustAdapter().parse_narrowing
        parsed = narrowing(["-p", "words", "-E", "test(a) & package(b)", "--package=calc", "--filterset=test(c)",
                            "adds"], profile)
        self.assertEqual({k: parsed[k] for k in NONE},
                         {"packages": ["words", "calc"], "filtersets": ["test(a) & package(b)", "test(c)"],
                          "filters": ["adds"], "run_ignored": None})
        self.assertEqual(narrowing(["--run-ignored", "only"], profile)["run_ignored"], "only")
        self.assertEqual(narrowing(["--run-ignored", "ignored-only"], profile)["run_ignored"], "only")  # its alias
        self.assertEqual(narrowing([], profile)["packages"], [])
        for args in (["-p"], ["-E"], ["--run-ignored", "some"], ["--features", "x"]):
            with self.subTest(args=args), self.assertRaises(UsageError):
                narrowing(args, profile)
        with self.assertRaises(UsageError):
            narrowing(["-E", "all()"], Profile(runner="cargo-test"))  # libtest has no filterset
        with self.assertRaises(UsageError):
            narrowing(["a", "b"], Profile(runner="cargo-test"))  # cargo test takes one name filter
        with self.assertRaises(UsageError):
            narrowing(["-E", "all()"], Profile(selection={"allow": ["filters"]}))
        self.assertEqual(narrowing([], Profile(selection={"default": ["-p", "calc"]}))["packages"], ["calc"])
        self.assertEqual(RustAdapter().describe_selection(narrowing(["-p", "calc", "--run-ignored", "only", "adds"],
                                                                    profile)),
                         "-p calc --run-ignored only adds")

    def test_the_doctests_of_a_filterset(self):
        narrowing = RustAdapter().parse_narrowing
        cases = [(["-E", "package(calc) | package(words)"], ["calc", "words"]),
                 (["-E", "package(calc) + package(words)"], ["calc", "words"]),  # + is a union too
                 (["-E", "(package(calc) | package(words))"], ["calc", "words"]),
                 (["-E", "(package(calc)) or (package(words))"], ["calc", "words"]),
                 (["-E", "package(calc)", "-E", "package(words)"], ["calc", "words"]),  # several -E: a union
                 (["-E", "all()"], []),
                 (["-p", "calc", "-E", "package(calc) | package(words)"], ["calc"]),  # what both select
                 (["-p", "calc", "-E", "all()"], ["calc"]),
                 (["-E", "package(calc) or test(x)"], None), (["-E", "package(calc) & test(x)"], None),
                 (["-E", "(package(calc) | test(x))"], None), (["-E", "test(x)"], None),
                 (["-E", "package(=calc)"], None), (["-p", "words", "-E", "package(calc)"], None),
                 # unions at any depth; all() in a union is all of them, wherever it is
                 (["-E", "package(calc) | (package(words) + package(other))"], ["calc", "words", "other"]),
                 (["-E", "all() | test(x)"], []), (["-E", "test(x) | all()"], []),
                 (["-E", "package(calc) | (package(words) & test(x))"], None),
                 # -p specs: a version kept, a glob not translated
                 (["-p", "calc@0.1.0", "-E", "package(calc) | package(words)"], ["calc@0.1.0"]),
                 (["-p", "cal*", "-E", "package(calc)"], None),
                 # a package named and; separate -E with all() in either order
                 (["-E", "package(and)"], ["and"]),
                 (["-E", "package(calc) | (package(and) | package(words))"], ["calc", "and", "words"]),
                 (["-E", "test(x)", "-E", "all()"], []), (["-E", "all()", "-E", "test(x)"], []),
                 (["-E", "package(calc) and test(x)"], None)]
        for args, expected in cases:
            with self.subTest(args=args):
                selection = narrowing(args, Profile())
                self.assertEqual(selection["doctest_packages"], expected)
                described = RustAdapter().describe_selection(selection)
                self.assertEqual("(no doctests" in described, expected is None)
        self.assertIsNone(narrowing(["-E", "test(x)"], Profile(doctests=False))["doctest_packages"])
        # --exclude of args: the excluded package's doctests are not named
        excluding = Profile(args=["--exclude", "words"])
        self.assertEqual(narrowing(["-E", "package(calc) | package(words)"], excluding)["doctest_packages"], ["calc"])
        self.assertIsNone(narrowing(["-E", "package(words)"], excluding)["doctest_packages"])
        # an --exclude cargo matches itself (a glob, a package ID): no doctests, said
        for pattern in ("word*", "words@0.1.0"):
            with self.subTest(pattern=pattern):
                selection = narrowing(["-E", "package(calc) | package(words)"], Profile(args=["--exclude", pattern]))
                self.assertIsNone(selection["doctest_packages"])
                self.assertIn("no doctests", RustAdapter().describe_selection(selection))
        # a partition: the first one runs the doctests, the others none, as the description says
        first = narrowing([], Profile(nextest_args=["--partition", "count:1/3"]))
        other = narrowing([], Profile(nextest_args=["--partition=hash:2/3"]))
        self.assertEqual((first["doctest_packages"], other["doctest_packages"]), ([], None))
        self.assertIn("partition count:1/3", RustAdapter().describe_selection(first))
        self.assertIn("no doctests: partition hash:2/3", RustAdapter().describe_selection(other))

    def snapshot(self, files, **given):
        src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, src)
        for name, text in files.items():
            (src / name).parent.mkdir(parents=True, exist_ok=True)
            (src / name).write_text(text)
        return RustAdapter().snapshot_extras(Profile(**given), {}, src)

    def test_a_workspace_that_defines_progons_nextest_profile_is_refused(self):
        workspace = {"Cargo.toml": "[workspace]\nmembers = [\"a\"]\n"}
        for text in ('[profile.progon]\nretries = 1\n', '[profile."progon".junit]\npath = "x.xml"\n',
                     'profile = { progon = { retries = 2 } }\n'):
            with self.subTest(text=text):
                with self.assertRaises(UsageError):
                    self.snapshot(dict(workspace, **{".config/nextest.toml": text}))
                self.assertEqual(self.snapshot(dict(workspace, **{".config/nextest.toml": text}),
                                               runner="cargo-test"), {})
        progon = '[profile.progon]\nretries = 1\n'
        # another workspace's configuration (an example of its own) is not this run's
        self.assertEqual(self.snapshot(dict(workspace, **{"examples/x/Cargo.toml": "[workspace]\n",
                                                          "examples/x/.config/nextest.toml": progon})), {})
        # a member's manifest in a workspace above it: the workspace's configuration
        with self.assertRaises(UsageError):
            self.snapshot({"Cargo.toml": "[workspace]\n", "a/Cargo.toml": "[package]\nname = \"a\"\n",
                           ".config/nextest.toml": progon}, args=["--manifest-path", "a/Cargo.toml"])
        # nextest_args' --config-file replaces the workspace's: that file is the one checked
        with self.assertRaises(UsageError):
            self.snapshot(dict(workspace, **{"ci/nextest.toml": progon}),
                          nextest_args=["--config-file", "ci/nextest.toml"])
        self.assertEqual(self.snapshot(dict(workspace, **{".config/nextest.toml": progon, "ci/nextest.toml": ""}),
                                       nextest_args=["--config-file=ci/nextest.toml"]), {})
        # a package at the root, run from a directory below it without a manifest: cargo finds the root's
        with self.assertRaises(UsageError):
            self.snapshot({"Cargo.toml": "[package]\nname = \"a\"\n", "tools/run.sh": "", ".config/nextest.toml": progon},
                          workdir="tools")
        # a valid TOML whose `profile` is no table: nextest says what is wrong, progon does not stop on it
        self.assertEqual(self.snapshot(dict(workspace, **{".config/nextest.toml": "profile = 1\n"})), {})

    def test_a_default_filter_is_said_for_the_doctests(self):
        selection = RustAdapter().parse_narrowing([], Profile())
        src = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, src)
        (src / ".config").mkdir()
        (src / "Cargo.toml").write_text("[workspace]\n")
        (src / ".config" / "nextest.toml").write_text("[profile.default]\ndefault-filter = 'not package(slow)'\n")
        RustAdapter().snapshot_extras(Profile(), selection, src)
        self.assertIn("do not follow nextest's default-filter", RustAdapter().describe_selection(selection))

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_a_collision_stops_the_run_before_any_grant(self):
        # the public command: exit 64 with the reason; the VMs are asked their version only, no grant is taken
        from tests.test_auto_update import FakeVms, hello
        from progon import cli
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        repo = root / "repo"
        (repo / ".config").mkdir(parents=True)
        (repo / "Cargo.toml").write_text("[workspace]\n")
        (repo / ".config" / "nextest.toml").write_text("[profile.progon]\nretries = 1\n")
        for argv in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                       "commit", "-qm", "s"]):
            subprocess.run(["git"] + argv, cwd=repo, check=True, capture_output=True)
        (root / "demo.toml").write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "rust"\n'
                                        'image = "rust:latest"\n[kind.unit]\n')
        fake = FakeVms({"u@h1": hello(cli.VERSION)}, {})
        env = {"PROGON_CONFIG": str(root / "none.toml"), "PROGON_VM_HOSTS": "u@h1", "PROGON_VM_ROOT": "/srv/progon",
               "PROGON_OWNER": "agent", "PROGON_HOME": str(root / "home"), "PROGON_PROFILE_PATH": str(root),
               cli.NO_AUTO_UPDATE: "1"}
        with mock.patch("progon.server.SshTransport", return_value=fake), mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["demo", "unit"])
        self.assertEqual(code, 64)
        self.assertIn("[profile.progon]", err.getvalue())
        self.assertEqual({command for _, command in fake.commands} - {"hello"}, set())

    def test_the_caches_are_the_grants_and_cargo_is_not_quiet(self):
        ctx = test_context(Profile(), "rust", Paths(repo="/work/repo", results="/work/results", scratch="/work/.progon"))
        env = RustAdapter().environment(Profile(), ctx)
        self.assertEqual((env["CARGO_HOME"], env["CARGO_TARGET_DIR"], env["CARGO_TERM_QUIET"]),
                         ("/work/.progon/cargo", "/work/.progon/target", "false"))


# A stand-in for `cargo`: records each call's argv (one line per argument, then the cargo environment, `@@` after each
# call) and plays the part of cargo metadata, nextest and cargo test as the case asks. `cargo nextest` runs
# `cargo-nextest` from PATH, as cargo does.
FAKE_CARGO = r"""#!/bin/sh
for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_LOG"; done
printf 'env CARGO_HOME=%s CARGO_TARGET_DIR=%s CARGO_TERM_QUIET=%s\n' "${CARGO_HOME:-}" "${CARGO_TARGET_DIR:-}" \
  "${CARGO_TERM_QUIET:-}" >> "$FAKE_LOG"
echo "@@" >> "$FAKE_LOG"
case "$1 $2" in
  "metadata --format-version") echo '{"workspace_root": "/work/repo", "packages": []}' ;;
  "nextest --version") command -v cargo-nextest >/dev/null || exit 101; cargo-nextest --version ;;
  "nextest list") printf '%s' "${FAKE_LIST:-}"; exit "${FAKE_LIST_EXIT:-0}" ;;
  "nextest run")
    if [ -n "${FAKE_JUNIT:-}" ]; then
      for a in "$@"; do case "$a" in progon:*) config="${a#progon:}" ;; esac; done
      path=$(sed -n 's/^path = "\(.*\)"$/\1/p' "$config"); cp "$FAKE_JUNIT" "$path"
    fi
    echo "    Starting 2 tests across 1 binary"; exit "${FAKE_NEXTEST_EXIT:-0}" ;;
  "test --doc") echo "${FAKE_DOC_OUTPUT:-}"; exit "${FAKE_DOC_EXIT:-0}" ;;
  "test --no-run") echo '{"reason":"build-finished","success":true}'; exit "${FAKE_BUILD_EXIT:-0}" ;;
  *) exit "${FAKE_TEST_EXIT:-0}" ;;
esac
"""
FAKE_NEXTEST = "#!/bin/sh\necho \"cargo-nextest ${FAKE_NEXTEST_VERSION:-0.9.152} (abc 2026-11-13)\"\n"


def write_tool(directory, name, text):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text)
    (directory / name).chmod(0o755)


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk") and shutil.which("tee"), "needs sh, awk and tee")
class FragmentTest(unittest.TestCase):
    """The test fragment run by sh against a stand-in cargo: the arguments each step gets and the exit it leaves."""

    def run_fragment(self, selection, profile=None, nextest=True, **env):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name in ("work/repo/.config", "results/progon", "W", "P"):
            (root / name).mkdir(parents=True)
        write_tool(root / "bin", "cargo", FAKE_CARGO)
        if nextest == "home":  # installed by the preparation into CARGO_HOME/bin, not on the runner's PATH
            write_tool(root / "W" / "cargo" / "bin", "cargo-nextest", FAKE_NEXTEST)
        elif nextest == "prepared":
            # the adapter's own preparation, in a shell of its own as the runner runs it, fetches the release archive
            write_tool(root / "release", "cargo-nextest", "#!/bin/sh\necho 'cargo-nextest 0.9.152 (fetched)'\n")
            with tarfile.open(root / "nextest.tar.gz", "w:gz") as archive:
                archive.add(root / "release" / "cargo-nextest", arcname="cargo-nextest")
            write_tool(root / "bin", "curl", "#!/bin/sh\ncat %s\n" % (root / "nextest.tar.gz"))
            command = RustAdapter().preparation(profile or Profile(), None)[0]
            prepared = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30,
                                      env=dict(os.environ, PATH="%s:%s" % (root / "bin", os.environ["PATH"]),
                                               CARGO_HOME=str(root / "W" / "cargo"), FAKE_LOG=str(root / "prep")))
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
        elif nextest:
            write_tool(root / "bin", "cargo-nextest", FAKE_NEXTEST)
        user_config = root / "work" / "repo" / ".config" / "nextest.toml"
        user_config.write_text("[profile.default]\nretries = 1\n")
        profile = profile or Profile()
        adapter = RustAdapter()
        paths = Paths(repo=str(root / "work" / "repo"), results=str(root / "results"), scratch=str(root / "W"))
        ctx = test_context(profile, "rust", paths)
        fragment = adapter.test_fragment(profile, dict(NONE, **selection), ctx)
        program = root / "progress.awk"
        program.write_text(adapter.progress_awk())
        exports = ["export %s=%s" % item for item in adapter.environment(profile, ctx).items()]
        script = "\n".join(["set -u", "W=%s" % (root / "W"), "P=%s" % (root / "P")] + exports + [
            "progon_progress() { awk -v P=\"$P\" -v SUFFIX= -f %s; }" % program, "cd %s" % (root / "work" / "repo"),
            fragment])
        stale = root / "W" / "rust-junit" / "junit.xml"
        stale.parent.mkdir(parents=True)
        stale.write_text("<testsuites/>")  # an earlier run's report: never this run's
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, PATH="%s:%s" % (root / "bin", os.environ["PATH"]),
                                         FAKE_LOG=str(root / "calls"), **env))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(user_config.read_text(), "[profile.default]\nretries = 1\n")  # the project's, never written
        calls = [call.strip("\n").split("\n") for call in (root / "calls").read_text().split("@@\n") if call.strip()]
        exit_code = Path(ctx.exit_file).read_text().strip()
        return calls, exit_code, Path(ctx.report_dir), root

    @staticmethod
    def call(calls, *head):
        found = [c for c in calls if c[:len(head)] == list(head)]
        return found[0] if found else None

    def test_the_steps_with_the_same_packages_filter_and_cargo_arguments(self):
        profile = Profile(args=["--features", "x", "--manifest-path", "Cargo.toml"],
                          nextest_args=["--retries", "2", "--partition=count:1/2", "--ignore-default-filter"])
        junit = FIXTURES / "nextest-package-spec" / "junit.xml"
        calls, exit_code, report, root = self.run_fragment(
            {"packages": ["words"], "filters": ["it's \"short\" $W"]}, profile, FAKE_JUNIT=str(junit),
            FAKE_LIST="words tests::ignored_one\n")
        metadata = self.call(calls, "metadata")
        self.assertEqual(metadata[metadata.index("--manifest-path") + 1], "Cargo.toml")
        listing, run, doc = self.call(calls, "nextest", "list"), self.call(calls, "nextest", "run"), \
            self.call(calls, "test", "--doc")
        for step in (listing, run, doc):
            self.assertEqual(step[step.index("-p") + 1], "words")
            self.assertNotIn("--workspace", step)
            self.assertEqual(step[step.index("--features") + 1], "x")
            self.assertIn("CARGO_HOME=%s/cargo" % (root / "W"), step[-1])  # the grant's caches reach cargo
            self.assertIn("CARGO_TARGET_DIR=%s/target" % (root / "W"), step[-1])
        # the filter is one argument as given, `$W` in it never expanded
        self.assertEqual(run[-2], "it's \"short\" $W")
        self.assertEqual(listing[-2], "it's \"short\" $W")
        self.assertEqual(doc[doc.index("--") + 1:-1], ["it's \"short\" $W"])
        # list: the run-ignored only selection, the selection flags of nextest_args, not the run's own
        self.assertEqual(listing[listing.index("--run-ignored") + 1], "only")
        self.assertIn("--partition=count:1/2", listing)
        self.assertIn("--ignore-default-filter", listing)
        self.assertNotIn("--retries", listing)
        self.assertEqual(run[run.index("--retries") + 1], "2")
        self.assertNotIn("--run-ignored", run)
        self.assertEqual(exit_code, "0")
        self.assertEqual((report / "junit.xml").read_bytes(), junit.read_bytes())  # this run's report, copied
        self.assertEqual((report / "ignored.txt").read_text(), "words tests::ignored_one\n")
        self.assertIn("progon: ignored words tests::ignored_one", (report / "cargo.log").read_text())

    def test_the_cargo_profile_and_the_workspace_in_every_step(self):
        profile = Profile(args=["--workspace", "--exclude", "words", "--cargo-profile", "ci"])
        selection = RustAdapter().parse_narrowing(["-E", "package(calc) | package(words)"], profile)
        calls, _, _, _ = self.run_fragment(selection, profile)
        build, listing, run, doc = (self.call(calls, "test", "--no-run"), self.call(calls, "nextest", "list"),
                                    self.call(calls, "nextest", "run"), self.call(calls, "test", "--doc"))
        for step in (build, doc):  # cargo's own commands: cargo's --profile
            self.assertEqual(step[step.index("--profile") + 1], "ci")
            self.assertNotIn("--cargo-profile", step)
        for step in (listing, run):  # nextest's: --cargo-profile (its --profile is progon's)
            self.assertEqual(step[step.index("--cargo-profile") + 1], "ci")
            self.assertEqual(step[step.index("--profile") + 1], "progon")
        for step in (build, listing, run):
            self.assertEqual(step.count("--workspace"), 1)
            self.assertEqual(step[step.index("--exclude") + 1], "words")
        # the doctests' packages named: without --workspace (cargo would take every member) and the exclusion done
        self.assertEqual([doc[i + 1] for i, a in enumerate(doc) if a == "-p"], ["calc"])
        self.assertNotIn("--workspace", doc)
        self.assertNotIn("--exclude", doc)

    def test_steps_left_out(self):
        selection = RustAdapter().parse_narrowing(["-E", "test(a) & package(b)"], Profile())
        calls, _, report, _ = self.run_fragment(selection)
        self.assertIsNone(self.call(calls, "test", "--doc"))  # a filterset libtest cannot follow: no doctest step
        run = self.call(calls, "nextest", "run")
        self.assertIn("--workspace", run)
        self.assertEqual(run[run.index("-E") + 1], "test(a) & package(b)")
        self.assertFalse((report / "junit.xml").exists())  # the earlier run's report is not copied
        # a filterset of packages: their doctests
        selection = RustAdapter().parse_narrowing(["-E", "package(calc) | package(words)"], Profile())
        doc = self.call(self.run_fragment(selection)[0], "test", "--doc")
        self.assertEqual([doc[i + 1] for i, a in enumerate(doc) if a == "-p"], ["calc", "words"])
        selection = RustAdapter().parse_narrowing(["-E", "all()"], Profile())
        self.assertIn("--workspace", self.call(self.run_fragment(selection)[0], "test", "--doc"))
        calls, _, _, _ = self.run_fragment({}, Profile(args=["--lib"]))
        self.assertIsNone(self.call(calls, "test", "--doc"))  # a target selection: cargo runs no doctests either
        calls, _, _, _ = self.run_fragment({}, Profile(doctests=False))
        self.assertIsNone(self.call(calls, "test", "--doc"))
        for run_ignored in ("only", "all"):  # the run runs the ignored tests: none is listed as skipped
            with self.subTest(run_ignored=run_ignored):
                calls, _, _, _ = self.run_fragment({"run_ignored": run_ignored})
                self.assertIsNone(self.call(calls, "nextest", "list"))
                run = self.call(calls, "nextest", "run")
                self.assertEqual(run[run.index("--run-ignored") + 1], run_ignored)
                doc = self.call(calls, "test", "--doc")
                self.assertEqual(doc[doc.index("--") + 1],
                                 {"only": "--ignored", "all": "--include-ignored"}[run_ignored])
        # the list failing: no run, its exit is nextest's, and the run's
        calls, exit_code, report, _ = self.run_fragment({}, FAKE_LIST_EXIT="101")
        self.assertIsNone(self.call(calls, "nextest", "run"))
        self.assertEqual(((report / "nextest-exit.txt").read_text().strip(), exit_code), ("101", "101"))

    def test_exits(self):
        cases = [({"FAKE_NEXTEST_EXIT": "4"}, "0"),  # no test selected: no test executed
                 ({"FAKE_NEXTEST_EXIT": "100"}, "0"),  # failed tests: the report says it, not the exit
                 # after the build passed, nextest's build failure is its own: an exit no step explains
                 ({"FAKE_NEXTEST_EXIT": "101"}, "101"),
                 ({"FAKE_DOC_EXIT": "101"}, "0"),
                 ({"FAKE_NEXTEST_EXIT": "94"}, "94"),  # an exit no step knows is the run's
                 ({"FAKE_NEXTEST_EXIT": "105", "FAKE_DOC_EXIT": "101"}, "105"),
                 ({"FAKE_DOC_EXIT": "2"}, "2"),
                 ({"FAKE_NEXTEST_EXIT": "100", "FAKE_DOC_EXIT": "2"}, "2")]
        for env, expected in cases:
            with self.subTest(env=env):
                _, exit_code, report, _ = self.run_fragment({}, **env)
                self.assertEqual(exit_code, expected)
                self.assertEqual((report / "nextest-exit.txt").read_text().strip(), env.get("FAKE_NEXTEST_EXIT", "0"))
                self.assertEqual((report / "doctests-exit.txt").read_text().strip(), env.get("FAKE_DOC_EXIT", "0"))
        calls, exit_code, report, _ = self.run_fragment({}, FAKE_NEXTEST_VERSION="0.9.130")
        self.assertEqual(((report / "nextest-exit.txt").read_text().strip(), exit_code), ("too-old", "2"))
        self.assertIsNone(self.call(calls, "nextest", "run"))  # an older nextest never runs
        self.assertIn("0.9.130", (report / "nextest-version.txt").read_text())
        self.assertIsNotNone(self.call(self.run_fragment({}, FAKE_NEXTEST_VERSION="0.9.131")[0], "nextest", "run"))
        calls, exit_code, report, _ = self.run_fragment({}, nextest=False)
        self.assertEqual(((report / "nextest-exit.txt").read_text().strip(), exit_code), ("too-old", "2"))
        # the build failed: no other step runs, its exit is the run's
        calls, exit_code, report, _ = self.run_fragment({}, FAKE_BUILD_EXIT="101")
        self.assertEqual((exit_code, [c[:2] for c in calls if c[0] in ("nextest", "test")]),
                         ("101", [["test", "--no-run"]]))
        self.assertFalse((report / "nextest-exit.txt").exists() or (report / "doctests-exit.txt").exists())
        build = self.call(calls, "test", "--no-run")
        self.assertEqual(build[build.index("--message-format") + 1], "json")
        self.assertIn('"build-finished"', (report / "build.json").read_text())

    def test_the_nextest_the_preparation_installed_is_the_one_run(self):
        # no nextest on the runner's PATH: the preparation fetches one into CARGO_HOME/bin in its shell, the fragment
        # (another shell) runs that one
        calls, exit_code, report, _ = self.run_fragment({}, nextest="prepared")
        self.assertIsNotNone(self.call(calls, "nextest", "run"))
        self.assertIn("(fetched)", (report / "nextest-version.txt").read_text())

    def test_cargo_test(self):
        calls, exit_code, _, _ = self.run_fragment({"filters": ["adds"], "run_ignored": "all"},
                                                   profile=Profile(runner="cargo-test", doctests=False),
                                                   FAKE_TEST_EXIT="101")
        test = self.call(calls, "test", "--no-fail-fast")
        self.assertIn("--tests", test)  # no doctests
        self.assertIn("--tests", self.call(calls, "test", "--no-run"))  # the build is of the same targets
        self.assertEqual(test[test.index("--") + 1:-1], ["adds", "--include-ignored"])
        self.assertIn("CARGO_TERM_QUIET=false", test[-1])
        self.assertEqual(exit_code, "101")
        self.assertIsNone(self.call(calls, "nextest"))


@unittest.skipUnless(shutil.which("sh") and shutil.which("tar"), "needs sh and tar")
class InstallTest(unittest.TestCase):
    def prepare(self, present):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        write_tool(root / "bin", "cargo", FAKE_CARGO)
        if present:
            write_tool(root / "bin", "cargo-nextest", FAKE_NEXTEST)
        # the release archive, as get.nexte.st gives it: a gzipped tar of cargo-nextest
        write_tool(root / "release", "cargo-nextest", "#!/bin/sh\necho 'cargo-nextest 0.9.152 (fetched)'\n")
        with tarfile.open(root / "nextest.tar.gz", "w:gz") as archive:
            archive.add(root / "release" / "cargo-nextest", arcname="cargo-nextest")
        write_tool(root / "bin", "curl", "#!/bin/sh\necho curl >> \"$FAKE_LOG\"\ncat %s\n" % (root / "nextest.tar.gz"))
        return root

    def test_nextest_is_fetched_when_missing_or_too_old(self):
        for present, version, fetched in ((True, "0.9.152", False), (True, "0.9.100", True), (False, None, True)):
            with self.subTest(present=present, version=version):
                root = self.prepare(present)
                command = RustAdapter().preparation(Profile(), None)[0]
                env = dict(os.environ, PATH="%s:%s" % (root / "bin", os.environ["PATH"]),
                           CARGO_HOME=str(root / "home"), FAKE_LOG=str(root / "calls"))
                if version:
                    env["FAKE_NEXTEST_VERSION"] = version
                result = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = (root / "calls").read_text().split() if (root / "calls").exists() else []
                self.assertEqual("curl" in calls, fetched)
                found = subprocess.run(["sh", "-c", 'export PATH="$CARGO_HOME/bin:$PATH"; cargo nextest --version'],
                                       capture_output=True, text=True, timeout=30, env=env)
                self.assertEqual("(fetched)" in found.stdout, fetched)  # the fetched one is the one cargo runs
        self.assertEqual(RustAdapter().preparation(Profile(runner="cargo-test"), None), [])
        self.assertEqual(RustAdapter().preparation(Profile(install=""), None), [])


@unittest.skipUnless(shutil.which("awk"), "needs awk")
class ProgressTest(unittest.TestCase):
    """The live progress filter over the real consoles: tests counted once, retries by their last try, the total."""

    def run_filter(self, data):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(RustAdapter().progress_awk())
        out = subprocess.run(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)], input=data,
                             capture_output=True, check=True)
        self.assertEqual(out.stdout, data)  # every line passes through unchanged
        return self.read(directory)

    @staticmethod
    def read(directory):
        files = {name: (directory / name).read_text() if (directory / name).exists() else None
                 for name in ("counts.tsv", "failures.tsv", "total.tsv")}
        counts = live.parse_counts(files["counts.tsv"])
        return {"done": sum(r[1] + r[2] + r[3] for r in counts), "failed": sum(r[2] for r in counts),
                "skipped": sum(r[3] for r in counts), "total": live.parse_total(files["total.tsv"])}, \
            live.parse_failures(files["failures.tsv"]), files

    def test_nextest_and_the_doctests(self):
        data = (FIXTURES / "nextest-full" / "cargo.log").read_bytes()
        counts, failures, files = self.run_filter(data)
        # nextest: 23 tests run and the 2 ignored ones progon listed (skipped, of the total); 3 doctests. strict_flaky
        # passed its retry: nextest's line says no more (its failure by flaky-result is the report's).
        self.assertEqual(counts, {"done": 28, "failed": 17, "skipped": 2, "total": 28})
        self.assertIn(("calc", "tests::always_fails"), failures)  # its last try failed
        self.assertIn(("calc", "tests::times_out"), failures)  # TIMEOUT
        self.assertNotIn(("calc", "tests::flaky"), failures)  # its first try failed, its last one passed
        # the doctests' suites are the report's
        self.assertIn(("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)"), failures)
        self.assertIn("words (doctests)", [r[0] for r in live.parse_counts(files["counts.tsv"])])

    def test_a_retried_test_is_pending_until_the_summary(self):
        data = (FIXTURES / "nextest-full" / "cargo.log").read_bytes()
        before = data[:data.rindex(b"\n", 0, data.index(b"Summary [")) + 1]
        # the prefix's last test line is times_out's TIMEOUT (its output follows): once recorded, all is read
        self.assertNotIn(b"PASS [", before[before.index(b"TIMEOUT ["):])
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(RustAdapter().progress_awk())
        # as the runner's progon_progress: mawk reads a pipe in blocks unless interactive
        version = subprocess.run(["awk", "-W", "version"], capture_output=True, text=True)
        flags = ["-W", "interactive"] if "mawk" in (version.stdout + version.stderr).split("\n", 1)[0] else []
        process = subprocess.Popen(["awk"] + flags + ["-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        process.stdin.write(before)
        process.stdin.flush()
        failures = directory / "failures.tsv"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and "tests::times_out" not in (failures.read_text()
                                                                         if failures.exists() else ""):
            time.sleep(0.05)
        self.assertIn("tests::times_out", failures.read_text())  # the filter has read the whole prefix
        self.assertNotIn("tests::always_fails", failures.read_text())
        process.stdin.write(data[len(before):])
        process.stdin.close()
        process.wait(timeout=20)
        self.assertIn("tests::always_fails", failures.read_text())

    def test_a_stream_cut_before_the_summary_settles_at_its_end(self):
        data = (FIXTURES / "nextest-full" / "cargo.log").read_bytes()
        _, failures, _ = self.run_filter(data[:data.index(b"     Summary [")])
        self.assertIn(("calc", "tests::always_fails"), failures)

    def test_the_total_is_known_before_any_test_ends(self):
        data = (FIXTURES / "nextest-full" / "cargo.log").read_bytes()
        counts, _, files = self.run_filter(data[:data.index(b"\n", data.index(b"Starting")) + 1])
        self.assertEqual(counts, {"done": 2, "failed": 0, "skipped": 2, "total": 25})
        state = live.live_state({live.COUNTS_FILE: files["counts.tsv"], live.TOTAL_FILE: files["total.tsv"]}, "12:00")
        self.assertIn("tests: 2/25 done", live.status_text(state))

    def test_narrowed_runs(self):
        # the name: three tests run, no ignored one is the run's; the filterset that takes an ignored test: it alone
        for case, expected in (("nextest-name", {"done": 3, "failed": 2, "skipped": 0, "total": 3}),
                               ("nextest-filterset-ignored", {"done": 1, "failed": 0, "skipped": 1, "total": 1})):
            with self.subTest(case=case):
                self.assertEqual(self.run_filter((FIXTURES / case / "cargo.log").read_bytes())[0], expected)

    def test_each_end_nextest_prints(self):
        # nextest 0.9.152's statuses (reporter/displayer/imp.rs: status_str, and short_status_str after `TRY n`)
        lines = ["    Starting 15 tests across 1 binary"]
        ends = [("PASS", "a"), ("LEAK", "b"), ("TIMEOUT-PASS", "c"), ("FAIL + LEAK", "d"), ("XFAIL", "e"),
                ("LEAK-FAIL", "f"), ("TIMEOUT", "g"), ("SIGSEGV", "h"), ("ABORT SIG 70", "i"), ("ABORT", "o")]
        lines += ["%12s [   0.003s] bin tests::%s" % end for end in ends]
        for short, name in (("TMT", "j"), ("FL+LK", "k"), ("LKFAIL", "l"), ("SEGV", "m")):  # retried, failed again
            lines += ["%12s [   0.003s] bin tests::%s" % ("TRY 1 " + short, name),
                      "%12s [   0.003s] bin tests::%s" % ("TRY 2 " + short, name)]
        lines += ["%12s [   0.003s] bin tests::n" % "TRY 1 FAIL", "%12s [   0.003s] bin tests::n" % "TRY 2 PASS",
                  "     Summary [   0.010s] 15 tests run: 4 passed, 11 failed, 0 skipped"]
        counts, failures, _ = self.run_filter(("\n".join(lines) + "\n").encode())
        self.assertEqual((counts["done"], counts["total"]), (15, 15))
        self.assertEqual(sorted(n.split("::")[1] for _, n in failures), list("defghijklmo"))

    def test_a_test_killed_by_a_signal(self):
        counts, failures, _ = self.run_filter((FIXTURES / "streams" / "nextest-sigabrt.log").read_bytes())
        self.assertEqual(counts, {"done": 2, "failed": 1, "skipped": 0, "total": 2})
        self.assertEqual(failures, [("abort", "tests::aborts")])

    def test_cargo_test(self):
        counts, failures, _ = self.run_filter((FIXTURES / "cargo-test-full" / "cargo.log").read_bytes())
        self.assertEqual(counts, {"done": 28, "failed": 18, "skipped": 2, "total": 28})
        # the words library's and the words binary's tests::shared_name, calc's and words' api `works`: two tests each,
        # in suites of their own
        self.assertEqual(len({f[0] for f in failures if f[1] == "tests::shared_name"}), 2)
        self.assertEqual(len({f[0] for f in failures if f[1] == "works"}), 2)

    def test_an_older_nextest_with_a_counter(self):
        _, failures, files = self.run_filter(
            (Path(__file__).parent / "fixtures" / "junit" / "nextest" / "console.log").read_bytes())
        self.assertEqual([r[:3] for r in live.parse_counts(files["counts.tsv"])], [("sample", 3, 2)])
        self.assertEqual(failures, [("sample", "tests::add_fails"), ("sample", "tests::divides_by_zero")])


class LiveTotalTest(unittest.TestCase):
    def test_the_total_in_the_live_state_and_its_line(self):
        files = {live.COUNTS_FILE: "calc\t4\t1\t0\t-\n", live.TOTAL_FILE: "15\n"}
        state = live.live_state(files, "12:00:00")
        self.assertEqual(state["tests"], {"done": 5, "failed": 1, "skipped": 0, "total": 15})
        self.assertIn("tests: 5/15 done", live.status_text(state))
        self.assertNotIn("total", live.live_state({live.COUNTS_FILE: "calc\t4\t1\t0\t-\n"}, "12:00:00")["tests"])
        self.assertIsNone(live.parse_total("1"))  # a line the filter has not finished

    def test_a_known_total_before_the_first_test_ends(self):
        files = {live.COUNTS_FILE: "", live.TOTAL_FILE: "15\n"}
        self.assertIn("tests: 0/15 done", live.status_text(live.live_state(files, "12:00:00")))
        self.assertNotIn("tests", live.live_state({live.COUNTS_FILE: ""}, "12:00:00"))

    def test_the_printer_shows_the_total(self):
        lines = []
        printer = live.ProgressPrinter(lines.append, interval=0)
        printer.update({live.COUNTS_FILE: "", live.TOTAL_FILE: "15\n"}, now=1)
        printer.update({live.COUNTS_FILE: "calc\t4\t1\t0\t-\n", live.TOTAL_FILE: "15\n"}, now=2)
        self.assertTrue(any("tests: 0/15 done" in line for line in lines), lines)
        self.assertTrue(any("tests: 5/15 done" in line for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
