"""Run state written by several processes at once: the client that starts a background run and its supervisor."""

import json
import shutil
import subprocess
import sys
import tempfile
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

        with mock.patch.object(orchestrate.subprocess, "Popen", Supervisor):
            return orchestrate.start_background(Config(), run_dir)

    def test_a_supervisor_already_running_stays_running(self):
        self.assertEqual(self.spawn(child_first=True), 4242)
        self.assertEqual(store.read_state(self.run_dir), {"status": "running", "pid": 4242, "started": 1.0})

    def test_a_supervisor_not_yet_running_is_starting_with_its_pid(self):
        self.assertEqual(self.spawn(child_first=False), 4242)
        self.assertEqual(store.read_state(self.run_dir), {"status": "starting", "pid": 4242})


if __name__ == "__main__":
    unittest.main()
