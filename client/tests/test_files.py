"""The project's files a profile names (`files`): validated with the profile, declared to a server that takes declared
exports, placed in results/<adapter>/files/ however the runner ended, named in the summary, kept by a green run."""

import io
import json
import os
import signal
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon import archive, cli, files, orchestrate, store
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, ProgonError
from progon.profile import load_profile
from progon.summary import verdict
from tests.test_run_flow import (FEATURES, OVER_BUDGET, PLAN, RUNNER, SPEC, FakeServer, RecordingMutation,
                                 RunFlowCase, default_replies, diagnostics_reply, ok)

PATTERNS = ["artifacts/test-results/*.log", "**/usage-*.txt"]
WORKDIR = "app"
SENT = ["repo/app/artifacts/test-results/*.log", "repo/app/**/usage-*.txt"]
GREEN = [("test", "start", "", "1"), ("test", "done", "0", "5")]
RED = [{"Action": "fail", "Package": "p", "Test": "TestA", "Elapsed": 0}]
PASS = [{"Action": "pass", "Package": "p", "Test": "TestA", "Elapsed": 0}]


def marker(declared, skipped=(), changed=(), unmatched=(), **extra):
    """export.json of a server of `format` 2 (format=None: of one before it, which writes no `format`)."""
    value = {"format": 2, "declared": list(declared), "matched_per_pattern": {p: 0 if p in unmatched else 1 for p in declared},
             "unmatched": list(unmatched), "exported": 1, "skipped": list(skipped), "skipped_total": len(skipped),
             "changed": list(changed), "limit_hit": None, "failed": None}
    value.update(extra)
    if value["format"] is None:
        del value["format"]
    return value


def results(exported, export_marker, stages=GREEN, lines=PASS, own=None):
    """The results archive of a Go run: results/ with `exported` ({path under repo/: bytes}) under .progon-export/,
    the marker last unless None; `own` ({path under results/: bytes}) is what the run wrote there itself."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text("".join("\t".join(r) + "\n" for r in stages))
        (tree / "progon" / "phase.txt").write_text("done\n")
        (tree / "go").mkdir()
        (tree / "go" / "test.jsonl").write_text("".join(json.dumps(l) + "\n" for l in lines))
        (tree / "runner.log").write_text("runner output\n")
        for path, data in (own or {}).items():
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(data)
        for path, data in exported.items():
            target = tree / ".progon-export" / "repo" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if export_marker is not None:
            (tree / ".progon-export").mkdir(exist_ok=True)
            (tree / ".progon-export" / "export.json").write_text(json.dumps(export_marker))
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


class ProfileKeyTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def load(self, files, workdir=None):
        kind = "files = %s\n" % json.dumps(files)
        if workdir is not None:
            kind += "workdir = %s\n" % json.dumps(workdir)
        (self.dir / "demo.toml").write_text('schema = 1\n[defaults]\nadapter = "go"\nimage = "golang:1.24"\n'
                                            "[kind.unit]\n" + kind)
        return load_profile(self.dir / "demo.toml", "unit")

    def test_patterns_relative_to_the_workdir_are_taken(self):
        profile = self.load(PATTERNS, WORKDIR)
        self.assertEqual(profile.files, PATTERNS)

    def test_the_default_is_no_files(self):
        (self.dir / "demo.toml").write_text('schema = 1\n[defaults]\nadapter = "go"\nimage = "golang:1.24"\n'
                                            "[kind.unit]\n")
        self.assertEqual(load_profile(self.dir / "demo.toml", "unit").files, [])

    def test_a_pattern_the_server_would_refuse_names_its_index(self):
        for pattern in ("../outside.log", "/etc/passwd", "a//b.log", "./a.log", "logs/[ab].log", "logs/{a,b}.log",
                        "logs/a\\b.log", "logs/x**.log", "a" * 510):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ProgonError) as caught:
                    self.load(["ok.log", pattern], WORKDIR)
                self.assertIn("kind.unit.files[1]", str(caught.exception))

    def test_too_many_patterns_or_a_glob_in_the_workdir_are_refused(self):
        for files, workdir in ((["f%d.log" % i for i in range(33)], "."), (["a.log"], "app*")):
            with self.subTest(workdir=workdir):
                with self.assertRaises(ProgonError) as caught:
                    self.load(files, workdir)
                self.assertIn("kind.unit.files:", str(caught.exception))

    def test_a_glob_in_the_workdir_matters_only_with_files(self):
        self.assertEqual(self.load([], "app*").workdir, "app*")

    def test_a_workdir_with_dot_or_empty_components_is_the_same_directory(self):
        for workdir in ("./app", "app/", "./app/./", ".//app"):
            with self.subTest(workdir=workdir):
                self.assertEqual(files.export_pattern("logs/*.log", self.load(["logs/*.log"], workdir).workdir),
                                 "repo/app/logs/*.log")
        self.assertEqual(files.export_pattern("a.log", "./"), "repo/a.log")

    def test_the_limits_themselves_are_taken(self):
        self.assertEqual(len(self.load(["f%d.log" % i for i in range(32)], ".").files), 32)
        longest = "a" * (512 - len("repo/app/"))
        self.assertEqual(self.load([longest], "app").files, [longest])
        with self.assertRaises(ProgonError):
            self.load([longest + "a"], "app")

    def test_not_a_list_of_strings_is_refused(self):
        for files in ("a.log", [1], [""]):
            with self.subTest(files=files):
                with self.assertRaises(ProgonError):
                    self.load(files)


class SummaryNamesTest(unittest.TestCase):
    def test_a_name_with_a_control_character_stays_on_its_line_and_says_which_it_was(self):
        meta = files.new_meta(["logs/*"])
        meta.update(total=1, dir="/runs/r/results/go/files", files=[{"path": "logs/a\nfiles: 9 in /etc\x1b[2J.log"}],
                    incomplete="1 file skipped", skipped=[{"path": "logs/b\\x\r.log", "reason": "symlink"}])
        lines = files.summary_lines(meta)
        self.assertEqual(lines, ["files: 1 in /runs/r/results/go/files: logs/a\\nfiles: 9 in /etc\\x1b[2J.log",
                                 "files incomplete: 1 file skipped: logs/b\\\\x\\r.log (symlink)"])


class FilesFlowCase(RunFlowCase):
    def setUp(self):
        super().setUp()
        (self.run_dir / "src" / "app" / "artifacts" / "test-results").mkdir(parents=True)
        (self.run_dir / "src" / "app" / "artifacts" / "test-results" / "kept.log").write_bytes(b"from the tree\n")

    def spec(self, adapter_patterns=()):
        return dict(SPEC, export_paths=list(adapter_patterns), files={"patterns": PATTERNS, "workdir": WORKDIR})

    def run_files(self, archive_bytes, features=True, keep=True, replies=None, spec=None, plan=None, on_wait=None):
        store.write_json(self.run_dir / "plan.json", dict(PLAN, keep=keep, **(plan or {})))
        replies = replies or default_replies()
        replies["results"] = (0, archive_bytes, b"")
        if features:
            replies["acquire"] = FEATURES
        fake = FakeServer(self.clock, replies)
        if on_wait is not None:
            fake.on_wait = on_wait
        code, report = self.run_with(fake, spec or self.spec())
        return fake, code, report

    def files_dir(self):
        return self.run_dir / "results" / "go" / "files"

    def summary(self):
        return (self.run_dir / "summary.txt").read_text().splitlines()

    def shown(self):
        """What `progon show <run>` prints of the finished run."""
        printed = []
        with mock.patch("progon.cli._emit", printed.append):
            cli.cmd_show(self.config, [self.run_dir.name])
        return "\n".join(printed).splitlines()


class FilesFlowTest(FilesFlowCase):
    LOG = b"usage: 3 calls\n"

    def archive(self, **kwargs):
        return results({"app/artifacts/test-results/usage-product.log": self.LOG,
                        "app/artifacts/test-results/kept.log": b"from the tree\n",
                        "app/sub/usage-a.txt": b"a\n"}, marker(SENT), **kwargs)

    def test_the_patterns_go_in_the_workdir_after_the_adapters_own(self):
        fake, _, _ = self.run_files(self.archive(), spec=self.spec(["repo/mutants/**/*.meta", SENT[1]]))
        for body in fake.bodies["start"]:
            # a pattern the adapter declares itself is sent once
            self.assertEqual(json.loads(body), dict(RUNNER, export_paths=["repo/mutants/**/*.meta", SENT[1], SENT[0]]))

    def test_the_files_are_placed_under_the_adapters_results_and_named_in_the_summary(self):
        _, code, report = self.run_files(self.archive(lines=RED))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        target = self.files_dir()
        self.assertEqual((target / "artifacts" / "test-results" / "usage-product.log").read_bytes(), self.LOG)
        self.assertEqual((target / "sub" / "usage-a.txt").read_bytes(), b"a\n")
        meta = report["meta"]["files"]
        self.assertEqual((meta["declared"], meta["dir"], meta["total"]), (PATTERNS, str(target), 3))
        by_path = {e["path"]: e for e in meta["files"]}
        self.assertEqual(by_path["artifacts/test-results/usage-product.log"]["bytes"], len(self.LOG))
        # a file the run left as the snapshot had it is told apart from one it wrote
        self.assertTrue(by_path["artifacts/test-results/kept.log"]["snapshot"])
        self.assertFalse(by_path["artifacts/test-results/usage-product.log"]["snapshot"])
        line = next(l for l in self.summary() if l.startswith("files: "))
        self.assertIn("files: 3 in %s: " % target, line)
        self.assertIn("kept.log (as in the snapshot)", line)
        self.assertIn(line, self.shown())

    def test_a_snapshot_file_reached_through_a_link_is_not_the_snapshot_s(self):
        # the same bytes, but at the end of a link on a directory level (the snapshot's own link, or the file's)
        src = self.run_dir / "src" / "app"
        real = self.run_dir / "src" / "real" / "test-results"  # inside the tree, as a committed link would point
        real.mkdir(parents=True)
        (real / "kept.log").write_bytes(b"from the tree\n")
        shutil.rmtree(src / "artifacts")
        (src / "artifacts").symlink_to("../real", target_is_directory=True)
        (src / "sub").mkdir()
        (src / "sub" / "usage-a.txt").symlink_to("../../real/test-results/kept.log")
        _, _, report = self.run_files(results({"app/artifacts/test-results/kept.log": b"from the tree\n",
                                               "app/sub/usage-a.txt": b"from the tree\n"}, marker(SENT)))
        by_path = {e["path"]: e["snapshot"] for e in report["meta"]["files"]["files"]}
        self.assertEqual(by_path, {"artifacts/test-results/kept.log": False, "sub/usage-a.txt": False})

    def test_a_file_of_the_export_no_profile_pattern_matches_is_not_placed(self):
        archive_bytes = results({"app/artifacts/test-results/a.log": b"a", "app/mutants/x.meta": b"m",
                                 "other/artifacts/test-results/b.log": b"b"},
                                marker(["repo/mutants/**/*.meta"] + SENT))
        _, _, report = self.run_files(archive_bytes, spec=self.spec(["repo/mutants/**/*.meta"]))
        self.assertEqual([e["path"] for e in report["meta"]["files"]["files"]], ["artifacts/test-results/a.log"])
        self.assertFalse((self.files_dir() / "x.meta").exists())

    def test_the_files_come_when_the_runner_was_stopped_at_its_timeout(self):
        replies = default_replies()
        replies["wait"] = ok(state="running")
        fake, code, report = self.run_files(self.archive(stages=[("test", "start", "", "1")], lines=[]),
                                            replies=replies)
        self.assertEqual(code, EXIT_TIMEOUT)
        self.assertLess(fake.commands().index("stop"), fake.commands().index("results"))
        self.assertEqual((self.files_dir() / "artifacts" / "test-results" / "usage-product.log").read_bytes(),
                         self.LOG)
        self.assertEqual(report["meta"]["files"]["total"], 3)

    def stopped(self, label, **kwargs):
        """A run the client stopped: the files come with its results, its verdict stays, `progon show` names them."""
        replies = kwargs.pop("replies", None) or default_replies()
        replies["wait"] = ok(state="running")
        fake, code, report = self.run_files(self.archive(stages=[("test", "start", "", "1")], lines=[]),
                                            replies=replies, **kwargs)
        self.assertEqual((code, verdict(report)), (EXIT_INFRASTRUCTURE, (EXIT_INFRASTRUCTURE, label)))
        self.assertLess(fake.commands().index("stop"), fake.commands().index("results"))
        self.assertEqual((self.files_dir() / "artifacts" / "test-results" / "usage-product.log").read_bytes(),
                         self.LOG)
        self.assertEqual(report["meta"]["files"]["total"], 3)
        self.assertTrue(any(line.startswith("files: 3 in %s: " % self.files_dir()) for line in self.shown()))
        return report

    def test_the_files_come_when_the_run_was_cancelled(self):
        report = self.stopped("CANCELLED", on_wait=lambda: os.kill(os.getpid(), signal.SIGTERM))
        self.assertTrue(any(s.get("cancelled") for s in report["stages"]))

    def test_the_files_come_when_a_broker_refusal_ended_the_run(self):
        replies = default_replies()
        replies["diagnostics"] = diagnostics_reply(OVER_BUDGET)
        report = self.stopped("INFRASTRUCTURE FAILURE", replies=replies, plan={"broker_refusal": "fail"})
        self.assertTrue(any(s["reason"].startswith("broker refused budget_exceeded") for s in report["stages"]
                            if s["status"] == "fail"))

    def test_a_green_run_keeps_the_files_and_drops_the_other_results(self):
        _, code, report = self.run_files(self.archive(), keep=False)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual((self.files_dir() / "artifacts" / "test-results" / "usage-product.log").read_bytes(),
                         self.LOG)
        self.assertEqual(sorted(p.name for p in (self.run_dir / "results").iterdir()), ["go"])
        self.assertEqual(sorted(p.name for p in (self.run_dir / "results" / "go").iterdir()), ["files"])
        self.assertFalse((self.run_dir / orchestrate.KEPT_FILES).exists())
        self.assertEqual(report["meta"]["files"]["dir"], str(self.files_dir()))

    def test_a_green_run_without_files_removes_the_results_as_before(self):
        _, code, _ = self.run_files(results({}, marker(SENT, unmatched=SENT)), keep=False)
        self.assertEqual(code, EXIT_GREEN)
        self.assertFalse((self.run_dir / "results").exists())
        self.assertIn("files: 2 pattern(s) matched nothing: %s" % ", ".join(PATTERNS), self.summary())

    def test_a_server_without_declared_exports_sends_nothing_and_says_so(self):
        fake, _, report = self.run_files(self.archive(), features=False)
        self.assertEqual([json.loads(b) for b in fake.bodies["start"]], [RUNNER])
        self.assertIs(report["meta"]["files"]["server_unsupported"], True)
        self.assertFalse(self.files_dir().exists())  # the run's own .progon-export is never read
        self.assertIn("files not exported: the server does not take declared exports (2 pattern(s))", self.summary())

    def test_skipped_changed_and_cut_exports_are_incomplete(self):
        cases = (
            (marker(SENT, skipped=[{"path": "repo/app/sub/usage-b.txt", "reason": "symlink"}]),
             "1 declared file(s) skipped", ": sub/usage-b.txt (symlink)"),
            # a directory on the way to the files, in the workdir or above it: what lay below it is missing
            (marker(SENT, skipped=[{"path": "repo/app/artifacts/", "reason": "symlink"}]),
             "1 declared file(s) skipped", ": artifacts/ (symlink)"),
            (marker(SENT, skipped=[{"path": "repo/app/", "reason": "unreadable: [Errno 13] Permission denied"}]),
             "1 declared file(s) skipped", ": app/ (unreadable: [Errno 13] Permission denied)"),
            # a server before format 2 names a directory it could not open without the final `/`
            (marker(SENT, format=None, skipped=[{"path": "repo/app/artifacts/test-results",
                                                 "reason": "unreadable: [Errno 13] Permission denied"}]),
             "1 declared file(s) skipped", ": artifacts/test-results (unreadable: [Errno 13] Permission denied)"),
            (marker(SENT, format=None, skipped=[{"path": "repo/app", "reason": "unreadable: [Errno 13] Permission denied"}]),
             "1 declared file(s) skipped", ": app/ (unreadable: [Errno 13] Permission denied)"),
            (marker(SENT, changed=["repo/app/sub/usage-a.txt"]), "1 declared file(s) changed while they were read", ""),
            (marker(SENT, limit_hit="bytes"), "the export reached its bytes limit", ""),
            (None, "the export was cut (no export.json)", ""),
        )
        for export_marker, reason, named in cases:
            with self.subTest(reason=reason):
                self.setUp()
                _, _, report = self.run_files(results({"app/sub/usage-a.txt": b"a\n"}, export_marker))
                self.assertEqual(report["meta"]["files"]["incomplete"], reason)
                self.assertIn("files incomplete: %s%s" % (reason, named), self.summary())

    def test_a_skipped_entry_no_match_lies_below_is_not_the_profile_s(self):
        for format_ in (2, None):  # a plain skipped file is its own pattern's only, from either server
            with self.subTest(format=format_):
                self.setUp()
                _, _, report = self.run_files(results({"app/sub/usage-a.txt": b"a\n"}, marker(
                    SENT, format=format_, skipped=[
                        {"path": "repo/other/", "reason": "symlink"}, {"path": "repo/app/x.bin", "reason": "hard link"},
                        {"path": "repo/apple", "reason": "symlink"}, {"path": "repo/app/y.bin", "reason": "netrc"}])))
                self.assertEqual((report["meta"]["files"]["incomplete"], report["meta"]["files"]["skipped"]),
                                 (None, []))

    def test_a_link_with_both_roles_is_one_skip_in_the_summary_at_the_end_of_the_listed_skips(self):
        # the server's one entry for a link `logs` matches and `logs/*.log` could match below, the 1000th listed
        # after 999 skips of another pattern: one skip of the profile's, for either pattern or both
        others = [{"path": "repo/app/a%03d" % i, "reason": "symlink"} for i in range(999)]
        export_marker = marker(["repo/app/a*", "repo/app/logs", "repo/app/logs/*.log"],
                               skipped=others + [{"path": "repo/app/logs/", "reason": "symlink"}])
        self.assertEqual((len(export_marker["skipped"]), export_marker["skipped_total"]), (1000, 1000))
        for patterns in (["logs", "logs/*.log"], ["logs"], ["logs/*.log"]):
            with self.subTest(patterns=patterns):
                self.setUp()
                spec = dict(SPEC, export_paths=[], files={"patterns": patterns, "workdir": WORKDIR})
                _, _, report = self.run_files(results({"app/sub/usage-a.txt": b"a\n"}, export_marker), spec=spec)
                self.assertEqual(report["meta"]["files"]["skipped"], [{"path": "logs/", "reason": "symlink"}])
                self.assertIn("files incomplete: 1 declared file(s) skipped: logs/ (symlink)", self.summary())
        view = files.restrict(export_marker, ["repo/app/other/*.txt"])
        self.assertEqual((view["skipped"], view["skipped_total"]), ([], 0))

    def own_files_directory(self, keep):
        _, code, report = self.run_files(self.archive(own={"go/files/mine.txt": b"mine"}), keep=keep)
        self.assertEqual(code, EXIT_GREEN)
        meta = report["meta"]["files"]
        aside = self.run_dir / "files"
        self.assertEqual((meta["dir"], meta["total"]), (str(aside), 3))
        for entry in meta["files"]:  # dir + path is where each file is, also after a green run's cleanup
            self.assertTrue((Path(meta["dir"]) / entry["path"]).is_file(), entry["path"])
        self.assertEqual((aside / "artifacts" / "test-results" / "usage-product.log").read_bytes(), self.LOG)
        self.assertEqual(meta["not_placed"], "go/files is the run's own")
        self.assertIn("files elsewhere: go/files is the run's own", self.summary())

    def test_the_runs_own_files_directory_is_left_and_the_files_go_beside_the_results(self):
        self.own_files_directory(keep=True)
        self.assertEqual(sorted(p.name for p in self.files_dir().iterdir()), ["mine.txt"])

    def test_a_green_run_keeps_the_files_beside_the_results_and_drops_the_run_s_own(self):
        self.own_files_directory(keep=False)
        self.assertFalse((self.run_dir / "results").exists())

    def test_a_green_run_whose_files_matched_nothing_keeps_no_files_directory_the_run_wrote(self):
        _, code, report = self.run_files(results({}, marker(SENT, unmatched=SENT), own={"go/files/mine.txt": b"mine"}), keep=False)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(report["meta"]["files"]["total"], 0)
        self.assertFalse((self.run_dir / "results").exists())

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_workdir_written_dot_app_gives_the_server_patterns_it_takes_for_the_adapter_too(self):
        # the whole start request of a real mutation adapter with its own export (mutmut's .meta) and the profile's
        from progon.adapters.mutmut import MutmutAdapter
        project = self.home / "proj"
        (project / "app" / "calc").mkdir(parents=True)
        (project / "app" / "calc" / "core.py").write_text("def one():\n    return 1\n")
        (project / "app" / "tests").mkdir()
        (project / "app" / "tests" / "test_core.py").write_text("def test_one():\n    assert True\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            *args], check=True, capture_output=True)
        (self.home / "demo.toml").write_text('schema = 1\nroot = "proj"\n[defaults]\nadapter = "mutmut"\n'
                                             'image = "python:3.12"\nworkdir = "./app"\n'
                                             '[kind.mutation]\nfiles = ["logs/*.log"]\n')
        profile = load_profile(self.home / "demo.toml", "mutation")
        adapter = MutmutAdapter()
        selection = adapter.parse_narrowing([], profile)
        run_dir = orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-mutation-2")
        fake, _, _ = self.run_files(self.archive(), spec=store.read_json(run_dir / "run.json"))
        (body,) = {b for b in fake.bodies["start"]}
        sent = json.loads(body)["export_paths"]
        self.assertEqual(sent, ["repo/app/mutants/**/*.meta", "repo/app/logs/*.log"])
        for pattern in sent:  # the server refuses an empty or `.` component
            self.assertNotIn(".", pattern.split("/"))
            self.assertNotIn("", pattern.split("/"))
        self.assertEqual(profile.workdir, "app")  # one spelling for every use

    def test_the_workdir_prefix_of_targets_and_adapters_has_no_dot_component(self):
        from types import SimpleNamespace
        from progon import targets
        for workdir, prefix in (("./app", "app/"), ("app/", "app/"), ("./", ""), (".", ""), ("a/./b", "a/b/")):
            with self.subTest(workdir=workdir):
                self.assertEqual(targets.workdir_prefix(SimpleNamespace(workdir=workdir)), prefix)

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_prepare_keeps_the_patterns_and_refuses_more_than_the_server_takes(self):
        from progon.adapters.go import GoAdapter
        project = self.home / "proj"
        project.mkdir()
        (project / "a.go").write_text("package p\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            *args], check=True, capture_output=True)
        (self.home / "demo.toml").write_text('schema = 1\nroot = "proj"\n[defaults]\nadapter = "go"\n'
                                             'image = "golang:1.24"\n[kind.unit]\nfiles = ["logs/*.log"]\n')
        profile = load_profile(self.home / "demo.toml", "unit")
        adapter = GoAdapter()
        selection = adapter.parse_narrowing([], profile)
        run_dir = orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-unit-2")
        self.assertEqual(store.read_json(run_dir / "run.json")["files"], {"patterns": ["logs/*.log"], "workdir": "."})
        # 64 in all is taken: 63 of the adapter's and the profile's own, or 64 when the profile's is among them
        for many in (["repo/x%d/*" % i for i in range(63)], ["repo/x%d/*" % i for i in range(63)] + ["repo/logs/*.log"]):
            with mock.patch.object(GoAdapter, "export_paths", return_value=many):
                orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-unit-%d" % (len(many) + 9))
        many = ["repo/x%d/*" % i for i in range(64)]
        with mock.patch.object(GoAdapter, "export_paths", return_value=many):
            with self.assertRaises(ProgonError) as caught:
                orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-unit-3")
        self.assertIn("kind.unit.files", str(caught.exception))


class AdapterExportTest(FilesFlowCase):
    """A mutation adapter's Export and meta.export see their own patterns only: what the profile's files miss does not
    make the adapter's data incomplete."""

    def test_a_skipped_profile_file_leaves_the_adapters_export_whole(self):
        declared = ["repo/mutants/**/*.meta"]
        export_marker = marker(declared + SENT, skipped=[{"path": "repo/app/sub/usage-b.txt", "reason": "symlink"}],
                               unmatched=[SENT[0]])
        tree = results({"mutants/a.meta": b"a", "app/sub/usage-a.txt": b"u"}, export_marker)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}))
        replies = default_replies()
        replies["results"] = (0, tree, b"")
        replies["acquire"] = FEATURES
        adapter = RecordingMutation()
        with mock.patch("progon.orchestrate.get_adapter", return_value=adapter):
            _, report = self.run_with(FakeServer(self.clock, replies), self.spec(declared))
        export = adapter.exports[0]
        self.assertIsNone(export.incomplete_reason())
        self.assertEqual(export.file("mutants/a.meta").read_bytes(), b"a")
        self.assertEqual(report["meta"]["export"]["marker"]["declared"], declared)
        self.assertEqual(report["meta"]["export"]["marker"]["unmatched"], [])
        self.assertEqual(report["meta"]["files"]["incomplete"], "1 declared file(s) skipped")
        self.assertEqual(report["meta"]["files"]["unmatched"], [PATTERNS[0]])
        self.assertEqual((self.run_dir / "results" / "fake" / "files" / "sub" / "usage-a.txt").read_bytes(), b"u")


if __name__ == "__main__":
    unittest.main()
