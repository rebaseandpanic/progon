"""Targets of a mutation run are checked against the snapshot before any VM is asked."""

import shutil
import tempfile
import subprocess
import unittest
from pathlib import Path

from progon import targets
from progon.adapters.gomutants import GomutantsAdapter
from progon.adapters.mutmut import MutmutAdapter
from progon.adapters.stryker_js import StrykerJsAdapter
from progon.adapters.stryker_net import StrykerNetAdapter
from progon.errors import NothingToMutate, UsageError


class Profile:
    def __init__(self, workdir=".", since_paths=()):
        self.workdir = workdir
        self.options = {"since_paths": list(since_paths)}
        self.selection = {"default": ["./..."]}


def tree(*names):
    return {name: "/local/" + name for name in names}


NET = tree("src/App/Auth/X.cs", "src/App/Auth/Y.cs", "src/App/Util/Z.cs", "src/App/App.csproj", "src/App/obj/Q.cs",
           "tests/AuthTests.cs", "README.md")


def net(targets_, workdir="src/App", hidden=()):
    selection = {"targets": targets_, "since": None}
    result, notes = StrykerNetAdapter().check_targets(selection, Profile(workdir), NET, set(hidden))
    return result["targets"], notes


class GlobTest(unittest.TestCase):
    def test_double_star_crosses_directories_and_star_does_not(self):
        self.assertTrue(targets.glob_match("**/Auth/*.cs", "src/App/Auth/X.cs"))
        self.assertTrue(targets.glob_match("**/*.cs", "X.cs"))
        self.assertTrue(targets.glob_match("Auth/**", "Auth/a/b.cs"))
        self.assertFalse(targets.glob_match("Auth/*.cs", "Auth/a/b.cs"))
        self.assertTrue(targets.glob_match("Auth/{X,Y}.cs", "Auth/Y.cs"))
        self.assertFalse(targets.glob_match("Auth/{X,Y}.cs", "Auth/Z.cs"))

    def test_a_bracket_expression_no_regular_expression_takes_is_a_usage_error(self):
        with self.assertRaises(UsageError) as caught:
            targets.glob_match("src/x[z-a].cs", "src/xb.cs")
        self.assertIn("src/x[z-a].cs", str(caught.exception))


SPLIT = tree("src/Auth/SessionWindow.cs", "src/Auth/Other.cs", "src/Tests/AuthTests.cs", "src/Tests/Tests.csproj",
             "src/Web.csproj", "docs/readme.md")


def split(targets_):
    result, notes = StrykerNetAdapter().check_targets({"targets": targets_, "since": None}, Profile("src/Tests"),
                                                      SPLIT, set())
    return result["targets"], notes


class ProductNextToTheTestsTest(unittest.TestCase):
    """workdir is the test project; the files Stryker mutates are in the project under test next to it."""

    def test_every_form_of_a_product_file_reaches_the_tool_relative_to_the_repository(self):
        for target in ("Auth/SessionWindow.cs", "src/Auth/SessionWindow.cs", "../Auth/SessionWindow.cs"):
            with self.subTest(target=target):
                self.assertEqual(split([target])[0], ["src/Auth/SessionWindow.cs"])
        self.assertEqual(split(["**/SessionWindow.cs"])[0], ["src/**/SessionWindow.cs"])

    def test_files_of_the_workdir_are_still_read_relative_to_it(self):
        self.assertEqual(split(["AuthTests.cs"])[0], ["src/Tests/AuthTests.cs"])

    def test_an_exclusion_of_product_files_is_anchored_where_it_matches(self):
        self.assertEqual(split(["Auth/**", "!Auth/Other.cs"])[0], ["src/Auth/**", "!src/Auth/Other.cs"])

    def test_a_target_that_exists_nowhere_still_fails(self):
        with self.assertRaises(UsageError):
            split(["Auth/Missing.cs"])


class FileGlobTargetsTest(unittest.TestCase):
    def test_both_forms_of_a_path_reach_the_tool_relative_to_the_repository(self):
        self.assertEqual(net(["Auth/X.cs"])[0], ["src/App/Auth/X.cs"])
        result, notes = net(["src/App/Auth/X.cs"])
        self.assertEqual(result, ["src/App/Auth/X.cs"])
        self.assertIn("read as Auth/X.cs", notes[0])
        self.assertEqual(net(["./Auth/X.cs"])[0], ["src/App/Auth/X.cs"])

    def test_globs_spans_and_exclusions_are_kept_under_the_workdir(self):
        self.assertEqual(net(["**/Auth/*.cs", "!**/Y.cs", "Util/Z.cs{3..9}"])[0],
                         ["src/App/**/Auth/*.cs", "!src/App/**/Y.cs", "src/App/Util/Z.cs{3..9}"])

    def test_a_target_that_matches_no_file_fails_and_names_what_it_looks_like(self):
        with self.assertRaises(UsageError) as caught:
            net(["Auth/Missing.cs", "Auth/Xx.cs", "Util/Z.cs"])
        text = str(caught.exception)
        self.assertIn("2 target(s) match nothing", text)
        self.assertIn("Auth/Missing.cs: no file of the snapshot matches", text)
        self.assertNotIn("Util/Z.cs:", text)

    def test_a_wrong_directory_suggests_the_file_with_that_name(self):
        with self.assertRaises(UsageError) as caught:
            net(["Authentication/X.cs"])
        self.assertIn("did you mean: Auth/X.cs", str(caught.exception))

    def test_all_matches_excluded_by_the_targets_own_exclusions_fails(self):
        with self.assertRaises(UsageError) as caught:
            net(["Auth/X.cs", "!Auth/*.cs"])
        self.assertIn("all excluded", str(caught.exception))

    def test_only_files_the_tool_does_not_mutate_fail(self):
        with self.assertRaises(UsageError) as caught:
            net(["App.csproj"])
        self.assertIn("does not mutate", str(caught.exception))

    def test_a_file_the_profile_keeps_out_of_the_snapshot_says_so(self):
        with self.assertRaises(UsageError) as caught:
            net(["Gen/G.cs"], hidden=["src/App/Gen/G.cs"])
        self.assertIn("exclude keeps it out of the snapshot", str(caught.exception))

    def test_stryker_js_checks_patterns_and_ranges_the_same_way(self):
        files = tree("src/a.ts", "src/b.test.ts", "docs/x.md")
        adapter = StrykerJsAdapter()
        result, _ = adapter.check_targets({"targets": ["src/a.ts:3-9", "src/*.ts"]}, Profile(), files, set())
        self.assertEqual(result["targets"], ["src/a.ts:3-9", "src/*.ts"])
        with self.assertRaises(UsageError):
            adapter.check_targets({"targets": ["lib/a.ts"]}, Profile(), files, set())

    def test_stryker_js_takes_html_with_inline_script_as_a_target(self):
        files = tree("page/index.html", "page/entry.mjs", "docs/x.md")
        result, _ = StrykerJsAdapter().check_targets({"targets": ["page/index.html"]}, Profile(), files, set())
        self.assertEqual(result["targets"], ["page/index.html"])
        with self.assertRaises(UsageError) as caught:
            StrykerJsAdapter().check_targets({"targets": ["docs/x.md"]}, Profile(), files, set())
        self.assertIn("does not mutate", str(caught.exception))


GO = tree("go.mod", "calc/calc.go", "calc/calc_test.go", "calc/deep/d.go", "svc/api/a.go", "svc/api/a_test.go")


def go(targets_, workdir="."):
    result, notes = GomutantsAdapter().check_targets({"targets": targets_}, Profile(workdir), GO, set())
    return result["targets"], notes


class GoTargetsTest(unittest.TestCase):
    def test_patterns_with_and_without_the_leading_dot_slash(self):
        self.assertEqual(go(["./calc", "calc/...", "./..."])[0], ["./calc", "./calc/...", "./..."])

    def test_a_file_stands_for_its_package_and_says_so(self):
        result, notes = go(["calc/calc.go"])
        self.assertEqual(result, ["./calc"])
        self.assertIn("whole package", notes[0])

    def test_the_workdir_may_be_part_of_the_path(self):
        files = tree("svc/go.mod", "svc/api/a.go")
        result, _ = GomutantsAdapter().check_targets({"targets": ["svc/api", "./api"]}, Profile("svc"), files, set())
        self.assertEqual(result["targets"], ["./api", "./api"])

    def test_a_package_that_does_not_exist_or_has_only_tests_fails(self):
        with self.assertRaises(UsageError) as caught:
            go(["./nope", "./calc/missing.go", "./svc"])
        text = str(caught.exception)
        self.assertIn("./nope: no Go package matches", text)
        self.assertIn("./calc/missing.go: no such file", text)
        self.assertIn("./svc: no Go package matches", text)  # svc itself holds no .go file

    def test_an_import_path_cannot_be_checked_and_goes_through(self):
        self.assertEqual(go(["example.com/m/calc"])[0], ["example.com/m/calc"])


PY = tree("src/pkg/__init__.py", "src/pkg/mod.py", "src/pkg/sub/inner.py", "README.md")


def mutmut(targets_):
    return MutmutAdapter().check_targets({"targets": targets_}, Profile(), PY, set())[0]["targets"]


class MutantNameTargetsTest(unittest.TestCase):
    def test_names_of_existing_modules_pass(self):
        self.assertEqual(mutmut(["pkg.mod.x_func*", "pkg.mod.*", "pkg.sub.inner.x_f__mutmut_1", "src.pkg.mod.*", "*"]),
                         ["pkg.mod.x_func*", "pkg.mod.*", "pkg.sub.inner.x_f__mutmut_1", "src.pkg.mod.*", "*"])

    def test_a_module_that_does_not_exist_fails_with_a_suggestion(self):
        with self.assertRaises(UsageError) as caught:
            mutmut(["pkg.other.x_func*", "pkg.mod.x_a*"])
        text = str(caught.exception)
        self.assertIn("1 target(s) match no module", text)
        self.assertIn("no Python module pkg.other", text)

    def test_a_path_is_refused_with_the_module_name_it_stands_for(self):
        with self.assertRaises(UsageError) as caught:
            mutmut(["src/pkg/mod.py"])
        self.assertIn("mutmut takes mutant names, not paths", str(caught.exception))
        self.assertIn("pkg.mod.*", str(caught.exception))


class SinceWithoutSourcesTest(unittest.TestCase):
    CHANGES = {"changes": {"src/App/Auth/X.cs": [[3, 9]], "src/App/obj/Q.cs": [[1, 1]], "README.md": [[1, 2]]},
               "ref": "main", "base": "abc"}

    def test_stryker_net_units_are_the_changed_source_files_with_their_lines(self):
        adapter = StrykerNetAdapter()
        self.assertEqual(adapter.split_units({"targets": []}, Profile("src/App"), False, self.CHANGES, {}),
                         [("src/App/Auth/X.cs", 7)])

    def test_since_with_no_source_change_is_refused(self):
        with self.assertRaises(NothingToMutate):
            StrykerNetAdapter().apply_since({"targets": []}, dict(self.CHANGES, changes={"README.md": [[1, 1]]}),
                                            Profile("src/App"))
        with self.assertRaises(NothingToMutate):
            GomutantsAdapter().apply_since({"targets": ["./..."]}, dict(self.CHANGES, changes={"a_test.go": [[1, 1]]}),
                                           Profile())


class SincePathsTest(unittest.TestCase):
    CHANGES = {"packages/a/src/x.ts": [[1, 4]], "packages/a/test/x.test.ts": [[1, 2]], "docs/g.md": [[1, 1]],
               "scripts/tool.mjs": [[1, 9]], "src/app.ts": [[2, 3]]}

    def kept(self, patterns, workdir="."):
        return sorted(targets.filter_changes(self.CHANGES, Profile(workdir), patterns))

    def test_directories_and_globs_select_the_products_own_files(self):
        self.assertEqual(self.kept(["src/"]), ["src/app.ts"])
        self.assertEqual(self.kept(["packages", "src"]), ["packages/a/src/x.ts", "packages/a/test/x.test.ts", "src/app.ts"])
        self.assertEqual(self.kept(["packages/*/src/**"]), ["packages/a/src/x.ts"])
        self.assertEqual(self.kept(["src/app.ts"]), ["src/app.ts"])

    def test_patterns_are_read_relative_to_the_workdir_too(self):
        self.assertEqual(self.kept(["a/src/"], workdir="packages"), ["packages/a/src/x.ts"])
        self.assertEqual(self.kept(["packages/a/src/"], workdir="packages"), ["packages/a/src/x.ts"])

    def test_the_filtered_change_set_drives_gomutants_and_stryker_net_targets(self):
        since = {"ref": "main", "base": "abc", "changes": {"svc/a/a.go": [[1, 2]], "tools/t.go": [[1, 1]]}}
        selection = GomutantsAdapter().apply_since({"targets": ["./..."]}, dict(since, changes=targets.filter_changes(
            since["changes"], Profile(), ["svc/"])), Profile(since_paths=["svc/"]))
        self.assertEqual(selection["targets"], ["./svc/a"])
        net_since = {"ref": "main", "base": "abc", "changes": {"src/App/A.cs": [[1, 3]]}}
        repo = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo)
        (repo / "src" / "App").mkdir(parents=True)
        (repo / "src" / "App" / "A.cs").write_text("x;\n" * 5)
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        profile = Profile("src/App", ["src/"])
        profile.sources = [{"repo": repo, "dest": ".", "exclude": []}]
        selection = StrykerNetAdapter().apply_since({"targets": []}, net_since, profile)
        self.assertEqual(selection["targets"], ["src/App/A.cs{0..9}"])  # lines 1-3 of 3-character lines


class StrykerNetLineRangeTest(unittest.TestCase):
    """`file.cs:first-last` names lines; Stryker.NET takes `{start..end}` character offsets (UTF-16, as Roslyn reads
    the file), with the end after the last line's line break."""

    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        contents = {
            "src/App/Auth/X.cs": b"ab\ncd\nef\n",
            # BOM; CRLF counts 2; Cyrillic is one UTF-16 unit, an emoji two; the last line has no line break.
            "src/App/Auth/Y.cs": b"\xef\xbb\xbf" + "x\r\n\u044f\U0001F600\r\nz".encode("utf-8"),
            "src/App/Auth/Wide.cs": b"\xff\xfe" + "x\r\n\u044f\U0001F600\r\nz".encode("utf-16-le"),
            "src/App/Auth/Bad.cs": b"ok\n\xff\xfe\xfd broken\n",
            "src/App/App.csproj": b"<Project/>\n",
        }
        self.files = {}
        for name, data in contents.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(data)
            self.files[name] = root / name

    def check(self, targets_):
        result, notes = StrykerNetAdapter().check_targets({"targets": targets_, "since": None}, Profile("src/App"),
                                                          self.files, set())
        return result, notes

    def refused(self, targets_):
        with self.assertRaises(UsageError) as caught:
            self.check(targets_)
        return str(caught.exception)

    def test_lines_become_the_character_span_of_those_lines(self):
        cases = [("Auth/X.cs:2-3", "src/App/Auth/X.cs{3..9}"),
                 ("Auth/X.cs:1-1", "src/App/Auth/X.cs{0..3}"),
                 ("src/App/Auth/X.cs:3-3", "src/App/Auth/X.cs{6..9}"),
                 ("Auth/Y.cs:1-1", "src/App/Auth/Y.cs{0..3}"),
                 ("Auth/Y.cs:2-2", "src/App/Auth/Y.cs{3..8}"),
                 ("Auth/Y.cs:2-3", "src/App/Auth/Y.cs{3..9}"),
                 ("Auth/Wide.cs:2-3", "src/App/Auth/Wide.cs{3..9}")]
        for target, expected in cases:
            with self.subTest(target=target):
                result, notes = self.check([target])
                self.assertEqual(result["targets"], [expected])
                self.assertNotIn("character_spans", result)
                span = expected[expected.index("{"):]
                self.assertTrue(any("lines" in n and span in n for n in notes), notes)

    def test_an_exclusion_with_lines_is_converted_the_same_way(self):
        result, _ = self.check(["Auth/*.cs", "!Auth/X.cs:2-2"])
        self.assertEqual(result["targets"], ["src/App/Auth/*.cs", "!src/App/Auth/X.cs{3..6}"])

    def test_an_exclusion_of_part_of_the_file_leaves_the_rest_of_it_a_target(self):
        for exclusion in ("!Auth/X.cs:2-2", "!Auth/X.cs{3..6}"):
            with self.subTest(exclusion=exclusion):
                result, _ = self.check(["Auth/X.cs:1-3", exclusion])
                self.assertEqual(result["targets"], ["src/App/Auth/X.cs{0..9}", "!src/App/Auth/X.cs{3..6}"])

    def test_character_spans_pass_unchanged_and_are_remembered(self):
        result, _ = self.check(["Auth/X.cs{1..5}", "Auth/Y.cs{0..2}{4..6}", "Auth/X.cs:2-2"])
        self.assertEqual(result["targets"], ["src/App/Auth/X.cs{1..5}", "src/App/Auth/Y.cs{0..2}{4..6}",
                                             "src/App/Auth/X.cs{3..6}"])
        self.assertEqual(result["character_spans"], ["src/App/Auth/X.cs{1..5}", "src/App/Auth/Y.cs{0..2}{4..6}"])

    def test_ranges_that_are_no_lines_of_the_file_are_refused(self):
        for target, reason in [("Auth/X.cs:0-2", "no range"), ("Auth/X.cs:3-2", "no range"),
                               ("Auth/X.cs:3-4", "has 3 line(s), line 4 is past its end"),
                               ("Auth/Y.cs:1-4", "has 3 line(s)"),
                               ("Auth/Bad.cs:1-1", "not valid UTF-8")]:
            with self.subTest(target=target):
                text = self.refused([target])
                self.assertIn("%s: " % target, text)
                self.assertIn(reason, text)

    def test_a_range_needs_one_named_file(self):
        for target in ("Auth/*.cs:1-2", "**/X.cs:1-2", "Auth/{X,Y}.cs:1-1", "!Auth/*.cs:1-1"):
            with self.subTest(target=target):
                self.assertIn("needs one file, not a glob", self.refused(["Auth/X.cs", target]))
        self.assertIn("lines cannot be counted", self.refused(["Auth/X.cs", "!Auth/Missing.cs:1-1"]))
        self.assertIn("no file of the snapshot matches", self.refused(["Auth/Missing.cs:1-1"]))

    def test_a_ranged_target_is_one_unit_of_a_split_and_with_since_cuts_the_changed_lines(self):
        from unittest import mock
        adapter = StrykerNetAdapter()
        selection, _ = self.check(["Auth/X.cs:1-1", "Auth/X.cs:3-3", "!Auth/Y.cs:2-2"])
        units = adapter.split_units(selection, Profile("src/App"), True, None, self.files)
        self.assertEqual([t for t, _ in units], ["src/App/Auth/X.cs{0..3}", "src/App/Auth/X.cs{6..9}"])
        # lines 1-3 changed: the targets' lines 1 and 3 of them, as character spans of the changed file
        since = {"ref": "main", "base": "abc", "changes": {"src/App/Auth/X.cs": [[1, 3]]}}
        profile = Profile(".")  # Stryker.NET runs in a test project; src/App is the product
        profile.options["since_paths"] = ["src/"]
        with mock.patch("progon.adapters.stryker_net._local_files", return_value=self.files):  # the snapshot's files
            after = adapter.apply_since(dict(selection, mode="targets"), since, profile)  # named on the command line
        # each ranged target its own --mutate: Stryker.NET joins touching spans of one pattern
        self.assertEqual(after["targets"], ["src/App/Auth/X.cs{0..3}", "src/App/Auth/X.cs{6..9}",
                                            "!src/App/Auth/Y.cs{3..8}"])


if __name__ == "__main__":
    unittest.main()
