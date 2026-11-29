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


if __name__ == "__main__":
    unittest.main()


class PlaceFromRootTest(unittest.TestCase):
    """A failure's place is a path from the repository root, whatever `go test` printed: an assertion at its file
    name in the package directory, a compiler error relative to the directory go test ran in, a panic's frame
    absolute. Real output of tests/samples/go-work (a go.work over the modules svc and lib), run from the root
    (`./svc/... ./lib/...`) and from lib (`./...`), with the listing the runner keeps (packages.tsv, workdir.txt)."""

    def places(self, report):
        tests, _, _ = GoAdapter().collect(FIXTURES / report, {}, {})
        return {t["name"]: (t.get("filePath"), t.get("line")) for t in tests if t["status"] != model.PASSED
                and model.is_counted(t)}

    def test_every_place_is_from_the_repository_root(self):
        # handler_test.go: t.Errorf at line 13, the subtest's t.Error at 19, t.Skip at 22; util_test.go: the nil map
        # write at 7; broken_test.go: the undefined call at 6.
        self.assertEqual(self.places("work-report"), {
            "TestGreetFails": ("svc/handler/handler_test.go", 13),
            "TestTable/bad": ("svc/handler/handler_test.go", 19),
            "TestSkipped": ("svc/handler/handler_test.go", 22),
            "TestPanics": ("lib/util/util_test.go", 7),
            "(build)": ("lib/broken/broken_test.go", 6),
        })

    def test_from_a_module_directory_too(self):
        self.assertEqual(self.places("work-sub-report"), {
            "TestPanics": ("lib/util/util_test.go", 7),
            "(build)": ("lib/broken/broken_test.go", 6),
        })
