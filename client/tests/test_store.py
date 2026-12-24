"""Run state written by several processes at once: the client that starts a background run and its supervisor."""

import contextlib
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import progon
from progon import orchestrate, state, store

ROOT = str(Path(progon.__file__).resolve().parent.parent)

# argv: checkout, run dir, writer number, mode. Every writer starts together once the go file exists.
WRITER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from progon import store
run_dir, writer, mode = Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
while not (run_dir / "go").exists():
    time.sleep(0.001)
for n in range(150):
    if mode == "update":
        store.update_state(run_dir, **{"w%d_%d" % (writer, n): n})
    else:
        store.write_json(run_dir / "live.json", {"writer": writer, "n": n, "pad": "x" * 4096})
"""

WRITERS = 4


class ConcurrentWritersTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)

    def run_writers(self, mode):
        processes = [subprocess.Popen([sys.executable, "-I", "-c", WRITER, ROOT, str(self.run_dir), str(w), mode],
                                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                     for w in range(WRITERS)]
        (self.run_dir / "go").touch()
        outputs = [p.communicate(timeout=120)[0].decode() for p in processes]
        for process, output in zip(processes, outputs):
            self.assertEqual(process.returncode, 0, output)

    def assert_no_temporary_files(self):
        self.assertEqual(sorted(p.name for p in self.run_dir.iterdir() if p.name.endswith(".tmp")), [])

    def test_concurrent_updates_lose_no_field(self):
        self.run_writers("update")
        expected = {"w%d_%d" % (w, n): n for w in range(WRITERS) for n in range(150)}
        self.assertEqual(store.read_state(self.run_dir), expected)
        self.assert_no_temporary_files()

    def test_concurrent_writes_of_one_file_all_succeed_and_leave_one_whole_document(self):
        self.run_writers("write")
        document = json.loads((self.run_dir / "live.json").read_text())
        self.assertEqual((document["n"], document["pad"]), (149, "x" * 4096))
        self.assertIn(document["writer"], range(WRITERS))
        self.assert_no_temporary_files()


class WriteJsonTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def test_a_failed_write_keeps_the_old_document_and_leaves_no_temporary_file(self):
        path = self.dir / "state.json"
        store.write_json(path, {"status": "running"})
        with self.assertRaises(TypeError):
            store.write_json(path, {"status": object()})
        self.assertEqual(store.read_json(path), {"status": "running"})
        self.assertEqual([p.name for p in self.dir.iterdir()], ["state.json"])

    def test_kept_state_replaces_the_previous_file_without_a_temporary_file_left(self):
        source, target = self.dir / "results", self.dir / "kept"
        source.mkdir()
        (source / "cache.json").write_text("new")
        target.mkdir()
        (target / "cache.json").write_text("old")
        self.assertEqual(state.save(source, ["cache.json"], target), ["cache.json"])
        self.assertEqual([(p.name, p.read_text()) for p in target.iterdir()], [("cache.json", "new")])


class StatusOrderTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)

    def test_starting_never_replaces_a_later_status(self):
        cases = [
            ({"status": "running", "pid": 7, "started": 1.0}, {"status": "running", "pid": 7, "started": 1.0}),
            ({"status": "finished", "pid": 7, "exit": 0}, {"status": "finished", "pid": 7, "exit": 0}),
            ({"status": "starting", "pid": 7}, {"status": "starting", "pid": 7}),
        ]
        for before, after in cases:
            with self.subTest(before=before["status"]):
                store.write_json(self.run_dir / "state.json", before)
                self.assertFalse(store.advance_state(self.run_dir, "starting", pid=9))
                self.assertEqual(store.read_state(self.run_dir), after)

    def test_starting_follows_prepared(self):
        store.update_state(self.run_dir, status="prepared")
        self.assertTrue(store.advance_state(self.run_dir, "starting", pid=9))
        self.assertEqual(store.read_state(self.run_dir), {"status": "starting", "pid": 9})


class Config:
    source = "environment"

    def child_environment(self, environ):
        return dict(environ)


class StartBackgroundTest(unittest.TestCase):
    """The supervisor may record itself before or after the client returns from spawning it."""

    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)
        store.update_state(self.run_dir, status="prepared")

    def spawn(self, child_first):
        run_dir = self.run_dir

        class Supervisor:
            pid = 4242

            def __init__(self, *args, **kwargs):
                if child_first:
                    store.update_state(run_dir, status="running", pid=self.pid, started=1.0)

        with mock.patch.object(orchestrate.subprocess, "Popen", Supervisor), \
                mock.patch("progon.store.process_identity", return_value="proc:7"):
            return orchestrate.start_background(Config(), run_dir)

    def test_a_supervisor_already_running_stays_running(self):
        self.assertEqual(self.spawn(child_first=True), 4242)
        self.assertEqual(store.read_state(self.run_dir), {"status": "running", "pid": 4242, "started": 1.0})

    def test_a_supervisor_not_yet_running_is_starting_with_its_pid(self):
        self.assertEqual(self.spawn(child_first=False), 4242)
        self.assertEqual(store.read_state(self.run_dir), {"status": "starting", "pid": 4242, "pid_identity": "proc:7"})

    def test_a_supervisor_that_dies_before_taking_the_pyz_image_is_recorded_for_wait(self):
        # From a pyz the supervisor gets the archive's image on its stdin; one that ends first breaks the pipe. The
        # run must still name it, so that `wait` finds a vanished supervisor instead of a run prepared forever.
        class BrokenStdin:
            def write(self, data):
                raise BrokenPipeError(32, "Broken pipe")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class Supervisor:
            pid = 4242

            def __init__(self, *args, **kwargs):
                self.stdin = BrokenStdin()

        with mock.patch.object(orchestrate.subprocess, "Popen", Supervisor), \
                mock.patch("progon.pyzimage.running_image", return_value=("/opt/progon.pyz", b"image")), \
                mock.patch("progon.store.process_identity", return_value="proc:7"):
            with self.assertRaises(BrokenPipeError):
                orchestrate.start_background(Config(), self.run_dir)
        self.assertEqual(store.read_state(self.run_dir), {"status": "starting", "pid": 4242, "pid_identity": "proc:7"})


class ProcessIdentityTest(unittest.TestCase):
    """A recorded pid is the run's process only while that pid's process is the one that started then."""

    def setUp(self):
        self.run_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.run_dir)

    def child(self):
        process = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (process.kill(), process.wait()))
        return process

    def identity(self, pid):
        identity = store.process_identity(pid)
        if identity is None:
            self.skipTest("this system tells no process start (neither /proc nor ps -o lstart)")
        return identity

    def record(self, pid, identity):
        store.update_state(self.run_dir, status="running", pid=pid, pid_identity=identity)

    def test_an_invalid_cached_pid_never_names_a_supervisor(self):
        for pid in ("123", True, -1, 1 << 100):
            with self.subTest(pid=pid):
                self.record(pid, "recorded-supervisor")
                state = store.read_state(self.run_dir)
                self.assertFalse(store.run_alive(state))
                self.assertFalse(store.unidentified(state))
                self.assertEqual(orchestrate.cancel(self.run_dir), "gone")

    def test_the_identity_of_a_running_process_stays_the_same_and_a_gone_one_has_none(self):
        process = self.child()
        first = self.identity(process.pid)
        self.assertEqual(store.process_identity(process.pid), first)
        self.assertTrue(store.process_alive(process.pid, first))
        process.kill()
        process.wait()
        self.assertIsNone(store.process_identity(process.pid))

    def test_another_start_however_close_is_another_process_and_is_never_signalled(self):
        process = self.child()
        identity = self.identity(process.pid)
        head, _, start = identity.rpartition(":")
        close = "%s:%s" % (head, int(start) + 1) if identity.startswith("proc:") else identity + " "  # one tick off
        self.record(process.pid, close)
        self.assertFalse(store.run_alive(store.read_state(self.run_dir)))
        self.assertEqual(orchestrate.cancel(self.run_dir), "gone")
        self.assertIsNone(process.poll())  # still running: the cancel sent it nothing
        self.record(process.pid, identity)
        self.assertEqual(orchestrate.cancel(self.run_dir), "sent")
        self.assertEqual(process.wait(timeout=10), -15)

    def test_without_a_recorded_or_a_readable_identity_cancel_sends_nothing(self):
        process = self.child()
        identity = self.identity(process.pid)
        store.update_state(self.run_dir, status="running", pid=process.pid)  # a state from an older progon
        self.assertFalse(store.run_alive(store.read_state(self.run_dir)))  # status and wait do not follow it either
        self.assertTrue(store.unidentified(store.read_state(self.run_dir)))
        self.assertEqual(orchestrate.cancel(self.run_dir), "unknown")
        self.record(process.pid, identity)
        with mock.patch("progon.store.process_identity", return_value=None):  # running, but unreadable now
            self.assertFalse(store.run_alive(store.read_state(self.run_dir)))
            self.assertEqual(orchestrate.cancel(self.run_dir), "unknown")
        self.assertIsNone(process.poll())

    def test_status_and_wait_of_a_run_an_older_progon_started_do_not_follow_its_pid(self):
        import contextlib
        import io
        import os
        from progon import cli
        home = self.run_dir / "home"
        run = home / "runs" / "demo-unit-20260101-000000-abcd"
        run.mkdir(parents=True)
        store.write_json(run / "plan.json", {"run_id": run.name, "kind": "unit"})
        process = self.child()
        store.update_state(run, status="running", pid=process.pid)  # no pid_identity: an older progon's state
        env = {"PROGON_HOME": str(home), "PROGON_CONFIG": str(home / "none.toml"), "PROGON_OWNER": "o"}
        with mock.patch.dict(os.environ, env):
            for argv, expected in ((["status", run.name], 0), (["wait", run.name], 2)):
                with self.subTest(argv=argv), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(argv), expected)
                    self.assertIn("cannot be told apart from another process", out.getvalue())
        self.assertIsNone(process.poll())

    def test_a_group_or_wait_all_never_gives_a_verdict_for_a_part_progon_cannot_follow(self):
        import contextlib
        import io
        import os
        from progon import cli, model
        home = self.run_dir / "home"
        group_dir = home / "groups" / "demo-g"
        group_dir.mkdir(parents=True)
        process = self.child()
        parts = []
        for number in (1, 2):
            run = home / "runs" / ("demo-g-p%d" % number)
            run.mkdir(parents=True)
            store.write_json(run / "plan.json", {"run_id": run.name, "kind": "mutation"})
            parts.append({"part": number, "run_id": run.name, "selection_text": "./p%d" % number})
        report = model.new_report({"run_id": "demo-g-p1", "project": "demo", "kind": "mutation"})
        report["mutation"] = {"mutants": [model.new_mutant("1", "a.go", "X", "Killed", 3)]}
        model.write_report(home / "runs" / "demo-g-p1" / "report.json", report)
        store.update_state(home / "runs" / "demo-g-p1", status="finished", exit=0)
        # Part 2 still runs under a supervisor an older progon started: its state has no identity.
        store.update_state(home / "runs" / "demo-g-p2", status="running", pid=process.pid)
        store.write_json(group_dir / "group.json", {"group_id": "demo-g", "project": "demo", "kind": "mutation",
                                                   "adapter": "gomutants", "parts": parts})
        env = {"PROGON_HOME": str(home), "PROGON_CONFIG": str(home / "none.toml"), "PROGON_OWNER": "o"}

        def run(argv):
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(argv)
            return code, out.getvalue()

        code, out = run(["status", "demo-g"])
        self.assertEqual(code, 0)
        self.assertIn("1 finished, 0 running, 1 unknown", out)
        self.assertIn("part 2 demo-g-p2: unknown: ", out)
        self.assertNotIn("group demo-g: finished", out)
        code, out = run(["status", "demo-g", "--json"])
        status = json.loads(out)
        self.assertEqual((status["status"], [p["status"] for p in status["parts"]]), ("unknown", ["finished", "unknown"]))
        code, out = run(["list"])
        self.assertIn("running, 1 of 2 parts finished", out)
        for argv in (["wait", "demo-g"], ["wait", "--all"]):
            with self.subTest(argv=argv):
                code, out = run(argv)
                self.assertEqual(code, 2)
                self.assertIn("demo-g-p2: its supervisor (pid %d) cannot be told apart" % process.pid, out)
                self.assertNotIn("no run is going", out)
                self.assertNotIn("GREEN", out)  # no group verdict
        # Beside a run that did end, it is not counted among the ended ones.
        done = home / "runs" / "demo-unit-20260101-000000-abcd"
        done.mkdir()
        store.write_json(done / "plan.json", {"run_id": done.name, "kind": "unit"})
        (done / "summary.txt").write_text("progon demo unit: GREEN\n")
        store.update_state(done, status="finished", exit=0)
        code, out = run(["wait", done.name, "demo-g"])
        self.assertEqual(code, 2)
        self.assertIn("1 ended: %s exit=0; not followed (supervisor not identified): demo-g" % done.name, out)
        self.assertNotIn("all 2 ended", out)
        self.assertIsNone(process.poll())
        # the wait of several names the part it cannot follow, and not the finished one
        self.assertIn("demo-g-p2: its supervisor (pid %d) cannot be told apart" % process.pid, out)
        self.assertNotIn("demo-g-p1:", out)

    def test_a_run_that_finishes_between_reading_its_state_and_checking_its_pid_is_not_lost(self):
        import contextlib
        import io
        import os
        from progon import cli, group, model
        home = self.run_dir / "home"
        run = home / "runs" / "demo-g-p1"
        run.mkdir(parents=True)
        store.write_json(run / "plan.json", {"run_id": run.name, "kind": "mutation"})
        report = model.new_report({"run_id": run.name, "project": "demo", "kind": "mutation"})
        report["mutation"] = {"mutants": [model.new_mutant("1", "a.go", "X", "Killed", 3)]}
        model.write_report(run / "report.json", report)
        (run / "summary.txt").write_text("progon demo mutation: GREEN\n")
        process = self.child()
        running = {"status": "running", "pid": process.pid, "pid_identity": self.identity(process.pid)}
        store.update_state(run, status="finished", exit=0)
        reads = []

        def read_state(path):
            # The first read sees the run still going; the supervisor then writes `finished` and exits.
            reads.append(path)
            if len(reads) == 1:
                return dict(running)
            return json.loads((Path(path) / "state.json").read_text())

        process.kill()
        process.wait()
        env = {"PROGON_HOME": str(home), "PROGON_CONFIG": str(home / "none.toml"), "PROGON_OWNER": "o"}
        with mock.patch("progon.store.read_state", side_effect=read_state), mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["wait", run.name]), 0)
        self.assertIn("GREEN", out.getvalue())
        # Among several ids too: an old-format state that becomes `finished` on the second read is not unknown.
        other = home / "runs" / "demo-unit-20260101-000000-abcd"
        other.mkdir()
        store.write_json(other / "plan.json", {"run_id": other.name, "kind": "unit"})
        (other / "summary.txt").write_text("progon demo unit: GREEN\n")
        store.update_state(other, status="finished", exit=0)
        legacy = {"status": "running", "pid": os.getpid()}  # alive, no identity

        def read_legacy_then_finished(path):
            reads.append(path)
            if Path(path) == run and len([p for p in reads if Path(p) == run]) == 1:
                return dict(legacy)
            return json.loads((Path(path) / "state.json").read_text())

        reads.clear()
        with mock.patch("progon.store.read_state", side_effect=read_legacy_then_finished), \
                mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["wait", run.name, other.name]), 0)
        self.assertIn("all 2 ended", out.getvalue())
        reads.clear()
        with mock.patch("progon.store.read_state", side_effect=read_state):
            part = group.Part({"part": 1, "run_id": run.name, "selection_text": "./p1"}, run)
        self.assertEqual((part.status, part.code), ("finished", 0))

    def test_a_finished_run_or_a_gone_process_is_not_running(self):
        process = self.child()
        identity = self.identity(process.pid)
        process.kill()
        process.wait()
        self.record(process.pid, identity)
        self.assertEqual(orchestrate.cancel(self.run_dir), "gone")
        store.update_state(self.run_dir, status="finished")
        self.assertEqual(orchestrate.cancel(self.run_dir), "gone")


if __name__ == "__main__":
    unittest.main()


class NewRunIdTest(unittest.TestCase):
    """Runs and split groups of one project and kind made in the same second may draw the same id: runs/ and groups/
    share one space of ids (store.resolve takes an id for either), and whichever comes second takes another."""

    ID = "demo-unit-20251205-020000-%s"

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.second = time.gmtime(1764900000)  # every id drawn in the test is of this second

    @contextlib.contextmanager
    def draws(self, tokens):
        """Ids drawn in this block are of one second; their tokens are `tokens` in order, or what `tokens()` returns."""
        gmtime = time.gmtime
        token = mock.patch("progon.store.secrets.token_hex", side_effect=tokens)
        with token, mock.patch("progon.store.time.gmtime", side_effect=lambda *a: gmtime(*a) if a else self.second):
            yield

    def project(self):
        """(config, profile, adapter, selection) of a git project with a Go unit kind."""
        from progon.adapters.go import GoAdapter
        from progon.config import Config as ClientConfig
        from progon.profile import load_profile
        project = self.home / "proj"
        project.mkdir()
        (project / "a.go").write_text("package p\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            *args], check=True, capture_output=True)
        (self.home / "demo.toml").write_text('schema = 1\nroot = "proj"\n[defaults]\nadapter = "go"\n'
                                             'image = "golang:1.24"\n[kind.unit]\n')
        profile = load_profile(self.home / "demo.toml", "unit")
        adapter = GoAdapter()
        config = ClientConfig(["u@h1"], "/srv/progon", None, "agent", self.home, [], None, "environment")
        return config, profile, adapter, adapter.parse_narrowing([], profile)

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_run_prepared_under_an_id_already_taken_is_prepared_under_another(self):
        config, profile, adapter, selection = self.project()
        with self.draws(["d0d6", "d0d6", "beef"]):
            first = orchestrate.prepare(config, profile, adapter, selection, {})
            second = orchestrate.prepare(config, profile, adapter, selection, {})
        self.assertEqual((first.name, second.name), (self.ID % "d0d6", self.ID % "beef"))
        self.assertEqual(store.read_json(first / "plan.json")["run_id"], self.ID % "d0d6")
        self.assertEqual(store.read_json(second / "plan.json")["run_id"], self.ID % "beef")
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (first, second)], [0o700, 0o700])

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_run_never_takes_the_id_of_a_group(self):
        config, profile, adapter, selection = self.project()
        group = config.groups_dir / (self.ID % "d0d6")
        group.mkdir(parents=True)
        (group / "group.json").write_text('{"group_id": "%s"}' % group.name)
        with self.draws(["d0d6", "beef"]):
            run_dir = orchestrate.prepare(config, profile, adapter, selection, {})
        self.assertEqual(run_dir.name, self.ID % "beef")
        self.assertFalse((config.runs_dir / group.name).exists())
        self.assertEqual(store.resolve(config.runs_dir, config.groups_dir, group.name), ("group", group))
        self.assertEqual(store.resolve(config.runs_dir, config.groups_dir, run_dir.name), ("run", run_dir))

    def race(self, work):
        """Runs work[name]() in a thread per name, each drawing `d0d6` then its own token: the two `mkdir` of `d0d6`
        start together (a barrier in mkdir, before the real one), so a check before a mkdir that does not claim the
        id sees nothing in either. Returns ({name: result}, [errors])."""
        barrier = threading.Barrier(len(work), timeout=30)
        tokens = {name: iter(["d0d6", "%s" % (name[0] * 4)]) for name in work}
        real = Path.mkdir

        def mkdir(path, *args, **kwargs):
            if path.name == self.ID % "d0d6":
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass  # only one got here: nothing to race
            return real(path, *args, **kwargs)

        made, errors = {}, []

        def run(name):
            try:
                made[name] = work[name]()
            except BaseException as exc:  # noqa: BLE001 - reported by the test
                errors.append(exc)

        with self.draws(lambda _: next(tokens[threading.current_thread().name])), \
                mock.patch("pathlib.Path.mkdir", mkdir):
            threads = [threading.Thread(target=run, args=(name,), name=name) for name in work]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(120)
        return made, errors

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_two_runs_that_draw_one_free_id_at_once_both_get_a_directory_of_their_own(self):
        config, profile, adapter, selection = self.project()
        made, errors = self.race({name: lambda: orchestrate.prepare(config, profile, adapter, selection, {})
                                  for name in ("aaaa", "bbbb")})
        self.assertEqual(errors, [])
        ids = {path.name for path in made.values()}
        self.assertEqual(len(ids), 2)
        self.assertLessEqual(ids, {self.ID % t for t in ("d0d6", "aaaa", "bbbb")})
        for path in made.values():
            self.assertEqual(store.read_json(path / "plan.json")["run_id"], path.name)

    def test_a_run_and_a_group_that_draw_one_free_id_at_once_get_two(self):
        runs, groups = self.home / "runs", self.home / "groups"
        made, errors = self.race({
            "run": lambda: store.create_new_run_dir(runs, groups, "demo", "unit"),
            "group": lambda: store.create_new_dir(groups, runs, "demo", "unit")})
        self.assertEqual(errors, [])
        (run_id, run_dir), (group_id, group_dir) = made["run"], made["group"]
        self.assertNotEqual(run_id, group_id)
        self.assertEqual((run_dir, group_dir), (runs / run_id, groups / group_id))
        self.assertEqual({p.name for p in runs.iterdir()} & {p.name for p in groups.iterdir()}, set())
        self.assertEqual(sorted(p.name for p in runs.iterdir()), [run_id])
        self.assertEqual(sorted(p.name for p in groups.iterdir()), [group_id])

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_a_part_whose_given_id_is_taken_fails_and_leaves_the_part_there(self):
        config, profile, adapter, selection = self.project()
        part = config.runs_dir / ((self.ID % "d0d6") + "-p1")
        part.mkdir(parents=True)
        store.write_json(part / "plan.json", {"run_id": part.name})
        with self.assertRaises(FileExistsError):
            orchestrate.prepare(config, profile, adapter, selection, {}, run_id=part.name,
                                group={"id": self.ID % "d0d6", "part": 1, "parts": 2})
        self.assertEqual(store.read_json(part / "plan.json"), {"run_id": part.name})
        self.assertEqual([p.name for p in part.iterdir()], ["plan.json"])

    def test_an_entry_under_the_id_drawn_is_left_as_it_is(self):
        taken = self.home / "groups" / "demo-mutation-20251205-020000-d0d6"
        taken.mkdir(parents=True)
        (taken / "group.json").write_text("{}")
        with self.draws(["d0d6", "beef"]):
            group_id, path = store.create_new_dir(self.home / "groups", self.home / "runs", "demo", "mutation")
        self.assertEqual((group_id, path), ("demo-mutation-20251205-020000-beef", self.home / "groups" / group_id))
        self.assertTrue(path.is_dir())
        self.assertEqual([p.name for p in taken.iterdir()], ["group.json"])

    def test_when_every_id_drawn_is_taken_it_fails_without_creating_one(self):
        (self.home / "runs" / (self.ID % "d0d6")).mkdir(parents=True)
        (self.home / "groups" / (self.ID % "beef")).mkdir(parents=True)
        tokens = ["d0d6", "beef"] * (store.NEW_ID_ATTEMPTS // 2)
        with self.draws(tokens):
            with self.assertRaises(FileExistsError):
                store.create_new_run_dir(self.home / "runs", self.home / "groups", "demo", "unit")
        self.assertEqual([p.name for p in (self.home / "runs").iterdir()], [self.ID % "d0d6"])
        self.assertEqual([p.name for p in (self.home / "groups").iterdir()], [self.ID % "beef"])
