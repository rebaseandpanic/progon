"""gomutants targets `file.go:first-last`: checked against the snapshot, turned into a line selection, and the
synthetic base the runner builds for it, so that `git diff` (what `--changed-since` reads) reports those lines."""

import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from progon import since
from progon.adapters.base import Adapter
from progon.adapters.gomutants import GomutantsAdapter
from progon.errors import NothingToMutate, UsageError
from progon.script import SCRIPT_DIR, SINCE_PATCH, STAGE_FAILED_EXIT, Paths, generate, test_context
from progon.snapshot import build_snapshot

FIXTURES = Path(__file__).parent / "fixtures" / "mutation"

# 10 lines; line 10 has no line break.
CALC = b"package calc\n\nfunc A(v int) int {\n\tif v > 0 {\n\t\treturn 1\n\t}\n\treturn 0\n}\n\nvar X = 1"
FILES = {
    "go.mod": b"module example.com/m\n",
    "calc/calc.go": CALC,
    "calc/more.go": b"package calc\n\nvar Y = 2\n",
    "calc/calc_test.go": b"package calc\n",
    "calc/testdata/x.go": b"package x\n",
    "util/u.go": b"package util\n\nvar Z = 3\nvar W = 4\n",
    "util/u_test.go": b"package util\n",
    "_gen/g.go": b"package gen\n",
}


class Profile:
    def __init__(self, workdir="."):
        self.workdir = workdir
        self.options = {"since_paths": []}
        self.selection = {"default": ["./..."]}


def write_tree(root, files):
    result = {}
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        result[name] = path
    return result


class GoLineRangeTargetsTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.files = write_tree(root, FILES)

    def check(self, targets, workdir=".", files=None):
        return GomutantsAdapter().check_targets({"targets": targets, "since": None}, Profile(workdir),
                                                files or self.files, set())

    def test_ranges_select_their_lines_and_the_tool_gets_each_package_once(self):
        selection, notes = self.check(["calc/calc.go:3-5", "./calc/calc.go:7-10", "calc/more.go:3-3"])
        self.assertEqual(selection["targets"], ["./calc"])
        self.assertEqual(selection["lines"], {"calc/calc.go": [[3, 5], [7, 10]], "calc/more.go": [[3, 3]]})
        self.assertEqual(len(notes), 3)

    def test_a_package_in_the_same_run_selects_every_line_of_its_non_test_files(self):
        selection, _ = self.check(["calc/calc.go:3-5", "./..."])
        self.assertEqual(selection["targets"], ["./calc", "./..."])
        # ./... holds calc and util; tests, testdata and _gen are no source the tool mutates.
        self.assertEqual(selection["lines"], {"calc/calc.go": [[1, 10]], "calc/more.go": [[1, 3]],
                                              "util/u.go": [[1, 4]]})

    def test_paths_relative_to_the_repository_and_to_the_workdir_name_the_same_file(self):
        files = {"svc/" + name: path for name, path in self.files.items()}
        selection, _ = self.check(["svc/calc/calc.go:2-3", "calc/calc.go:3-4"], workdir="svc", files=files)
        self.assertEqual(selection["targets"], ["./calc"])
        self.assertEqual(selection["lines"], {"svc/calc/calc.go": [[2, 4]]})

    def extra(self, files):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        return dict(self.files, **write_tree(root, files))

    def test_a_target_ending_in_go_is_what_the_go_tool_takes_it_for(self):
        # The go tool: an argument ending in .go is a file when that path, from workdir, is a regular file; a
        # directory of that name is a package; anything else with a dot in its first element is an import path.
        body = b"package main\n\nvar A = 1\nvar B = 2\n"
        files = self.extra({"main.go": body, "root.go": body, "_generated.go": body, "api.v1/a.go": b"package api\n"
                            b"\nvar C = 3\n", "codec.go/real.go": b"package codec\n\nvar D = 4\n"})
        for target in ("main.go", "./main.go", "root.go"):  # a file of the root package: the package `.`
            with self.subTest(target=target):
                self.assertEqual(self.check([target], files=files)[0], {"targets": ["."], "since": None})
        for target, name in (("main.go:3-4", "main.go"), ("./main.go:3-4", "main.go"), ("root.go:3-4", "root.go")):
            with self.subTest(target=target):
                selection, _ = self.check([target], files=files)
                self.assertEqual((selection["targets"], selection["lines"]), (["."], {name: [[3, 4]]}))
        selection, _ = self.check(["api.v1/a.go:3-3"], files=files)  # a dot in a directory's name, a file of it
        self.assertEqual((selection["targets"], selection["lines"]), (["./api.v1"], {"api.v1/a.go": [[3, 3]]}))
        self.assertEqual(self.check(["api.v1/a.go"], files=files)[0]["targets"], ["./api.v1"])
        for target in ("codec.go", "./codec.go"):  # a directory whose name ends in .go: its package
            with self.subTest(target=target):
                self.assertEqual(self.check([target], files=files)[0]["targets"], ["./codec.go"])
        # an import path that ends in .go and names no file of workdir goes to the tool as it is
        self.assertEqual(self.check(["example.com/m/standalone.go"], files=files)[0]["targets"],
                         ["example.com/m/standalone.go"])
        # a file the go tool leaves out of every package, and one that is not there, are refused, not another file's
        # package
        for target in ("_generated.go", "nope.go"):
            with self.subTest(target=target), self.assertRaises(UsageError):
                self.check([target], files=files)

    def test_an_import_path_that_a_path_from_the_repository_would_also_name(self):
        # workdir domain.test, module domain.test/m: from workdir, domain.test/m/codec.go is no file, so the go tool
        # takes it for the import path of the package in domain.test/codec.go/ (as progon must), not for m/codec.go
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        files = write_tree(root, {"domain.test/go.mod": b"module domain.test/m\n",
                                  "domain.test/m/codec.go": b"package m\n\nvar A = 1\n",
                                  "domain.test/codec.go/real.go": b"package codec\n\nvar B = 2\n"})
        selection, _ = self.check(["domain.test/m/codec.go"], workdir="domain.test", files=files)
        self.assertEqual(selection["targets"], ["domain.test/m/codec.go"])

    def test_without_a_range_the_selection_is_what_it_was(self):
        selection, _ = self.check(["./calc", "util/u.go"])
        self.assertEqual(selection, {"targets": ["./calc", "./util"], "since": None})

    def test_every_unusable_range_is_refused_at_once(self):
        bad = ["calc/*.go:1-2", "./calc:1-2", "calc/calc.go:0-2", "calc/calc.go:5-3", "calc/calc.go:9-11",
               "calc/nope.go:1-1", "calc/calc_test.go:1-1", "calc/testdata/x.go:1-1", "example.com/m/calc"]
        with self.assertRaises(UsageError) as caught:
            self.check(["calc/calc.go:1-2"] + bad)
        listed = [line.strip().split(": ", 1)[0] for line in str(caught.exception).splitlines()
                  if line.startswith("  ") and not line.startswith("  (")]
        self.assertEqual(sorted(listed), sorted(bad))

    def test_the_last_line_without_a_line_break_is_a_line(self):
        selection, _ = self.check(["calc/calc.go:10-10"])
        self.assertEqual(selection["lines"], {"calc/calc.go": [[10, 10]]})


class GoLineSelectionTest(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.files = write_tree(root, FILES)
        self.adapter = GomutantsAdapter()

    def selection(self, targets):
        return self.adapter.check_targets({"targets": targets, "since": None}, Profile(), self.files, set())[0]

    def test_since_keeps_only_the_selected_lines_that_changed(self):
        selection = self.selection(["calc/calc.go:3-5", "calc/calc.go:9-10", "./util"])
        since_ = {"ref": "main", "base": "abc123", "changes": {"calc/calc.go": [[5, 9]], "README.md": [[1, 1]]}}
        result = self.adapter.apply_since(selection, since_, Profile())
        self.assertEqual(result["lines"], {"calc/calc.go": [[5, 5], [9, 9]]})
        self.assertEqual(result["targets"], ["./calc"])  # ./util has no changed line left
        self.assertEqual(result["since"]["files"], ["calc/calc.go"])

    def test_since_without_a_changed_selected_line_is_refused(self):
        selection = self.selection(["calc/calc.go:3-5"])
        since_ = {"ref": "main", "base": "abc123", "changes": {"calc/calc.go": [[8, 9]]}}
        with self.assertRaises(NothingToMutate):
            self.adapter.apply_since(selection, since_, Profile())

    def test_split_units_are_packages_weighed_by_their_selected_lines_and_each_part_keeps_its_lines(self):
        selection = self.selection(["calc/calc.go:3-5", "util/u.go:1-1", "calc/more.go:2-3"])
        units = self.adapter.split_units(selection, Profile(), True, None, self.files)
        self.assertEqual(units, [("./calc", 5), ("./util", 1)])
        part = self.adapter.part_selection(selection, ["./util"])
        self.assertEqual((part["targets"], part["lines"]), (["./util"], {"util/u.go": [[1, 1]]}))
        self.assertEqual(self.adapter.describe_selection(part), "util/u.go:1-1")

    def test_the_tool_filters_by_the_base_of_the_selection(self):
        class RunProfile:
            options = {"workers": 2, "worker_memory_mib": 512, "args": [], "install": "", "version": "v0.7.3"}
            cpu = 2
            memory_mib = 4096
            workdir = "."
        selection = self.selection(["calc/calc.go:3-5"])
        fragment = self.adapter.test_fragment(RunProfile(), selection, test_context(RunProfile(), "gomutants",
                                                                                    Paths()))
        argv = next(shlex.split(l.strip("{} ;")) for l in fragment.splitlines() if "gomutants" in l and "-w" in l)
        self.assertEqual(argv[argv.index("--changed-since") + 1], since.BASE_TAG)
        self.assertIn("./calc", argv)

    def test_the_summary_note_names_the_selected_lines(self):
        selection = self.selection(["calc/calc.go:3-5", "calc/calc.go:9-10", "./util"])
        _, _, mutation = self.adapter.collect(FIXTURES / "gomutants", {}, selection)
        self.assertEqual(len(mutation["notes"]), 1)
        self.assertIn("calc/calc.go:3-5,9-10", mutation["notes"][0])
        self.assertIn("./util", mutation["notes"][0])


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True).stdout


HUNK_RE = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def reported_lines(tree, cwd):
    """{file: set of lines} that `git diff --unified=0 --merge-base` reports, run where gomutants runs it."""
    out = subprocess.run(["git", "diff", "--unified=0", "--no-color", "--no-ext-diff", "--merge-base", since.BASE_TAG],
                         cwd=cwd, check=True, capture_output=True).stdout
    result = {}
    current = None
    for line in out.splitlines():
        if line.startswith(b"+++ "):
            current = line[6:].decode() if line.startswith(b"+++ b/") else None
        elif current and HUNK_RE.match(line):
            match = HUNK_RE.match(line)
            first, count = int(match.group(1)), int(match.group(2) or 1)
            result.setdefault(current, set()).update(range(first, first + count))
    return result


class RecordingAdapter(Adapter):
    name = "fake"

    def test_fragment(self, profile, selection, ctx):
        return 'mkdir -p "%s" && printf \'0\\n\' > "%s"' % (ctx.report_dir, ctx.exit_file)


class RunnerProfile:
    workdir = "calc"
    cpu = 1
    env = {}
    fixture = []
    prepare = []


# Selected lines next to unselected lines with the same text: git may align an unchanged `\t\tx++` with a
# selected one and report the wrong line, unless every line is told apart by its number.
ALIKE = (b"package calc\n\nfunc B() int {\n\tx := 0\n\t\tx++\n\t\tx++\n\t\tx++\n\t}\n\t}\n\treturn x\n}\n"
         b"\nfunc C() int {\n\t\tx++\n\t\tx++\n\treturn 1\n}")


@unittest.skipUnless(shutil.which("git") and shutil.which("awk"), "git and awk are needed")
class LineSelectionBaseTest(unittest.TestCase):
    """The runner's repository for a line selection, built by the generated script from a real snapshot."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        write_tree(self.repo, {"calc/alike.go": ALIKE, "calc/crlf.go": b"package calc\r\n\r\nvar A = 1\r\nvar B = 2\r\n",
                               "calc/calc.go": CALC, "go.mod": b"module example.com/m\n"})
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "sample")

    def run_runner(self, lines, prepare=()):
        tree = self.root / "tree"
        build_snapshot([{"repo": self.repo, "dest": ".", "exclude": []}], tree, 10)
        (tree / SCRIPT_DIR).mkdir()
        patch, table = since.lines_base(tree, lines)
        (tree / SCRIPT_DIR / SINCE_PATCH).write_bytes(patch)
        (tree / SCRIPT_DIR / since.LINES_FILE).write_bytes(table)
        profile = RunnerProfile()
        profile.prepare = list(prepare)
        paths = Paths(repo=str(tree), results=str(self.root / "results"), scratch=str(self.root / "scratch"))
        text = generate(profile, RecordingAdapter(), {"targets": ["."], "since": None, "lines": lines},
                        "demo-mutation-20260101-000000-abcd", "fake", paths=paths)
        run = subprocess.run(["sh", "-c", text], capture_output=True, text=True, timeout=60)
        stages = [l.split("\t")[:2] for l in (self.root / "results/progon/stages.tsv").read_text().splitlines()]
        return run.returncode, stages, tree

    def test_git_diff_reports_exactly_the_selected_lines_and_the_tree_is_the_snapshot(self):
        lines = {"calc/alike.go": [[5, 5], [7, 7], [14, 14], [17, 17]], "calc/crlf.go": [[3, 4]],
                 "calc/calc.go": [[1, 10]]}
        code, stages, tree = self.run_runner(lines)
        self.assertEqual(code, 0, stages)
        self.assertEqual([s for s, status in stages if status == "ok"], ["since", "since-repo"])
        self.assertEqual(reported_lines(tree, tree / "calc"),
                         {"calc/alike.go": {5, 7, 14, 17}, "calc/crlf.go": {3, 4}, "calc/calc.go": set(range(1, 11))})
        for name in ("calc/alike.go", "calc/crlf.go", "calc/calc.go"):
            self.assertEqual((tree / name).read_bytes(), (self.repo / name).read_bytes())
        self.assertEqual(git(tree, "status", "--porcelain"), b"")

    def test_a_selected_file_that_prepare_rewrites_fails_the_stage_instead_of_mutating_other_lines(self):
        code, stages, _ = self.run_runner({"calc/alike.go": [[5, 5]]},
                                          prepare=["sed 's/return 1/return 2/' alike.go > a.tmp && mv a.tmp alike.go"])
        self.assertEqual(code, STAGE_FAILED_EXIT)
        self.assertEqual(stages[-1], ["since-repo", "fail"])
        self.assertFalse((self.root / "results/fake").exists())


if __name__ == "__main__":
    unittest.main()
