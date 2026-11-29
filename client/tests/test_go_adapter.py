"""Go adapter: parsing real `go test -json` output of tests/samples/go-edge.

The fixture tests/fixtures/go/edge.jsonl is the unmodified stream of
`go test -json -timeout 20s -p 2 ./...` over tests/samples/go-edge (Go 1.27).
Expected outcomes come from what each sample package is written to do.
"""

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
    tests/samples/go-work (a go.work over the modules svc and lib), with the listing the runner keeps (packages.tsv,
    workdir.txt): from the root (`./svc/... ./lib/...`, -fullpath), from lib (`./...`), with `-tags=integration`,
    with `-trimpath`, through a wrapper that changes to lib, and with `-fullpath=false` (an assertion at its file's
    name alone, as before Go 1.21)."""

    ROOT = {
        # handler_test.go: t.Errorf at 17, the subtest's t.Error at 23, t.Skip at 26; TestHelperFails: the helper's
        # t.Error, in lib/check/check.go at 7 (it does not call t.Helper); util_test.go: the nil map write at 7;
        # broken_test.go: the undefined call at 6; initpanic_test.go: init's panic at 6.
        "TestGreetFails": ("svc/handler/handler_test.go", 17),
        "TestTable/bad": ("svc/handler/handler_test.go", 23),
        "TestSkipped": ("svc/handler/handler_test.go", 26),
        "TestHelperFails": ("lib/check/check.go", 7),
        "TestPanics": ("lib/util/util_test.go", 7),
        "(build)": ("lib/broken/broken_test.go", 6),
        "(package)": ("lib/initpanic/initpanic_test.go", 6),
    }
    LIB = {name: place for name, place in ROOT.items() if place[0].startswith(("lib/util", "lib/broken", "lib/init"))}

    def places(self, report):
        tests, _, _ = GoAdapter().collect(FIXTURES / report, {}, {})
        return {t["name"]: (t.get("filePath"), t.get("line")) for t in tests
                if t["status"] != model.PASSED and t["name"] != "TestTable"}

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

    def test_a_files_name_alone_goes_to_its_package_only_when_the_package_has_it(self):
        # the helper's check.go is not a file of svc/handler: its name stays as printed, not svc/handler/check.go
        self.assertEqual(self.places("work-names-report"), dict(self.ROOT, TestHelperFails=("check.go", 7)))


class FragmentTest(unittest.TestCase):
    """The runner's Go fragment, run by sh with a stand-in `go` that records where and how it is called."""

    GO = """#!/bin/sh
printf '%s|%s\\n' "$(pwd)" "$*" >> "$PROGON_GO_LOG"
case "$1 $2" in
  "help testflag") [ -n "$PROGON_GO_OLD" ] || echo '  -fullpath';;
  "list -e") echo "example.com/m/a	$(pwd)/a	a.go,,a_test.go,";;
esac
"""

    def run_fragment(self, options, selection, old=False):
        import os, subprocess, tempfile
        work = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, work)
        (work / "bin").mkdir()
        (work / "sub").mkdir()
        go = work / "bin" / "go"
        go.write_text(self.GO)
        go.chmod(0o755)
        adapter = GoAdapter()
        checked = adapter.validate_options(options, lambda key, msg: self.fail(msg))
        profile = type("P", (), {"options": checked, "test_timeout_seconds": 60})()
        ctx = type("C", (), {"report_dir": str(work / "r"), "exit_file": str(work / "exit")})()
        script = "progon_progress() { cat; }\n" + adapter.test_fragment(profile, selection, ctx)
        env = dict(os.environ, PATH="%s:%s" % (work / "bin", os.environ["PATH"]), PROGON_GO_LOG=str(work / "go.log"))
        if old:
            env["PROGON_GO_OLD"] = "1"
        subprocess.run(["sh", "-c", script], cwd=str(work), env=env, check=True)
        calls = [line.split("|", 1) for line in (work / "go.log").read_text().splitlines()]
        return work, {args.split(" ", 1)[0]: (cwd, args) for cwd, args in calls if not args.startswith("help")}

    def test_go_list_and_pwd_see_what_go_test_sees(self):
        # the profile's flags in one token each, the narrowing's as parse_narrowing gives them
        work, calls = self.run_fragment({"flags": ["-mod=vendor", "-count=1"],
                                         "wrapper": ["sh", "-c", 'cd sub && exec "$@"', "wrap"]},
                                        {"flags": ["-tags", "integration"], "packages": ["./..."]})
        self.assertEqual(calls["test"], (str(work / "sub"), "test -json -fullpath -timeout 60s -mod=vendor -count=1 "
                                                                "-tags integration ./..."))
        self.assertEqual(calls["list"][0], str(work / "sub"))  # through the wrapper
        self.assertTrue(calls["list"][1].endswith(" -mod=vendor -tags=integration ./..."), calls["list"][1])
        self.assertEqual((work / "r" / "workdir.txt").read_text().strip(), str(work / "sub"))
        self.assertTrue((work / "r" / "packages.tsv").read_text().startswith("example.com/m/a\t"))

    def test_an_older_go_test_runs_without_fullpath(self):
        work, calls = self.run_fragment({}, {"flags": [], "packages": ["./..."]}, old=True)
        self.assertEqual(calls["test"], (str(work), "test -json -timeout 60s ./..."))
        self.assertEqual((work / "r" / "workdir.txt").read_text().strip(), str(work))


if __name__ == "__main__":
    unittest.main()
