"""Go adapter: parsing real `go test -json` output of tests/samples/go-edge.

The fixture tests/fixtures/go/edge.jsonl is the unmodified stream of
`go test -json -timeout 20s -p 2 ./...` over tests/samples/go-edge (Go 1.27).
Expected outcomes come from what each sample package is written to do.
"""

import json
import unittest
from pathlib import Path

from progon import model
from progon.adapters.go import GoAdapter, own_goroutines, parse_events

FIXTURES = Path(__file__).parent / "fixtures" / "go"
MODULE = "example.com/edge/"


def collect():
    tests, stages, mutation = GoAdapter().collect(FIXTURES / "edge-report", {}, {})
    return tests


def by_name(tests):
    return {(t["suite"][0].replace(MODULE, ""), t["name"]): t for t in tests}


class EdgeSampleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tests = collect()
        cls.index = by_name(cls.tests)

    def test_totals_count_leaves_and_synthetic_failures(self):
        # passed: okpkg one/two, panicpkg TestOK, skippkg TestRuns, mainpkg TestInMain, timeoutpkg TestFast.
        # failed: okpkg TestTable (parent-level t.Error), panicpkg TestPanic, timeoutpkg TestHang/inner,
        #         buildfail (build), mainpkg (package: TestMain exits 1).
        # skipped: skippkg TestParent/a and /b, TestQueryOne, TestQueryTwo; TestParent itself is a
        #          container and not counted.
        _, overall = model.totals(self.tests)
        self.assertEqual((overall["passed"], overall["failed"], overall["skipped"], overall["other"]), (6, 5, 4, 0))

    def test_parent_with_all_subtests_skipped_is_not_counted_as_passed(self):
        parent = self.index[("skippkg", "TestParent")]
        self.assertFalse(model.is_counted(parent))

    def test_parent_level_failure_counts_although_subtests_passed(self):
        parent = self.index[("okpkg", "TestTable")]
        self.assertTrue(model.is_counted(parent))
        self.assertEqual(parent["status"], model.FAILED)
        self.assertEqual(parent["message"], "o_test.go:9: parent-level failure")
        self.assertEqual((parent["filePath"], parent["line"]), ("o_test.go", 9))

    def test_timeout_is_attributed_to_the_hanging_subtest(self):
        inner = self.index[("timeoutpkg", "TestHang/inner")]
        self.assertEqual((inner["status"], inner["rawStatus"]), (model.FAILED, "timeout"))
        self.assertEqual(inner["message"], "panic: test timed out after 20s")
        self.assertFalse(model.is_counted(self.index[("timeoutpkg", "TestHang")]))

    def test_timeout_stack_keeps_only_the_tests_own_goroutines(self):
        trace = self.index[("timeoutpkg", "TestHang/inner")]["trace"]
        self.assertIn("timeoutpkg.TestHang.func1(", trace)
        self.assertIn("timeoutpkg.TestHang(", trace)
        self.assertNotIn("main.main()", trace)
        self.assertNotIn("timeoutpkg.background()", trace)
        self.assertNotIn("startAlarm", trace)

    def test_output_tail_does_not_repeat_the_goroutine_dump(self):
        for name in (("timeoutpkg", "TestHang/inner"), ("panicpkg", "TestPanic")):
            output = self.index[name]["extra"]["output"]
            self.assertNotIn("goroutine ", output)
            self.assertNotIn("panic: ", output)

    def test_panic_keeps_the_panicking_goroutine_and_location(self):
        test = self.index[("panicpkg", "TestPanic")]
        self.assertEqual(test["status"], model.FAILED)
        self.assertTrue(test["message"].startswith("panic: assignment to entry in nil map"))
        self.assertIn("panicpkg.TestPanic(", test["trace"])
        self.assertEqual((test["filePath"], test["line"]), ("panicpkg/p_test.go", 5))

    def test_build_failure_reports_the_compiler_error_once(self):
        build = self.index[("buildfail", "(build)")]
        self.assertEqual((build["status"], build["rawStatus"]), (model.FAILED, "build-failed"))
        self.assertEqual(build["message"].splitlines(), [
            'buildfail/b_test.go:6:14: cannot use "not an int" (untyped string constant) as int value in variable declaration'])
        self.assertEqual((build["filePath"], build["line"]), ("buildfail/b_test.go", 6))

    def test_package_failure_without_failing_test_is_reported(self):
        package = self.index[("mainpkg", "(package)")]
        self.assertEqual(package["status"], model.FAILED)
        self.assertEqual(package["message"], "setup check failed: database missing")
        self.assertEqual(self.index[("mainpkg", "TestInMain")]["status"], model.PASSED)

    def test_skip_reason_is_the_message(self):
        self.assertEqual(self.index[("skippkg", "TestParent/a")]["message"], "s_test.go:6: no a")

    def test_skip_reason_follows_earlier_logs_and_names_the_caller_of_a_skipping_helper(self):
        # TestQueryOne logs a line before its helper skips; t.Helper makes the skip report the caller's line.
        one = self.index[("skippkg", "TestQueryOne")]
        self.assertEqual(one["message"], "db_test.go:18: SAMPLE_DATABASE_URL is not set")
        self.assertEqual((one["filePath"], one["line"]), ("db_test.go", 18))
        self.assertEqual(self.index[("skippkg", "TestQueryTwo")]["message"],
                         "db_test.go:22: SAMPLE_DATABASE_URL is not set")


class EventEdgeCasesTest(unittest.TestCase):
    def test_package_only_events_are_not_tests(self):
        tests = parse_events([
            {"Action": "start", "Package": "p"},
            {"Action": "output", "Package": "p", "Output": "ok  \tp\t0.01s\n"},
            {"Action": "pass", "Package": "p", "Elapsed": 0.01},
        ])
        self.assertEqual(tests, [])

    def test_test_without_terminal_event_is_incomplete(self):
        tests = parse_events([
            {"Action": "run", "Package": "p", "Test": "TestCut"},
            {"Action": "output", "Package": "p", "Test": "TestCut", "Output": "=== RUN   TestCut\n"},
        ])
        self.assertEqual([(t["name"], t["status"], t["rawStatus"]) for t in tests],
                         [("TestCut", model.OTHER, "incomplete")])

    def test_no_test_name_keeps_first_goroutine(self):
        text = "panic: boom\n\ngoroutine 1 [running]:\nmain.f()\n\t/x.go:1\n\ngoroutine 2 [sleep]:\nmain.g()\n"
        trace = own_goroutines(text, None)
        self.assertIn("main.f()", trace)
        self.assertNotIn("main.g()", trace)


class DependencyBuildTest(unittest.TestCase):
    """Real `go test -json -p 1 ./...` over tests/samples/go-buildfail (Go 1.26.1, GOPROXY=off): `dep` does not
    compile, `user` imports it, `missing` imports a package of a module that cannot be fetched."""

    @classmethod
    def setUpClass(cls):
        tests, _, _ = GoAdapter().collect(FIXTURES / "dep-build-report", {}, {})
        cls.index = {(t["suite"][0].replace("example.com/bf/", ""), t["name"]): t for t in tests}

    def test_a_package_whose_dependency_fails_to_compile_shows_that_compiler_output(self):
        user = self.index[("user", "(build)")]
        self.assertEqual((user["status"], user["rawStatus"]), (model.FAILED, "build-failed"))
        self.assertEqual(user["message"].splitlines(), [
            'dep/dep.go:3:27: cannot use "not an int" (untyped string constant) as int value in return statement'])
        self.assertEqual((user["filePath"], user["line"]), ("dep/dep.go", 3))

    def test_a_module_that_cannot_be_fetched_shows_the_go_command_error(self):
        missing = self.index[("missing", "(build)")]
        self.assertEqual(missing["message"].splitlines(), [
            "missing/m_test.go:3:20: cannot find module providing package example.com/notthere/x: "
            "module lookup disabled by GOPROXY=off"])

    def test_long_compiler_output_is_bounded(self):
        events = [{"ImportPath": "m/dep", "Action": "build-output", "Output": "# m/dep\n"}]
        events += [{"ImportPath": "m/dep", "Action": "build-output", "Output": "dep/d.go:%d:1: error %d\n" % (i, i)}
                   for i in range(1, 61)]
        events += [{"ImportPath": "m/dep", "Action": "build-fail"},
                   {"Action": "fail", "Package": "m/user", "FailedBuild": "m/dep"}]
        build = parse_events(events)[0]
        lines = build["message"].splitlines()
        self.assertEqual(len(lines), 41)
        self.assertEqual((lines[0], lines[39], lines[40]),
                         ("dep/d.go:1:1: error 1", "dep/d.go:40:1: error 40", "... 20 more line(s) in go/test.jsonl"))


class NarrowingTest(unittest.TestCase):
    class Profile:
        selection = {"default": ["./..."], "allow": ["-run", "packages"]}

    def test_flags_and_packages(self):
        selection = GoAdapter().parse_narrowing(["-run", "TestA|TestB", "./internal/x/"], self.Profile())
        self.assertEqual(selection, {"flags": ["-run", "TestA|TestB"], "packages": ["./internal/x/"]})

    def test_default_packages(self):
        selection = GoAdapter().parse_narrowing(["-run=TestA"], self.Profile())
        self.assertEqual(selection, {"flags": ["-run", "TestA"], "packages": ["./..."]})

    def test_flag_not_allowed_by_profile(self):
        from progon.errors import UsageError
        with self.assertRaises(UsageError):
            GoAdapter().parse_narrowing(["-count", "3"], self.Profile())

    def test_package_outside_module_is_refused(self):
        from progon.errors import UsageError
        with self.assertRaises(UsageError):
            GoAdapter().parse_narrowing(["../other"], self.Profile())



class PlaceFromRootTest(unittest.TestCase):
    """A failure's place is a path from the repository root, whatever `go test` printed. Real output of
    tests/samples/go-work (a go.work over the modules svc, lib and `nested module`, with example.com/ext required at
    v1.2.3 and replaced by ./ext), with the listing the runner keeps (packages.tsv, workdir.txt): from the root
    (`./svc/... ./lib/...`, -fullpath), from lib (`./...`), with `-tags=integration`, with `-trimpath`, with
    `-trimpath` and only ./svc/handler selected (its helpers' packages are dependencies, not selected), through a
    wrapper that changes to lib, with `-fullpath=false` (an assertion at its file's name alone, as before Go 1.21),
    and in the directory `nested module`, whose path holds a space."""

    ROOT = {
        # handler_test.go: t.Errorf at 18, the subtest's t.Error at 24, t.Skip at 27; TestHelperFails: the helper's
        # t.Error, in lib/check/check.go at 7 (it does not call t.Helper); TestExtHelper: ext/ext.go at 8;
        # logged_test.go: t.Fatal at 7 after a t.Log at 6, a panic at 13 after a t.Log at 11; util_test.go: the nil
        # map write at 7; broken_test.go: the undefined call at 6; initpanic_test.go: init's panic at 6.
        "TestGreetFails": ("svc/handler/handler_test.go", 18),
        "TestTable/bad": ("svc/handler/handler_test.go", 24),
        "TestSkipped": ("svc/handler/handler_test.go", 27),
        "TestHelperFails": ("lib/check/check.go", 7),
        "TestExtHelper": ("ext/ext.go", 8),
        "TestLogThenFatal": ("lib/logged/logged_test.go", 7),
        "TestLogThenPanic": ("lib/logged/logged_test.go", 13),
        "TestPanics": ("lib/util/util_test.go", 7),
        "(build)": ("lib/broken/broken_test.go", 6),
        "(package)": ("lib/initpanic/initpanic_test.go", 6),
    }
    LIB = {name: place for name, place in ROOT.items() if place[0].startswith(("lib/util", "lib/broken", "lib/init",
                                                                                 "lib/logged"))}
    HANDLER = {name: place for name, place in ROOT.items()
               if name in ("TestGreetFails", "TestTable/bad", "TestSkipped", "TestHelperFails", "TestExtHelper")}

    def collect(self, report):
        tests, _, _ = GoAdapter().collect(FIXTURES / report, {}, {})
        return {t["name"]: t for t in tests if t["status"] != model.PASSED and t["name"] != "TestTable"}

    def places(self, report):
        return {name: (t.get("filePath"), t.get("line")) for name, t in self.collect(report).items()}

    def test_every_place_is_from_the_repository_root(self):
        self.assertEqual(self.places("work-report"), self.ROOT)

    def test_from_a_module_directory_too(self):
        self.assertEqual(self.places("work-sub-report"), self.LIB)

    def test_a_wrapper_that_changes_the_directory(self):
        self.assertEqual(self.places("work-wrapper-report"), self.LIB)

    def test_a_package_only_a_build_tag_selects(self):
        self.assertEqual(self.places("work-tags-report"), dict(self.ROOT, TestTagged=("lib/tagged/tagged_test.go", 8)))

    def test_trimmed_paths_are_read_by_the_listing(self):
        self.assertEqual(self.places("work-trimpath-report"), self.ROOT)

    def test_trimmed_paths_of_packages_the_selection_only_depends_on(self):
        # lib/check and the module example.com/ext@v1.2.3 are not selected: the listing of the tests' dependencies
        self.assertEqual(self.places("work-trimnarrow-report"), self.HANDLER)

    def test_a_directory_whose_path_holds_a_space(self):
        self.assertEqual(self.places("work-spaced-report"), {
            "TestNestedFails": ("nested module/pkg/pkg_test.go", 6),
            "TestNestedSkips": ("nested module/pkg/pkg_test.go", 8),
            "TestNestedPanics": ("nested module/pkg/pkg_test.go", 12),
            "(build)": ("nested module/broken/broken_test.go", 6),
        })

    def test_a_files_name_alone_goes_to_its_package_only_when_the_package_has_it(self):
        # the helpers' check.go and ext.go are not files of svc/handler: their names stay as printed
        self.assertEqual(self.places("work-names-report"),
                         dict(self.ROOT, TestHelperFails=("check.go", 7), TestExtHelper=("ext.go", 8)))

    def test_the_failure_not_a_log_before_it_is_the_message_and_the_place(self):
        tests = self.collect("work-report")
        self.assertTrue(tests["TestLogThenFatal"]["message"].splitlines()[0].endswith("fatal after the note"))
        self.assertIn("a note first", tests["TestLogThenFatal"]["message"])
        self.assertTrue(tests["TestLogThenPanic"]["message"].startswith("panic: assignment to entry in nil map"))

    def test_a_long_failure_split_into_fragments_keeps_its_place(self):
        # test2json splits a line longer than its buffer: `error`, then `error-continue` fragments; the second line
        # of the message looks like a place and is not one
        tests = self.collect("work-long-report")
        self.assertEqual((tests["TestLongFatal"].get("filePath"), tests["TestLongFatal"].get("line")),
                         ("long/pkg/long_test.go", 12))
        lines = tests["TestLongFatal"]["message"].splitlines()
        self.assertTrue(lines[0].endswith("x" * 100), lines[0][:120])
        self.assertIn("other.go:3: not a place of its own", lines[1])

    def untyped(self, report):
        """The same run as an older go test reports it (before Go 1.27 its events carry no OutputType)."""
        import shutil, tempfile
        target = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, target)
        for name in ("stderr.txt", "packages.tsv", "workdir.txt"):
            shutil.copy(FIXTURES / report / name, target / name)
        events = [json.loads(line) for line in (FIXTURES / report / "test.jsonl").read_text().splitlines()]
        (target / "test.jsonl").write_text("".join(json.dumps({k: v for k, v in e.items() if k != "OutputType"}) + "\n"
                                                   for e in events))
        tests, _, _ = GoAdapter().collect(target, {}, {})
        return {t["name"]: t for t in tests}

    def test_without_output_types_a_panic_takes_its_frame_over_a_log_before_it(self):
        for report in ("work-report", "work-trimpath-report"):  # an absolute frame, and one the listing resolves
            with self.subTest(report=report):
                tests = self.untyped(report)
                self.assertEqual((tests["TestLogThenPanic"]["filePath"], tests["TestLogThenPanic"]["line"]),
                                 ("lib/logged/logged_test.go", 13))

    def test_a_build_failure_names_the_package_whose_build_failed(self):
        build = self.collect("work-report")["(build)"]
        self.assertEqual((build["extra"]["build"], build["filePath"]), ("example.com/lib/broken", "lib/broken/broken_test.go"))

    def test_an_import_path_in_two_directories_does_not_fall_back_to_its_module(self):
        import tempfile
        from progon.adapters.go import Listing, place_from_root
        path = Path(tempfile.mkdtemp()) / "packages.tsv"
        self.addCleanup(__import__("shutil").rmtree, path.parent)
        path.write_text("example.com/a\t/work/repo/a\ta.go,,,\texample.com\t\t/work/repo\n"
                        "example.com/a\t/work/repo/vendor/a\ta.go,,,\texample.com\t\t/work/repo\n")
        test = model.new_test("TestX", model.FAILED, ["example.com/b"], filePath="example.com/a/a.go", line=3,
                              extra={"package": "example.com/b"})
        place_from_root([test], Listing.read(path), "")
        self.assertEqual(test["filePath"], "example.com/a/a.go")

    def test_a_compiler_error_is_placed_in_the_package_whose_build_failed_or_left_as_printed(self):
        from progon.adapters.go import Listing, place_from_root
        listing = Listing({"example.com/inner/dep": ("inner/dep", {"broken.go"}), "example.com/dep": ("dep", {"broken.go"})})

        def place(build, path, workdir="", wrapped=False):
            test = model.new_test("(build)", model.FAILED, ["example.com/inner/dep"], filePath=path, line=3,
                                  rawStatus="build-failed", extra={"package": "example.com/inner/dep", "build": build})
            place_from_root([test], listing, workdir, wrapped)
            return test["filePath"]
        self.assertEqual(place("example.com/dep", "dep/broken.go"), "dep/broken.go")
        self.assertEqual(place("example.com/inner/dep", "inner/dep/broken.go"), "inner/dep/broken.go")
        # a wrapper changed the directory and the path is not of the failed package: as the compiler printed it
        self.assertEqual(place("example.com/other", "../dep/broken.go", wrapped=True), "../dep/broken.go")

    def test_a_vendored_module_named_as_trimpath_names_it(self):
        import tempfile
        from progon.adapters.go import Listing, place_from_root
        path = Path(tempfile.mkdtemp()) / "packages.tsv"
        self.addCleanup(__import__("shutil").rmtree, path.parent)
        path.write_text("example.com/lib/check\t/work/repo/vendor/example.com/lib/check\tcheck.go,,,\t"
                        "example.com/lib\tv1.2.3\t\n")
        test = model.new_test("TestX", model.FAILED, ["example.com/svc"], filePath="example.com/lib@v1.2.3/check/check.go",
                              line=7, extra={"package": "example.com/svc"})
        place_from_root([test], Listing.read(path), "")
        self.assertEqual(test["filePath"], "vendor/example.com/lib/check/check.go")

    def test_a_name_outside_the_snapshot_counts_and_an_external_test_package_counts_once(self):
        import tempfile
        from progon.adapters.go import Listing
        path = Path(tempfile.mkdtemp()) / "packages.tsv"
        self.addCleanup(__import__("shutil").rmtree, path.parent)
        path.write_text("example.com/a\t/work/repo/a\ta.go,,,a_x_test.go\t\n"
                        "example.com/a_test\t/work/repo/a\ta_x_test.go,,,\t\n"
                        "example.com/helper\t/root/go/pkg/mod/example.com/helper@v1.0.0\ta.go,,,\t\n")
        listing = Listing.read(path)
        self.assertEqual((listing.names["a_x_test.go"], listing.names["a.go"]), (1, 2))

    def test_a_name_two_listed_packages_have_is_not_put_in_either(self):
        from progon.adapters.go import Listing, place_from_root
        listing = Listing({"example.com/a": ("a", {"check.go", "a_test.go"}), "example.com/b": ("b", {"check.go"})})
        tests = [model.new_test("TestX", model.FAILED, ["example.com/a"], filePath="check.go", line=7,
                                extra={"package": "example.com/a"}),
                 model.new_test("TestY", model.FAILED, ["example.com/a"], filePath="a_test.go", line=3,
                                extra={"package": "example.com/a"})]
        place_from_root(tests, listing, "")
        self.assertEqual([t["filePath"] for t in tests], ["check.go", "a/a_test.go"])

    def test_an_import_path_listed_in_two_directories_is_not_told(self):
        import tempfile
        from progon.adapters.go import Listing
        path = Path(tempfile.mkdtemp()) / "packages.tsv"
        self.addCleanup(__import__("shutil").rmtree, path.parent)
        path.write_text("example.com/a\t/work/repo/a\ta.go,,,\t\nexample.com/a\t/work/repo/vendor/a\ta.go,,,\t\n"
                        "example.com/b\t/work/repo/b\tb.go,,,\t\n")
        self.assertEqual(sorted(Listing.read(path).packages), ["example.com/b"])


class FragmentTest(unittest.TestCase):
    """The runner's Go fragment, run by sh with a stand-in `go` that records where and how it is called, and a
    profile wrapper that counts its calls and changes the directory before it execs its command."""

    GO = """#!/bin/sh
printf '%s|%s\\n' "$(pwd)" "$*" >> "$PROGON_GO_LOG"
case "$1 $2" in
  "env GOVERSION") echo "$PROGON_GO_VERSION";;
  "test -json") echo '{"Action":"start","Package":"example.com/m/a"}';;
  "list -e") echo "example.com/m/a	$(pwd)/a	a.go,,a_test.go,	";;
esac
"""
    WRAPPER = """#!/bin/sh
printf '%s|%s\\n' "$(pwd)" "$*" >> "$PROGON_WRAP_LOG"
cd sub && exec "$@"
"""

    def run_fragment(self, options, selection, version="go1.27.4", wrapper=False):
        import os, subprocess, tempfile
        work = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, work)
        (work / "bin").mkdir()
        (work / "sub").mkdir()
        for name, text in (("go", self.GO), ("wrap.sh", self.WRAPPER)):
            (work / "bin" / name).write_text(text)
            (work / "bin" / name).chmod(0o755)
        if wrapper:
            options = dict(options, wrapper=[str(work / "bin" / "wrap.sh")])
        adapter = GoAdapter()
        checked = adapter.validate_options(options, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": checked, "test_timeout_seconds": 60})()
        ctx = type("C", (), {"report_dir": str(work / "r"), "exit_file": str(work / "exit")})()
        script = "progon_progress() { cat; }\n" + adapter.test_fragment(profile, selection, ctx)
        env = dict(os.environ, PATH="%s:%s" % (work / "bin", os.environ["PATH"]), PROGON_GO_LOG=str(work / "go.log"),
                   PROGON_WRAP_LOG=str(work / "wrap.log"), PROGON_GO_VERSION=version)
        subprocess.run(["sh", "-c", script], cwd=str(work), env=env, check=True)
        calls = {}
        for line in (work / "go.log").read_text().splitlines():
            cwd, args = line.split("|", 1)
            calls.setdefault(args.split(" ", 1)[0], (cwd, args))
        wrapped = (work / "wrap.log").read_text().splitlines() if (work / "wrap.log").exists() else []
        return work, calls, wrapped

    def test_the_wrapper_runs_once_and_only_go_test(self):
        work, calls, wrapped = self.run_fragment({"flags": ["-mod=vendor", "-modfile=alt.mod", "-race", "-count=1"]},
                                                 {"flags": ["-run", "TestX", "-tags", "integration"],
                                                  "packages": ["./a"]}, wrapper=True)
        self.assertEqual(wrapped, ["%s|go test -json -fullpath -timeout 60s -mod=vendor -modfile=alt.mod -race "
                                   "-count=1 -run TestX -tags integration ./a" % work])
        self.assertEqual(calls["test"][0], str(work / "sub"))  # where the wrapper took it
        # the metadata from the runner's own go, in the runner's directory, with the flags that load the packages
        self.assertEqual(calls["list"][0], str(work))
        self.assertTrue(calls["list"][1].startswith("list -e -deps -test -f "), calls["list"][1])
        self.assertTrue(calls["list"][1].endswith(" -mod=vendor -modfile=alt.mod -tags=integration -race=true example.com/m/a"),
                        calls["list"][1])
        self.assertEqual((work / "r" / "workdir.txt").read_text().strip(), str(work))
        self.assertTrue((work / "r" / "packages.tsv").read_text().startswith("example.com/m/a\t"))

    def test_a_switch_goes_to_the_listing_with_the_value_it_ends_with(self):
        from progon.adapters.go import load_flags
        self.assertEqual(load_flags(["-race", "-race=false", "-asan"]), ["-race=false", "-asan=true"])
        self.assertEqual(load_flags(["-tags", "x", "-race"]), ["-tags=x", "-race=true"])
        self.assertEqual(load_flags(["-overlay=o.json"]), ["-overlay=o.json"])

    def test_fullpath_by_the_version_of_go(self):
        for version, flag in (("go1.27.4", True), ("go1.21.0", True), ("go1.20.14", False), ("", False)):
            with self.subTest(version=version):
                work, calls, _ = self.run_fragment({}, {"flags": [], "packages": ["./..."]}, version=version)
                self.assertEqual(calls["test"], (str(work), "test -json%s -timeout 60s ./..."
                                                 % (" -fullpath" if flag else "")))


if __name__ == "__main__":
    unittest.main()
