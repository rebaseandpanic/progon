"""The Rust adapter (cargo-nextest, cargo test) over real runs of tests/samples/rust-workspace and rust-broken.

The fixtures (tests/fixtures/rust/<case>/) are the report directories of runs through progon: cargo-nextest 0.9.152,
Rust 1.100.0, the image rust:latest. The expected results below are the sample's design, read off its sources.
"""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from progon import live
from progon.adapters.rust import RustAdapter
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
    ("calc", "tests::flaky"): ("passed", None, None),
    ("calc", "tests::always_fails"): ("failed", LIB, 108),
    ("calc", "tests::macro_made"): ("failed", LIB, 112),  # the block given where the macro is used
    ("calc", "tests::async_panics"): ("failed", LIB, 119),  # after the await
    ("words", "tests::short"): ("passed", None, None),
    ("words", "tests::shared_name"): ("failed", "crates/words/src/lib.rs", 24),
    ("words", "tests::length_is_positive"): ("failed", CHECKS, 6),  # in another crate's code
    ("words::api", "long_is_not_short"): ("passed", None, None),
    ("words::api", "six_letters_are_short"): ("failed", "crates/words/tests/api.rs", 10),
    ("calc (doctests)", "crates/calc/src/lib.rs - add (line 7)"): ("passed", None, None),
    ("calc (doctests)", "crates/calc/src/lib.rs - half (line 16)"): ("failed", LIB, 16),  # the doctest's fence
    ("words (doctests)", "crates/words/src/lib.rs - is_short (line 5)"): ("passed", None, None),
}
# cargo test runs no retry: `flaky` fails on its only attempt, at its panic.
CARGO_TEST_FULL = {**NEXTEST_FULL, ("calc", "tests::flaky"): ("failed", LIB, 102)}


def options(**given):
    return RustAdapter().validate_options(given, lambda key, message: (_ for _ in ()).throw(AssertionError(message)))


class Profile:
    workdir = "."
    cpu = 2
    memory_mib = 4096

    def __init__(self, selection=None, **given):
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


def collect(case, runner="nextest", selection=None, directory=None):
    selection = selection or {"packages": [], "filtersets": [], "filters": [], "run_ignored": None}
    return RustAdapter().collect(directory or FIXTURES / case, options(runner=runner), selection)


class CollectNextestTest(unittest.TestCase):
    def test_a_whole_run_of_the_sample(self):
        tests, stages, mutation = collect("nextest-full")
        self.assertEqual(places(tests), NEXTEST_FULL)
        self.assertEqual((stages, mutation), ([], None))
        by_name = {(t["suite"][0], t["name"]): t for t in tests}
        self.assertEqual(by_name[("calc", "tests::adds_wrong")]["message"].splitlines(),
                         ["assertion `left == right` failed", "  left: 4", " right: 5"])  # no panic header
        self.assertEqual(by_name[("calc", "tests::returns_err")]["message"], 'Error: Marker("returns-err-marker")')
        self.assertEqual(by_name[("words", "tests::shared_name")]["message"], "shared-name-marker")
        flaky, always = by_name[("calc", "tests::flaky")], by_name[("calc", "tests::always_fails")]
        self.assertEqual((flaky["extra"]["attempts"], flaky["extra"]["flaky"]), (2, True))
        self.assertEqual((always["extra"]["attempts"], always["message"]), (2, "fails on every attempt"))
        self.assertNotIn("flaky", always.get("extra") or {})
        self.assertEqual(by_name[("calc", "tests::ignored_with_reason")]["message"], "ignored")

    def test_a_workspace_below_the_repository_root(self):
        tests, _, _ = collect("nextest-workdir")
        self.assertEqual(places(tests), {key: (status, "rust/" + file if file else None, line)
                                         for key, (status, file, line) in NEXTEST_FULL.items()})

    def test_narrowed_runs_keep_only_what_the_narrowing_takes(self):
        empty = {"packages": [], "filtersets": [], "filters": [], "run_ignored": None}
        cases = {
            # a filterset of both operands: words' test of that name, not calc's
            "nextest-filterset": (dict(empty, filtersets=["test(shared_name) & package(words)"]),
                                  {("words", "tests::shared_name"): NEXTEST_FULL[("words", "tests::shared_name")]}),
            "nextest-name": (dict(empty, filters=["adds"]),
                             {k: NEXTEST_FULL[k] for k in (("calc", "tests::adds"), ("calc", "tests::adds_wrong"))}),
            "nextest-package": (dict(empty, packages=["words"]),
                                {k: v for k, v in NEXTEST_FULL.items() if k[0].startswith("words")}),
            "nextest-none": (dict(empty, filtersets=["test(no_such_test)"]), {}),
            # a name that only an ignored test has: it is skipped, nothing ran
            "nextest-only-ignored-selected": (dict(empty, filters=["ignored_with_reason"]),
                                              {("calc", "tests::ignored_with_reason"): ("skipped", None, None)}),
            # the ignored test runs; the others are not this run's
            "nextest-run-ignored": (dict(empty, run_ignored="only"),
                                    {("calc", "tests::ignored_with_reason"): ("passed", None, None)}),
        }
        for case, (selection, expected) in cases.items():
            with self.subTest(case=case):
                tests, stages, _ = collect(case, selection=selection)
                self.assertEqual(places(tests), expected)
                self.assertEqual(stages, [])

    def test_a_build_that_fails_is_a_failure_with_the_compilers_place(self):
        tests, stages, _ = collect("nextest-broken")
        self.assertEqual(places(tests), {("broken", "(build)"): ("failed", "src/lib.rs", 5)})
        self.assertTrue(tests[0]["message"].startswith("error[E0308]: mismatched types"))
        self.assertEqual(stages, [])

    def test_a_filterset_nextest_cannot_parse_leaves_no_result(self):
        # exit 94: the runner's own rule makes it an infrastructure failure (no failing test in the report)
        tests, stages, _ = collect("nextest-bad-filterset", selection={"packages": [], "filtersets": ["bad("],
                                                                      "filters": [], "run_ignored": None})
        self.assertEqual((tests, stages), ([], []))

    def test_a_report_nextest_should_have_written_is_a_failed_collection(self):
        for exit_code, failed in (("0", True), ("100", True), ("101", False), ("4", False)):
            with self.subTest(exit=exit_code):
                directory = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, directory)
                for name in ("cargo.log", "workspace.txt"):
                    shutil.copyfile(FIXTURES / "nextest-full" / name, directory / name)
                (directory / "nextest-exit.txt").write_text(exit_code + "\n")
                tests, stages, _ = collect(None, directory=directory)
                self.assertEqual([s["name"] for s in stages if s["status"] == "fail"], ["collection"] if failed else [])
                # the doctests are read all the same, and never stand in for nextest's results
                self.assertEqual(sorted(t["suite"][0] for t in tests), ["calc (doctests)"] * 2 + ["words (doctests)"])

    def test_a_report_that_is_not_xml_is_a_failed_collection(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        shutil.copytree(FIXTURES / "nextest-full", directory, dirs_exist_ok=True)
        (directory / "junit.xml").write_text("<testsuites>")
        _, stages, _ = collect(None, directory=directory)
        self.assertEqual([s["name"] for s in stages], ["collection"])


class CollectCargoTestTest(unittest.TestCase):
    def test_the_same_run_with_cargo_test(self):
        tests, stages, _ = collect("cargo-test-full", runner="cargo-test")
        self.assertEqual(places(tests), CARGO_TEST_FULL)
        self.assertEqual(stages, [])
        by_name = {(t["suite"][0], t["name"]): t for t in tests}
        self.assertEqual(by_name[("calc", "tests::ignored_with_reason")]["message"], "needs a network")
        self.assertEqual(by_name[("calc", "tests::adds_wrong")]["message"].splitlines(),
                         ["assertion `left == right` failed", "  left: 4", " right: 5"])

    def test_a_package_and_a_filter_without_a_match(self):
        tests, _, _ = collect("cargo-test-package", runner="cargo-test")
        self.assertEqual(places(tests), {k: v for k, v in CARGO_TEST_FULL.items() if k[0].startswith("words")})
        self.assertEqual(collect("cargo-test-none", runner="cargo-test")[0], [])

    def test_a_build_that_fails(self):
        tests, _, _ = collect("cargo-test-broken", runner="cargo-test")
        self.assertEqual(places(tests), {("broken", "(build)"): ("failed", "src/lib.rs", 5)})

    def test_a_failing_test_is_never_taken_for_a_build_failure(self):
        tests, _, _ = collect("cargo-test-full", runner="cargo-test")
        self.assertNotIn("(build)", [t["name"] for t in tests])


class OptionsAndNarrowingTest(unittest.TestCase):
    def test_defaults_and_refusals(self):
        self.assertEqual(options(), {"runner": "nextest", "args": [], "doctests": True,
                                     "install": options()["install"]})
        self.assertIn("get.nexte.st", options()["install"])
        self.assertEqual(options(runner="cargo-test")["install"], "")
        for given in ({"runner": "libtest"}, {"args": ["--profile", "ci"]}, {"args": ["--color=always"]},
                      {"doctests": "yes"}, {"install": 1}, {"retries": 2}):
            with self.subTest(given=given):
                failures = []
                RustAdapter().validate_options(given, lambda key, message: failures.append(key))
                self.assertTrue(failures)

    def test_arguments_of_the_stack(self):
        profile = Profile()
        narrowing = RustAdapter().parse_narrowing
        self.assertEqual(narrowing(["-p", "words", "-E", "test(a) & package(b)", "--package=calc", "adds"], profile),
                         {"packages": ["words", "calc"], "filtersets": ["test(a) & package(b)"], "filters": ["adds"],
                          "run_ignored": None})
        self.assertEqual(narrowing(["--run-ignored", "only"], profile)["run_ignored"], "only")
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

    def test_a_project_that_defines_progons_nextest_profile_is_refused(self):
        for text in ('[profile.progon]\nretries = 1\n', '[profile."progon".junit]\npath = "x.xml"\n',
                     'profile = { progon = { retries = 2 } }\n'):
            with self.subTest(text=text):
                src = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, src)
                (src / "sub" / ".config").mkdir(parents=True)
                (src / "sub" / ".config" / "nextest.toml").write_text(text)
                with self.assertRaises(UsageError):
                    RustAdapter().snapshot_extras(Profile(), {}, src)
                self.assertEqual(RustAdapter().snapshot_extras(Profile(runner="cargo-test"), {}, src), {})
        sample = SAMPLES / "rust-workspace"
        before = (sample / ".config" / "nextest.toml").read_bytes()
        self.assertEqual(RustAdapter().snapshot_extras(Profile(), {}, sample), {})
        self.assertEqual((sample / ".config" / "nextest.toml").read_bytes(), before)  # never written

    def test_the_caches_are_the_grants(self):
        ctx = test_context(Profile(), "rust", Paths(repo="/work/repo", results="/work/results", scratch="/work/.progon"))
        env = RustAdapter().environment(Profile(), ctx)
        self.assertEqual((env["CARGO_HOME"], env["CARGO_TARGET_DIR"]), ("/work/.progon/cargo", "/work/.progon/target"))


# A stand-in for `cargo`: records each call's argv (one line per argument, `@@` after each call) and plays the part of
# nextest and cargo test as the case asks.
FAKE_CARGO = r"""#!/bin/sh
for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_LOG"; done; echo "@@" >> "$FAKE_LOG"
case "$1 $2" in
  "locate-project --workspace") echo /work/repo/Cargo.toml ;;
  "nextest --version") exit "${FAKE_NEXTEST_MISSING:-0}" ;;
  "nextest run")
    if [ -n "${FAKE_JUNIT:-}" ]; then
      for a in "$@"; do case "$a" in progon:*) config="${a#progon:}" ;; esac; done
      path=$(sed -n 's/^path = "\(.*\)"$/\1/p' "$config"); cp "$FAKE_JUNIT" "$path"
    fi
    echo "    Starting 2 tests across 1 binary"; exit "${FAKE_NEXTEST_EXIT:-0}" ;;
  "test --doc") echo "${FAKE_DOC_OUTPUT:-}"; exit "${FAKE_DOC_EXIT:-0}" ;;
  *) exit "${FAKE_TEST_EXIT:-0}" ;;
esac
"""


@unittest.skipUnless(shutil.which("sh") and shutil.which("awk"), "needs sh and awk")
class FragmentTest(unittest.TestCase):
    """The test fragment run by sh against a stand-in cargo: the arguments each step gets and the exit it leaves."""

    def run_fragment(self, selection, profile=None, **env):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        for name in ("bin", "work/repo", "results/progon", "W", "P"):
            (root / name).mkdir(parents=True)
        (root / "bin" / "cargo").write_text(FAKE_CARGO)
        (root / "bin" / "cargo").chmod(0o755)
        profile = profile or Profile()
        adapter = RustAdapter()
        paths = Paths(repo=str(root / "work" / "repo"), results=str(root / "results"), scratch=str(root / "W"))
        ctx = test_context(profile, "rust", paths)
        fragment = adapter.test_fragment(profile, dict({"packages": [], "filtersets": [], "filters": [],
                                                        "run_ignored": None}, **selection), ctx)
        program = root / "progress.awk"
        program.write_text(adapter.progress_awk())
        script = "\n".join(["set -u", "W=%s" % (root / "W"), "P=%s" % (root / "P"), "CARGO_HOME=%s" % (root / "W"),
                            "progon_progress() { awk -v P=\"$P\" -v SUFFIX= -f %s; }" % program,
                            "cd %s" % (root / "work" / "repo"), fragment])
        stale = root / "W" / "rust-junit" / "junit.xml"
        stale.parent.mkdir(parents=True)
        stale.write_text("<testsuites/>")  # an earlier run's report: never this run's
        result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, PATH="%s:%s" % (root / "bin", os.environ["PATH"]),
                                         FAKE_LOG=str(root / "calls"), **env))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [call.strip("\n").split("\n") for call in (root / "calls").read_text().split("@@\n") if call.strip()]
        exit_code = Path(ctx.exit_file).read_text().strip()
        report = Path(ctx.report_dir)
        return calls, exit_code, report

    def test_nextest_then_the_doctests_with_the_same_packages_and_filter(self):
        calls, exit_code, report = self.run_fragment({"packages": ["words"], "filters": ["it's \"short\""]},
                                                     FAKE_JUNIT=str(FIXTURES / "nextest-package" / "junit.xml"))
        nextest, doc = calls[1], calls[2]
        self.assertEqual(nextest[:3], ["nextest", "run", "--profile"])
        self.assertEqual(nextest[nextest.index("-p") + 1], "words")
        self.assertEqual(nextest[-1], "it's \"short\"")  # one argument, as given
        self.assertNotIn("--workspace", nextest)
        self.assertEqual(doc[:3], ["test", "--doc", "--no-fail-fast"])
        self.assertEqual(doc[doc.index("-p") + 1], "words")
        self.assertEqual(doc[doc.index("--") + 1:], ["it's \"short\""])
        self.assertEqual(exit_code, "0")
        self.assertTrue((report / "junit.xml").is_file())
        self.assertEqual((report / "nextest-exit.txt").read_text().strip(), "0")

    def test_the_whole_workspace_and_a_filterset_without_the_doctests(self):
        calls, _, report = self.run_fragment({"filtersets": ["test(a) & package(b)"]})
        self.assertEqual(len(calls), 2)  # locate-project and nextest: no doctest step
        nextest = calls[1]
        self.assertIn("--workspace", nextest)
        self.assertEqual(nextest[nextest.index("-E") + 1], "test(a) & package(b)")
        self.assertFalse((report / "junit.xml").exists())  # the earlier run's report is not copied

    def test_exits(self):
        cases = [({"FAKE_NEXTEST_EXIT": "4"}, "0"),  # no test selected: no test executed
                 ({"FAKE_NEXTEST_EXIT": "100"}, "100"),
                 ({"FAKE_DOC_EXIT": "101"}, "101"),  # the doctests failed
                 ({"FAKE_NEXTEST_EXIT": "100", "FAKE_DOC_EXIT": "101"}, "100"),
                 ({"FAKE_DOC_EXIT": "101", "FAKE_DOC_OUTPUT": "error: no library targets found in package `b`"},
                  "0")]
        for env, expected in cases:
            with self.subTest(env=env):
                self.assertEqual(self.run_fragment({}, **env)[1], expected)

    def test_doctests_off_and_cargo_test(self):
        calls, _, _ = self.run_fragment({}, profile=Profile(doctests=False))
        self.assertEqual(len(calls), 2)
        calls, exit_code, _ = self.run_fragment({"filters": ["adds"], "run_ignored": "all"},
                                                profile=Profile(runner="cargo-test", doctests=False),
                                                FAKE_TEST_EXIT="101")
        test = calls[1]
        self.assertEqual(test[:2], ["test", "--no-fail-fast"])
        self.assertIn("--tests", test)  # no doctests
        self.assertEqual(test[test.index("--") + 1:], ["adds", "--include-ignored"])
        self.assertEqual(exit_code, "101")
        self.assertNotIn(["nextest", "--version"], [c[:2] for c in calls])


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class InstallTest(unittest.TestCase):
    def test_nextest_is_fetched_only_when_missing(self):
        for missing, fetched in (("0", False), ("1", True)):
            with self.subTest(missing=missing):
                root = Path(tempfile.mkdtemp())
                self.addCleanup(shutil.rmtree, root)
                (root / "bin").mkdir()
                (root / "bin" / "cargo").write_text(FAKE_CARGO)
                (root / "bin" / "curl").write_text("#!/bin/sh\necho curl >> \"$FAKE_LOG\"\n")
                for name in ("cargo", "curl"):
                    (root / "bin" / name).chmod(0o755)
                command = RustAdapter().preparation(Profile(), None)[0]
                subprocess.run(["sh", "-c", command], capture_output=True, timeout=30,
                               env=dict(os.environ, PATH="%s:%s" % (root / "bin", os.environ["PATH"]),
                                        CARGO_HOME=str(root / "home"), FAKE_LOG=str(root / "calls"),
                                        FAKE_NEXTEST_MISSING=missing))
                self.assertEqual("curl" in (root / "calls").read_text().split(), fetched)
        self.assertEqual(RustAdapter().preparation(Profile(runner="cargo-test"), None), [])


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
        files = {name: (directory / name).read_text() if (directory / name).exists() else None
                 for name in ("counts.tsv", "failures.tsv", "total.tsv")}
        return live.parse_counts(files["counts.tsv"]), live.parse_failures(files["failures.tsv"]), \
            live.parse_total(files["total.tsv"])

    def test_nextest_and_the_doctests(self):
        data = (FIXTURES / "nextest-full" / "cargo.log").read_bytes()
        counts, failures, total = self.run_filter(data)
        done = sum(r[1] + r[2] + r[3] for r in counts)
        self.assertEqual((done, sum(r[2] for r in counts), total), (18, 11, 18))  # 15 nextest tests and 3 doctests
        self.assertIn(("calc", "tests::always_fails"), failures)  # its last try failed
        self.assertNotIn(("calc", "tests::flaky"), failures)  # its first try failed, its last one passed
        # While the stream is open, before nextest's summary, the failed try of always_fails is pending, not yet a
        # failure; the summary settles it.
        before = data[:data.rindex(b"\n", 0, data.index(b"Summary [")) + 1]
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        program = directory / "progress.awk"
        program.write_text(RustAdapter().progress_awk())
        process = subprocess.Popen(["awk", "-v", "P=%s" % directory, "-v", "SUFFIX=", "-f", str(program)],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        process.stdin.write(before)
        process.stdin.flush()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:  # until the filter has read up to the last test of the prefix
            text = (directory / "failures.tsv").read_text() if (directory / "failures.tsv").exists() else ""
            if "six_letters_are_short" in text:
                break
            time.sleep(0.05)
        self.assertNotIn("tests::always_fails", (directory / "failures.tsv").read_text())
        process.stdin.write(data[len(before):])
        process.stdin.close()
        process.wait(timeout=20)
        self.assertIn("tests::always_fails", (directory / "failures.tsv").read_text())
        # Right after `Starting`: the total is known, nothing is done.
        start = data[:data.index(b"\n", data.index(b"Starting")) + 1]
        counts, _, total = self.run_filter(start)
        self.assertEqual((sum(r[1] + r[2] for r in counts), total), (0, 15))

    def test_cargo_test(self):
        counts, failures, total = self.run_filter((FIXTURES / "cargo-test-full" / "cargo.log").read_bytes())
        done = sum(r[1] + r[2] + r[3] for r in counts)
        self.assertEqual((done, sum(r[2] for r in counts), sum(r[3] for r in counts), total), (19, 12, 1, 19))
        self.assertIn(("calc", "tests::flaky"), failures)

    def test_an_older_nextest_with_a_counter(self):
        counts, failures, _ = self.run_filter(
            (Path(__file__).parent / "fixtures" / "junit" / "nextest" / "console.log").read_bytes())
        self.assertEqual([r[:3] for r in counts], [("sample", 3, 2)])
        self.assertEqual(failures, [("sample", "tests::add_fails"), ("sample", "tests::divides_by_zero")])


class LiveTotalTest(unittest.TestCase):
    def test_the_total_in_the_live_state_and_its_line(self):
        files = {live.COUNTS_FILE: "calc\t4\t1\t0\t-\n", live.TOTAL_FILE: "15\n"}
        state = live.live_state(files, "12:00:00")
        self.assertEqual(state["tests"], {"done": 5, "failed": 1, "skipped": 0, "total": 15})
        self.assertIn("tests: 5/15 done", live.status_text(state))
        self.assertNotIn("total", live.live_state({live.COUNTS_FILE: "calc\t4\t1\t0\t-\n"}, "12:00:00")["tests"])
        self.assertIsNone(live.parse_total("1"))  # a line the filter has not finished


if __name__ == "__main__":
    unittest.main()
