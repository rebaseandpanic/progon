"""A whole run against a fake progon-server (protocol §3): acquire → image → upload → start → wait/live → results → release."""

import base64
import io
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import unittest
import zlib
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

from progon import archive, cli, debts, install, live, model, orchestrate, reach, resume, retention, script, sources
from progon import state, store
from progon.adapters import place
from progon.adapters.base import Export
from progon.adapters.go import GoAdapter
from progon.adapters.mutation import MutationAdapter
from progon.adapters.stryker_js import INCREMENTAL, StrykerJsAdapter
from progon.config import IDENTITY_VARIABLES, Config, load_config
from progon.errors import EXIT_GREEN, EXIT_INFRASTRUCTURE, EXIT_TESTS_FAILED, EXIT_TIMEOUT, EXIT_USAGE, ProgonError
from progon.orchestrate import CALLS_LOG, supervise
from progon.profile import load_profile
from progon.server import Interrupted
from progon.summary import verdict
from tests.test_mutation_modes import ModeCase, git
from tests.test_sources import MTIME, TREE, make_tree

ROOT = "/srv/progon"
# The keys protocol §3 allows in the runner spec of `start`.
RUNNER_KEYS = {"image", "command", "cpu", "memory_mib", "pids_limit", "environment", "network", "broker", "gateway",
               "relay", "nuget_cache", "timeout_seconds", "export_paths"}
RUNNER = {"image": "golang:1.24", "command": ["sh", "/work/repo/.progon/run.sh"], "cpu": 2, "memory_mib": 2048,
          "environment": {}, "network": "none", "broker": False, "gateway": False, "relay": False,
          "nuget_cache": False, "timeout_seconds": 60}
SPEC = {"owner": "agent", "project": "demo", "task": "progon unit demo-unit-1", "request_key": "demo-unit-1",
        "budget": {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}, "quota_wait_seconds": 0,
        "prepare_image": True, "runner": RUNNER}
PLAN = {"run_id": "demo-unit-1", "progon_version": "t", "project": "demo", "kind": "unit", "adapter": "go",
        "options": {}, "selection": {}, "selection_text": "", "interval": 15, "timeout_seconds": 60, "keep": True,
        "background": False, "baseline": False, "state": {}, "snapshot": {"repositories": [], "files": 1, "bytes": 6}}


def ok(**payload):
    return 0, json.dumps(dict(payload, ok=True)).encode(), b""


def fail(code, exit_code, details=None):
    return exit_code, json.dumps({"ok": False, "error": {"code": code, "message": "m", "details": details or {}}}).encode(), b""


def results_tar(stages, test_lines, files=None, phase="done"):
    """The tar.gz the server's `results` returns: the runner's results/ tree, with `files` (path -> bytes) added."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        for path, data in (files or {}).items():
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(data)
        (tree / "progon" / "stages.tsv").write_text("".join("\t".join(r) + "\n" for r in stages))
        (tree / "progon" / "phase.txt").write_text(phase + "\n")
        (tree / "go").mkdir()
        (tree / "go" / "test.jsonl").write_text("".join(json.dumps(l) + "\n" for l in test_lines))
        (tree / "runner.log").write_text("runner output\n")
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


GREEN_RESULTS = results_tar([("test", "start", "", "1"), ("test", "done", "0", "5")],
                            [{"Action": "pass", "Package": "p", "Test": "TestA", "Elapsed": 0}])


class Clock:
    def __init__(self):
        self.now = 5000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class CancelInPauseClock(Clock):
    """A Clock whose first sleep, a pause of the run (the quota wait's), brings SIGTERM as `progon cancel` does;
    `calls` is the number of calls `fake` had made by then."""

    def __init__(self):
        super().__init__()
        self.fake = None
        self.calls = None

    def sleep(self, seconds):
        if self.calls is None:
            self.calls = len(self.fake.calls)
            os.kill(os.getpid(), signal.SIGTERM)
        super().sleep(seconds)


class FakeServer:
    """Plays progon-server on two hosts. `replies[command]` is a reply or a list of replies used in turn."""

    def __init__(self, clock, replies):
        self.clock = clock
        self.replies = {k: list(v) if isinstance(v, list) else [v] for k, v in replies.items()}
        self.calls = []
        self.stdin = {}
        self.bodies = {}  # every body sent, per command, in order
        self.argvs = []  # every command line, in order
        self.records = []  # (host, command, argv, stdin) of every call, each written in one step
        self.on_wait = None
        self.argv_of_release = []

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        command = argv[2]
        data = None if stdin is None else stdin if isinstance(stdin, bytes) else stdin.read()
        self.records.append((host, command, list(argv), data))
        self.calls.append((host, command))
        self.argvs.append(list(argv))
        if command == "release":
            self.argv_of_release.append(list(argv))
        if data is not None:
            self.stdin[command] = data
            self.bodies.setdefault(command, []).append(data)
        if command == "status":
            room = {"h1": {"cpu": 8, "memory_mib": 16384, "disk_mib": 100000},
                    "h2": {"cpu": 8, "memory_mib": 8192, "disk_mib": 100000}}[host.split("@")[-1]]
            reply = self.replies.get("status", [ok(room=room, active_grants=0, own=[])])
        elif command in self.replies:
            reply = self.replies[command]
        else:  # a command this server does not describe: refused as an older server refuses one it does not know
            reply = [(2, json.dumps({"ok": False, "error": {"code": "invalid_arguments",
                                                            "message": "invalid choice: %r" % command}}).encode(),
                      b"")]
        code, out, err = reply.pop(0) if len(reply) > 1 else reply[0]
        if command == "wait":
            self.clock.now += int(argv[argv.index("--seconds") + 1])
            if self.on_wait:
                self.on_wait()
        if stdout is not None:
            stdout.write(out)
            out = b""
        return code, out, err

    def commands(self):
        return [c for _, c in self.calls]

    def wait_seconds(self):
        """The --seconds of each wait, in order."""
        return [argv[argv.index("--seconds") + 1] for argv in self.argvs if argv[2] == "wait"]


def default_replies():
    return {"acquire": ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1", activation_deadline="d"),
            "image": ok(image_id="sha256:1", pulled=True), "upload": ok(files=1, bytes=6),
            "start": ok(container_id="c-1", started_at="s", lease_deadline="l"),
            "wait": [ok(state="running"), ok(state="exited", exit_code=0, oom_killed=False, finished_at="f")],
            "live": ok(state={}, files={}), "diagnostics": ok(events=[], refusal_digest={"groups": [], "dropped": 0}),
            "results": (0, GREEN_RESULTS, b""), "stop": ok(stopped=True), "release": ok(state="released")}


def reporting_replies(**overrides):
    """default_replies() of a server that takes `report` and answers `stats` (and reads the token from stdin)."""
    replies = default_replies()
    replies["acquire"] = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1", activation_deadline="d",
                            features=["export_paths", "token_stdin", "report", "stats"])
    replies["report"] = ok(grant_id="g-1", at="2027-01-15T08:00:00Z", oseq=1, changed=True)
    replies["stats"] = ok(format=1)
    replies.update(overrides)
    return replies


class FakeServerTest(unittest.TestCase):
    """The double of the server: by default an older one, without `report` and `stats`; `reporting_replies` has them."""

    def test_a_command_it_does_not_describe_is_refused_and_the_reporting_mode_answers_it(self):
        argv = ["python3", ROOT + "/progon-server.pyz", "report", "--protocol", "1"]
        for command in ("report", "stats"):
            with self.subTest(command=command):
                code, out, _ = FakeServer(Clock(), default_replies()).run("u@h1", argv[:2] + [command] + argv[3:])
                self.assertEqual((code, json.loads(out)["error"]["code"]), (2, "invalid_arguments"))
                code, out, _ = FakeServer(Clock(), reporting_replies()).run("u@h1", argv[:2] + [command] + argv[3:])
                self.assertEqual((code, json.loads(out)["ok"]), (0, True))
        self.assertNotIn("report", json.loads(default_replies()["acquire"][1]).get("features") or [])


class RunFlowCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.run_dir = self.home / "runs" / "demo-unit-1"
        (self.run_dir / "src").mkdir(parents=True)
        (self.run_dir / "src" / "a.go").write_text("package p\n")
        store.write_json(self.run_dir / "plan.json", PLAN)
        store.write_json(self.run_dir / "run.json", SPEC)
        self.config = Config(["u@h1", "u@h2"], ROOT, None, "agent", self.home, [], None, "environment")
        self.clock = Clock()
        self.lines = []
        self.previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def run_with(self, fake, spec=None):
        if spec is not None:
            store.write_json(self.run_dir / "run.json", spec)
        code = supervise(self.config, self.run_dir, lambda line, final=False: self.lines.append(line),
                         transport=fake, clock=self.clock)
        for sig, handler in self.previous.items():
            self.assertIs(signal.getsignal(sig), handler)
        return code, model.read_report(self.run_dir / "report.json")

    def failed(self, report):
        return next(s for s in report["stages"] if s["status"] == "fail")


class RunFlowTest(RunFlowCase):
    def test_unreadable_checkpoint_does_not_prevent_runner_start(self):
        image = "sha256:" + "a" * 64
        retry = {"source": "retry", "fresh": False, "files": ["checkpoint.json"], "room": 1024}
        store.write_json(self.run_dir / "plan.json", dict(PLAN, resume=retry))
        previous = self.run_dir.parent / "previous"
        retained = previous / "results" / resume.DIRECTORY
        retained.mkdir(parents=True)
        (retained / "checkpoint.json").symlink_to("missing-checkpoint")
        model.write_report(previous / "report.json", model.new_report({
            "resume": {"key": [retry["source"], image], "measured": 1},
        }))
        fake = FakeServer(self.clock, dict(default_replies(), image=ok(image_id=image, pulled=True)))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("start", fake.commands())
        self.assertFalse(report["meta"].get("resume_restored"))
        self.assertNotIn(".progon-run/resume/checkpoint.json", archive_members(fake.stdin["upload"]))
        reason = resume.UnreadableCheckpoint().reason
        self.assertTrue(reason)
        self.assertEqual(sum(reason in line for line in self.lines), 1)

    def test_green_run_follows_the_protocol_and_releases(self):
        shutil.rmtree(self.run_dir / "src")
        make_tree(str(self.run_dir / "src"))  # the reference src/ of the archive's literal members
        fake = FakeServer(self.clock, default_replies())
        code, report = self.run_with(fake)
        self.assertEqual(archive_members(fake.stdin["upload"]), REFERENCE_MEMBERS)  # an older server's upload
        self.assertFalse([c for c in fake.commands() if c.startswith("source-")])
        self.assertEqual(code, EXIT_GREEN)
        on_vm = [c for h, c in fake.calls if h == "u@h1"]
        self.assertEqual([c for c in on_vm if c not in ("live", "diagnostics", "wait")],
                         ["status", "acquire", "image", "upload", "start", "results", "release"])
        self.assertNotIn("acquire", [c for h, c in fake.calls if h == "u@h2"])  # vm1 has the most memory room
        self.assertEqual((report["meta"]["vm"], report["meta"]["grant_id"], report["meta"]["cleanup"]),
                         ("vm1", "g-1", "released"))
        state = store.read_state(self.run_dir)  # what `progon status` names the run's VM and grant from
        self.assertEqual((state["vm"], state["grant_id"]), ("vm1", "g-1"))
        self.assertEqual((state.get("vm_host"), report["meta"].get("vm_host")), ("h1", "h1"))
        self.assertTrue(any("on vm1 (h1), grant g-1" in line for line in self.lines))
        self.assertIn("vm1 (h1)", (self.run_dir / "summary.txt").read_text())

    def test_results_that_arrived_whole_record_what_they_took_before_they_are_removed(self):
        # (progon-264) the next run of the project and kind asks room for as much (retention.ensure_room)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, keep=False))
        code, _ = self.run_with(FakeServer(self.clock, default_replies()))
        self.assertEqual(code, EXIT_GREEN)
        self.assertFalse((self.run_dir / "results").exists())  # a green run's raw results are gone; the figure stays
        self.assertGreater(store.read_state(self.run_dir)["results_disk_bytes"], 0)

    def test_results_that_did_not_arrive_record_nothing(self):
        replies = default_replies()
        replies["results"] = fail("results_unavailable", 4)
        self.run_with(FakeServer(self.clock, replies))
        self.assertNotIn("results_disk_bytes", store.read_state(self.run_dir))

    def test_both_archives_are_made_in_the_run_directory(self):
        # (progon-264) on the cache's disk, which the free-space check asked room of
        made = []
        real = orchestrate.tempfile.TemporaryFile

        def temporary(*args, **kwargs):
            made.append(kwargs.get("dir"))
            return real(*args, **kwargs)
        with mock.patch.object(orchestrate.tempfile, "TemporaryFile", side_effect=temporary):
            self.run_with(FakeServer(self.clock, default_replies()))
        self.assertEqual(made, [self.run_dir, self.run_dir])

    def test_a_full_disk_while_the_results_are_unpacked_is_one_line(self):
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=OSError(28, "No space left on device")):
            code, report = self.run_with(FakeServer(self.clock, default_replies()))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        failed = self.failed(report)
        self.assertEqual(failed["name"], "collection")
        self.assertRegex(failed["reason"], r"^results: no space left on the disk of %s \(.+ free\): free space, or "
                                           r"remove older runs with progon clean --days N" % re.escape(str(self.run_dir)))
        self.assertNotIn("results_disk_bytes", store.read_state(self.run_dir))

    def test_a_full_disk_collecting_the_results_of_a_timed_out_run_is_said_beside_the_timeout(self):
        replies = default_replies()
        replies["wait"] = ok(state="running")
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=OSError(28, "No space left on device")):
            code, report = self.run_with(FakeServer(self.clock, replies))
        self.assertEqual(code, EXIT_TIMEOUT)
        self.assertTrue(self.failed(report).get("timeout"))
        self.assertTrue(any(w.startswith("results: no space left on the disk of ")
                            for w in report["meta"].get("warnings", [])), report["meta"].get("warnings"))

    def test_a_quota_wait_shows_in_the_live_lines(self):
        store.write_json(self.run_dir / "plan.json", dict(PLAN, interval=0))  # every heartbeat prints
        refused = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "retryable": True})
        replies = default_replies()
        replies["acquire"] = [refused, refused, default_replies()["acquire"]]  # both VMs busy in the first round
        fake = FakeServer(self.clock, replies)
        code, _ = self.run_with(fake, dict(SPEC, quota_wait_seconds=600))
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands().count("acquire"), 3)
        self.assertTrue([line for line in self.lines if line.startswith("running: ") and "waiting for a grant" in line],
                        self.lines)

    def test_an_acquire_ended_by_a_server_error_fails_the_quota_stage_with_its_code(self):
        replies = default_replies()
        replies["acquire"] = fail("invalid_arguments", 2)
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "quota")
        self.assertIn("invalid_arguments", stage["reason"])
        self.assertNotIn("release", fake.commands())

    def broker_run(self, diagnostics):
        replies = default_replies()
        replies["diagnostics"] = diagnostics
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, runner=dict(RUNNER, broker=True, network="grant")))
        return fake, code, report

    def test_a_green_broker_run_whose_diagnostics_were_not_read_after_the_release_fails_collection(self):
        plain = ok(events=[], refusal_digest={"groups": [], "dropped": 0})
        fake, code, report = self.broker_run([plain, fail("internal_error", 1)])  # the live read answers, the last not
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "collection")
        self.assertTrue(stage["reason"].startswith("the grant diagnostics were not read after the release "
                                                   "(internal_error)"), stage["reason"])
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])

    def test_a_green_broker_run_whose_diagnostics_could_not_be_kept_fails_collection(self):
        (self.run_dir / "server" / "diagnostics.json").mkdir(parents=True)  # where they go: kept nowhere
        fake, code, report = self.broker_run(ok(events=[], refusal_digest={"groups": [], "dropped": 0}))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "collection")
        self.assertTrue(stage["reason"].startswith("the grant diagnostics were not read after the release "
                                                   "(IsADirectoryError)"), stage["reason"])
        self.assertIn("release", fake.commands())
        self.assertEqual(report["meta"]["cleanup"], "released")

    def test_a_release_refused_for_now_is_asked_again_with_the_same_credential_and_the_green_run_stays_green(self):
        replies = default_replies()
        replies["release"] = [fail("preparation_busy", 10), fail("cleanup_pending", 10, {"cause": "cleanup_running"}),
                              ok(state="released")]
        fake = FakeServer(self.clock, replies)
        credentials = []
        run = fake.run

        def recording(host, argv, **kwargs):
            if argv[2] == "release":
                credentials.append((host, argv[argv.index("--grant") + 1], argv[argv.index("--token") + 1]))
            return run(host, argv, **kwargs)

        fake.run = recording
        code, report = self.run_with(fake)
        self.assertEqual((code, verdict(report)[1]), (EXIT_GREEN, "GREEN"))
        self.assertEqual(credentials, [("u@h1", "g-1", "tok-SECRET-1")] * 3)
        self.assertEqual(report["meta"]["cleanup"], "released")
        self.assertFalse([s for s in report["stages"] if s["name"] == "release"])

    def test_a_retry_notice_that_cannot_be_printed_does_not_stop_the_release(self):
        replies = default_replies()
        replies["release"] = [fail("cleanup_pending", 10, {"cause": "cleanup_running"}), ok(state="released")]
        fake = FakeServer(self.clock, replies)

        def emit(line, final=False):
            if line.startswith("release:"):
                raise OSError(28, "No space left on device")  # a background run's progress.log on a full disk
        code = supervise(self.config, self.run_dir, emit, transport=fake, clock=self.clock)
        report = model.read_report(self.run_dir / "report.json")
        self.assertEqual((code, report["meta"]["cleanup"]), (EXIT_GREEN, "released"))
        self.assertEqual([c for c in fake.commands() if c == "release"], ["release", "release"])

    def release_failed(self, reply):
        replies = default_replies()
        replies["release"] = reply
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(self.failed(report)["name"], "release")
        self.assertIn(json.loads(reply[1])["error"]["code"], self.failed(report)["reason"])
        return fake

    def test_a_release_still_refused_for_now_at_the_bound_fails_the_run(self):
        fake = self.release_failed(fail("preparation_pending", 10))
        self.assertGreater(fake.commands().count("release"), 1)

    def test_a_release_refused_for_good_is_not_asked_again(self):
        fake = self.release_failed(fail("docker_error", 12))
        self.assertEqual(fake.commands().count("release"), 1)

    def test_a_grant_left_unreleased_is_released_by_the_next_run_before_it_asks_for_one(self):
        # the first run's release gets no answer; the next run here releases that grant with its token first
        replies = default_replies()
        replies["release"] = (255, b"", b"ssh: connect to host h1 port 22: Connection timed out")
        code, report = self.run_with(FakeServer(self.clock, replies))
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "release"))
        self.assertIn("g-1", self.failed(report)["reason"])
        replies = default_replies()
        replies["acquire"] = ok(grant_id="g-2", token="tok-2", workdir=ROOT + "/runs/g-2", activation_deadline="d")
        room = {"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}
        replies["status"] = [ok(room=room, active_grants=1, own=[{"grant_id": "g-1", "state": "running"}]),
                             ok(room=room, active_grants=0, own=[])]
        later = FakeServer(self.clock, replies)
        code, _ = self.run_with(later)
        self.assertEqual(code, EXIT_GREEN)
        first = later.commands().index("acquire")
        self.assertIn("release", later.commands()[:first])  # the old grant, before the new one is asked for
        self.assertIn("tok-SECRET-1", " ".join(later.argv_of_release[0]))

    def test_start_gets_the_runner_spec_and_upload_the_snapshot(self):
        fake = FakeServer(self.clock, default_replies())
        self.run_with(fake)
        runner = json.loads(fake.stdin["start"])
        self.assertLessEqual(set(runner), RUNNER_KEYS)
        self.assertEqual(runner, RUNNER)
        with tarfile.open(fileobj=io.BytesIO(fake.stdin["upload"]), mode="r:gz") as tar:
            self.assertEqual(tar.getnames(), ["a.go"])

    def test_results_land_in_the_run_directory(self):
        fake = FakeServer(self.clock, default_replies())
        self.run_with(fake)
        self.assertEqual((self.run_dir / "results" / "runner.log").read_text(), "runner output\n")

    def test_completed_runner_stages_are_recorded_and_the_open_stage_names_the_failure(self):
        test = {"Action": "pass", "Package": "p", "Test": "TestA"}
        stages = [("prepare", "ok", "0", "1"), ("test", "done", "0", "2"), ("finalize", "start", "", "3")]
        replies = dict(default_replies(), results=(0, results_tar(stages, [test], phase="finalize"), b""),
                       wait=ok(state="exited", exit_code=137))
        code, report = self.run_with(FakeServer(self.clock, replies))

        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        reported = [(s["name"], s["status"]) for s in report["stages"]]
        self.assertIn(("prepare", "ok"), reported)
        self.assertIn(("test", "ok"), reported)
        self.assertNotIn(("finalize", "ok"), reported)
        self.assertEqual(self.failed(report)["name"], "finalize")
        self.assertEqual(report["results"]["tests"][0]["status"], model.PASSED)

    def test_a_runner_failure_points_to_a_log_only_if_it_arrived(self):
        for log in (None, b"unable to create the fixture\n"):
            with self.subTest(log=log):
                self.setUp()
                stages = [("prepare", "fail", "3", "1")]
                files = {"progon/prepare.log": log} if log is not None else {}
                reply = results_tar(stages, [], files, phase="prepare")
                replies = dict(default_replies(), results=(0, reply, b""),
                               wait=ok(state="exited", exit_code=script.STAGE_FAILED_EXIT))
                code, report = self.run_with(FakeServer(self.clock, replies))

                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                stage = self.failed(report)
                self.assertEqual(stage["name"], "prepare")
                expected = str(self.run_dir / "results" / "progon" / "prepare.log") if log is not None else None
                self.assertEqual(stage.get("log"), expected)

    def test_a_runner_that_never_started_leaves_its_container_log(self):
        replies = dict(default_replies(), results=(0, results_tar([], [], phase=""), b""),
                       wait=ok(state="exited", exit_code=126))
        code, report = self.run_with(FakeServer(self.clock, replies))

        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "image")
        self.assertEqual(Path(stage["log"]).read_text(), "runner output\n")

    def test_the_tests_policy_controls_the_saved_tests_and_verdict(self):
        store.write_json(self.run_dir / "plan.json", dict(PLAN, tests_policy={"ignore": ["TestPrecondition"]}))
        events = [{"Action": "pass", "Package": "p", "Test": "TestA"},
                  {"Action": "fail", "Package": "p", "Test": "TestPrecondition"}]
        staged = results_tar([("test", "done", "1", "1")], events)
        replies = dict(default_replies(), results=(0, staged, b""), wait=ok(state="exited", exit_code=1))
        code, report = self.run_with(FakeServer(self.clock, replies))

        self.assertEqual(report["meta"]["ignored_tests"], 1)
        self.assertEqual([(t["name"], t["status"]) for t in report["results"]["tests"]], [("TestA", model.PASSED)])
        self.assertEqual(code, EXIT_INFRASTRUCTURE)  # a non-zero test exit still needs a reported failure

    def test_an_unreadable_report_is_a_collection_failure(self):
        store.write_json(self.run_dir / "plan.json", dict(PLAN, adapter="shell", options={"junit": ["artifacts/*.xml"]}))
        files = {"shell/shell.tsv": b"check.sh\t0\t1\t1\n",
                 "shell/junit.tsv": b"1\tartifacts/bad.xml\n",
                 "shell/junit/1.xml": b"<testsuite"}
        staged = results_tar([("test", "done", "0", "1")], [], files)
        replies = dict(default_replies(), results=(0, staged, b""))
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)

        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "collection"))
        self.assertIn("artifacts/bad.xml", self.failed(report)["reason"])
        self.assertEqual(report["results"]["tests"], [])
        self.assertIn("release", fake.commands())

    def test_a_failed_start_still_releases_the_grant(self):
        replies = default_replies()
        replies["start"] = fail("invalid_spec", 4, {"key": "relay"})
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(self.failed(report)["name"], "quota")
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])  # the final diagnostics follow the release
        self.assertNotIn("wait", fake.commands())

    def test_the_run_starts_from_the_image_the_server_answered_and_reports_its_digest(self):
        from progon.summary import summary_lines
        image = "sha256:" + "a" * 64
        cases = [  # (reply, digest in report.json, what the summary's image line holds)
            (ok(image_id=image, pulled=True, refreshed=True, repo_digest="golang@sha256:" + "b" * 64,
                checked_at="2026-11-29T10:00:00+00:00"), "golang@sha256:" + "b" * 64, ["sha256:bbbbbbbbbbbb", "updated"]),
            (ok(image_id=image, pulled=False, refreshed=False, repo_digest="golang@sha256:" + "b" * 64,
                checked_at="2026-11-29T10:00:00+00:00"), "golang@sha256:" + "b" * 64, ["sha256:bbbbbbbbbbbb"]),
            # the registry could not be asked: the VM's image ran, and its digest is the one shown
            (ok(image_id=image, pulled=False, refreshed=False, repo_digest="golang@sha256:" + "c" * 64,
                checked_at="2026-11-28T10:00:00+00:00", check_failed="registry_unreachable"),
             "golang@sha256:" + "c" * 64, ["sha256:cccccccccccc", "registry_unreachable"])]
        for reply, digest, shown in cases:
            with self.subTest(reply=reply):
                replies = default_replies()
                replies["image"] = reply
                fake = FakeServer(self.clock, replies)
                code, report = self.run_with(fake)
                self.assertEqual(code, EXIT_GREEN)
                # the run's image is the one the server answered, by its id, not the tag another grant may move
                self.assertEqual(json.loads(fake.stdin["start"])["image"], image)
                meta = report["meta"]["image"]
                self.assertEqual((meta["reference"], meta["id"], meta["digest"], meta["refreshed"], meta["checked_at"]),
                                 ("golang:1.24", image, digest, json.loads(reply[1])["refreshed"],
                                  json.loads(reply[1])["checked_at"]))
                self.assertEqual(meta.get("check_failed"), json.loads(reply[1]).get("check_failed"))
                line = [l for l in summary_lines(report)[0] if l.startswith("image: ")]
                self.assertEqual(len(line), 1)
                # the summary written for the run, and the live line of the image step, say it too
                self.assertIn(line[0], (self.run_dir / "summary.txt").read_text().splitlines())
                self.assertIn(line[0], self.lines)
                for part in shown:
                    self.assertIn(part, line[0])
                self.assertEqual("updated" in line[0], bool(meta["refreshed"]))

    def test_a_server_before_digests(self):
        from progon.summary import summary_lines
        fake = FakeServer(self.clock, default_replies())  # image_id only, and not a full id
        code, report = self.run_with(fake)
        self.assertEqual(json.loads(fake.stdin["start"])["image"], "golang:1.24")
        self.assertEqual((report["meta"]["image"]["digest"], report["meta"]["image"]["id"]), (None, "sha256:1"))
        [line] = [l for l in summary_lines(report)[0] if l.startswith("image: ")]
        self.assertIn("golang:1.24", line)
        self.assertIn("sha256:1", line)
        # an older server's full id: the run starts from it all the same
        replies = default_replies()
        replies["image"] = ok(image_id="sha256:" + "d" * 64, pulled=False)
        fake = FakeServer(self.clock, replies)
        self.run_with(fake)
        self.assertEqual(json.loads(fake.stdin["start"])["image"], "sha256:" + "d" * 64)

    def test_a_setup_build_runs_from_the_image_it_built_and_names_the_bases_digest(self):
        replies = default_replies()
        replies["image"] = ok(image_id="sha256:" + "e" * 64, image_tag="pg-g-1/build:x", built=True, pulled=False,
                              refreshed=False, repo_digest="golang@sha256:" + "b" * 64,
                              checked_at="2026-11-29T10:00:00+00:00")
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, image_setup=["apt-get install -y make"]))
        self.assertEqual(json.loads(fake.stdin["start"])["image"], "pg-g-1/build:x")
        self.assertEqual(report["meta"]["image"]["digest"], "golang@sha256:" + "b" * 64)

    def test_a_build_reply_without_its_image_tag_fails_the_image_stage_and_releases(self):
        replies = default_replies()
        replies["image"] = ok(image_id="sha256:1")  # a build must name the image it made
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, image_setup=["apt-get install -y make"]))
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "image"))
        self.assertIn("release", fake.commands())
        self.assertNotIn("start", fake.commands())

    def test_an_unexpected_error_during_the_run_still_ends_it_with_a_report_and_releases_the_grant(self):
        class Crashing(FakeServer):
            def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
                if argv[2] == "start":
                    self.calls.append((host, "start"))
                    raise RuntimeError("a defect")
                return super().run(host, argv, stdin, stdout, timeout, interrupt)

        fake = Crashing(self.clock, default_replies())
        code, report = self.run_with(fake)
        failed = self.failed(report)
        self.assertEqual((code, failed["name"]), (EXIT_INFRASTRUCTURE, "server"))
        self.assertIn("RuntimeError: a defect", failed["reason"])
        self.assertEqual(store.read_state(self.run_dir)["status"], "finished")
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])

    def test_an_error_while_finishing_still_ends_the_run_finished_with_a_report(self):
        with mock.patch("progon.orchestrate._keep_state", side_effect=RuntimeError("a defect")):
            code, report = self.run_with(FakeServer(self.clock, default_replies()))
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "collection"))
        self.assertEqual(store.read_state(self.run_dir)["status"], "finished")
        self.assertTrue((self.run_dir / "summary.txt").is_file())

    def test_a_call_log_that_cannot_be_written_neither_loses_the_grant_nor_fails_the_run(self):
        (self.run_dir / CALLS_LOG).mkdir(parents=True)  # every write fails, the one of `acquire: ok` too
        fake = FakeServer(self.clock, default_replies())
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])

    def test_a_summary_that_cannot_be_printed_still_leaves_the_run_finished(self):
        def emit(line, final=False):
            if final:
                raise OSError(28, "No space left on device")
        code = supervise(self.config, self.run_dir, emit, transport=FakeServer(self.clock, default_replies()),
                         clock=self.clock)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(store.read_state(self.run_dir)["status"], "finished")

    def test_an_error_right_after_the_acquire_still_releases_the_grant(self):
        fake = FakeServer(self.clock, default_replies())
        update = store.update_state

        def failing(run_dir, **fields):
            if "grant_id" in fields:
                raise OSError(5, "Input/output error")  # a full disk is not one: the run goes on (progon-343)
            return update(run_dir, **fields)

        with mock.patch("progon.orchestrate.store.update_state", side_effect=failing):
            code, report = self.run_with(fake)
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "server"))
        self.assertRegex(self.failed(report)["reason"], r"^progon internal error during the run: OSError: ")
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])
        self.assertNotIn("image", fake.commands())

    def test_a_missing_image_fails_the_image_stage(self):
        replies = default_replies()
        replies["image"] = fail("image_pull_failed", 12)
        code, report = self.run_with(FakeServer(self.clock, replies))
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "image"))

    def test_an_uncached_image_at_start_is_the_image_stage_with_advice(self):
        # With prepare_image = false the server refuses `start` with image_missing (exit 4).
        replies = default_replies()
        replies["start"] = fail("image_missing", 4, {"image": "golang:1.24"})
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, prepare_image=False))
        stage = self.failed(report)
        self.assertEqual((code, stage["name"]), (EXIT_INFRASTRUCTURE, "image"))
        self.assertTrue(stage["reason"].startswith("vm1 start: image_missing ("), stage["reason"])
        self.assertIn("drop that line to let the VM pull it", stage["reason"])
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])  # the final diagnostics follow the release

    def test_a_netrc_kind_sends_the_file_with_secret_between_upload_and_start_and_keeps_it_nowhere(self):
        netrc = self.home / "netrc"
        netrc.write_bytes(b"machine git.example login bot password NETRC-SECRET-1\n")
        fake = FakeServer(self.clock, dict(default_replies(), secret=ok(kind="netrc")))
        code, _ = self.run_with(fake, dict(SPEC, netrc_file=str(netrc)))
        self.assertEqual(code, EXIT_GREEN)
        on_vm = [c for h, c in fake.calls if h == "u@h1" and c not in ("live", "diagnostics", "wait")]
        self.assertEqual(on_vm, ["status", "acquire", "image", "upload", "secret", "start", "results", "release"])
        self.assertEqual(fake.stdin["secret"], netrc.read_bytes())
        for path in self.run_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"NETRC-SECRET-1", path.read_bytes(), path)
        self.assertNotIn("NETRC-SECRET-1", "\n".join(self.lines))

    def test_a_netrc_file_gone_since_preparation_fails_as_configuration_before_any_vm_contact(self):
        fake = FakeServer(self.clock, default_replies())
        code, report = self.run_with(fake, dict(SPEC, netrc_file=str(self.home / "absent")))
        stage = self.failed(report)
        self.assertEqual((code, stage["name"]), (EXIT_USAGE, "config"))
        self.assertIn("run.netrc_file %s cannot be read" % (self.home / "absent"), stage["reason"])
        self.assertEqual(fake.calls, [])

    def test_without_netrc_no_secret_call(self):
        fake = FakeServer(self.clock, default_replies())
        self.run_with(fake)
        self.assertNotIn("secret", fake.commands())

    def test_without_prepare_image_no_image_call(self):
        fake = FakeServer(self.clock, default_replies())
        self.run_with(fake, dict(SPEC, prepare_image=False))
        self.assertNotIn("image", fake.commands())

    def test_run_timeout_stops_the_runner_and_exits_three(self):
        replies = default_replies()
        replies["wait"] = ok(state="running")
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_TIMEOUT)
        self.assertTrue(self.failed(report).get("timeout"))
        commands = fake.commands()
        self.assertLess(commands.index("stop"), commands.index("results"))
        self.assertEqual(commands[-2:], ["release", "diagnostics"])  # the final diagnostics follow the release

    def test_cancel_stops_the_runner_and_releases(self):
        replies = default_replies()
        replies["wait"] = ok(state="running")
        fake = FakeServer(self.clock, replies)
        fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
        code, report = self.run_with(fake)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        # one wait of the loop, then the stop and a wait of 0 s for the container's end
        self.assertEqual(fake.wait_seconds()[1:], ["0"])
        self.assertEqual(len(fake.wait_seconds()), 2)
        self.assertLess(fake.commands().index("stop"), len(fake.commands()) - fake.commands()[::-1].index("wait"))
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])  # the final diagnostics follow the release

    def test_a_run_cancelled_before_it_started_ends_cancelled_without_a_vm(self):
        # a part of a group stopped before it was started (cli._run_split): no VM, no debt sweep, a cancelled report
        fake = FakeServer(self.clock, default_replies())
        self.config.hosts = []  # not even configured: none is asked
        RecordingThread.made = []
        with mock.patch("progon.debts.settle") as settled, \
                mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=RecordingThread)):
            code = supervise(self.config, self.run_dir, lambda line, final=False: self.lines.append(line),
                             transport=fake, clock=self.clock, cancelled=True)
        self.assertNotIn("progon-report", [thread.name for thread in RecordingThread.made])  # no grant: no sender
        report = model.read_report(self.run_dir / "report.json")
        self.assertEqual((code, verdict(report)), (EXIT_INFRASTRUCTURE, (EXIT_INFRASTRUCTURE, "CANCELLED")))
        failed = self.failed(report)
        self.assertEqual(failed["name"], "quota")  # before any grant: the stage it waited in
        self.assertTrue(str(failed["log"]).endswith(CALLS_LOG))
        self.assertEqual((fake.calls, settled.call_count), ([], 0))
        self.assertEqual(store.read_state(self.run_dir)["status"], "finished")
        for sig, handler in self.previous.items():
            self.assertIs(signal.getsignal(sig), handler)

    def test_no_capacity_is_the_quota_stage_without_a_grant(self):
        replies = default_replies()
        replies["status"] = ok(room={"cpu": 1, "memory_mib": 512, "disk_mib": 100000}, active_grants=3, own=[])
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake)
        stage = self.failed(report)
        self.assertEqual((code, stage["name"]), (EXIT_INFRASTRUCTURE, "quota"))
        self.assertTrue(stage["reason"].startswith("refused: insufficient_capacity"))
        self.assertNotIn("acquire", fake.commands())
        self.assertNotIn("release", fake.commands())
        self.assertTrue(str(stage["log"]).endswith(CALLS_LOG))

    def test_a_budget_above_the_vm_capacity_says_waiting_cannot_help(self):
        replies = default_replies()
        replies["status"] = ok(room={"cpu": 1, "memory_mib": 512, "disk_mib": 100000}, active_grants=0, own=[],
                               capacity={"cpu": 1.5, "memory_mib": 12288, "disk_mib": 100000})
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, quota_wait_seconds=600))
        stage = self.failed(report)
        self.assertEqual((code, stage["name"]), (EXIT_INFRASTRUCTURE, "quota"))
        self.assertEqual(stage["reason"], "refused: insufficient_capacity (vm1: exceeds_static_cap, vm2: "
                                          "exceeds_static_cap); waiting cannot help, the budget is not below what "
                                          "the VM can ever grant (total minus reserves: vm1 cpu 1.5, vm2 cpu 1.5); "
                                          "lower cpu, memory_mib or disk_gib in the profile, or pass "
                                          "--cpu/--memory-mib")
        self.assertNotIn("acquire", fake.commands())

    def test_client_outdated_is_a_configuration_error_with_the_advice_of_the_check_before_the_run(self):
        # The refusal the check before the run did not see (that VM was backed off, or changed since): exit 64 as
        # there, with the same advice for how progon is installed, or for a VM whose protocol is older.
        def refusing(protocol):
            replies = default_replies()
            replies["status"] = fail("client_outdated", 4, {"server_protocol": protocol, "client_version": None,
                                                            "client_path": ROOT + "/dist/progon.pyz"})
            return FakeServer(self.clock, replies)

        for installation, protocol, ending in (
                (install.Installation(install.PACKAGE, "/env/progon", "pipx", ["pipx", "upgrade", "progon"]), 2,
                 "upgrade: pipx upgrade progon"),
                (install.Installation(install.PYZ, "/home/u/bin/progon"), 2, "update with: progon update"),
                (install.Installation(install.CHECKOUT, "/src/progon"), 2, "update with: git -C /src/progon pull"),
                (install.Installation(install.PYZ, "/home/u/bin/progon"), 0, "that VM needs a newer progon-server")):
            with self.subTest(kind=installation.kind, protocol=protocol), \
                    mock.patch("progon.cli.installation", return_value=installation):
                code, report = self.run_with(refusing(protocol))
                stage = self.failed(report)
                self.assertEqual((code, stage["name"]), (EXIT_USAGE, "config"))
                self.assertTrue(stage["reason"].endswith(ending), stage["reason"])

    def test_the_token_never_reaches_the_run_directory(self):
        self.run_with(FakeServer(self.clock, default_replies()))
        for path in self.run_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET", path.read_bytes(), path)


# 2026-11-16T11:52:00Z and on: the runner's stage epochs and the broker's refusal times share the VM's clock.
T0 = 1794829920
STAGED_RESULTS = results_tar([("preparation", "start", "", str(T0)), ("preparation", "ok", "0", str(T0 + 10)),
                              ("test", "start", "", str(T0 + 10)), ("test", "done", "0", str(T0 + 20))],
                             [{"Action": "pass", "Package": "p", "Test": "TestA", "Elapsed": 0}])
HOST_NETWORK = {"at": "2026-11-16T11:52:15+00:00", "kind": "broker_refusal", "code": "unsafe_network",
                "http_status": 403, "message": "POST /containers/create: Host networking is forbidden"}
PULL_FIRST = {"at": "2026-11-16T11:52:05+00:00", "kind": "broker_refusal", "code": "not_found", "http_status": 404,
              "message": "POST /containers/create: No such image: alpine:3.20"}
# A server that keeps a refusal's details: the start of a container (its full id in the route) over the grant's budget.
OVER_BUDGET = {"at": "2026-11-16T11:52:15+00:00", "kind": "broker_refusal", "code": "budget_exceeded",
               "http_status": 403,
               "message": "POST /containers/%s/start: The grant's containers would exceed its CPU or memory" % ("e6" * 32),
               "details": {"limit_cpu": 2.0, "limit_memory_bytes": 2147483648, "requested_cpu": 1.0,
                           "requested_memory_bytes": 536870912, "used_cpu": 1.5, "used_memory_bytes": 1879048192}}
OVER_BUDGET_NUMBERS = ("(limit_cpu=2.0, limit_memory_bytes=2147483648, requested_cpu=1.0, "
                       "requested_memory_bytes=536870912, used_cpu=1.5, used_memory_bytes=1879048192)")


# The runner's CPU journal: 20 s of tests, 80 of 200 periods held at the limit for 6 s.
CPU_JOURNAL = ("cgroup\tv2\n"
               "phase\ttest\tbegin\t1700000000\t0\t0\t0\t0\t0\t0\n"
               "phase\ttest\tend\t1700000020\t9000000\t200\t80\t6000000\t4000000\t2000000\n"
               "final\t1700000021\t9100000\t210\t80\t6000000\t4000000\t2000000\n").encode()


IMAGE_ID = "sha256:" + "c" * 64
FINAL_TREE, BASE_TREE = "sha256:" + "1" * 64, "sha256:" + "2" * 64
LONG_LOG = bytes(range(256)) * (4 * 4096 + 1)  # a snapshot longer than one `--log` answer (4 MiB)


def poll(state="running", need=(), current=None, log=b"", at=0, outcome=None):
    reply = {"stage_id": "s-1", "state": state, "need": list(need), "current": current,
             "log": {"offset": at, "data_b64": base64.b64encode(log).decode()}}
    if outcome is not None:
        reply["outcome"] = outcome
    return reply


class ImageStageServer(FakeServer):
    """FakeServer with `image-build`: `polls` answered in turn, each taking `poll_seconds` of the clock (a poll
    `("reset", s)` fails as SSH does after s seconds, `("hang",)` gets no answer until its network timeout); `--log`
    answers exactly [offset, offset + max-bytes) of `logs[folder]`, or fails as SSH does for a folder in `lost`.
    `interrupt_on` (action, n): the n-th call of that action is interrupted (SIGTERM, then the call's interrupt);
    (action, n, "answered"): SIGTERM comes during it, but the call answers as one that ended first does; an action
    may also be a command of the grant (`upload`). `cancel`: the answer of `--cancel` instead of the cancelled stage;
    `contexts` {host name: answer of `--context` there}."""

    def __init__(self, clock, replies, polls, logs, need=(BASE_TREE,), poll_seconds=500, lost=(), chunk=None,
                 cancel=None, contexts=None, context_steps=(), begin_replies=()):
        super().__init__(clock, replies)
        self.cancel, self.contexts = cancel, dict(contexts or {})
        self.context_steps = list(context_steps)  # (elapsed seconds, protocol reply), per successive context call
        self.begin_replies = list(begin_replies)
        self.cancelled_at = None  # the clock at the `--cancel`
        self.polls, self.logs, self.need, self.poll_seconds = list(polls), logs, need, poll_seconds
        # {folder: answers of `--log` before the connection breaks}; a folder alone breaks at once
        self.lost = dict(lost) if isinstance(lost, dict) else dict.fromkeys(lost, 0)
        self.chunk = chunk  # at most this many bytes in one `--log` answer
        self.stage = []  # (action, argv, timeout) of every image-build call, in order
        self.live_states = []  # live-state.json as each poll found it
        self.context_states = []  # live-state.json when each upload began
        self.begin_state = None
        self.log_states = []
        self.run_dir = None
        self.interrupt_on = None
        self.seen = {}  # action: its calls so far
        self.poll_calls = []  # (clock at the call, its network timeout) of every poll

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] == "status":
            # a VM that can build project images now: the only kind a run of an image_build kind goes to
            code, out, err = super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)
            reply = json.loads(out)
            reply["image_build"] = {"state": "ready", "reason": None, "hint": None, "evictable_mib": 0,
                                    "measured_at": "2026-12-09T10:00:00Z"}
            return code, json.dumps(reply).encode(), err
        if argv[2] != "image-build":
            if self.interrupt_on is not None and self.interrupt_on[0] == argv[2]:
                self.seen[argv[2]] = self.seen.get(argv[2], 0) + 1
                if self.interrupt_on[1] == self.seen[argv[2]]:
                    os.kill(os.getpid(), signal.SIGTERM)
                    if interrupt is not None and interrupt():
                        self.calls.append((host, argv[2]))
                        raise Interrupted()
            return super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)
        data = None if stdin is None else stdin if isinstance(stdin, bytes) else stdin.read()
        action = next(a for a in ("--begin", "--context", "--poll", "--log", "--cancel") if a in argv)
        self.calls.append((host, "image-build " + action))
        self.argvs.append(list(argv))
        self.stage.append((action, list(argv), timeout, data))
        self.seen[action] = self.seen.get(action, 0) + 1
        if self.interrupt_on is not None and self.interrupt_on[:2] == (action, self.seen[action]):
            os.kill(os.getpid(), signal.SIGTERM)
            answered = len(self.interrupt_on) > 2 and self.interrupt_on[2] == "answered"
            if not answered and interrupt is not None and interrupt():
                raise Interrupted()
        if action == "--begin":
            self.begin_state = store.read_live(self.run_dir / "live-state.json")
            if self.begin_replies:
                return self.begin_replies.pop(0)
            return ok(stage_id="s-1", state="running", need=list(self.need), replayed=False)
        if action == "--context":
            path = self.run_dir / "live-state.json"
            self.context_states.append(store.read_live(path))
            if self.context_steps:
                seconds, reply = self.context_steps.pop(0)
                self.clock.now += seconds
                return reply
            if host.split("@")[-1] in self.contexts:
                return self.contexts[host.split("@")[-1]]
            return ok(tree=argv[argv.index("--tree") + 1], stored=True)
        if action == "--poll":
            path = self.run_dir / "live-state.json"
            self.live_states.append(json.loads(path.read_text()) if path.is_file() else None)
            self.poll_calls.append((self.clock.now, timeout))
            item = self.polls.pop(0)
            if isinstance(item, tuple):
                if item[0] == "hang":
                    self.clock.now += timeout
                    raise subprocess.TimeoutExpired(argv, timeout)
                self.clock.now += item[1]
                return 255, b"", b"ssh: connection reset"
            self.clock.now += self.poll_seconds
            return ok(**item)
        if action == "--log":
            self.log_states.append(store.read_live(self.run_dir / "live-state.json"))
            folder = argv[argv.index("--folder") + 1]
            if folder in self.lost:
                if self.lost[folder] <= 0:
                    return 255, b"", b"ssh: connection reset"
                self.lost[folder] -= 1
            start, size = int(argv[argv.index("--offset") + 1]), int(argv[argv.index("--max-bytes") + 1])
            size = min(size, self.chunk or size)
            whole = self.logs[folder]
            return ok(folder=folder, offset=start, size=len(whole), complete=True,
                      data_b64=base64.b64encode(whole[start:start + size]).decode())
        self.cancelled_at = self.clock.now
        return self.cancel or ok(stage_id="s-1", state="failed", cancelled=True)

    def actions(self):
        """The commands of h1 with each image-build call by its action, without the reads of the run's wait loop."""
        return [c for h, c in self.calls if h == "u@h1" and c not in ("live", "diagnostics", "wait")]


SUCCEEDED = {"images": [{"folder": "base", "key": "k" * 64, "image_id": "sha256:" + "b" * 64, "result": "built",
                         "seconds": 400},
                        {"folder": "ci", "key": "j" * 64, "image_id": IMAGE_ID, "result": "built", "seconds": 600}],
             "image_id": IMAGE_ID, "seconds": 1000,
             "logs": [{"folder": "base", "size": len(LONG_LOG), "complete": True},
                      {"folder": "ci", "size": 12, "complete": True}]}


class ImageStageCase(RunFlowCase):
    """The layout of a run of a kind with image_build: its two folders stored, the runner without an image."""

    def setUp(self):
        super().setUp()
        stored = self.run_dir / "images"
        stored.mkdir()
        for tree in (FINAL_TREE, BASE_TREE):
            (stored / (tree[len("sha256:"):] + ".tar.gz")).write_bytes(b"archive of " + tree.encode())
        folders = [{"name": "ci", "tree": FINAL_TREE, "bytes": 10, "entries": 1},
                   {"name": "base", "tree": BASE_TREE, "bytes": 10, "entries": 1}]
        store.write_json(self.run_dir / "plan.json",
                         dict(PLAN, images={"final": "ci", "timeout_seconds": 1800, "folders": folders,
                                            "dir": str(stored)}))
        self.spec = dict(SPEC, runner=dict(RUNNER, image=None))

    def fake(self, polls, logs=None, **more):
        fake = ImageStageServer(self.clock, default_replies(), polls,
                                logs if logs is not None else {"base": LONG_LOG, "ci": b"ci build log"}, **more)
        fake.run_dir = self.run_dir
        return fake

    def green_polls(self):
        return [poll(need=[BASE_TREE], current={"folder": "base", "mode": "awaiting_context", "elapsed": 1},
                     log=b"resolving\n"),
                poll(current={"folder": "base", "mode": "building", "step": 2, "steps": 5, "elapsed": 12},
                     log=b"step 2\n", at=10),
                poll(state="succeeded", outcome=SUCCEEDED, log=b"done\n", at=17)]


class ImageStageFlowTest(ImageStageCase):
    """A kind with image_build: the stage on the grant's VM before the sources go up, the run started from the image
    id the stage answered, every folder's log read whole before the release."""

    def test_a_missing_runner_utility_is_reported_as_an_image_failure(self):
        fake = self.fake(self.green_polls())
        fake.replies["wait"] = [ok(state="exited", exit_code=script.STAGE_FAILED_EXIT, oom_killed=False, finished_at="f")]
        fake.replies["results"] = [(0, results_tar([], [], {"missing-tools.txt": b"runner:wc\n"}, phase=""), b"")]
        code, report = self.run_with(fake, self.spec)
        failure = self.failed(report)
        self.assertEqual((code, failure["name"]), (EXIT_INFRASTRUCTURE, "image"))
        self.assertEqual(failure["reason"].partition(":")[0], "image_tools_missing")
        self.assertIn("wc", failure["reason"])
        self.assertIn("PATH", failure["reason"])
        self.assertIn("release", fake.actions())

    def test_the_stage_comes_before_the_upload_and_the_run_starts_from_its_image_id(self):
        fake = self.fake(self.green_polls())
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.actions(),
                         ["status", "acquire", "image-build --begin", "image-build --context", "image-build --poll",
                          "image-build --context", "image-build --poll", "image-build --poll", "image-build --log",
                          "image-build --log", "image-build --log", "upload", "start", "results", "release"])
        self.assertIn("--image-build", fake.argvs[fake.commands().index("acquire")])
        runner = json.loads(fake.stdin["start"])
        self.assertEqual(runner["image"], IMAGE_ID)  # the id, never a tag
        # 1000 s of stage leave the tests' own limit as it was
        self.assertEqual(runner["timeout_seconds"], RUNNER["timeout_seconds"])
        begin = json.loads(fake.stage[0][3])
        self.assertEqual((begin["final"], begin["timeout_seconds"], [f["tree"] for f in begin["folders"]]),
                         ("ci", 1800, [FINAL_TREE, BASE_TREE]))
        contexts = [(argv[argv.index("--tree") + 1], data) for action, argv, _, data in fake.stage
                    if action == "--context"]
        self.assertEqual(contexts, [(BASE_TREE, b"archive of " + BASE_TREE.encode())] * 2)  # only the folder needed
        self.assertEqual(report["meta"]["image_build"]["final"], "ci")

    def test_the_live_lines_name_the_stage_and_what_it_is_doing(self):
        store.write_json(self.run_dir / "plan.json",
                         dict(store.read_json(self.run_dir / "plan.json"), interval=0))  # every heartbeat prints
        fake = self.fake(self.green_polls())
        code, _ = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("stage: image", self.lines)
        # after the second poll: two polls of 500 s since the run started
        self.assertIn("running: image, 1000s; building image base (step 2/5, 12s)", self.lines)
        self.assertLess(self.lines.index("stage: image"),
                        self.lines.index("running: image, 1000s; building image base (step 2/5, 12s)"))

    def test_a_poll_waits_25_seconds_on_the_server_and_45_on_the_network(self):
        fake = self.fake(self.green_polls())
        self.run_with(fake, self.spec)
        polls = [(argv, timeout) for action, argv, timeout, _ in fake.stage if action == "--poll"]
        self.assertEqual(len(polls), 3)
        for argv, timeout in polls:
            self.assertEqual((argv[argv.index("--seconds") + 1], timeout), ("25", 45))
        offsets = [argv[argv.index("--log-offset") + 1] for argv, _ in polls]
        self.assertEqual(offsets, ["0", "10", "17"])  # each from where the last log piece ended

    def test_a_log_longer_than_one_answer_is_kept_whole_before_the_release(self):
        fake = self.fake(self.green_polls())
        code, report = self.run_with(fake, self.spec)
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), LONG_LOG)
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"ci build log")
        self.assertEqual((self.run_dir / "server" / "image-stage.log").read_bytes(), b"resolving\nstep 2\ndone\n")
        actions = fake.actions()
        self.assertLess(max(i for i, c in enumerate(actions) if c == "image-build --log"), actions.index("release"))
        self.assertEqual(report["meta"]["image_build"]["logs"],
                         [{"folder": "base", "size": len(LONG_LOG), "kept": len(LONG_LOG), "complete": True},
                          {"folder": "ci", "size": 12, "kept": 12, "complete": True}])
        self.assertEqual(report["meta"]["image_build"]["log_incomplete"], [])

    def stage_with_logs(self, logs, sizes):
        """A green stage whose outcome names `sizes` {folder: size} of the logs the server holds as `logs`."""
        polls = self.green_polls()
        polls[-1] = dict(polls[-1], outcome=dict(SUCCEEDED, logs=[{"folder": folder, "size": size, "complete": True}
                                                                  for folder, size in sizes.items()]))
        fake = self.fake(polls, logs=logs)
        code, report = self.run_with(fake, self.spec)
        from progon.summary import summary_lines
        return fake, code, report, "\n".join(summary_lines(report)[0])

    def test_an_empty_folder_log_is_not_asked_for_and_is_whole(self):
        fake, code, report, shown = self.stage_with_logs({"base": b"", "ci": b"ci build log"}, {"base": 0, "ci": 12})
        self.assertEqual(code, EXIT_GREEN)
        asked = [argv[argv.index("--folder") + 1] for action, argv, _, _ in fake.stage if action == "--log"]
        self.assertEqual(asked, ["ci"])
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), b"")
        self.assertEqual(report["meta"]["image_build"]["log_incomplete"], [])
        self.assertNotIn("image base: the full build log did not arrive", shown)

    def test_a_log_shorter_than_the_size_the_outcome_named_is_kept_and_marked_incomplete(self):
        fake, code, report, shown = self.stage_with_logs({"base": b"base log\n", "ci": b"ci build log"},
                                                         {"base": 9, "ci": 20})
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"ci build log")
        meta = report["meta"]["image_build"]
        self.assertEqual(meta["log_incomplete"], ["ci"])
        self.assertEqual(meta["logs"][1], {"folder": "ci", "size": 20, "kept": 12, "complete": True})
        self.assertIn("image ci: the full build log did not arrive (12 of 20 bytes kept)", shown)

    def test_a_log_directory_that_cannot_be_written_leaves_every_log_incomplete_and_the_run_green(self):
        (self.run_dir / "image").write_text("a file where the logs go\n")
        fake = self.fake(self.green_polls())
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.actions()[-1], "release")
        self.assertEqual(report["meta"]["image_build"]["log_incomplete"], ["base", "ci"])

    def test_a_local_write_failure_after_one_log_slice_reports_only_saved_bytes(self):
        base_log = self.run_dir / "image" / "base.log"
        real_open = open

        def open_log(path, mode="r", *args, **kwargs):
            if path == base_log and mode == "ab" and base_log.stat().st_size:
                raise OSError("no space left")
            return real_open(path, mode, *args, **kwargs)

        fake = self.fake(self.green_polls(), chunk=8)
        with mock.patch("builtins.open", side_effect=open_log):
            code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(base_log.read_bytes(), LONG_LOG[:8])
        image_build = report["meta"]["image_build"]
        self.assertEqual(image_build["logs"][0]["kept"], 8)
        self.assertEqual(image_build["log_incomplete"], ["base"])

    def test_a_failed_stage_sends_no_sources_and_starts_nothing_but_keeps_its_logs(self):
        failed = {"error": {"code": "image_build_failed", "message": "step 3 exited 1",
                            "details": {"folder": "base", "step": 3, "tail": ["boom"]}},
                  "logs": [{"folder": "base", "size": 12, "complete": True}]}
        fake = self.fake([poll(current={"folder": "base", "mode": "building", "step": 3, "steps": None}),
                          poll(state="failed", outcome=failed)], logs={"base": b"base log end"}, need=())
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "image")
        self.assertIn("image_build_failed", stage["reason"])
        self.assertIn("folder base, step 3", stage["reason"])
        self.assertNotIn("upload", fake.commands())
        self.assertNotIn("start", fake.commands())
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), b"base log end")
        self.assertEqual(fake.actions()[-1], "release")

    def test_a_log_read_lost_on_the_network_is_marked_incomplete_and_the_run_goes_on(self):
        fake = self.fake(self.green_polls(), lost=("base",))
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertIn("start", fake.commands())
        self.assertIn("image log base: 0 of %d bytes kept: vm1 image-build: ssh_failed" % len(LONG_LOG),
                      (self.run_dir / CALLS_LOG).read_text())
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"ci build log")

    def test_registry_failure_keeps_the_registry_diagnostic(self):
        from progon.summary import infra_lines

        reference = "docker.io/library/busybox:musl"
        message = "registry: too many requests"
        failed = {"error": {"code": "image_registry_unavailable", "message": "registry unavailable",
                            "details": {"ref": reference, "registry_message": message}}}
        fake = self.fake([poll(state="failed", outcome=failed)], need=())
        code, report = self.run_with(fake, self.spec)

        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        error = report["meta"]["image_build"]["error"]
        self.assertEqual(error["ref"], reference)
        self.assertEqual(error["registry_message"], message)
        diagnostic = "\n".join(infra_lines(report))
        self.assertIn(reference, diagnostic)
        self.assertIn(message, diagnostic)

    def test_the_live_state_during_the_stage_names_where_it_is(self):
        fake = self.fake(self.green_polls())
        self.run_with(fake, self.spec)
        for state in fake.context_states:
            self.assertEqual(state.get("phase"), "image")
            self.assertIn("base", state.get("activity", ""))
            self.assertNotIn(BASE_TREE, state["activity"])
        self.assertEqual(len(fake.context_states), 2)
        self.assertIn("sending image folder base", self.lines)
        # A poll sees the last published activity, including uploads requested by begin or a previous poll.
        self.assertEqual([s and (s["phase"], s["activity"]) for s in fake.live_states],
                         [("image", "sending image folder base"), ("image", "sending image folder base"),
                          ("image", "building image base (step 2/5, 12s)")])
        states = [s for s in fake.live_states if s is not None]
        self.assertEqual(len(states), 3)
        for state in states:
            self.assertRegex(state["updated"], r"\A\d\d:\d\d:\d\d\Z")  # `progon status`: `as of 13:24:54 UTC`
            self.assertEqual((state["failures"], state["survivors"]), ([], []))
        self.assertFalse((self.run_dir / "live-state.json").exists())

    def test_a_warm_stage_is_visible_before_begin_and_during_its_first_poll_outcomes_logs(self):
        terminal = poll(state="succeeded", outcome=SUCCEEDED, current={"folder": "ci", "mode": "present"})
        fake = self.fake([terminal], need=(), poll_seconds=0)
        code, _ = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.begin_state.get("phase"), "image")
        self.assertEqual(fake.begin_state.get("activity"), "preparing the project image")
        self.assertTrue(fake.log_states)
        self.assertEqual({state.get("activity") for state in fake.log_states}, {"image ci: present"})
        self.assertFalse((self.run_dir / "live-state.json").exists())

    def test_an_unknown_requested_tree_does_not_prevent_sending_a_known_folder(self):
        unknown = "sha256:" + "0" * 64
        fake = self.fake([poll(state="succeeded", outcome=SUCCEEDED)], need=(unknown, BASE_TREE))
        code, _ = self.run_with(fake, self.spec)

        self.assertEqual(code, EXIT_GREEN)
        sent = [argv[argv.index("--tree") + 1] for action, argv, _, _ in fake.stage if action == "--context"]
        self.assertEqual(sent, [BASE_TREE])

    def test_an_image_without_a_successful_digest_cannot_start_the_runner(self):
        for status, image_id, error in (("succeeded", "tag-only", None), ("failed", IMAGE_ID, "malformed")):
            with self.subTest(status=status):
                self.setUp()
                payload = {"image_id": image_id, "logs": [], "error": error}
                fake = self.fake([poll(state=status, outcome=payload)], need=())
                code, report = self.run_with(fake, self.spec)

                self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "image"))
                self.assertNotIn("upload", fake.actions())
                self.assertNotIn("start", fake.actions())
                self.assertEqual(fake.actions()[-1], "release")


# Hints a progon-server gives in `status.image_build` (server/progon_server/imageready.py), as it words them.
SERVER_HINTS = {
    "image_store_conflict": "every root on this Docker daemon must name the same image store, one made for this daemon "
                            "(install.md §3, image_store)",
    "image_store_unusable": "the image store must be a directory of the server user that no one else may write, in "
                            "format 1 (install.md §3, image_store)",
    "no_subordinate_ids": "allot the runner user 65536 subordinate ids in /etc/subuid and /etc/subgid (install.md §1)",
}


class UnreadyPoolServer(FakeServer):
    """A pool whose every VM answers `status` with a builder that is not set up, each for its own reason."""

    def __init__(self, clock, replies, reasons, hints=SERVER_HINTS):
        super().__init__(clock, replies)
        self.reasons = reasons  # {host: reason}
        self.hints = hints  # {reason: hint}

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        if argv[2] != "status":
            return super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)
        self.calls.append((host, "status"))
        reason = self.reasons[host.split("@")[-1]]
        return ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}, active_grants=0, own=[],
                  image_build={"state": "unavailable", "reason": reason, "hint": self.hints[reason],
                               "evictable_mib": 0, "measured_at": "2026-12-09T10:00:00Z"})


class PoolRefusalTest(ImageStageCase):
    """No VM of the pool can build the project image: the refusal keeps every VM's own reason and hint whole."""

    def test_every_vm_and_every_hint_reach_the_summary_and_the_report(self):
        self.config = Config(["u@h1", "u@h2", "u@h3"], ROOT, None, "agent", self.home, [], None, "environment")
        reasons = {"h1": "image_store_conflict", "h2": "image_store_unusable", "h3": "no_subordinate_ids"}
        fake = UnreadyPoolServer(self.clock, default_replies(), reasons)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertNotIn("acquire", fake.commands())
        from progon.summary import summary_lines
        stage = self.failed(report)
        line = next(l for l in summary_lines(report)[0] if l.startswith("infrastructure failure: stage=image"))
        for text in (stage["reason"], line,
                     next(s for s in model.read_report(self.run_dir / "report.json")["stages"]
                          if s["status"] == "fail")["reason"]):
            self.assertIn("image_builder_unavailable", text)
            for number, (host, reason) in enumerate(sorted(reasons.items()), 1):
                self.assertIn("vm%d: cannot build project images (%s); %s" % (number, reason, SERVER_HINTS[reason]),
                              text)
            self.assertIn("kinds without image_build run there as before", text)  # the advice, whole

    def test_a_vm_s_reason_longer_than_300_characters_is_cut_on_its_own(self):
        self.config = Config(["u@h1", "u@h2"], ROOT, None, "agent", self.home, [], None, "environment")
        # vm1's part exactly 300 characters, vm2's 357
        hints = {"image_store_conflict": "x" * 243, "image_store_unusable": "y" * 300}
        fake = UnreadyPoolServer(self.clock, default_replies(),
                                 {"h1": "image_store_conflict", "h2": "image_store_unusable"}, hints)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        reason = self.failed(report)["reason"]
        whole = "vm1: cannot build project images (image_store_conflict); " + "x" * 243
        cut = "vm2: cannot build project images (image_store_unusable); " + "y" * 240 + "..."
        self.assertIn("(" + whole + ", " + cut + ")", reason)


class ImageStageFailureFlowTest(ImageStageCase):
    """A failed stage of two folders whose logs come in short pieces, the connection lost while the second is read:
    what came is kept, the failure's code stays as the server gave it, and the release comes after the reads."""

    def failing(self, error):
        logs = {"base": b"base " * 20, "ci": b"ci build output " * 4}
        outcome = {"error": error, "logs": [{"folder": "base", "size": len(logs["base"]), "complete": True},
                                            {"folder": "ci", "size": len(logs["ci"]), "complete": True}]}
        fake = self.fake([poll(current={"folder": "base", "mode": "waiting", "elapsed": 3}),
                          poll(state="failed", outcome=outcome)], logs=logs, need=(), chunk=7, lost={"ci": 2})
        code, report = self.run_with(fake, self.spec)
        return fake, code, report, logs

    def check(self, error):
        fake, code, report, logs = self.failing(error)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(self.failed(report)["reason"].startswith(error["code"] + ":"))  # the break changes no code
        meta = report["meta"]["image_build"]
        self.assertEqual((meta["error"]["code"], meta["log_incomplete"]), (error["code"], ["ci"]))
        self.assertEqual((meta["images"], meta["seconds"]), ([], None))  # older servers omit partial results
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), logs["base"])
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), logs["ci"][:14])  # two answers of 7
        from progon.summary import build_log_lines, summary_lines
        self.assertIn("image ci: the full build log did not arrive (14 of %d bytes kept)" % len(logs["ci"]),
                      summary_lines(report)[0])
        shown = "\n".join(build_log_lines(self.run_dir, report))
        self.assertIn(logs["base"].decode(), shown)
        self.assertIn(logs["ci"][:14].decode(), shown)
        actions = fake.actions()
        self.assertLess(max(i for i, c in enumerate(actions) if c == "image-build --log"), actions.index("release"))
        self.assertNotIn("upload", actions)

    def test_a_builder_refusal(self):
        # one VM: a builder failure moves a run to the next VM (NextVmTest), and there is none here
        self.config = Config(["u@h1"], ROOT, None, "agent", self.home, [], None, "environment")
        self.check({"code": "image_builder_unavailable", "message": "the builder is gone",
                    "details": {"folder": "base"}})

    def test_a_failed_child_keeps_the_completed_parent_in_the_report(self):
        parent = {"folder": "base", "key": "2" * 64, "image_id": "sha256:" + "a" * 64,
                  "result": "built", "seconds": 3, "registry_checked": True}
        outcome = {"images": [parent], "seconds": 7, "logs": [], "error": {
            "code": "image_build_failed", "message": "step failed", "details": {"folder": "ci", "step": 2}}}
        fake = self.fake([poll(state="failed", outcome=outcome)], logs={}, need=())
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        meta = report["meta"]["image_build"]
        self.assertEqual((meta["state"], meta["seconds"], meta["error"]["folder"]), ("failed", 7, "ci"))
        self.assertEqual(meta["images"], [parent])

    def test_a_wait_past_the_time_limit(self):
        self.check({"code": "image_build_timeout", "message": "waited too long",
                    "details": {"folder": "base", "mode": "wait", "started_steps": 0}})

    def test_the_meta_of_a_stage_run_only_adds_its_own_field(self):
        _, staged = self.run_with(self.fake(self.green_polls()), self.spec)
        self.run_dir = self.home / "runs" / "demo-unit-2"  # the same run without the stage, in a directory of its own
        (self.run_dir / "src").mkdir(parents=True)
        (self.run_dir / "src" / "a.go").write_text("package p\n")
        store.write_json(self.run_dir / "plan.json", PLAN)
        _, ordinary = self.run_with(FakeServer(self.clock, default_replies()), SPEC)
        self.assertLessEqual(set(ordinary["meta"]) - {"image"}, set(staged["meta"]))
        self.assertEqual(set(staged["meta"]) - set(ordinary["meta"]), {"image_build"})


class PoolStageServer(ImageStageServer):
    """ImageStageServer of a pool: each host its own polls (`by_host`), its own acquire replies (`acquires`), and the
    image-build calls of every host recorded."""

    def __init__(self, clock, replies, by_host, logs, acquires=None, contexts=None):
        super().__init__(clock, replies, [], logs, need=(), contexts=contexts)
        self.by_host = {host: list(polls) for host, polls in by_host.items()}
        self.acquires = {host: list(answers) for host, answers in (acquires or {}).items()}
        self.statuses = {}

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        name = host.split("@")[-1]
        if argv[2] == "status" and name in self.statuses:
            self.calls.append((host, "status"))
            self.argvs.append(list(argv))
            answers = self.statuses[name]
            return answers.pop(0) if len(answers) > 1 else answers[0]
        if argv[2] == "status" and name not in ("h1", "h2"):  # FakeServer knows the room of h1 and h2 only
            self.calls.append((host, "status"))
            self.argvs.append(list(argv))
            return ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}, active_grants=0, own=[],
                      image_build={"state": "ready", "reason": None, "hint": None, "evictable_mib": 0,
                                   "measured_at": "2026-12-09T10:00:00Z"})
        if argv[2] == "image-build" and "--poll" in argv:
            self.polls = self.by_host[name]
        if argv[2] == "acquire" and self.acquires.get(name):
            self.records.append((host, "acquire", list(argv), None))
            self.calls.append((host, "acquire"))
            self.argvs.append(list(argv))
            answers = self.acquires[name]
            return answers.pop(0) if len(answers) > 1 else answers[0]
        return super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)

    def on(self, host):
        """The commands of `host`, without the reads of the run's wait loop."""
        return [c for h, c in self.calls if h == "u@" + host and c not in ("live", "diagnostics", "wait")]


def grant_reply(n):
    return ok(grant_id="g-%d" % n, token="tok-SECRET-%d" % n, workdir=ROOT + "/runs/g-%d" % n, activation_deadline="d")


MIB = 1024 * 1024
# The failures of the stage that are a resource of the VM, as the server gives them, and the line the client makes.
SHORT_OF_DISK = {"code": "image_insufficient_disk", "message": "the docker filesystem has 812 MiB above the line",
                 "details": {"fs": "docker", "available_bytes": 812 * MIB, "required_bytes": 5632 * MIB,
                             "evictable_bytes": 0, "folder": "base"}}
VM_RESOURCE_FAILURES = {
    "image_insufficient_disk": (SHORT_OF_DISK, "image_insufficient_disk on docker (free 812 MiB, needed 5632 MiB, "
                                               "evictable 0 MiB)"),
    "image_disk_full": ({"code": "image_disk_full", "message": "a filesystem the build writes fell below its line",
                         "details": {"folder": "base"}},
                        "image_disk_full (a filesystem the build writes fell below its line)"),
    "image_builder_unavailable": ({"code": "image_builder_unavailable", "message": "the builder did not start",
                                   "details": {"folder": "base", "reason": "builder_failed"}},
                                  "image_builder_unavailable (the builder did not start)"),
}
# Failures of the project's description, and a closed grant: never tried on another VM.
DESCRIPTION_FAILURES = {
    "image_build_invalid": {"rule": "from_platform", "line": 1},
    "image_base_not_found": {"folder": "base", "base": "example.invalid/none:1"},
    "image_build_failed": {"folder": "base", "step": 3},
    "image_grant_closed": {"folder": "base", "reason": "released"},
}


class NextVmTest(ImageStageCase):
    """A stage that fails for a resource of its VM releases the grant, leaves the VM out and acquires on the next VM
    in the same call; a failure of the description is never tried elsewhere; with no VM left the run ends naming
    every VM it was tried on, with the numbers each gave."""

    LOGS = {"base": b"base log\n", "ci": b"ci build log"}

    def green_polls(self):
        """The stage of ImageStageCase, its logs as long as LOGS."""
        logs = [{"folder": "base", "size": len(self.LOGS["base"]), "complete": True},
                {"folder": "ci", "size": len(self.LOGS["ci"]), "complete": True}]
        polls = super().green_polls()
        polls[-1] = dict(polls[-1], outcome=dict(SUCCEEDED, logs=logs))
        return polls

    def failed_stage(self, error):
        return [poll(state="failed", outcome={"error": error,
                                              "logs": [{"folder": "base", "size": 9, "complete": True}]})]

    def pool(self, by_host, acquires=None, hosts=("h1", "h2"), contexts=None):
        self.config = Config(["u@" + h for h in hosts], ROOT, None, "agent", self.home, [], None, "environment")
        replies = default_replies()
        # every VM with the same room: the first in the configuration is asked first
        replies["status"] = ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}, active_grants=0, own=[])
        fake = PoolStageServer(self.clock, replies, by_host, self.LOGS,
                               acquires or {"h1": [grant_reply(1)], "h2": [grant_reply(2)], "h3": [grant_reply(3)]},
                               contexts)
        fake.run_dir = self.run_dir
        return fake

    def moves_on(self, code):
        error, line = VM_RESOURCE_FAILURES[code]
        fake = self.pool({"h1": self.failed_stage(error), "h2": self.green_polls()})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_GREEN)
        # vm1 first: its stage, its log read, its release; it is not asked again, not even for its room
        self.assertEqual(fake.on("h1"), ["status", "acquire", "image-build --begin", "image-build --poll",
                                         "image-build --log", "release"])
        self.assertEqual(fake.on("h2")[-4:], ["upload", "start", "results", "release"])
        ordered = [(h, c) for h, c in fake.calls if c in ("acquire", "release")]
        self.assertEqual(ordered, [("u@h1", "acquire"), ("u@h1", "release"), ("u@h2", "acquire"),
                                   ("u@h2", "release")])  # release, leave out, then the next acquire
        self.assertEqual(json.loads(fake.stdin["start"])["image"], IMAGE_ID)
        self.assertIn("vm1: %s; ran on vm2" % line, report["meta"]["vm_notes"])
        self.assertIn("vm1: %s; its grant is released, the run goes to the next VM" % line,
                      (self.run_dir / CALLS_LOG).read_text())
        self.assertIn("run demo-unit-1: vm1: %s; trying the next VM" % line, self.lines)

    def test_a_disk_short_after_eviction_moves_the_run_to_the_next_vm_with_its_numbers(self):
        self.moves_on("image_insufficient_disk")

    def test_a_disk_full_during_the_build_moves_the_run_to_the_next_vm(self):
        self.moves_on("image_disk_full")

    def test_a_builder_that_failed_after_the_acquire_moves_the_run_to_the_next_vm(self):
        self.moves_on("image_builder_unavailable")

    def stays(self, code):
        error = {"code": code, "message": "m", "details": DESCRIPTION_FAILURES[code]}
        fake = self.pool({"h1": self.failed_stage(error), "h2": self.green_polls()})
        status, report = self.run_with(fake, self.spec)
        self.assertNotEqual(status, EXIT_GREEN)
        self.assertEqual(fake.on("h2"), ["status"])  # asked for its room only, before the choice
        self.assertEqual(fake.on("h1")[-1], "release")
        self.assertEqual([c for _, c in fake.calls].count("acquire"), 1)
        self.assertTrue(self.failed(report)["reason"].startswith(code + ":"))
        self.assertNotIn("tried on every VM", self.failed(report)["reason"])
        self.assertFalse([n for n in report["meta"].get("vm_notes") or [] if code in n])

    def test_an_invalid_dockerfile_is_not_tried_on_another_vm(self):
        self.stays("image_build_invalid")

    def test_a_missing_base_is_not_tried_on_another_vm(self):
        self.stays("image_base_not_found")

    def test_a_failed_build_step_is_not_tried_on_another_vm(self):
        self.stays("image_build_failed")

    def test_a_closed_grant_is_not_tried_on_another_vm(self):
        self.stays("image_grant_closed")

    def test_an_acquire_refused_for_disk_goes_to_the_next_vm_in_the_same_call(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "retryable": True, "resources": ["disk_mib"],
            "room": {"cpu": 8, "memory_mib": 16384, "disk_mib": 1024}, "capacity": {"cpu": 14, "memory_mib": 61440,
                                                                                  "disk_mib": 494880},
            "requested": {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}, "holders": []})
        fake = self.pool({"h1": [], "h2": self.green_polls()}, acquires={"h1": [refused], "h2": [grant_reply(2)]})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_GREEN)
        self.assertEqual(fake.on("h1"), ["status", "acquire"])  # no grant there: nothing to release
        self.assertEqual(fake.on("h2")[:2], ["status", "acquire"])
        self.assertIn("start", fake.on("h2"))

    def test_an_acquire_disk_refusal_is_kept_when_the_next_vm_runs_out_of_image_disk(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "resources": ["disk_mib"],
            "room": {"disk_mib": 1024}, "requested": {"disk_mib": 4096}})
        fake = self.pool({"h1": [], "h2": self.failed_stage(SHORT_OF_DISK)},
                         acquires={"h1": [refused], "h2": [grant_reply(2)]})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertEqual(fake.on("h1"), ["status", "acquire"])
        reason = self.failed(report)["reason"]
        self.assertIn("vm1 (h1): no room now for disk_mib (requested 4096, room 1024)", reason)
        self.assertIn("vm2: image_insufficient_disk on docker (free 812 MiB, needed 5632 MiB", reason)

    def test_a_status_disk_shortage_is_kept_when_the_next_vm_runs_out_of_image_disk(self):
        fake = self.pool({"h1": [], "h2": self.failed_stage(SHORT_OF_DISK)})
        fake.statuses["h1"] = [ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 1024}, active_grants=0, own=[],
                                  image_build={"state": "ready"})]
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertEqual(fake.on("h1"), ["status"])
        self.assertIn("vm1 (h1): no room now for disk_mib (requested 4096, room 1024)", self.failed(report)["reason"])

    def test_a_vm_that_recovers_during_the_quota_wait_can_take_the_fallback(self):
        fake = self.pool({"h1": self.green_polls(), "h2": self.failed_stage(SHORT_OF_DISK)})

        def ready(memory, disk):
            return ok(room={"cpu": 8, "memory_mib": memory, "disk_mib": disk}, active_grants=0, own=[],
                      image_build={"state": "ready"})

        fake.statuses["h1"] = [ready(8192, 1024), ready(8192, 100000)]
        fake.statuses["h2"] = [ready(1024, 100000), ready(16384, 100000)]
        status, report = self.run_with(fake, dict(self.spec, quota_wait_seconds=600))
        self.assertEqual(status, EXIT_GREEN)
        self.assertEqual([h for h, command in fake.calls if command == "acquire"], ["u@h2", "u@h1"])
        self.assertIn("vm2: %s; ran on vm1" % VM_RESOURCE_FAILURES["image_insufficient_disk"][1],
                      report["meta"]["vm_notes"])

    def test_a_mixed_disk_refusal_on_the_final_fallback_keeps_its_measurements(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "resources": ["disk_mib", "inodes"],
            "room": {"disk_mib": 1024, "inodes": 100}, "requested": {"disk_mib": 4096, "inodes": 400}})
        for error in (None, {"code": "image_build_invalid", "message": "bad Dockerfile"}):
            with self.subTest(error=error):
                final = self.green_polls() if error is None else self.failed_stage(error)
                fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h3": final}, hosts=("h1", "h2", "h3"),
                                 acquires={"h1": [grant_reply(1)], "h2": [refused], "h3": [grant_reply(3)]})
                status, report = self.run_with(fake, self.spec)
                self.assertEqual(status, EXIT_GREEN if error is None else EXIT_INFRASTRUCTURE)
                self.assertEqual(fake.on("h2"), ["status", "status", "acquire"])
                self.assertIn("vm2 (h2): no room now for disk_mib (requested 4096, room 1024), "
                              "inodes (requested 400, room 100); ran on vm3", report["meta"]["vm_notes"])

    def test_a_mixed_disk_refusal_reports_both_shortages_when_no_vm_grants(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "resources": ["disk_mib", "inodes"],
            "room": {"disk_mib": 1024, "inodes": 100}, "requested": {"disk_mib": 4096, "inodes": 400}})
        fake = self.pool({"h1": []}, acquires={"h1": [refused]}, hosts=("h1",))
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        reason = self.failed(report)["reason"]
        self.assertIn("disk_mib (requested 4096, room 1024)", reason)
        self.assertIn("inodes (requested 400, room 100)", reason)

    def test_a_final_acquire_disk_refusal_reports_its_measured_room(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "resources": ["disk_mib"],
            "room": {"disk_mib": 1024}, "requested": {"disk_mib": 4096}})
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h2": []},
                         acquires={"h1": [grant_reply(1)], "h2": [refused]})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertIn("vm2 (h2): no room now for disk_mib (requested 4096, room 1024)", self.failed(report)["reason"])

    def test_an_exhausted_pool_ends_with_every_vm_and_its_numbers(self):
        second = {"code": "image_insufficient_disk", "message": "short",
                  "details": {"fs": "image_store", "available_bytes": 100 * MIB, "required_bytes": 6144 * MIB,
                              "evictable_bytes": 2048 * MIB}}
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h2": self.failed_stage(second)})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertEqual([c for _, c in fake.calls].count("acquire"), 2)
        self.assertEqual([h for h, c in fake.calls if c == "release"], ["u@h1", "u@h2"])
        stage = self.failed(report)
        self.assertEqual(stage["name"], "image")
        self.assertTrue(stage["reason"].startswith("image_insufficient_disk: short"))
        self.assertIn("tried on every VM that could take it: vm1: image_insufficient_disk on docker (free 812 MiB, "
                      "needed 5632 MiB, evictable 0 MiB), vm2: image_insufficient_disk on image_store (free 100 MiB, "
                      "needed 6144 MiB, evictable 2048 MiB)", stage["reason"])
        self.assertNotIn("no other VM took it", stage["reason"])  # no VM left: none other was asked
        self.assertEqual(report["meta"]["image_build"]["error"]["code"], "image_insufficient_disk")

    def busy_after_vm1(self, h2_acquire):
        """vm1's stage short of disk after its one poll of 500 s, then vm2's acquire answering `h2_acquire` every time,
        within a quota wait of 600 s."""
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h2": []},
                         acquires={"h1": [grant_reply(1)], "h2": [h2_acquire]})
        if isinstance(self.clock, CancelInPauseClock):
            self.clock.fake = fake
        status, report = self.run_with(fake, dict(self.spec, quota_wait_seconds=600))
        return fake, status, report

    BUSY = fail("insufficient_capacity", 10, {
        "kind": "transient_shortage", "retryable": True, "resources": ["memory_mib"],
        "room": {"cpu": 8, "memory_mib": 1024, "disk_mib": 100000}, "capacity": {"cpu": 14, "memory_mib": 61440,
                                                                                "disk_mib": 494880},
        "requested": {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}, "holders": []})

    def test_the_next_acquire_waits_only_what_is_left_of_the_quota_wait(self):
        fake, status, report = self.busy_after_vm1(self.BUSY)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertGreater(fake.on("h2").count("acquire"), 1)  # the wait went on for vm2
        # the 600 s count from the first acquire, vm1's 500 s of them included; one pause of 10 s at most past them
        self.assertLessEqual(self.clock.now, 5000 + 600 + 10)
        self.assertIn("no other VM took it: refused: insufficient_capacity", self.failed(report)["reason"])

    def test_a_cancel_while_the_next_vm_is_waited_for_ends_cancelled_with_the_vm_left_out_named_first(self):
        self.clock = CancelInPauseClock()
        fake, status, report = self.busy_after_vm1(self.BUSY)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual([h for h, c in fake.calls if c == "release"], ["u@h1"])
        self.assertNotIn("acquire", [c for _, c in fake.calls[self.clock.calls:]])  # nothing more asked
        self.assertEqual(report["meta"]["vm_notes"][0],
                         "vm1: " + VM_RESOURCE_FAILURES["image_insufficient_disk"][1])

    def test_a_server_error_on_the_next_acquire_ends_the_run_with_both(self):
        fake, status, report = self.busy_after_vm1(fail("invalid_arguments", 2))
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "image")
        self.assertIn("; tried on every VM that could take it: vm1: "
                      + VM_RESOURCE_FAILURES["image_insufficient_disk"][1], stage["reason"])
        self.assertIn("; no other VM took it: ", stage["reason"])
        others = stage["reason"].split("; no other VM took it: ", 1)[1]
        self.assertIn("vm2", others)
        self.assertIn("invalid_arguments", others)
        self.assertEqual([h for h, c in fake.calls if c == "release"], ["u@h1"])

    def test_when_the_rest_of_the_pool_takes_no_grant_the_run_ends_with_both(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "retryable": True, "resources": ["memory_mib"],
            "room": {"cpu": 8, "memory_mib": 1024, "disk_mib": 100000}, "capacity": {"cpu": 14, "memory_mib": 61440,
                                                                                    "disk_mib": 494880},
            "requested": {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}, "holders": []})
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h2": []},
                         acquires={"h1": [grant_reply(1)], "h2": [refused]})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        reason = self.failed(report)["reason"]
        self.assertIn("tried on every VM that could take it: vm1: image_insufficient_disk on docker (free 812 MiB, "
                      "needed 5632 MiB, evictable 0 MiB)", reason)
        self.assertIn("no other VM took it: refused: insufficient_capacity (vm2: transient_shortage)", reason)
        self.assertEqual([h for h, c in fake.calls if c == "release"], ["u@h1"])

    def test_a_vm_left_out_is_not_asked_again_and_the_third_takes_the_run(self):
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK),
                          "h2": self.failed_stage(VM_RESOURCE_FAILURES["image_disk_full"][0]),
                          "h3": self.green_polls()}, hosts=("h1", "h2", "h3"))
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_GREEN)
        acquires = [h for h, c in fake.calls if c == "acquire"]
        self.assertEqual(acquires, ["u@h1", "u@h2", "u@h3"])
        statuses = [h for h, c in fake.calls if c == "status"]
        self.assertEqual(statuses.count("u@h1"), 1)  # left out: not even asked for its room again
        self.assertEqual(report["meta"]["vm_notes"][:2],
                         ["vm1: %s; ran on vm3" % VM_RESOURCE_FAILURES["image_insufficient_disk"][1],
                          "vm2: %s; ran on vm3" % VM_RESOURCE_FAILURES["image_disk_full"][1]])

    def test_a_vm_silent_on_the_acquire_after_the_one_left_out_is_named_in_the_notes(self):
        refused = fail("insufficient_capacity", 10, {
            "kind": "transient_shortage", "retryable": True, "resources": ["memory_mib"],
            "room": {"cpu": 8, "memory_mib": 1024, "disk_mib": 100000}, "capacity": {"cpu": 14, "memory_mib": 61440,
                                                                                    "disk_mib": 494880},
            "requested": {"cpu": 2, "memory_mib": 2048, "disk_mib": 4096}, "holders": []})
        fake = self.pool({"h1": self.failed_stage(SHORT_OF_DISK), "h2": [], "h3": []},
                         acquires={"h1": [grant_reply(1)], "h2": [refused], "h3": [SILENT]}, hosts=("h1", "h2", "h3"))
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_INFRASTRUCTURE)
        self.assertIn("no other VM took it", self.failed(report)["reason"])
        self.assertEqual([h for h, c in fake.calls if c == "release"], ["u@h1"])
        # vm3 was first asked after vm1 was left out: the note of that second attempt stays with the run
        self.assertEqual(len([n for n in report["meta"]["vm_notes"] if n.startswith("vm3 did not answer acquire (")]),
                         1)

    def test_a_folder_refused_for_the_vm_s_disk_moves_the_run_to_the_next_vm(self):
        short = (10, json.dumps({"ok": False, "error": {
            "code": "image_insufficient_disk", "message": "short",
            "details": {"fs": "image_store", "available_bytes": 100 * MIB, "required_bytes": 900 * MIB,
                        "evictable_bytes": 0}}}).encode(), b"")
        fake = self.pool({"h1": [poll(need=[BASE_TREE])], "h2": self.green_polls()}, contexts={"h1": short})
        status, report = self.run_with(fake, self.spec)
        self.assertEqual(status, EXIT_GREEN)
        self.assertEqual(fake.on("h1")[-2:], ["image-build --context", "release"])
        ordered = [(h, c) for h, c in fake.calls if c in ("acquire", "release")]
        self.assertEqual(ordered, [("u@h1", "acquire"), ("u@h1", "release"), ("u@h2", "acquire"),
                                   ("u@h2", "release")])
        self.assertIn("vm1: image_insufficient_disk on image_store (free 100 MiB, needed 900 MiB, evictable 0 MiB); "
                      "ran on vm2", report["meta"]["vm_notes"])


CANCELLED_OUTCOME = {"error": {"code": "image_grant_closed", "message": "the image stage was cancelled",
                               "details": {"folder": "base", "step": None, "reason": "cancelled"}},
                     "logs": [{"folder": "base", "size": 12, "complete": True}]}
CANCELLED_LOGS = {"base": b"base so far\n", "ci": b"ci build log"}


class ImageStageInterruptTest(ImageStageCase):
    """Ctrl-C or `progon cancel` anywhere in the stage (begin, a folder sent, a poll, a log read): one `--cancel`, the
    stage followed to its outcome and every log read to it, none of it interrupted again, then the release; nothing
    is packed, uploaded or started."""

    def interrupted_at(self, action, n, polls, logs=CANCELLED_LOGS, **more):
        fake = self.fake(polls, logs=dict(logs), poll_seconds=5, **more)
        fake.interrupt_on = (action, n)
        code, report = self.run_with(fake, self.spec)
        actions = fake.actions()
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual(actions.count("image-build --cancel"), 1)
        cancel = actions.index("image-build --cancel")
        self.assertNotIn("upload", actions)
        self.assertNotIn("start", actions)
        self.assertEqual(actions[-1], "release")
        self.assertIn("image-build --log", actions[cancel:])  # the logs are read after the cancel, before the release
        # after the interrupt every call of the stage is bounded: the cancel, the polls and the log reads alike
        stopping = fake.stage[[action for action, _, _, _ in fake.stage].index("--cancel"):]
        self.assertTrue({"--cancel", "--log"} <= {action for action, _, _, _ in stopping})
        for action, _, timeout, _ in stopping:
            self.assertLessEqual(timeout, orchestrate.IMAGE_CALL_SECONDS, action)
        meta = report["meta"]["image_build"]
        self.assertEqual(meta["log_incomplete"], [])
        failed = self.failed(report)
        self.assertEqual(failed["name"], "image")  # the stage it happened in, in report.json ...
        self.assertTrue(failed["cancelled"])
        self.assertIn("during stage image", failed["reason"])
        self.assertEqual(str(failed["log"]), str(self.run_dir / orchestrate.IMAGE_STAGE_LOG))  # the stage's own log
        from progon.summary import summary_lines
        self.assertIn("stage=image", "\n".join(summary_lines(report)[0]))  # ... and in the summary
        return fake, actions[cancel:], meta

    def test_an_interrupt_in_begin(self):
        fake, after, meta = self.interrupted_at("--begin", 1, [poll(state="failed", outcome=CANCELLED_OUTCOME)])
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --log", "release"])
        self.assertNotIn("image-build --context", fake.actions())  # the begin it cut short needed a folder: none sent
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), CANCELLED_LOGS["base"])
        self.assertEqual(meta["error"]["code"], "image_grant_closed")
        self.assertEqual(meta["state"], "failed")
        self.assertEqual(meta["logs"], [{"folder": "base", "size": 12, "kept": 12, "complete": True}])

    def test_a_cancel_lost_on_the_network_still_follows_the_stage_and_reads_its_logs(self):
        _, after, _ = self.interrupted_at("--begin", 1, [poll(state="failed", outcome=CANCELLED_OUTCOME)],
                                          cancel=(255, b"", b"ssh: connection reset"))
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --log", "release"])
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), CANCELLED_LOGS["base"])

    def test_a_poll_lost_after_the_cancel_is_tried_again_and_the_logs_are_read(self):
        _, after, _ = self.interrupted_at("--begin", 1, [("reset", 0), poll(state="failed", outcome=CANCELLED_OUTCOME)])
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --poll",
                                 "image-build --log", "release"])
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), CANCELLED_LOGS["base"])

    def test_the_polls_after_the_cancel_go_on_from_the_end_of_the_stage_s_log(self):
        fake, after, _ = self.interrupted_at(
            "--begin", 1, [poll(log=b"x\n"), poll(state="failed", outcome=CANCELLED_OUTCOME, log=b"y\n", at=2)])
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --poll",
                                 "image-build --log", "release"])
        offsets = [argv[argv.index("--log-offset") + 1] for action, argv, _, _ in fake.stage if action == "--poll"]
        self.assertEqual(offsets, ["0", "2"])
        self.assertEqual((self.run_dir / orchestrate.IMAGE_STAGE_LOG).read_bytes(), b"x\ny\n")

    def test_without_an_outcome_within_30_seconds_of_the_cancel_the_grant_is_released(self):
        fake = self.fake([("reset", 0)] * 10, logs=dict(CANCELLED_LOGS), poll_seconds=5)
        fake.interrupt_on = ("--begin", 1)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        # tried again every 5 s from the cancel, the last before its 30 s are over
        self.assertEqual([at for at, _ in fake.poll_calls], [fake.cancelled_at + 5 * i for i in range(6)])
        actions = fake.actions()
        self.assertNotIn("image-build --log", actions)
        self.assertEqual(actions[-1], "release")
        self.assertNotIn("image_build", report["meta"])

    def test_a_poll_started_near_the_end_of_the_cancel_window_gets_only_the_time_left(self):
        fake = self.fake([("reset", 24), ("hang",)])
        fake.interrupt_on = ("--begin", 1)
        _, report = self.run_with(fake, self.spec)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual([(at - fake.cancelled_at, limit) for at, limit in fake.poll_calls], [(0, 25), (29, 1)])
        self.assertEqual(fake.actions()[-1], "release")

    def test_a_log_read_lost_after_the_cancel_is_marked_incomplete(self):
        fake = self.fake([poll(state="failed", outcome=CANCELLED_OUTCOME)], logs=dict(CANCELLED_LOGS),
                         poll_seconds=5, lost=("base",))
        fake.interrupt_on = ("--begin", 1)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual(fake.actions()[-1], "release")
        self.assertEqual(report["meta"]["image_build"]["log_incomplete"], ["base"])
        self.assertEqual(report["meta"]["image_build"]["logs"],
                         [{"folder": "base", "size": 12, "kept": 0, "complete": True}])

    def test_an_interrupt_after_the_stage_succeeded_names_the_calls_log(self):
        fake = self.fake(self.green_polls(), poll_seconds=5)
        fake.interrupt_on = ("upload", 1)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        actions = fake.actions()
        self.assertIn("upload", actions)
        self.assertNotIn("start", actions)
        self.assertEqual(actions[-1], "release")
        failed = self.failed(report)
        self.assertTrue(failed["cancelled"])
        # the image stage had ended: its log is not the place of a cancel that came after it
        self.assertTrue(str(failed["log"]).endswith(CALLS_LOG))

    def test_an_interrupt_while_a_folder_is_sent(self):
        _, after, _ = self.interrupted_at("--context", 1, [poll(state="failed", outcome=CANCELLED_OUTCOME)])
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --log", "release"])

    def test_an_interrupt_while_the_first_of_two_folders_is_sent_sends_no_other(self):
        fake, after, _ = self.interrupted_at("--context", 1, [poll(state="failed", outcome=CANCELLED_OUTCOME)],
                                             need=(BASE_TREE, FINAL_TREE))
        actions = fake.actions()
        self.assertEqual(actions.count("image-build --context"), 1)
        self.assertEqual(actions[actions.index("image-build --cancel") - 1], "image-build --context")
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --log", "release"])

    def test_an_interrupt_in_a_poll(self):
        fake, after, _ = self.interrupted_at(
            "--poll", 2, [poll(current={"folder": "base", "mode": "building", "step": 1, "steps": 3, "elapsed": 1},
                               log=b"step 1\n"),
                          poll(state="failed", outcome=CANCELLED_OUTCOME, log=b"cancelled\n", at=7)])
        self.assertEqual(after, ["image-build --cancel", "image-build --poll", "image-build --log", "release"])
        self.assertEqual((self.run_dir / orchestrate.IMAGE_STAGE_LOG).read_bytes(), b"step 1\ncancelled\n")
        self.assertEqual(fake.stage[-2][1][fake.stage[-2][1].index("--log-offset") + 1], "7")  # read on from its end

    def test_an_interrupt_the_last_log_read_answered_is_not_lost(self):
        outcome = dict(SUCCEEDED, logs=[{"folder": "base", "size": 8, "complete": True},
                                        {"folder": "ci", "size": 6, "complete": True}])
        polls = self.green_polls()[:-1] + [poll(state="succeeded", outcome=outcome, log=b"done\n", at=17)]
        fake = self.fake(polls, logs={"base": b"base log", "ci": b"ci log"}, poll_seconds=5)
        fake.interrupt_on = ("--log", 2, "answered")  # the stage's last call, answered whole with the flag set
        with mock.patch.object(orchestrate.sources, "prepare", wraps=sources.prepare) as prepare:
            code, report = self.run_with(fake, self.spec)
        prepare.assert_not_called()
        actions = fake.actions()
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual(actions.count("image-build --log"), 2)
        self.assertEqual(actions.count("image-build --cancel"), 1)
        self.assertLess(actions.index("image-build --log"), actions.index("image-build --cancel"))
        self.assertEqual(actions[-1], "release")
        self.assertNotIn("upload", actions)
        self.assertNotIn("start", actions)
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"ci log")
        self.assertEqual(self.failed(report)["name"], "image")

    def test_an_interrupt_while_a_log_is_read_after_a_stage_that_succeeded(self):
        _, after, meta = self.interrupted_at("--log", 1, self.green_polls(),
                                             logs={"base": LONG_LOG, "ci": b"ci build log"})
        self.assertNotIn("image-build --poll", after)  # the outcome is known: only the logs are read again
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), LONG_LOG)
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"ci build log")
        self.assertEqual(meta["state"], "succeeded")


    def test_a_failed_log_read_after_cancelling_preserves_complete_logs_and_partial_bytes(self):
        terminal = dict(SUCCEEDED, logs=[{"folder": "base", "size": 4, "complete": True},
                                         {"folder": "ci", "size": 8, "complete": True}])
        fake = self.fake([poll(state="succeeded", outcome=terminal)], logs={"base": b"base", "ci": b"12345678"},
                         lost={"base": 1, "ci": 1}, chunk=4, poll_seconds=1)
        fake.interrupt_on = ("--log", 3)
        _, report = self.run_with(fake, self.spec)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), b"base")
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"1234")
        image_build = report["meta"]["image_build"]
        self.assertEqual(image_build["log_incomplete"], ["ci"])
        self.assertEqual([entry["kept"] for entry in image_build["logs"]], [4, 4])
        offsets = [argv[argv.index("--offset") + 1] for action, argv, _, _ in fake.stage if action == "--log"]
        self.assertEqual(offsets, ["0", "0", "4", "4"])


class ImageStageTimeoutTest(ImageStageCase):
    """A stage past its limit: the build's own and a wait for another run's build say so differently; nothing runs."""

    def timed_out(self, mode):
        outcome = {"error": {"code": "image_build_timeout", "message": "the image stage took longer than its 1800 s",
                             "details": {"folder": "base", "step": None, "mode": mode, "started_steps": True,
                                         "tail": ["#3 RUN make"]}},
                   "logs": [{"folder": "base", "size": 4, "complete": True}]}
        fake = self.fake([poll(state="failed", outcome=outcome)], logs={"base": b"log\n"}, need=())
        _, report = self.run_with(fake, self.spec)
        self.assertNotIn("upload", fake.actions())
        self.assertNotIn("start", fake.actions())
        from progon.summary import summary_lines
        return "\n".join(summary_lines(report)[0])

    def test_a_build_past_its_limit(self):
        shown = self.timed_out("build")
        self.assertIn("image base: image_build_timeout (the build took longer than image_build_timeout_seconds)",
                      shown)
        self.assertNotIn("waited", shown)
        # no step had begun: the line names none, and goes on to the tail
        self.assertIn("image base: image_build_timeout (the build took longer than image_build_timeout_seconds), "
                      "the last lines of its build:", shown.split("\n"))
        self.assertNotIn("at step", shown)

    def test_a_wait_past_its_limit(self):
        shown = self.timed_out("wait")
        self.assertIn("image base: image_build_timeout while it waited for another run's build of the image", shown)
        self.assertNotIn("the build took longer", shown)

    def test_a_stage_that_ends_between_contexts_reports_its_outcome_and_logs(self):
        plan = store.read_json(self.run_dir / "plan.json")
        plan["images"]["timeout_seconds"] = 60
        store.write_json(self.run_dir / "plan.json", plan)
        outcome = {"error": {"code": "image_build_timeout", "message": "the image stage took longer than its 60 s",
                             "details": {"folder": "ci", "mode": "build"}},
                   "logs": [{"folder": "ci", "size": 4, "complete": True}]}
        fake = self.fake([poll(state="failed", outcome=outcome)], logs={"ci": b"log\n"}, poll_seconds=1,
                         need=(BASE_TREE, FINAL_TREE),
                         context_steps=[(55, ok(tree=BASE_TREE, stored=True)),
                                        (5, fail("invalid_arguments", 2, {"state": "failed"}))])
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(report["meta"]["image_build"]["error"]["code"], "image_build_timeout")
        self.assertEqual((self.run_dir / "image" / "ci.log").read_bytes(), b"log\n")
        transfers = [timeout for action, _, timeout, _ in fake.stage if action == "--context"]
        self.assertEqual(transfers, [60, 5])
        self.assertNotIn("start", fake.actions())

    def past_the_clients_deadline(self, cancel=None):
        """A stage that never ends: polls of 480 s each against the stage's 1800 s and the client's 120 s on top."""
        polls = [poll(current={"folder": "base", "mode": "building", "step": 1, "steps": 3, "elapsed": 1})] * 6
        fake = self.fake(polls, need=(), poll_seconds=480, cancel=cancel)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        # The fourth poll ends at the deadline, so the client cancels without another poll.
        self.assertEqual(fake.actions(), ["status", "acquire", "image-build --begin"] + ["image-build --poll"] * 4
                         + ["image-build --cancel", "release"])
        [cancel_timeout] = [timeout for action, _, timeout, _ in fake.stage if action == "--cancel"]
        self.assertEqual(cancel_timeout, 30)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "image")
        self.assertIn("image_build_timeout_seconds=1800", stage["reason"])  # the profile key and its value

    def test_a_stage_past_the_clients_deadline_is_cancelled_and_nothing_runs(self):
        self.past_the_clients_deadline()

    def test_a_cancel_past_the_deadline_lost_on_the_network_ends_the_run_the_same(self):
        self.past_the_clients_deadline(cancel=(255, b"", b"ssh: connection reset"))


class ImageStageSessionTest(ImageStageCase):
    """Polls that get no answer: tried again every 5 s within 50 s of the last answer (the server's boundary is 60 s),
    no call going past it; then the stage is given up and the grant released."""

    def test_a_long_upload_requested_by_a_poll_refreshes_the_session(self):
        fake = self.fake([poll(need=[BASE_TREE]), poll(state="succeeded", outcome=SUCCEEDED)],
                         need=(), poll_seconds=1, context_steps=[(55, ok(tree=BASE_TREE, stored=True))])
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(report["meta"]["image_build"]["state"], "succeeded")

    def test_a_begin_without_a_reply_stops_at_the_session_boundary(self):
        fake = self.fake([], need=())
        run = fake.run
        timeouts = []

        def delayed_begin(host, argv, **kwargs):
            if "--begin" in argv:
                timeout = kwargs["timeout"]
                timeouts.append(timeout)
                self.clock.sleep(timeout)
                raise subprocess.TimeoutExpired(argv, timeout)
            return run(host, argv, **kwargs)

        fake.run = delayed_begin
        code, report = self.run_with(fake, self.spec)

        self.assertEqual((code, self.failed(report).get("cause")), (EXIT_INFRASTRUCTURE, "image_session_lost"))
        self.assertEqual(timeouts, [50])
        self.assertEqual(fake.actions()[-1], "release")

    def test_a_lost_context_reply_at_either_boundary_polls_without_sending_the_next_folder(self):
        reset = (255, b"", b"ssh: connection reset")
        for limit, elapsed, hold in ((45, 45, "25"), (1800, 45, "0")):
            with self.subTest(build_limit=limit):
                self.setUp()
                plan = store.read_json(self.run_dir / "plan.json")
                plan["images"]["timeout_seconds"] = limit
                store.write_json(self.run_dir / "plan.json", plan)
                fake = self.fake([poll(state="succeeded", outcome=SUCCEEDED)], need=(BASE_TREE, FINAL_TREE),
                                 context_steps=[(elapsed, reset)], poll_seconds=1)
                code, report = self.run_with(fake, self.spec)

                self.assertEqual(code, EXIT_GREEN)
                self.assertEqual(report["meta"]["image_build"]["state"], "succeeded")
                [context] = [argv for action, argv, _, _ in fake.stage if action == "--context"]
                self.assertEqual(context[context.index("--tree") + 1], BASE_TREE)
                [probe] = [argv for action, argv, _, _ in fake.stage if action == "--poll"]
                self.assertEqual(probe[probe.index("--seconds") + 1], hold)

    def test_a_lost_reply_to_a_long_upload_checks_what_the_live_stage_still_needs(self):
        reset = (255, b"", b"ssh: connection reset")
        fake = self.fake([poll(need=[BASE_TREE]), ("reset", 0), poll(need=[BASE_TREE]),
                          poll(state="succeeded", outcome=SUCCEEDED)], need=(), poll_seconds=1,
                         context_steps=[(55, reset), (0, ok(tree=BASE_TREE, stored=True))])
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(report["meta"]["image_build"]["state"], "succeeded")
        self.assertEqual([data for action, _, _, data in fake.stage if action == "--context"],
                         [b"archive of " + BASE_TREE.encode()] * 2)

    def test_context_recovery_stops_at_its_own_or_the_stage_deadline(self):
        reset = (255, b"", b"ssh: connection reset")
        for stage_limit, upload_time, polls, recovery_time in (
            (1800, 55, [("hang",), ("hang",)], 50),
            (60, 46, [("hang",)], 14),
        ):
            with self.subTest(stage_limit=stage_limit):
                plan = store.read_json(self.run_dir / "plan.json")
                plan["images"]["timeout_seconds"] = stage_limit
                store.write_json(self.run_dir / "plan.json", plan)
                fake = self.fake(polls, need=(BASE_TREE,), context_steps=[(upload_time, reset)])
                code, report = self.run_with(fake, self.spec)
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                stage = self.failed(report)
                self.assertEqual((stage["name"], stage.get("cause")), ("image", "image_context_recovery_timeout"))
                self.assertNotEqual(stage["reason"].partition(":")[0], str(None))
                first, _ = fake.poll_calls[0]
                self.assertEqual(self.clock.now - first, recovery_time)
                self.assertTrue(all(at + limit <= first + recovery_time for at, limit in fake.poll_calls))
                holds = [argv[argv.index("--seconds") + 1] for action, argv, _, _ in fake.stage
                         if action == "--poll"]
                self.assertEqual(holds, ["0"] * len(fake.poll_calls))
                self.assertEqual(fake.actions().count("image-build --context"), 1)
                self.assertEqual(fake.actions()[-1], "release")

    def test_a_lost_begin_and_context_reply_are_retried_with_the_same_grant_and_bytes(self):
        reset = (255, b"", b"ssh: connection reset")
        fake = self.fake([poll(state="succeeded", outcome=SUCCEEDED)], poll_seconds=1,
                         begin_replies=[reset, ok(stage_id="s-1", state="running", need=[BASE_TREE], replayed=True)],
                         context_steps=[(0, reset), (0, ok(tree=BASE_TREE, stored=False))])
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(report["meta"]["image_build"]["state"], "succeeded")
        begin = [(argv, data) for action, argv, _, data in fake.stage if action == "--begin"]
        contexts = [(argv, data) for action, argv, _, data in fake.stage if action == "--context"]
        self.assertEqual(begin, [begin[0], begin[0]])
        self.assertEqual(contexts, [contexts[0], contexts[0]])
        self.assertEqual(contexts[0][1], b"archive of " + BASE_TREE.encode())

    def test_polls_without_an_answer_are_tried_every_5_seconds_and_the_same_stage_is_followed_to_its_outcome(self):
        polls = [poll(current={"folder": "base", "mode": "building", "step": 1, "steps": 3, "elapsed": 1},
                      log=b"a\n"),
                 ("reset", 0), ("reset", 0), ("reset", 0),
                 poll(state="succeeded", outcome=SUCCEEDED, log=b"b\n", at=2)]
        fake = self.fake(polls, need=(), poll_seconds=5)
        code, report = self.run_with(fake, self.spec)
        self.assertEqual(code, EXIT_GREEN)
        starts = [at for at, _ in fake.poll_calls]
        self.assertEqual([b - a for a, b in zip(starts[1:], starts[2:])], [5, 5, 5])
        actions = fake.actions()
        self.assertEqual(actions.count("image-build --begin"), 1)  # the same stage, no second begin
        self.assertEqual((self.run_dir / orchestrate.IMAGE_STAGE_LOG).read_bytes(), b"a\nb\n")
        self.assertEqual((self.run_dir / "image" / "base.log").read_bytes(), LONG_LOG)
        self.assertEqual(report["meta"]["image_build"]["state"], "succeeded")

    def test_without_an_answer_for_50_seconds_the_client_gives_the_stage_up_before_the_servers_boundary(self):
        polls = [poll(current={"folder": "base", "mode": "building", "step": 1, "steps": 3, "elapsed": 1}),
                 ("reset", 44), ("hang",)]
        fake = self.fake(polls, need=(), poll_seconds=5)
        code, report = self.run_with(fake, self.spec)
        answered = fake.poll_calls[0][0] + 5
        last_start, last_timeout = fake.poll_calls[-1]
        self.assertEqual(last_start - answered, 49)  # tried again at the 49th second ...
        self.assertLessEqual(last_start + last_timeout, answered + 50)  # ... with a timeout that ends at the boundary
        self.assertEqual(len(fake.poll_calls), 3)  # and none after it
        last_poll = [argv for action, argv, _, _ in fake.stage if action == "--poll"][-1]
        self.assertEqual(last_poll[last_poll.index("--seconds") + 1], "0")
        self.assertLess(self.clock.now - answered, 60)
        actions = fake.actions()
        self.assertEqual(actions[-1], "release")
        self.assertNotIn("upload", actions)
        self.assertNotIn("start", actions)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual((stage["name"], stage.get("cause")), ("image", "image_session_lost"))
        self.assertIn("no answer of the image stage for 50 s", self.failed(report)["reason"])

    def test_each_poll_waits_on_the_server_at_most_until_its_timeout_reaches_the_boundary(self):
        polls = [poll(current={"folder": "base", "mode": "building", "step": 1, "steps": 3, "elapsed": 1}),
                 ("reset", 20), poll(state="succeeded", outcome=SUCCEEDED)]
        fake = self.fake(polls, need=(), poll_seconds=5)
        self.run_with(fake, self.spec)
        held = [int(argv[argv.index("--seconds") + 1]) for action, argv, _, _ in fake.stage if action == "--poll"]
        self.assertEqual(held[:2], [25, 25])  # a whole hold while the session has room for it and its slack
        self.assertEqual(held[2], 5)  # 25 s left: 5 s on the server and 20 s of slack
        self.assertEqual(fake.poll_calls[2][1], 25)


class RunnerCpuTest(RunFlowCase):
    """meta.runner_cpu as the run's report.json keeps it, and a journal the project damaged changes nothing else."""

    def replies(self, files, test_lines=None):
        replies = default_replies()
        replies["results"] = (0, results_tar([("test", "start", "", "1"), ("test", "done", "0", "5")],
                                             test_lines or [{"Action": "pass", "Package": "p", "Test": "TestA",
                                                             "Elapsed": 0}], files), b"")
        return replies

    def test_the_journal_reaches_the_report(self):
        code, report = self.run_with(FakeServer(self.clock, self.replies({"progon/cpu.tsv": CPU_JOURNAL})))
        self.assertEqual(code, EXIT_GREEN)
        runner_cpu = report["meta"]["runner_cpu"]
        self.assertEqual((runner_cpu["state"], runner_cpu["scope"], runner_cpu["seconds"], runner_cpu["periods"],
                          runner_cpu["throttled"], runner_cpu["throttled_share"], runner_cpu["throttled_seconds"],
                          runner_cpu["pressure"], runner_cpu["host_pressure"]),
                         ("measured", "test", 20, 200, 80, 0.4, 6.0, 0.2, 0.1))

    def test_without_a_journal_the_report_has_no_runner_cpu(self):
        code, report = self.run_with(FakeServer(self.clock, self.replies({})))
        self.assertEqual(code, EXIT_GREEN)
        self.assertNotIn("runner_cpu", report["meta"])

    def test_a_failed_run_names_its_cpu_in_the_summary(self):
        failing = [{"Action": "fail", "Package": "p", "Test": "TestA", "Elapsed": 0}]
        code, report = self.run_with(FakeServer(self.clock, self.replies({"progon/cpu.tsv": CPU_JOURNAL}, failing)))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        from tests.test_cpu import LIMIT, hints
        self.assertEqual(hints(self.lines), [(None, LIMIT, [40])])

    def test_a_damaged_journal_leaves_a_passed_run_green_and_its_state_kept(self):
        huge = ("cgroup\tv2\nphase\ttest\tbegin\t1700000000\t0\t0\t0\t0\t0\t0\n"
                "phase\ttest\tend\t1700000020\t1\t1\t1\t%s\t1\t1\n" % ("9" * 400))
        cases = {"a counter no float holds": huge.encode(),
                 "larger than a runner writes": b"cgroup\tv2\n" + b"9" * (1 << 20),
                 "not text": b"cgroup\tv2\n\xff\xfe\x00\t\t\n" + bytes(range(256)),
                 "a header not of the runner": b"cgroup\tv3\n" + CPU_JOURNAL.split(b"\n", 1)[1]}
        from progon import state
        for case, journal in cases.items():
            with self.subTest(case=case):
                self.setUp()
                # an incremental state file the run keeps: the earlier bytes in the store, the run's in its results
                kept = self.home / "state" / "demo"
                kept.mkdir(parents=True)
                (kept / "cache.json").write_bytes(b"from the earlier run\n")
                store.write_json(self.run_dir / "plan.json", dict(PLAN, state={
                    "files": ["cache.json"], "dir": str(kept), "restored": ["cache.json"], "fresh": False}))
                files = {"progon/cpu.tsv": journal, state.RESULTS_DIR + "/cache.json": b"from this run\n",
                         state.MANIFEST_DIR + "/cache.json.txt": b"file\n"}
                code, report = self.run_with(FakeServer(self.clock, self.replies(files)))
                self.assertEqual(code, EXIT_GREEN, report["stages"])
                self.assertEqual(verdict(report)[0], EXIT_GREEN)
                self.assertEqual(report["meta"]["runner_cpu"]["state"], "unavailable")
                self.assertEqual(report["meta"]["state"]["saved"], ["cache.json"])
                self.assertEqual((kept / "cache.json").read_bytes(), b"from this run\n")


def diagnostics_reply(*events):
    return ok(events=list(events), refusal_digest={"groups": [], "dropped": 0})


class BrokerRefusalTest(RunFlowCase):
    """`broker_refusal = "fail"`: the first reported refusal ends the run as an infrastructure failure."""

    def setUp(self):
        super().setUp()
        store.write_json(self.run_dir / "plan.json", dict(PLAN, broker_refusal="fail"))

    def replies(self, diagnostics, waits):
        replies = default_replies()
        replies["diagnostics"] = diagnostics
        replies["wait"] = waits
        replies["results"] = (0, STAGED_RESULTS, b"")
        return replies

    def test_a_budget_refusal_names_its_numbers_in_the_stop_and_the_verdict(self):
        # The reason is at most 300 characters: the long message gives way, the numbers stay whole.
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(OVER_BUDGET), ok(state="running")))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        reason = self.failed(report)["reason"]
        self.assertTrue(reason.startswith("broker refused budget_exceeded 403: POST /containers/e6e6"), reason)
        self.assertTrue(reason.endswith("... " + OVER_BUDGET_NUMBERS), reason)
        self.assertLessEqual(len(reason), 300)
        stops = [line for line in self.lines if line.startswith("stopping: broker refused budget_exceeded 403")]
        self.assertEqual(len(stops), 1, self.lines)
        self.assertIn(OVER_BUDGET_NUMBERS + '; broker_refusal = "fail" ends the run', stops[0])
        summary = (self.run_dir / "summary.txt").read_text()
        self.assertIn("reason=" + reason + " log=", summary)

    def test_the_saved_diagnostics_keep_the_details_of_the_first_and_the_latest_refusal(self):
        later = dict(OVER_BUDGET, at="2026-11-16T11:52:40+00:00",
                     details={"limit_cpu": 2.0, "limit_memory_bytes": 2147483648, "requested_cpu": 0.5,
                              "requested_memory_bytes": 268435456, "used_cpu": 1.75, "used_memory_bytes": 2013265920})
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(OVER_BUDGET, later), ok(state="running")))
        _, report = self.run_with(fake)
        broker = report["meta"]["broker"]
        self.assertEqual((broker["first"]["at"], broker["first"]["details"]),
                         ("2026-11-16T11:52:15+00:00", OVER_BUDGET["details"]))
        self.assertEqual([(item["at"], item["details"]) for item in broker["latest"]],
                         [("2026-11-16T11:52:40+00:00", later["details"])])

    def test_a_refusal_naming_a_multiline_entry_that_is_not_utf_8_keeps_the_summary_one_line(self):
        # An image archive entry name with a line break and a byte that is not UTF-8 (the server's surrogateescape).
        unsafe = {"at": "2026-11-16T11:52:15+00:00", "kind": "broker_refusal", "code": "unsafe_load_archive",
                  "http_status": 400, "message": "POST /images/load: Unsafe image archive",
                  "details": {"rule": "unknown_entry", "entry": "evil\n\udcff.tar"}}
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(unsafe), ok(state="running")))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        reason = ("broker refused unsafe_load_archive 400: POST /images/load: Unsafe image archive "
                  "(entry=evil .tar, rule=unknown_entry)")  # in the order of the saved diagnostics.json
        self.assertEqual(self.failed(report)["reason"], reason)
        summary = (self.run_dir / "summary.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual([line for line in summary if line.startswith("infrastructure failure:")],
                         ["infrastructure failure: stage=test reason=%s log=%s" % (reason, self.failed(report)["log"])])
        kept = json.loads((self.run_dir / "server" / "diagnostics.json").read_text())["events"][0]["details"]
        self.assertEqual(kept["entry"], "evil\n\udcff.tar")  # the diagnostics keep the name as it came

    def test_a_refusal_seen_during_the_run_stops_it_as_an_infrastructure_failure_and_releases(self):
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(PULL_FIRST, HOST_NETWORK), ok(state="running")))
        code, report = self.run_with(fake)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual((stage["name"], stage["reason"]),
                         ("test", "broker refused unsafe_network 403: POST /containers/create: "
                                  "Host networking is forbidden"))
        self.assertTrue(stage["log"].endswith("results/runner.log"))  # the test stage's log; the sample has no stream
        commands = fake.commands()
        # stopped on the first diagnostics read, not at the timeout; the stop is followed by a wait of 0 s
        self.assertEqual(fake.wait_seconds(), ["15", "0"])
        self.assertLess(commands.index("stop"), commands.index("results"))
        self.assertEqual(commands[-2:], ["release", "diagnostics"])  # the final diagnostics follow the release
        self.assertIn('stopping: broker refused unsafe_network 403: POST /containers/create: Host networking is '
                      'forbidden; broker_refusal = "fail" ends the run', self.lines)
        summary = (self.run_dir / "summary.txt").read_text().splitlines()
        self.assertIn("infrastructure failure: stage=test reason=broker refused unsafe_network 403: POST "
                      "/containers/create: Host networking is forbidden log=%s" % stage["log"], summary)
        self.assertIn("broker refused 1 request(s): unsafe_network 403 ×1", summary)
        self.assertIn("where: vm1 (h1), grant g-1", summary)
        # the same refusal in a mutation run: what the tool wrote is still read, its mutants with their fingerprints
        self.setUp()
        (self.run_dir / "src" / "m.py").write_text(BIG)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, broker_refusal="fail", kind="mutation", adapter="fake",
                                                          options={}, selection={"targets": []}))
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(PULL_FIRST, HOST_NETWORK), ok(state="running")))
        with mock.patch("progon.orchestrate.get_adapter", return_value=PlacingMutation()):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(self.failed(report)["name"], "test")
        self.assertFalse([s for s in report["stages"] if s["name"] == "collection"])
        known, deletion, unknown = report["mutation"]["mutants"]
        self.assertEqual((known["fingerprint"]["fragment"], deletion["fingerprint"]["replacement"]), ("x + 100", ""))
        self.assertNotIn("fingerprint", unknown)

    def test_a_refusal_between_the_last_read_and_the_exit_fails_a_run_that_would_be_green(self):
        fake = FakeServer(self.clock, self.replies([diagnostics_reply(), diagnostics_reply(HOST_NETWORK)],
                                                   [ok(state="running"), ok(state="exited", exit_code=0)]))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertNotIn("stop", fake.commands())
        self.assertEqual(self.failed(report)["name"], "test")
        self.assertEqual(report["results"]["tests"][0]["status"], model.PASSED)

    def test_the_stage_is_the_one_the_runner_was_in_when_the_broker_refused(self):
        early = dict(HOST_NETWORK, at="2026-11-16T11:52:05Z")  # during `preparation`
        fake = FakeServer(self.clock, self.replies([diagnostics_reply(), diagnostics_reply(early)],
                                                   [ok(state="running"), ok(state="exited", exit_code=0)]))
        code, report = self.run_with(fake)
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "preparation"))

    def test_the_refusal_is_the_cause_of_a_run_that_also_timed_out(self):
        # Two live reads (at 15 s and 45 s of the 60 s timeout) see nothing; the export after the timeout stop
        # has the refusal, and the timeout is not the verdict.
        fake = FakeServer(self.clock, self.replies([diagnostics_reply(), diagnostics_reply(),
                                                    diagnostics_reply(HOST_NETWORK)], ok(state="running")))
        code, report = self.run_with(fake)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))
        self.assertTrue(any(s.get("timeout") for s in report["stages"]))

    def test_routine_refusals_do_not_fail_the_run(self):
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(PULL_FIRST),
                                                   [ok(state="running"), ok(state="exited", exit_code=0)]))
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertNotIn("stop", fake.commands())

    def test_with_report_a_refusal_is_listed_and_the_run_goes_on_to_its_verdict(self):
        store.write_json(self.run_dir / "plan.json", PLAN)  # a plan without the key: "report"
        fake = FakeServer(self.clock, self.replies(diagnostics_reply(HOST_NETWORK),
                                                   [ok(state="running"), ok(state="exited", exit_code=0)]))
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertNotIn("stop", fake.commands())
        self.assertEqual(report["meta"]["broker"]["refused"], 1)



class PerHostServer(FakeServer):
    """FakeServer whose `acquire` and `release` on one host answer from their own replies."""

    def __init__(self, clock, replies, host, own):
        super().__init__(clock, replies)
        self.host = host
        self.own = {k: list(v) if isinstance(v, list) else [v] for k, v in own.items()}

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        command = argv[2]
        if host == self.host and command in self.own:
            data = None if stdin is None else stdin if isinstance(stdin, bytes) else stdin.read()
            self.records.append((host, command, list(argv), data))  # as on the common path
            self.calls.append((host, command))
            self.argvs.append(list(argv))
            if data is not None:
                self.stdin[command] = data
                self.bodies.setdefault(command, []).append(data)
            queue = self.own[command]
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return super().run(host, argv, stdin, stdout, timeout, interrupt)


SILENT = (255, b"", b"client_loop: send disconnect: Broken pipe\n")


class VmChoiceNotesTest(RunFlowCase):
    """The summary names a VM the choice skipped and a VM whose acquire got no reply (docs/configuration.md)."""

    def summary(self):
        return (self.run_dir / "summary.txt").read_text().splitlines()

    def test_an_orphan_grant_on_the_silent_vm_is_released_and_the_summary_says_so(self):
        fake = PerHostServer(self.clock, default_replies(), "u@h1", {
            "acquire": [SILENT, SILENT, ok(grant_id="g-orphan", token="tok-O", replayed=True)],
            "release": ok(state="released")})
        code, report = self.run_with(fake)
        self.assertEqual((code, report["meta"]["vm"]), (EXIT_GREEN, "vm2"))
        self.assertEqual([c for h, c in fake.calls if h == "u@h1"], ["status", "acquire", "acquire", "acquire",
                                                                    "release"])
        self.assertIn("vm1 did not answer acquire; ran on vm2 (the grant it made on vm1 is released)", self.summary())
        self.assertIn("vm1 reclaim: the grant it made on vm1 is released",
                      (self.run_dir / CALLS_LOG).read_text())

    def test_an_acquire_reply_without_a_token_counts_as_no_reply_and_its_grant_is_reclaimed(self):
        no_token = ok(grant_id="g-orphan", workdir=ROOT + "/runs/g-orphan", activation_deadline="d")
        fake = PerHostServer(self.clock, default_replies(), "u@h1", {
            "acquire": [no_token, no_token, ok(grant_id="g-orphan", token="tok-O", replayed=True)],
            "release": ok(state="released")})
        code, report = self.run_with(fake)
        self.assertEqual((code, report["meta"]["vm"]), (EXIT_GREEN, "vm2"))
        self.assertEqual([c for h, c in fake.calls if h == "u@h1"], ["status", "acquire", "acquire", "acquire",
                                                                    "release"])

    def test_a_possible_grant_is_reclaimed_also_when_no_vm_grants_the_run(self):
        no_token = ok(grant_id="g-orphan", workdir=ROOT + "/runs/g-orphan", activation_deadline="d")
        replies = default_replies()
        replies["acquire"] = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "retryable": True})
        fake = PerHostServer(self.clock, replies, "u@h1", {
            "acquire": [no_token, no_token, ok(grant_id="g-orphan", token="tok-O", replayed=True)],
            "release": ok(state="released")})
        code, report = self.run_with(fake)
        self.assertEqual((code, self.failed(report)["name"]), (EXIT_INFRASTRUCTURE, "quota"))
        self.assertEqual([c for h, c in fake.calls if h == "u@h1"][-2:], ["acquire", "release"])
        self.assertIn("vm1 did not answer acquire (the grant it made on vm1 is released)",
                      (self.run_dir / "summary.txt").read_text())

    def test_a_silent_vm_that_stays_unreachable_is_left_to_expire(self):
        fake = PerHostServer(self.clock, default_replies(), "u@h1", {"acquire": SILENT})
        code, report = self.run_with(fake)
        self.assertEqual((code, report["meta"]["vm"]), (EXIT_GREEN, "vm2"))
        notes = [line for line in self.summary() if line.startswith("vm1 ")]
        self.assertEqual(len(notes), 1)
        self.assertRegex(notes[0], r"^vm1 did not answer acquire; ran on vm2 \(vm1 still did not answer; a possible "
                                   r"grant there expires by \d\d:\d\d UTC\)$")
        self.assertNotIn("release", [c for h, c in fake.calls if h == "u@h1"])

    def test_a_skipped_vm_is_named_in_the_summary(self):
        memory = reach.HostMemory(self.home)
        memory.failed("u@h1", memory.now(), "timeout")
        fake = FakeServer(self.clock, default_replies())
        code, report = self.run_with(fake)
        self.assertEqual((code, report["meta"]["vm"]), (EXIT_GREEN, "vm2"))
        self.assertNotIn("u@h1", [h for h, _ in fake.calls])
        self.assertRegex(self.summary()[1], r"^vm1 skipped: unreachable since \d\d:\d\d, next probe \d\d:\d\d UTC$")

    BUSY = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "retryable": True})

    def silent_vm1(self, vm2_acquire=None, release=ok(state="released"), cancel=False):
        """vm1 silent on its acquire, its grant then reclaimed (the repeat answers `replayed`), that release answering
        `release`; vm2's acquire answers `vm2_acquire` (by default a grant). `cancel`: vm2 busy within a quota wait
        of 600 s, and SIGTERM in its pause."""
        replies = default_replies()
        if vm2_acquire is not None:
            replies["acquire"] = vm2_acquire
        if cancel:
            self.clock = CancelInPauseClock()
        fake = PerHostServer(self.clock, replies, "u@h1", {
            "acquire": [SILENT, SILENT, ok(grant_id="g-orphan", token="tok-O", replayed=True)], "release": release})
        if cancel:
            self.clock.fake = fake
        code, report = self.run_with(fake, dict(SPEC, quota_wait_seconds=600) if cancel else None)
        return fake, code, report

    def test_a_cancel_during_the_quota_wait_ends_cancelled_and_reclaims_the_silent_vm_s_grant(self):
        fake, code, report = self.silent_vm1(self.BUSY, cancel=True)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        failed = self.failed(report)
        self.assertEqual(failed["name"], "quota")
        self.assertTrue(failed["cancelled"])
        # after the signal only the reclaim on vm1: no round of the wait asks again
        self.assertEqual(fake.calls[self.clock.calls:], [("u@h1", "acquire"), ("u@h1", "release")])
        self.assertEqual(report["meta"]["vm_notes"],
                         ["vm1 did not answer acquire (the grant it made on vm1 is released)"])

    def test_an_acquire_ended_by_a_server_error_reclaims_the_silent_vm_s_grant(self):
        fake, code, report = self.silent_vm1(fail("invalid_arguments", 2))
        failed = self.failed(report)
        self.assertEqual(failed["name"], "quota")
        self.assertIn("invalid_arguments", failed["reason"])
        self.assertEqual([c for h, c in fake.calls if h == "u@h1"][-2:], ["acquire", "release"])
        self.assertEqual(report["meta"]["vm_notes"],
                         ["vm1 did not answer acquire (the grant it made on vm1 is released)"])

    def reclaim_release_fails(self, **how):
        """The reclaim's release gets no reply twice: the grant stays a release debt the next command releases."""
        fake, code, report = self.silent_vm1(release=SILENT, **how)
        self.assertEqual([c for h, c in fake.calls if h == "u@h1"][-3:], ["acquire", "release", "release"])
        path = debts.directory(self.home) / "g-orphan.json"
        self.assertTrue(path.is_file(), report["meta"].get("vm_notes"))
        self.assertEqual((store.read_json(path)["grant_id"], store.read_json(path)["host"]), ("g-orphan", "u@h1"))
        self.assertEqual(len([n for n in report["meta"]["vm_notes"] if n.startswith("vm1 did not answer acquire")]), 1)
        return report

    def test_a_reclaim_whose_release_fails_is_a_debt_when_another_vm_takes_the_run(self):
        self.assertEqual(self.reclaim_release_fails()["meta"]["vm"], "vm2")

    def test_a_reclaim_whose_release_fails_is_a_debt_when_no_vm_grants_the_run(self):
        self.reclaim_release_fails(vm2_acquire=self.BUSY)

    def test_a_reclaim_whose_release_fails_is_a_debt_when_the_acquire_ends_with_a_server_error(self):
        self.reclaim_release_fails(vm2_acquire=fail("invalid_arguments", 2))

    def test_a_reclaim_whose_release_fails_is_a_debt_when_the_run_is_cancelled_while_it_waits(self):
        self.reclaim_release_fails(vm2_acquire=self.BUSY, cancel=True)



class OwnerOnTheWireCase(unittest.TestCase):
    """`progon demo unit --background` from a git repository, with one configuration file for every session: the run
    is prepared by the command and asks the VMs from the supervisor, as a background run does. Only what every client
    has is used here (the command line, load_config, prepare, supervise), so the same test runs on any of them."""

    def setUp(self):
        import subprocess
        if not shutil.which("git"):
            self.skipTest("git is not installed in this environment")
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.config_file = self.root / "config.toml"
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.config_file), "PROGON_HOME": str(self.root / "home"),
            "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": ROOT, "PROGON_NO_AUTO_UPDATE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("PROGON_OWNER", "PROGON_ENV_SCRIPT", "PROGON_AUTO_UPDATED", "PROGON_OWNER_WARNED",
                     "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "GROK_SESSION_ID", "KIMI_CODE_SESSION_ID"):
            os.environ.pop(name, None)
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "go.mod").write_text("module example.com/demo\n")
        (repo / "a.go").write_text("package demo\n")
        for argv in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "A"]):
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True)
        self.profile = self.root / "demo.toml"
        self.profile.write_text('schema = 1\nroot = "repo"\n[defaults]\nadapter = "go"\nimage = "golang:1.27"\n'
                                '[kind.unit]\n')
        self.started = []
        checkout = install.Installation(install.CHECKOUT, "/src/progon")  # no auto-update
        for patcher in (mock.patch("progon.cli.installation", return_value=checkout),
                        mock.patch("progon.server.local_transport", return_value=object()),
                        mock.patch("progon.orchestrate.start_background",
                                   side_effect=lambda config, run_dir: self.started.append(run_dir))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lines = []

    def start(self, session, *options):
        """The run the command prepares with CLAUDE_CODE_SESSION_ID `session` and `options`."""
        from progon.cli import main
        os.environ["CLAUDE_CODE_SESSION_ID"] = session
        before = len(self.started)
        with mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
            code = main(["demo", "unit", "--background", *options, "--profile", str(self.profile)])
        self.assertEqual((code, len(self.started)), (0, before + 1), out.getvalue() + err.getvalue())
        self.said = (out.getvalue(), err.getvalue())  # the stdout and stderr of the command
        return self.started[-1]

    def supervise(self, run_dir, fake):
        """The run's supervisor with the configuration as it is now, against `fake`."""
        from progon.config import load_config
        return supervise(load_config(), run_dir, lambda line, final=False: self.lines.append(line), transport=fake,
                         clock=fake.clock)

    @staticmethod
    def owners(fake, command, host=None):
        """The value after --owner in each `command` the fake got (on `host`, when given), in order."""
        return [argv[argv.index("--owner") + 1] for on, name, argv, _ in fake.records
                if name == command and host in (None, on)]

    def assert_asked_with(self, fake, owner):
        """`status` and `acquire` reached the fake, then each carries `owner`."""
        for command in ("status", "acquire"):
            found = self.owners(fake, command)
            self.assertTrue(found, "no %s reached the VMs" % command)
            self.assertEqual(found, [owner] * len(found), command)


class TwoSessionsTest(OwnerOnTheWireCase):
    """Two sessions of one agent environment, on one configuration file, are two owners on the VMs."""

    def test_two_sessions_on_one_configuration_ask_with_owners_of_their_own(self):
        cases = (('[run]\nowner = "team"\n', "team/claude=sessone", "team/claude=sesstwo"),
                 ("", "me@box/claude=sessone", "me@box/claude=sesstwo"))
        with mock.patch("getpass.getuser", return_value="me"), mock.patch("socket.gethostname", return_value="box"):
            for text, first, second in cases:
                with self.subTest(configuration=text):
                    self.config_file.write_text(text)
                    for session, owner in (("sessone", first), ("sesstwo", second)):
                        run_dir = self.start(session)
                        fake = FakeServer(Clock(), default_replies())
                        self.assertEqual(self.supervise(run_dir, fake), EXIT_GREEN)
                        self.assert_asked_with(fake, owner)


class OwnerKeptForTheRunTest(OwnerOnTheWireCase):
    """Every request of a run that carries the owner carries the one it was prepared with, whatever its sources say
    by the time the request is made (docs/configuration.md "The run owner")."""

    OWNER = "team/claude=sessa"

    def prepared(self, session="sessa", *options):
        """A run prepared with run.owner `team` and the session `session`, its owner read back from its state."""
        self.config_file.write_text('[run]\nowner = "team"\n')
        run_dir = self.start(session, *options)
        self.assertEqual(store.read_json(run_dir / "state.json")["owner"], "team/claude=" + session)
        return run_dir

    def change_sources(self):
        """Every source of the owner says another usable owner now."""
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sessb"
        os.environ["PROGON_OWNER"] = "x"
        self.config_file.write_text('[run]\nowner = "other"\n')

    def test_a_background_run_asks_every_vm_with_its_prepared_owner(self):
        run_dir = self.prepared()
        self.change_sources()
        fake = FakeServer(Clock(), default_replies())
        self.assertEqual(self.supervise(run_dir, fake), EXIT_GREEN)
        self.assertEqual(sorted(host for host, command, _, _ in fake.records if command == "status"),
                         ["u@h1", "u@h2"])
        self.assertEqual(fake.commands().count("acquire"), 1)
        self.assertEqual(self.owners(fake, "status") + self.owners(fake, "acquire"), [self.OWNER] * 3)

    def test_the_repeats_the_other_vm_and_the_grant_taken_back_carry_the_prepared_owner(self):
        run_dir = self.prepared()
        self.change_sources()
        fake = PerHostServer(Clock(), default_replies(), "u@h1", {
            "acquire": [SILENT, SILENT, ok(grant_id="g-orphan", token="tok-O", replayed=True)],
            "release": ok(state="released")})
        self.assertEqual(self.supervise(run_dir, fake), EXIT_GREEN)
        # two silent acquires on vm1, the grant on vm2, then the repeat on vm1 that names the grant vm1 made; status
        # and the other calls may come in between
        acquires = [(index, host) for index, (host, command, _, _) in enumerate(fake.records) if command == "acquire"]
        self.assertEqual([host for _, host in acquires], ["u@h1", "u@h1", "u@h2", "u@h1"])
        repeat = acquires[-1][0]
        release = next((argv for host, command, argv, _ in fake.records[repeat + 1:]
                        if host == "u@h1" and command == "release"), None)
        self.assertIsNotNone(release, "no release on vm1 after the repeat")
        self.assertEqual(release[release.index("--grant") + 1], "g-orphan")
        self.assertEqual(self.owners(fake, "acquire", "u@h1"), [self.OWNER] * 3)
        self.assertEqual(self.owners(fake, "acquire", "u@h2"), [self.OWNER])
        self.assertEqual(self.owners(fake, "status"), [self.OWNER] * 2)

    def test_the_parts_of_a_split_run_ask_with_the_owner_they_were_prepared_with(self):
        from progon import group
        from progon.adapters import get_adapter
        from progon.config import load_config
        from progon.profile import load_profile
        self.config_file.write_text('[run]\nowner = "team"\n')
        os.environ["CLAUDE_CODE_SESSION_ID"] = "sessa"
        profile = load_profile(self.profile, "unit")
        adapter = get_adapter(profile.adapter)
        selection = adapter.parse_narrowing([], profile)
        group.create(load_config(), profile, adapter, [selection, selection], {})
        self.assertEqual(len(self.started), 2)
        self.change_sources()
        for run_dir in self.started:
            with self.subTest(part=run_dir.name):
                fake = FakeServer(Clock(), default_replies())
                self.assertEqual(self.supervise(run_dir, fake), EXIT_GREEN)
                self.assert_asked_with(fake, self.OWNER)

    def test_the_identity_value_reaches_the_vm_only_in_the_owner(self):
        mark = "idZqX9mark"
        owner = "team/claude=" + mark
        run_dir = self.prepared(mark, "--keep")  # kept: the calls log of the run is there to read after it
        out, err = self.said
        self.assertTrue(out)  # the command said what it started
        self.assertNotIn(mark, out)
        self.assertNotIn(mark, err)
        spec = store.read_json(run_dir / "run.json")
        self.assertEqual(spec["owner"], owner)
        self.assertNotIn(mark, json.dumps(spec["runner"]))
        self.assertNotIn(mark, spec["task"])
        self.change_sources()
        fake = FakeServer(Clock(), default_replies())
        self.assertEqual(self.supervise(run_dir, fake), EXIT_GREEN)
        self.assertEqual(self.owners(fake, "status") + self.owners(fake, "acquire"), [owner] * 3)
        for _, _, argv, _ in fake.records:  # every other word of every call
            words = list(argv)
            if "--owner" in words:
                del words[words.index("--owner") + 1]
            self.assertFalse([word for word in words if mark in word], argv)
        self.assertTrue(fake.bodies.get("start"))
        for body in fake.bodies["start"]:
            self.assertNotIn(mark, body.decode())
        self.assertNotIn(mark, json.dumps([json.loads(body)["environment"] for body in fake.bodies["start"]]))
        self.assertEqual(len(fake.bodies.get("upload", [])), 1)
        unpacked = self.root / "uploaded"
        unpacked.mkdir()
        archive.unpack(io.BytesIO(fake.bodies["upload"][0]), unpacked)
        files = [path for path in unpacked.rglob("*") if path.is_file()]
        self.assertTrue(files)
        for path in unpacked.rglob("*"):
            self.assertNotIn(mark, str(path.relative_to(unpacked)))
            if path.is_file():
                self.assertNotIn(mark.encode(), path.read_bytes(), path)
        self.assertTrue(self.lines)
        self.assertFalse([line for line in self.lines if mark in line])
        for name in ("summary.txt", "report.json", CALLS_LOG):
            self.assertNotIn(mark, (run_dir / name).read_text(), name)


DECLARED = ["repo/mutants/**/*.meta"]
FEATURES = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1", activation_deadline="d",
              features=["export_paths"])


class DeclaringGo(GoAdapter):
    """The Go adapter declaring files under repo/; records what it was asked with."""

    def __init__(self):
        self.asked = []

    def export_paths(self, profile, selection, ctx):
        self.asked.append((profile.kind, selection, ctx.repo_dir))
        return list(DECLARED)


class DeclaredExportsTest(RunFlowCase):
    """The declared files of a run: asked when it is prepared, sent only to a server that takes them."""

    @unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
    def test_prepare_asks_the_adapter_and_keeps_its_patterns_with_the_spec(self):
        import subprocess
        from progon.profile import load_profile
        project = self.home / "proj"
        project.mkdir()
        (project / "a.go").write_text("package p\n")
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):  # the snapshot is a git tree's
            subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            *args], check=True, capture_output=True)
        (self.home / "demo.toml").write_text('schema = 1\nroot = "proj"\n[defaults]\nadapter = "go"\n'
                                             'image = "golang:1.24"\n[kind.unit]\n')
        profile = load_profile(self.home / "demo.toml", "unit")
        adapter = DeclaringGo()
        selection = adapter.parse_narrowing([], profile)
        asked = []

        def room(size, made):
            self.assertEqual(made, run_dir_of)
            # the runner script is written after the history bundle and the kept state: all of them are counted
            asked.append((size, (run_dir_of / "plan.json").exists(),
                          (run_dir_of / "src" / orchestrate.script.SCRIPT_DIR / orchestrate.script.SCRIPT_NAME).is_file()))
        run_dir_of = self.config.runs_dir / "demo-unit-2"
        run_dir = orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-unit-2", room=room)
        self.assertEqual(store.read_json(run_dir / "run.json")["export_paths"], DECLARED)
        self.assertEqual(adapter.asked, [("unit", selection, "/work/repo")])
        # (progon-264) the room is asked of the finished snapshot as it stands on disk, before the plan is written
        self.assertEqual(asked, [(retention.dir_bytes(run_dir / "src"), False, True)])
        self.assertGreater(asked[0][0], 0)

        def refuse(size, made):
            raise ProgonError("snapshot", "estimated: only 1 MiB free")
        with self.assertRaises(ProgonError):
            orchestrate.prepare(self.config, profile, adapter, selection, {}, run_id="demo-unit-3", room=refuse)
        self.assertFalse((self.config.runs_dir / "demo-unit-3").exists())  # the refusal leaves no run behind

    def spec(self):
        return dict(SPEC, export_paths=list(DECLARED))

    def test_a_server_that_takes_them_gets_the_patterns_in_every_start_of_the_run(self):
        replies = default_replies()
        replies["acquire"] = FEATURES
        fake = FakeServer(self.clock, replies)
        _, report = self.run_with(fake, self.spec())
        bodies = [json.loads(body) for body in fake.bodies["start"]]
        self.assertTrue(bodies)
        for body in bodies:
            self.assertEqual(body, dict(RUNNER, export_paths=DECLARED))
        self.assertIs(report["meta"]["export"]["server_unsupported"], False)

    def test_a_server_without_the_feature_gets_the_spec_without_the_key(self):
        fake = FakeServer(self.clock, default_replies())
        _, report = self.run_with(fake, self.spec())
        self.assertEqual([json.loads(body) for body in fake.bodies["start"]], [RUNNER])
        self.assertIs(report["meta"]["export"]["server_unsupported"], True)

    def test_in_a_mixed_pool_the_vm_that_grants_the_run_decides(self):
        # vm1 (more room) is chosen unless it is skipped; only one of the two names the feature
        for featured, skip_h1, sent in (("u@h1", False, True), ("u@h1", True, False),
                                        ("u@h2", False, False), ("u@h2", True, True)):
            with self.subTest(featured=featured, skip_h1=skip_h1):
                self.setUp()
                if skip_h1:
                    memory = reach.HostMemory(self.home)
                    memory.failed("u@h1", memory.now(), "timeout")
                fake = PerHostServer(self.clock, default_replies(), featured, {"acquire": FEATURES})
                _, report = self.run_with(fake, self.spec())
                self.assertEqual(report["meta"]["vm"], "vm2" if skip_h1 else "vm1")
                body = json.loads(fake.bodies["start"][-1])
                self.assertEqual("export_paths" in body, sent)


def exported_results(marker=None, files=(), own=False):
    """The results of a mutation run whose archive also has declared files: `.progon-export/repo/<path>` for each
    of `files` ({path: bytes}) and, unless None, the marker last. `own`: the tree is the run's own results/ copied by
    an older server (the same names)."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t0\t5\n")
        (tree / "progon" / "phase.txt").write_text("done\n")
        (tree / "fake").mkdir()
        (tree / "runner.log").write_text("runner output\n")
        for path, data in dict(files).items():
            target = tree / ".progon-export" / "repo" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        if marker is not None:
            (tree / ".progon-export" / "export.json").write_text(json.dumps(marker))
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


class RecordingMutation(MutationAdapter):
    """A mutation adapter that keeps the Export its collect got."""
    name = "fake"
    default_install = ""

    def __init__(self):
        self.exports = []

    def collect(self, report_dir, options, selection, export=None):
        self.exports.append(export)
        return [], [], model.new_mutation("fake", [], model.NONE, "final")


class ExportCollectTest(RunFlowCase):
    MARKER = {"declared": DECLARED, "matched_per_pattern": {DECLARED[0]: 3}, "unmatched": [], "exported": 2,
              "skipped": [{"path": "repo/mutants/c.meta", "reason": "symlink"}], "skipped_total": 1,
              "changed": ["repo/mutants/b.meta"], "limit_hit": None, "failed": None}
    # c.meta is skipped by the marker: also when the archive has a file of that name, it is not whole
    FILES = {"mutants/a.meta": b"a whole", "mutants/b.meta": b"b changed", "mutants/c.meta": b"c skipped"}

    def collected(self, results, features=True):
        plan = dict(PLAN, kind="mutation", adapter="fake", options={}, selection={"targets": []})
        store.write_json(self.run_dir / "plan.json", plan)
        replies = default_replies()
        replies["results"] = (0, results, b"")
        if features:
            replies["acquire"] = FEATURES
        adapter = RecordingMutation()
        with mock.patch("progon.orchestrate.get_adapter", return_value=adapter):
            _, report = self.run_with(FakeServer(self.clock, replies), dict(SPEC, export_paths=list(DECLARED)))
        self.assertEqual(len(adapter.exports), 1)
        return adapter.exports[0], report

    def test_skipped_and_changed_files_reach_collect_and_the_report(self):
        export, report = self.collected(exported_results(self.MARKER, self.FILES))
        self.assertIsInstance(export, Export)
        self.assertEqual(export.file("mutants/a.meta").read_bytes(), b"a whole")
        self.assertIsNone(export.file("mutants/b.meta"))  # changed while the server read it: not whole
        self.assertIsNone(export.file("mutants/c.meta"))  # skipped
        self.assertIsNotNone(export.incomplete_reason())
        self.assertEqual(report["meta"]["export"]["marker"], self.MARKER)

    def test_a_failed_or_limited_export_is_incomplete(self):
        for change in ({"failed": "OSError: No space left on device", "exported": 0}, {"limit_hit": "files"}):
            with self.subTest(change=change):
                self.setUp()
                marker = dict(self.MARKER, skipped=[], skipped_total=0, changed=[], **change)
                export, report = self.collected(exported_results(marker, {"mutants/a.meta": b"a"}))
                self.assertIsNotNone(export.incomplete_reason())
                self.assertEqual(report["meta"]["export"]["marker"], marker)

    def test_an_export_without_its_marker_is_cut_and_nothing_of_it_is_whole(self):
        export, report = self.collected(exported_results(None, self.FILES))
        self.assertIsNone(export.file("mutants/a.meta"))
        self.assertIsNotNone(export.incomplete_reason())
        self.assertIsNone(report["meta"]["export"]["marker"])

    def test_without_the_feature_the_same_archive_is_not_read(self):
        # an older server copies the run's own results/.progon-export: nothing of it is taken
        export, report = self.collected(exported_results(self.MARKER, self.FILES), features=False)
        self.assertFalse(export.sent)
        self.assertIsNone(export.file("mutants/a.meta"))
        self.assertEqual((report["meta"]["export"]["server_unsupported"], report["meta"]["export"]["marker"]),
                         (True, None))


class FixedMutation(MutationAdapter):
    """A mutation adapter whose results are the mutants it is given."""
    name = "fake"
    default_install = ""

    def __init__(self, mutants):
        self.mutants = mutants

    def collect(self, report_dir, options, selection, export=None):
        return [], [], model.new_mutation("fake", list(self.mutants), model.COMPLETE, "final")


class SummaryAtTheEndTest(RunFlowCase):
    """Row 58: a mutation run with its context in the plan and a registry beside the profile writes its summary.txt
    with the lines of accepting as they stand at the end, the accepted survivor counted, not listed."""

    def test_summary_txt_has_the_filtered_tail(self):
        from progon import acceptance, registry
        from tests.test_acceptance import ORIGINS, Runs, context, mutant
        repo, profile = Runs(self).repository()
        run_context = context(profile=str(profile))
        mutants = [dict(mutant(n, position={"line": n}), mutatorName="Boundary") for n in (1, 2)]
        form = acceptance.canonical(mutants[0], run_context, ORIGINS)
        digest = acceptance.digest_of(form)
        registry.apply(profile, "demo", cwd=repo, add=[{
            "id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
            "readable": {"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                         "mutator": "Boundary"},
            "reason": "equivalent", "run": "demo-old", "date": "2026-12-01T09:00:00Z"}])
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}, context=run_context))
        store.write_json(self.run_dir / acceptance.SNAPSHOT_FILES, ORIGINS)
        with mock.patch("progon.orchestrate.get_adapter", return_value=FixedMutation(mutants)):
            code, report = self.run_with(FakeServer(self.clock, default_replies()))
        tail = ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                "1 accepted — reasons: progon show demo-unit-1 --accepted",
                'to accept a survivor: progon accept demo-unit-1 <handle>... --reason "..."']
        summary = (self.run_dir / "summary.txt").read_text().splitlines()
        self.assertEqual(summary[-3:], tail)
        self.assertEqual(self.lines[-3:], tail)  # what the run printed at its end
        self.assertEqual(len(report["mutation"]["mutants"]), 2)  # the report keeps every mutant
        self.assertFalse([line for line in summary if "calc/core.py" in line])  # no survivor listed

    def test_the_summary_txt_of_a_part_counts_the_other_part_already_finished(self):
        # the group's last part ends: its summary.txt has the lines of accepting of the whole group, narrowed to it
        from progon import acceptance, registry
        from tests.test_acceptance import ORIGINS, Runs, context, mutant
        repo, profile = Runs(self).repository()
        run_context = context(profile=str(profile), group="demo-g")
        mutants = [dict(mutant(n, position={"line": n}), mutatorName="Boundary") for n in (1, 2, 3)]
        form = acceptance.canonical(mutants[0], run_context, ORIGINS)
        digest = acceptance.digest_of(form)
        registry.apply(profile, "demo", cwd=repo, add=[{
            "id": acceptance.entry_id(digest), "digest": digest, "fingerprint": form,
            "readable": {"file": "calc/core.py", "line": 3, "source": "v > hi", "replacement": "v >= hi",
                         "mutator": "Boundary"},
            "reason": "equivalent", "run": "demo-old", "date": "2026-12-01T09:00:00Z"}])
        other = self.home / "runs" / "demo-g-p2"
        other.mkdir()
        store.write_json(other / "plan.json", dict(PLAN, run_id="demo-g-p2", kind="mutation", adapter="fake",
                                                   group={"id": "demo-g", "part": 2, "parts": 2},
                                                   context=run_context))
        store.write_json(other / acceptance.SNAPSHOT_FILES, ORIGINS)
        finished = model.new_report({"run_id": "demo-g-p2", "project": "demo", "kind": "mutation"})
        finished["mutation"] = model.new_mutation("fake", [mutants[2]], model.COMPLETE, "final")
        model.write_report(other / "report.json", finished)
        store.write_json(other / "state.json", {"status": "finished", "started": 1700000000, "finished": 1700000060,
                                                "exit": 0})
        (self.home / "groups" / "demo-g").mkdir(parents=True)
        store.write_json(self.home / "groups" / "demo-g" / "group.json", {
            "group_id": "demo-g", "project": "demo", "kind": "mutation", "adapter": "fake", "created": 1700000000,
            "parts": [{"part": 1, "run_id": "demo-unit-1", "selection_text": "part 1"},
                      {"part": 2, "run_id": "demo-g-p2", "selection_text": "part 2"}]})
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}, context=run_context,
                                                          group={"id": "demo-g", "part": 1, "parts": 2}))
        store.write_json(self.run_dir / acceptance.SNAPSHOT_FILES, ORIGINS)
        with mock.patch("progon.orchestrate.get_adapter", return_value=FixedMutation(mutants[:2])):
            self.run_with(FakeServer(self.clock, default_replies()))
        summary = (self.run_dir / "summary.txt").read_text().splitlines()
        self.assertEqual(summary[-3:], ["survived 2: to review 1 · accepted 1 · ambiguous 0",
                                        "1 accepted — reasons: progon show demo-unit-1 --accepted",
                                        'to accept a survivor: progon accept demo-unit-1 <handle>... --reason "..."'])


class GomutantsCacheFlowTest(RunFlowCase):
    def test_the_final_counter_keeps_the_refused_cache_diagnostic(self):
        entry = {"rel_file": "a.go", "line": 5, "col": 7, "original": "<", "replacement": "<=",
                 "status": "KILLED", "type": "A"}
        cache = json.dumps({"entries": [entry]}).encode()
        for count, planned, error in ((None, 2, "count_missing"), (0, 2, "count_mismatch"), (2, 4, "count_mismatch")):
            with self.subTest(count=count):
                self.setUp()
                restored = self.run_dir / "src/.progon-run/state/gomutants-cache.json"
                restored.parent.mkdir(parents=True)
                restored.write_bytes(cache)
                console = [f"Discovering mutants... {planned} found", "  [1/2] KILLED a.go:6:1 > → >= (1ms)"]
                if count is not None:
                    console.insert(1, f"Cache: {count} mutant outcomes reused")
                files = {"gomutants/stream.log": "\n".join(console).encode() + b"\n",
                         "gomutants/progon-channel.txt": b"enabled\n", "progon/mutants.tsv": b"1\t2\t5\n",
                         "progon/state/gomutants-cache.json": cache,
                         "progon/test-exit.status": b"main\tsignal\t9\t5\n", "progon/test-exit": b"137\n"}
                results = results_tar([("test", "start", "", "1"), ("test", "done", "137", "5")], [], files)
                store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="gomutants",
                                                                  selection={"targets": [], "baseline": True}))
                replies = default_replies()
                replies["wait"] = ok(state="exited", exit_code=137, oom_killed=False, finished_at="f")
                replies["results"] = (0, results, b"")
                _, report = self.run_with(FakeServer(self.clock, replies))

                mutation = report["mutation"]
                self.assertEqual((mutation["completeness"], mutation["done"], mutation["plan_size"]), ("counter", 1, 2))
                self.assertEqual((mutation.get("cache_reuse_error"), mutation["reused"]), (error, None))


MUTMUT_META = Path(__file__).parent / "fixtures" / "mutation" / "mutmut-meta-partial" / "acts-3.9.0"


PROJECT_META = "docs/mutants/calc/core.py.meta"  # a file of the project the profile declares (`files`), not mutmut's
PROJECT_META_PATTERN = "docs/**/*.meta"


def mutmut_died_results(marker=True, project_meta=False, skipped=()):
    """The results of a mutmut run that died before `mutmut results`: its version and decision, the counter, and
    mutmut's .meta in the declared exports (with the server's marker unless not `marker`); with `project_meta` also a
    .meta of the project's that the profile's `files` declared, which says every mutant of calc/core.py was killed."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t137\t5\n")
        (tree / "progon" / "phase.txt").write_text("done\n")
        (tree / "progon" / "mutants.tsv").write_text("20\t36\t5\n")
        (tree / "mutmut").mkdir()
        (tree / "mutmut" / "mutmut-version.txt").write_text("3.9.0\n")
        (tree / "mutmut" / "progon-channel.txt").write_text("enabled\n")
        shutil.copytree(MUTMUT_META / "meta", tree / ".progon-export" / "repo" / "mutants")
        declared = ["repo/mutants/**/*.meta"]
        if project_meta:
            own = json.loads((MUTMUT_META / "meta" / "calc" / "core.py.meta").read_text())
            killed = {key: 1 for key in own["exit_code_by_key"]}
            (tree / ".progon-export" / "repo" / PROJECT_META).parent.mkdir(parents=True)
            (tree / ".progon-export" / "repo" / PROJECT_META).write_text(json.dumps(dict(own, exit_code_by_key=killed)))
            declared.append("repo/" + PROJECT_META_PATTERN)
        if marker:
            declared += [p for p, _ in skipped if p not in declared]
            (tree / ".progon-export" / "export.json").write_text(json.dumps(
                {"declared": declared, "matched_per_pattern": {p: 2 for p in declared},
                 "unmatched": [], "exported": 2, "skipped": [entry for _, entry in skipped],
                 "skipped_total": len(skipped), "changed": [],
                 "limit_hit": None, "failed": None}))
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


def live_reply(activity, size=10, phase="test", stages=None, extra=None):
    """A `live` reply whose runner has the phase line `phase`, its activity line `activity`, its log `size` bytes and
    the journal `stages` (default: the phase's stage begun; "" none)."""
    def entry(text):
        return {"size": len(text), "tail_b64": base64.b64encode(text.encode()).decode()}
    journal = "%s\tstart\t\t1\n" % phase.partition(":")[0] if stages is None else stages
    paths = {"progon/phase.txt": phase + "\n", "progon/activity.txt": activity + "\n",
             "progon/activity.size": "%d\n" % size, "progon/stages.tsv": journal, **(extra or {})}
    return ok(state={}, files={path: entry(text) for path, text in paths.items()})


class QuietRunTest(RunFlowCase):
    """A run that makes no progress says so live and in its verdict; with stall_timeout_seconds it is stopped then,
    not at its timeout (progon-122)."""

    # what a runner its stop found still in the test stage leaves: its stop trap's stop.txt and `stopped` row
    STOPPED_RESULTS = results_tar([("test", "start", "", "1"), ("test", "stopped", "", "9")], [],
                                  files={"progon/stop.txt": b"9\trunning\n"})

    def run_quiet(self, lives, stall=0, timeout=3600, results=None, stop=None, exit_code=0, on_live=None, adapter="go",
                  baseline=False):
        replies = default_replies()
        replies["wait"] = ok(state="running")
        replies["live"] = lives
        replies["results"] = results if isinstance(results, tuple) else (0, results or self.STOPPED_RESULTS, b"")
        if stop is not None:
            replies["stop"] = stop
        fake = FakeServer(self.clock, replies)
        run = fake.run

        def ended_after_the_stop(host, argv, **kwargs):
            # the container has ended once a stop was asked: `wait --seconds 0` after it says so
            if argv[2] == "wait" and "stop" in fake.commands():
                fake.calls.append((host, "wait"))
                return ok(state="exited", exit_code=exit_code, oom_killed=False, finished_at="f")
            if argv[2] == "live" and on_live is not None:
                on_live()
            return run(host, argv, **kwargs)

        fake.run = ended_after_the_stop
        states = []
        fake.on_wait = lambda: states.append(store.read_json(self.run_dir / orchestrate.LIVE_STATE)
                                             if (self.run_dir / orchestrate.LIVE_STATE).exists() else None)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, adapter=adapter, timeout_seconds=timeout,
                                                         stall_timeout_seconds=stall, baseline=baseline))
        code, report = self.run_with(fake, dict(SPEC, runner=dict(RUNNER, timeout_seconds=timeout)))
        return code, report, fake, [s for s in states if s]

    def test_stopping_the_baseline_diagnostic_keeps_the_original_failed_verdict(self):
        test = [("test", "start", "", "1"), ("test", "done", "1", "4")]
        diagnostic = [("baseline-diagnostic", "start", "", "4")]
        files = {
            "progon/test-exit.status": b"main\texit\t1\t4\n",
            "progon/test-exit": b"1\n",
            "progon/stop.txt": b"61\texited\n",
            "gomutants/stream.log": b"Measuring baseline...gomutants: baseline test failed: exit status 1\n",
            "gomutants/baseline-rerun.status": b"incomplete: interrupted before it finished\n",
            "gomutants/baseline-rerun.log": (
                b"--- FAIL: TestSaveOnce (0.00s)\n    store_test.go:14: save: record already exists\n"
                b"FAIL\texample.com/mgo/calc\t0.001s\n"),
            "gomutants-baseline/baseline-rerun.log": b"comparison diagnostic output\n",
        }
        diagnostic_done = test + diagnostic + [("baseline-diagnostic", "ok", "0", "7")]
        cases = [
            ("deadline", 60, 0, False, test + diagnostic, files, "FAILED"),
            ("deadline without stop row", 60, 0, False, test + diagnostic, files, "FAILED"),
            ("stall", 300, 30, False, test + diagnostic, files, "FAILED"),
            ("cancel", 300, 30, True, test + diagnostic, files, "CANCELLED"),
            ("deadline after diagnostic completed", 60, 0, False, diagnostic_done, files, "TIMEOUT"),
            ("stall seen before diagnostic completed", 300, 30, False, diagnostic_done, files, "FAILED"),
            ("no baseline failure", 60, 0, False, test + diagnostic,
             dict(files, **{"gomutants/stream.log": b"gomutants: other error\n"}), "TIMEOUT"),
            ("before diagnostic", 60, 0, False, test[:1], files, "TIMEOUT"),
            ("no completed test stage", 60, 0, False, test[:1] + diagnostic, files, "TIMEOUT"),
            ("missing tool exit", 60, 0, False, [test[0], ("test", "done", "unknown", "4")] + diagnostic, files,
             "TIMEOUT"),
            ("unknown raw tool status", 60, 0, False, test + diagnostic,
             dict(files, **{"progon/test-exit.status": b"main\tunknown\t-\t4\n"}), "FAILED"),
            ("missing raw tool status", 60, 0, False, test + diagnostic,
             {key: value for key, value in files.items() if key != "progon/test-exit.status"}, "FAILED"),
            ("tool signal contradicts stage exit", 60, 0, False, test + diagnostic,
             dict(files, **{"progon/test-exit.status": b"main\tsignal\t15\t4\n"}), "TIMEOUT"),
            ("comparison diagnostic", 60, 0, False,
             test + [("baseline", "done", "1", "5"), ("baseline-comparison-diagnostic", "start", "", "5")],
             files, "TIMEOUT"),
        ]
        for tool_exit, expected in (("128", "FAILED"), ("129", "TIMEOUT")):
            boundary_files = dict(files, **{"progon/test-exit": f"{tool_exit}\n".encode(),
                                            "progon/test-exit.status": f"main\texit\t{tool_exit}\t4\n".encode()})
            cases.append((f"diagnostic with tool exit {tool_exit}", 60, 0, False,
                          [test[0], ("test", "done", tool_exit, "4")] + diagnostic, boundary_files, expected))
        for case, timeout, stall, cancel, rows, exported, expected in cases:
            with self.subTest(case=case):
                self.setUp()
                phase = rows[-1][0]
                closed = rows[-1][1] == "ok"
                live_rows = rows[:-1] if closed else rows
                exported_rows = rows if closed or case == "deadline without stop row" else (
                    rows + [(phase, "stopped", "143", "61")])
                journal = "".join("\t".join(row) + "\n" for row in live_rows)
                results = results_tar(exported_rows, [], files=exported, phase=phase + " stopped")
                reply = live_reply(phase + ": waiting for a test", phase=phase, stages=journal)
                on_live = (lambda: os.kill(os.getpid(), signal.SIGTERM)) if cancel else None
                code, report, _, _ = self.run_quiet([reply], timeout=timeout, stall=stall, results=results,
                                                    stop=ok(stopped=True), exit_code=143, adapter="gomutants",
                                                    on_live=on_live)
                expected_exit = {"FAILED": EXIT_TESTS_FAILED, "CANCELLED": EXIT_INFRASTRUCTURE,
                                 "TIMEOUT": EXIT_TIMEOUT}[expected]
                self.assertEqual((code, verdict(report)[1]), (expected_exit, expected))
                if expected == "FAILED":
                    tests = {t["name"]: t for t in report["results"]["tests"]}
                    self.assertEqual(tests["baseline test run"]["rawStatus"], "initial-run")
                    self.assertIn("exit status 1", tests["baseline test run"]["message"])
                    self.assertIn("results/gomutants/baseline-rerun.log", tests["baseline test run"]["message"])
                    self.assertEqual(tests["TestSaveOnce"]["line"], 14)
                    self.assertFalse(any(s.get("timeout") for s in report["stages"]))
                    self.assertNotIn("death", report["meta"])
                    self.assertIsNone(report["mutation"])
                    limit = "stall_timeout_seconds=30" if stall else "timeout_seconds=60"
                    self.assertTrue(any(limit in warning for warning in report["meta"]["warnings"]))
                elif phase in ("baseline-diagnostic", "baseline-comparison-diagnostic"):
                    stage = self.failed(report)
                    self.assertEqual(stage["name"], phase)
                    directory = "gomutants-baseline" if phase == "baseline-comparison-diagnostic" else "gomutants"
                    self.assertEqual(Path(stage["log"]), self.run_dir / "results" / directory / "baseline-rerun.log")

    def test_a_comparison_deadline_keeps_a_confirmed_legacy_baseline_failure(self):
        test = [("test", "start", "", "1"), ("test", "done", "1", "4")]
        diagnostic = [("baseline-diagnostic", "start", "", "4"), ("baseline-diagnostic", "ok", "0", "7")]
        baseline = [("baseline", "start", "", "8")]
        files = {
            "progon/test-exit.status": b"main\texit\t1\t4\n",
            "progon/test-exit": b"1\n",
            "progon/stop.txt": b"61\texited\n",
            "gomutants/stream.log": b"Measuring baseline...gomutants: baseline test failed: exit status 1\n",
            "gomutants/baseline-rerun.status": b"exit 1\n",
            "gomutants-baseline/stream.log": b"Measuring baseline...\n",
        }
        cases = (
            ("deadline", test + diagnostic + baseline, "stopped", 0, files, "FAILED"),
            ("no stop row", test + diagnostic + baseline, None, 0, files, "FAILED"),
            ("comparison finished", test + diagnostic + baseline, "done", 0, files, "TIMEOUT"),
            ("no legacy diagnostic", test + baseline, "stopped", 0, files, "TIMEOUT"),
            ("comparison stalled", test + diagnostic + baseline, "stopped", 30, files, "TIMEOUT"),
            ("main failure not confirmed", test + diagnostic + baseline, "stopped", 0,
             dict(files, **{"progon/test-exit.status": b"main\tsignal\t15\t4\n"}), "TIMEOUT"),
        )
        for case, rows, end_status, stall, exported, expected in cases:
            with self.subTest(case=case):
                self.setUp()
                journal = "".join("\t".join(row) + "\n" for row in rows)
                end = [("baseline", end_status, "143" if end_status == "stopped" else "1", "61")] if end_status else []
                results = results_tar(rows + end, [], files=exported, phase="baseline stopped")
                reply = live_reply("baseline: Measuring baseline...", phase="baseline", stages=journal)
                code, report, _, _ = self.run_quiet([reply], timeout=300 if stall else 60, stall=stall, results=results,
                                                    stop=ok(stopped=True), exit_code=143, adapter="gomutants",
                                                    baseline=True)

                self.assertEqual((code, verdict(report)[1]),
                                 (EXIT_TESTS_FAILED if expected == "FAILED" else EXIT_TIMEOUT, expected))
                self.assertFalse(report["baseline"]["holds"])
                if expected == "FAILED":
                    self.assertTrue(any(t["rawStatus"] == "initial-run" and t["status"] == model.FAILED
                                        for t in report["results"]["tests"]))
                    self.assertTrue(report["baseline"]["undecided"])
                    self.assertTrue(report["baseline"]["timeout"])
                    self.assertEqual(report["baseline"]["fail_to_pass"], [])
                    self.assertIn("timeout_seconds=60", report["baseline"]["line"])
                    self.assertEqual(Path(report["baseline"]["log"]),
                                     self.run_dir / "results/gomutants-baseline/stream.log")

    def test_a_mutation_startup_oom_stops_before_the_run_timeout(self):
        memory = "cgroup\tv2\nphase\ttest\tbegin\t1\t1000\t268435456\t0\t0\nperiodic\t2\t268435456\t268435456\t1\t1\n"
        phases = (("mutmut", "test", "test: ⠋ Generating mutants", "generating mutants"),
                  ("gomutants", "test", "test: Measuring baseline...", "baseline test run"),
                  ("stryker-js", "test", "test: INFO DryRunExecutor Starting initial test run", "initial test run"),
                  ("stryker-net", "test", "test: Number of tests found: 4. Initial test run started.", "initial test run"),
                  ("cosmic-ray", "test: baseline test run", "test: cosmic-ray", "baseline test run"))
        for adapter, phase, activity, expected in phases:
            with self.subTest(adapter=adapter):
                self.setUp()
                reply = live_reply(activity, phase=phase, extra={"progon/memory.tsv": memory})
                code, report, fake, _ = self.run_quiet([reply], timeout=120, adapter=adapter, exit_code=143,
                                                      stop=ok(stopped=True))
                self.assertEqual((code, verdict(report)[1]), (EXIT_INFRASTRUCTURE, "INFRASTRUCTURE FAILURE"))
                stage = self.failed(report)
                self.assertTrue(stage["oom_killed"])
                self.assertEqual(stage["name"], "test")
                self.assertIn(expected, stage["reason"])
                self.assertIn("256 MiB", stage["reason"])
                self.assertEqual(fake.wait_seconds(), ["15", "5"])
                commands = fake.commands()
                self.assertEqual(commands[commands.index("stop") - 1], "live")
                self.assertLess(commands.index("stop"), commands.index("results"))

    def test_a_mutation_keeps_waiting_without_an_early_phase_oom(self):
        begin = "cgroup\tv2\nphase\ttest\tbegin\t1\t1000\t268435456\t0\t0\n"
        killed = begin + "periodic\t2\t268435456\t268435456\t1\t1\n"
        for activity, memory in (("test: Running clean tests", "cgroup\tnone\n"),
                                 ("test: Running clean tests", begin + "periodic\t2\t8\t268435456\t0\t1\n"),
                                 ("test: Mutation testing", killed)):
            with self.subTest(activity=activity, memory=memory):
                self.setUp()
                reply = live_reply(activity, extra={"progon/memory.tsv": memory})
                code, report, _, _ = self.run_quiet([reply], timeout=60, adapter="mutmut", exit_code=143,
                                                   stop=ok(stopped=True))
                self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))

    def test_an_oom_kill_waits_for_the_activity_watcher_to_report_the_phase(self):
        memory = "cgroup\tv2\nphase\ttest\tbegin\t1\t1000\t268435456\t0\t0\nperiodic\t2\t8\t268435456\t1\t1\n"
        journal = {"progon/memory.tsv": memory}
        early = "test: ⠋ Generating mutants"
        for before, after, expected in (("test: no output yet", early, EXIT_INFRASTRUCTURE),
                                        (early, "test: Mutation testing", EXIT_TIMEOUT)):
            with self.subTest(before=before, after=after):
                self.setUp()
                replies = [live_reply(activity, extra=journal) for activity in (before, after)]
                code, report, _, _ = self.run_quiet(replies, timeout=120, adapter="mutmut", exit_code=143,
                                                   stop=ok(stopped=True))
                self.assertEqual(code, expected)
                self.assertEqual(self.failed(report).get("oom_phase"),
                                 "generating mutants" if expected == EXIT_INFRASTRUCTURE else None)

    def test_memory_telemetry_does_not_reset_a_mutation_stall_timeout(self):
        activity = "test: running mutant tests"
        begin = "cgroup\tv2\nphase\ttest\tbegin\t1\t1000\t268435456\t0\t0\n"
        journal = begin
        replies = []
        for tick in range(2, 12):
            journal += "periodic\t%d\t%d\t268435456\t0\t%d\n" % (tick, tick * 1000, tick)
            replies.append(live_reply(activity, extra={"progon/memory.tsv": journal}))
        code, report, _, _ = self.run_quiet(replies, stall=30, timeout=120, adapter="mutmut", exit_code=143,
                                           stop=ok(stopped=True))
        self.assertEqual(code, EXIT_TIMEOUT)
        self.assertTrue(self.failed(report)["stalled"])

    def test_a_stall_waits_for_an_oom_candidate_to_be_classified(self):
        activity = "test: no output yet"
        memory = "cgroup\tv2\nphase\ttest\tbegin\t1\t1000\t268435456\t0\t0\n"
        oom = {"progon/memory.tsv": memory + "periodic\t75\t268435456\t268435456\t1\t1\n"}
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed):
                self.setUp()
                # The first four polls establish sixty seconds of unchanged activity at the fifth poll.
                replies = [live_reply(activity, extra={"progon/memory.tsv": memory})] * 4
                replies.append(live_reply(activity, extra=oom))
                replies.append(live_reply("test: ⠋ Generating mutants" if confirmed else activity, extra=oom))

                code, report, fake, _ = self.run_quiet(replies, stall=60, timeout=180, adapter="mutmut", exit_code=143,
                                                      stop=ok(stopped=True))

                self.assertEqual(fake.wait_seconds(), ["15"] * 5 + ["5"])
                stage = self.failed(report)
                if confirmed:
                    self.assertEqual(code, EXIT_INFRASTRUCTURE)
                    self.assertEqual(stage["oom_phase"], "generating mutants")
                else:
                    self.assertEqual(code, EXIT_TIMEOUT)
                    self.assertTrue(stage["stalled"])
                    self.assertIsNone(stage.get("oom_phase"))

    def test_a_run_with_no_progress_is_stopped_at_its_stall_timeout_as_a_timeout(self):
        code, report, fake, states = self.run_quiet([live_reply("test: Running clean tests")], stall=600)
        self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))
        stage = self.failed(report)
        self.assertTrue(stage["timeout"] and stage["stalled"])
        self.assertIn("stopped: no progress for 10m in stage test (stall_timeout_seconds=600)", stage["reason"])
        self.assertIn("last activity: test: Running clean tests", stage["reason"])
        # stopped at about the stall timeout, far from the run's timeout of an hour
        self.assertLess(len(fake.wait_seconds()), 3600 // 15 // 4)
        self.assertLess(fake.commands().index("stop"), fake.commands().index("results"))
        self.assertTrue(any("stopping: no progress for 10m (stall_timeout_seconds=600)" in line for line in self.lines))
        # live: the quiet time grows, and `progon status` says it once it passes 5 minutes
        self.assertEqual(states[0]["idle_seconds"], 0)
        self.assertGreaterEqual(states[-1]["idle_seconds"], 300)
        self.assertIn("no progress for", live.status_text(states[-1]))

    def test_a_runner_that_ended_on_its_own_before_the_stall_s_stop_is_not_a_stall(self):
        # the last live read is at the stall timeout, the runner ends before the stop reaches it: no stop trap ran, and
        # it ended every stage it began
        code, report, fake, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600,
                                               results=GREEN_RESULTS)
        self.assertIn("stop", fake.commands())
        self.assertEqual((code, verdict(report)[1]), (EXIT_GREEN, "GREEN"))
        self.assertFalse([s for s in report["stages"] if s.get("stalled") or s.get("timeout")])

    def test_a_stop_trap_prevents_a_completed_journal_from_masking_a_stall(self):
        stages = [("test", "start", "", "1"), ("test", "done", "0", "5")]
        tests = [{"Action": "pass", "Package": "p", "Test": "TestA"}]
        stopped = results_tar(stages, tests, files={"progon/stop.txt": b"9\trunning\n"})
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, results=stopped)

        self.assertEqual(code, EXIT_TIMEOUT)
        self.assertTrue(self.failed(report)["stalled"])

    def test_a_runner_the_stall_s_stop_killed_after_its_last_stage_closed_is_a_stall(self):
        # every stage closed, no stop trap ran (its EXIT trap holds TERM), and the stop's kill ended it: exit 137,
        # with or without the script's end mark, is not an end the script makes
        for phase in ("test", "done"):
            with self.subTest(phase=phase):
                self.setUp()
                code, report, _, _ = self.run_quiet(
                    [live_reply("test: Running clean tests")], stall=600, exit_code=137,
                    results=results_tar([("test", "start", "", "1"), ("test", "done", "0", "5")],
                                        [{"Action": "pass", "Package": "p", "Test": "TestA", "Elapsed": 0}],
                                        phase=phase))
                self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))
                self.assertTrue(self.failed(report)["stalled"])

    def test_a_failed_stage_proves_the_runner_s_own_end_only_with_the_exit_the_script_gives_after_one(self):
        # a stage failed after the last live read; the stop answered and the container's end seen, no stop.txt
        failed = results_tar([("prepare", "start", "", "1"), ("prepare", "fail", "3", "2")], [], phase="prepare")
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, exit_code=90,
                                            stop=ok(stopped=True), results=failed)
        self.assertNotEqual(verdict(report)[1], "TIMEOUT")  # the script's own end: the failed stage is the run's
        self.assertFalse([s for s in report["stages"] if s.get("stalled")])
        self.setUp()
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, exit_code=137,
                                            stop=ok(stopped=True), results=failed)
        # killed by the stop on its way out: the stall, first of the failed stages, the runner's failure kept
        self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))
        failures = [s for s in report["stages"] if s["status"] == "fail"]
        self.assertTrue(failures[0]["stalled"])
        self.assertEqual([s["name"] for s in failures[1:]], ["prepare"])

    def test_a_failed_stage_and_the_run_s_timeout_as_a_stall_s(self):
        # the same at the run's own timeout (no stall_timeout_seconds): exit 90 is the runner's own failed end, exit
        # 137 a runner the timeout's stop killed on its way out, the timeout first
        failed = results_tar([("prepare", "start", "", "1"), ("prepare", "fail", "3", "2")], [], phase="prepare")
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], timeout=600, exit_code=90,
                                            stop=ok(stopped=True), results=failed)
        self.assertNotEqual(verdict(report)[1], "TIMEOUT")
        self.setUp()
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], timeout=600, exit_code=137,
                                            stop=ok(stopped=True), results=failed)
        self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))
        failures = [s for s in report["stages"] if s["status"] == "fail"]
        self.assertTrue(failures[0]["timeout"])
        self.assertEqual([s["name"] for s in failures[1:]], ["prepare"])

    def test_the_stall_s_stop_follows_its_live_read_and_names_the_stage_that_read_saw(self):
        # the runner moved on to the baseline after the read that saw the stall: the stop comes right after that read
        # (no diagnostics call between them), and the reason names the stage and activity the read saw
        moved = results_tar([("test", "start", "", "1"), ("test", "done", "0", "5"), ("baseline", "start", "", "6"),
                             ("baseline", "stopped", "", "9")], [], files={"progon/stop.txt": b"9\trunning\n",
                                                                         "progon/activity.txt": b"baseline: go\n"})
        code, report, fake, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, results=moved)
        commands = fake.commands()
        self.assertEqual(commands[commands.index("stop") - 1], "live")
        stage = self.failed(report)
        self.assertTrue(stage["stalled"])
        self.assertEqual(stage["name"], "test")
        self.assertIn("in stage test", stage["reason"])
        self.assertIn("last activity: test: Running clean tests", stage["reason"])

    def test_the_stall_names_the_stage_its_read_saw_without_the_results_and_from_a_phase_with_its_doing(self):
        # a stall in the preparation, and the results never came: the stage and the activity are that read's
        code, report, _, _ = self.run_quiet([live_reply("preparation: installing", phase="preparation", stages="")],
                                            stall=600, results=fail("results_unavailable", 2))
        stage = next(s for s in report["stages"] if s.get("stalled"))
        self.assertEqual(stage["name"], "preparation")
        self.assertIn("in stage preparation", stage["reason"])
        self.assertIn("last activity: preparation: installing", stage["reason"])
        # a phase line that says what the stage does (an adapter's `test: locating the mutants`), the results' last
        # stage another
        self.setUp()
        moved = results_tar([("test", "start", "", "1"), ("test", "done", "0", "5"), ("baseline", "start", "", "6"),
                             ("baseline", "stopped", "", "9")], [], files={"progon/stop.txt": b"9\trunning\n"})
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests", phase="test: locating the mutants",
                                                        stages="")], stall=600, results=moved)
        stage = next(s for s in report["stages"] if s.get("stalled"))
        self.assertEqual(stage["name"], "test")
        # the same words in the baseline (`--baseline-without` runs the adapter's fragment again): the read's journal
        # has the baseline open, whatever the phase line says and whether or not the results came
        for results in (moved, fail("results_unavailable", 2)):
            with self.subTest(results=type(results).__name__):
                self.setUp()
                code, report, _, _ = self.run_quiet(
                    [live_reply("baseline: mutmut", phase="test: locating the mutants",
                                stages="test\tstart\t\t1\ntest\tok\t0\t5\nbaseline\tstart\t\t6\n")],
                    stall=600, results=results)
                stalled = [s for s in report["stages"] if s.get("stalled")]
                self.assertEqual([s["name"] for s in stalled], ["baseline"])
                self.assertIn("in stage baseline", stalled[0]["reason"])

    def test_a_baseline_stall_s_log_is_its_test_console_once_written_else_its_patch_reversal(self):
        from progon.orchestrate import _stage_log
        from progon.adapters import get_adapter
        adapter = get_adapter("mutmut")
        results = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, results)
        (results / "progon").mkdir()
        (results / "progon" / "baseline.log").write_text("")
        (results / "mutmut").mkdir()
        (results / "mutmut" / adapter.console_file).write_text("main\n")
        self.assertEqual(_stage_log(results, "baseline", adapter), results / "progon" / "baseline.log")
        console = results / "mutmut-baseline" / adapter.console_file
        console.parent.mkdir()
        console.write_text("baseline: mutmut\n")
        self.assertEqual(_stage_log(results, "baseline", adapter), console)
        # neither baseline log came (results unpacked in part): runner.log, not the main run's stream
        for gone in (console, results / "progon" / "baseline.log"):
            gone.unlink()
        self.assertEqual(_stage_log(results, "baseline", adapter), results / "runner.log")

    def test_the_stall_s_activity_is_its_read_s_as_it_was_a_tool_s_note_included(self):
        # the JVM's note in the read; the log the results bring has a line written after it: not the stall's
        from progon.adapters import jvm
        note = "test: Picked up JAVA_TOOL_OPTIONS: -Djava.net.preferIPv6Addresses=true"
        later = results_tar([("test", "start", "", "1"), ("test", "stopped", "", "9")], [],
                            files={"progon/stop.txt": b"9\trunning\n", "jvm/stream.log": b"CalcTest > later PASSED\n"})
        with mock.patch("progon.orchestrate.get_adapter", return_value=jvm.JvmAdapter()):
            code, report, _, _ = self.run_quiet([live_reply(note)], stall=600, results=later)
        stage = next(s for s in report["stages"] if s.get("stalled"))
        self.assertNotIn("later PASSED", stage["reason"])
        self.assertIn("last activity: " + note, stage["reason"])

    def test_the_stall_s_read_without_an_activity_takes_none_of_a_later_stage(self):
        moved = results_tar([("test", "start", "", "1"), ("test", "done", "0", "5"), ("baseline", "start", "", "6"),
                             ("baseline", "stopped", "", "9")], [], files={"progon/stop.txt": b"9\trunning\n",
                                                                         "progon/activity.txt": b"baseline: go\n"})
        code, report, _, _ = self.run_quiet([live_reply("")], stall=600, results=moved)
        stage = next(s for s in report["stages"] if s.get("stalled"))
        self.assertNotIn("baseline: go", stage["reason"])
        self.assertNotIn("last activity", stage["reason"])

    def test_a_runner_the_run_s_timeout_stop_found_ended_is_its_death_not_a_timeout(self):
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], timeout=600,
                                            results=results_tar([("test", "start", "", "1")], []),
                                            stop=ok(stopped=False), exit_code=137)
        self.assertEqual(verdict(report)[1], "INFRASTRUCTURE FAILURE")
        self.assertFalse([s for s in report["stages"] if s.get("timeout")])

    def test_a_runner_the_stall_s_stop_found_before_its_first_stage_is_a_stall(self):
        # the stop answered, the container's end seen, no stop.txt, and no stage row: nothing says the runner ended
        # by itself
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, exit_code=137,
                                            stop=ok(stopped=True), results=results_tar([], [], phase="prepare"))
        self.assertEqual((code, verdict(report)[1]), (EXIT_TIMEOUT, "TIMEOUT"))
        self.assertTrue(self.failed(report)["stalled"])

    def test_a_runner_that_died_before_the_stall_s_stop_is_its_death_not_a_stall(self):
        # killed in the test stage after the last live read: the server finds it ended (`stopped: false`), the stage
        # stays open and no stop trap ran
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600,
                                            results=results_tar([("test", "start", "", "1")], []),
                                            stop=ok(stopped=False), exit_code=137)
        self.assertEqual(verdict(report)[1], "INFRASTRUCTURE FAILURE")
        self.assertFalse([s for s in report["stages"] if s.get("stalled") or s.get("timeout")])

    def test_a_cancel_that_comes_during_the_live_read_is_a_cancel_not_a_stall(self):
        # the quiet time starts at the first live read, 15 s of wait apart: the 41st read is the one at 600 s of
        # quiet, and the cancel comes during it
        reads = []

        def cancel_at_the_stall():
            reads.append(1)
            if len(reads) == 41:
                os.kill(os.getpid(), signal.SIGTERM)

        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600,
                                            on_live=cancel_at_the_stall)
        self.assertEqual(len(reads), 41)
        self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
        self.assertFalse([s for s in report["stages"] if s.get("stalled")])

    def test_a_stall_reached_with_the_run_s_timeout_is_the_timeout(self):
        # the last wait ends at the run's timeout of 600 s; the live read after it is the first at 585 s of quiet
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=585, timeout=600)
        stage = self.failed(report)
        self.assertNotIn("stalled", stage)
        self.assertTrue(stage["reason"].startswith("run exceeded timeout_seconds=600"), stage["reason"])

    def test_a_stall_one_read_before_the_timeout_is_the_stall(self):
        # the boundary of the case above: the read at 585 s of quiet comes before the deadline
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=585, timeout=615)
        self.assertTrue(self.failed(report).get("stalled"))

    def test_a_stall_s_stop_without_an_answer_is_a_stall_though_every_stage_ended(self):
        # the stop's answer lost, the results with every stage ended and no stop.txt (the runner in its EXIT trap):
        # nothing says the container ended on its own
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, stop=SILENT,
                                            results=GREEN_RESULTS)
        self.assertTrue([s for s in report["stages"] if s.get("stalled")])

    def test_a_stall_s_stop_without_an_answer_is_still_a_stall(self):
        # the stop reached the VM, its answer was lost: nothing says the runner ended on its own
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], stall=600, stop=SILENT)
        self.assertTrue([s for s in report["stages"] if s.get("stalled")])

    def test_progress_is_any_change_of_the_live_files_the_size_of_the_log_too(self):
        # the activity line stays the same (a line that grows past what activity.txt keeps), the log grows
        lives = [live_reply("test: " + "x" * 300, size=n) for n in range(1, 400)]
        code, report, _, states = self.run_quiet(lives, stall=600, timeout=1800)
        stage = self.failed(report)
        self.assertNotIn("stalled", stage)
        self.assertTrue(stage["reason"].startswith("run exceeded timeout_seconds=1800; last activity: "))
        self.assertEqual({s["idle_seconds"] for s in states}, {0})
        self.assertEqual({(s["vm"], s["vm_host"], s["grant_id"]) for s in states}, {("vm1", "h1", "g-1")})

    def test_without_a_stall_timeout_the_timeout_says_how_long_the_run_had_made_no_progress(self):
        code, report, _, _ = self.run_quiet([live_reply("test: Running clean tests")], timeout=1800)
        stage = self.failed(report)
        self.assertNotIn("stalled", stage)
        self.assertRegex(stage["reason"], r"^run exceeded timeout_seconds=1800; no progress for (29|30)m before it; "
                                          r"last activity: test: Running clean tests")

    def quiet_phase(self, activity, current=None):
        # an adapter that names a phase it logs nothing in: from `capturing` in the activity line, kept by a
        # `warning`, ended by anything else
        if "capturing" in (activity or ""):
            return "the tool's capture of 9 tests"
        return current if "warning" in (activity or "") else None

    def test_a_phase_the_tool_logs_nothing_in_is_named_and_is_no_stall(self):
        with mock.patch.object(GoAdapter, "quiet_phase", lambda adapter, activity, current=None: self.quiet_phase(activity, current)):
            code, report, _, states = self.run_quiet([live_reply("test: capturing")], stall=600, timeout=1800)
        stage = self.failed(report)
        # the stall timeout does not stop it: its timeout does, and says in what and what to change
        self.assertNotIn("stalled", stage)
        self.assertRegex(stage["reason"], r"^run exceeded timeout_seconds=1800; stopped during the tool's capture of 9 "
                                          r"tests; give the run a larger --timeout or narrow it; last activity: "
                                          r"test: capturing")
        self.assertEqual(states[-1]["quiet_phase"], "the tool's capture of 9 tests")
        self.assertRegex(live.status_text(states[-1]),
                         r"in the tool's capture of 9 tests for (2[0-9]|30)m, which logs no progress")
        self.assertNotIn("no progress for", live.status_text(states[-1]))
        self.assertFalse(any("no progress for" in line for line in self.lines))

    def test_a_line_inside_the_phase_keeps_it(self):
        lives = [live_reply("test: capturing")] * 3 + [live_reply("test: a warning")]
        with mock.patch.object(GoAdapter, "quiet_phase",
                               lambda adapter, activity, current=None: self.quiet_phase(activity, current)):
            code, report, _, states = self.run_quiet(lives, stall=600, timeout=1800)
        stage = self.failed(report)
        self.assertNotIn("stalled", stage)
        self.assertIn("stopped during the tool's capture of 9 tests", stage["reason"])
        self.assertEqual(states[-1]["quiet_phase"], "the tool's capture of 9 tests")

    def test_the_phase_at_the_stop_is_the_one_of_the_last_activity_the_reason_names(self):
        # the live reads saw the phase; the runner's exported last line is after it: no phase in the reason
        with mock.patch.object(GoAdapter, "quiet_phase",
                               lambda adapter, activity, current=None: self.quiet_phase(activity, current)):
            results = results_tar([("test", "start", "", "1"), ("test", "stopped", "", "9")], [],
                                  files={"progon/stop.txt": b"9\trunning\n",
                                         "progon/activity.txt": b"test: mutants planned\n"})
            code, report, _, _ = self.run_quiet([live_reply("test: capturing")], timeout=1800, results=results)
        stage = self.failed(report)
        self.assertNotIn("stopped during", stage["reason"])
        self.assertIn("last activity: test: mutants planned", stage["reason"])

    def test_a_phase_only_the_runner_s_last_line_shows_is_named_at_the_stop(self):
        # the live reads did not see the phase, the runner's exported last line is in it
        with mock.patch.object(GoAdapter, "quiet_phase",
                               lambda adapter, activity, current=None: self.quiet_phase(activity, current)):
            results = results_tar([("test", "start", "", "1"), ("test", "stopped", "", "9")], [],
                                  files={"progon/stop.txt": b"9\trunning\n",
                                         "progon/activity.txt": b"test: capturing\n"})
            code, report, _, _ = self.run_quiet([live_reply("test: building")], timeout=1800, results=results)
        self.assertIn("stopped during the tool's capture of 9 tests", self.failed(report)["reason"])

    def test_a_phase_the_run_left_is_no_longer_named(self):
        lives = [live_reply("test: capturing")] * 5 + [live_reply("test: Running clean tests")]
        with mock.patch.object(GoAdapter, "quiet_phase", lambda adapter, activity, current=None: self.quiet_phase(activity, current)):
            code, report, _, states = self.run_quiet(lives, timeout=1800)
        stage = self.failed(report)
        self.assertIn("no progress for", stage["reason"])
        self.assertNotIn("stopped during", stage["reason"])
        self.assertNotIn("quiet_phase", states[-1])

    def test_a_live_read_that_fails_is_no_progress_and_does_not_stop_the_run(self):
        # reads that fail tell nothing: the quiet time counts only between reads that came
        lives = [live_reply("test: a")] + [fail("internal_error", 1)] * 100 + [live_reply("test: b")]
        code, report, _, _ = self.run_quiet(lives, stall=600, timeout=1800)
        stage = self.failed(report)
        self.assertNotIn("stalled", stage)


class MutmutExportFlowTest(RunFlowCase):
    """D3 through the client: the declared .meta of a mutmut run that died reach the real adapter's collect."""

    def run_mutmut(self, results, spec_files=None):
        plan = dict(PLAN, kind="mutation", adapter="mutmut", options={}, selection={"targets": []})
        store.write_json(self.run_dir / "plan.json", plan)
        replies = default_replies()
        replies["results"] = (0, results, b"")
        replies["acquire"] = FEATURES
        spec = dict(SPEC, export_paths=["repo/mutants/**/*.meta"])
        if spec_files:
            spec["files"] = spec_files
        _, report = self.run_with(FakeServer(self.clock, replies), spec)
        return report

    def test_a_skipped_file_of_the_project_s_leaves_mutmut_s_result_whole(self):
        # a file the profile's `files` declare under mutmut's mutants/, skipped by the server: it is the profile's
        # incomplete file, never a directory on the way to a .meta of mutmut's
        alone = self.run_mutmut(mutmut_died_results())["mutation"]
        self.setUp()
        report = self.run_mutmut(mutmut_died_results(skipped=[(
            "repo/mutants/*.bin", {"path": "repo/mutants/notes.bin", "reason": "hard link"})]),
            {"patterns": ["mutants/*.bin"], "workdir": "."})
        mutation = report["mutation"]
        for key in ("source", "plan_size", "completeness", "incomplete_reason", "mutants"):
            self.assertEqual(mutation.get(key), alone.get(key), key)
        self.assertEqual(report["meta"]["files"]["skipped"], [{"path": "mutants/notes.bin", "reason": "hard link"}])

    def test_a_skipped_directory_on_the_way_to_mutmut_s_meta_makes_its_result_partial(self):
        report = self.run_mutmut(mutmut_died_results(skipped=[(
            "repo/mutants/**/*.meta", {"path": "repo/mutants/calc/sub/", "reason": "symlink"})]))
        self.assertEqual(report["mutation"]["completeness"], "partial")
        self.assertIn("1 declared file(s) skipped", report["mutation"]["incomplete_reason"])

    def test_a_meta_of_the_project_s_declared_files_is_not_read_as_mutmut_s(self):
        alone = self.run_mutmut(mutmut_died_results())["mutation"]
        self.setUp()  # a run directory of its own
        report = self.run_mutmut(mutmut_died_results(project_meta=True),
                                 {"patterns": [PROJECT_META_PATTERN], "workdir": "."})
        mutation = report["mutation"]
        for key in ("source", "plan_size", "completeness", "incomplete_reason", "mutants"):
            self.assertEqual(mutation.get(key), alone.get(key), key)
        self.assertEqual([f["path"] for f in report["meta"]["files"]["files"]], [PROJECT_META])

    def test_the_meta_in_the_archive_give_the_report_its_mutants(self):
        mutation = self.run_mutmut(mutmut_died_results())["mutation"]
        self.assertEqual((mutation["source"], mutation["plan_size"], len(mutation["mutants"])), ("per-mutant", 36, 36))
        self.assertIn("calc.core.x_clamp__mutmut_2", {m["id"] for m in mutation["mutants"]})

    def test_an_export_without_its_marker_is_seen_cut(self):
        report = self.run_mutmut(mutmut_died_results(marker=False))
        mutation = report["mutation"]
        self.assertEqual((mutation["completeness"], mutation["mutants"]), ("counter", []))
        self.assertIn("export", mutation["incomplete_reason"])
        self.assertIsNone(report["meta"]["export"]["marker"])


SJS_EVENTS = Path(__file__).parent / "fixtures" / "mutation" / "stryker-js-events" / "cancel" / "events"


def stryker_js_died_results():
    """The results of a StrykerJS run cancelled at 25 of 27: its version and decision, the counter, and the
    event-recorder's files in the declared exports, the server's marker last."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t143\t5\n")
        (tree / "progon" / "phase.txt").write_text("done\n")
        (tree / "progon" / "mutants.tsv").write_text("25\t27\t5\n")
        (tree / "stryker-js").mkdir()
        (tree / "stryker-js" / "stryker-js-version.txt").write_text("10.1.1\n")
        (tree / "stryker-js" / "progon-channel.txt").write_text("enabled\n")
        shutil.copytree(SJS_EVENTS, tree / ".progon-export" / "repo" / "reports" / "mutation" / "events")
        (tree / ".progon-export" / "export.json").write_text(json.dumps(
            {"declared": ["repo/reports/mutation/events/*.json"], "matched_per_pattern": {}, "unmatched": [],
             "exported": 27, "skipped": [], "skipped_total": 0, "changed": [], "limit_hit": None, "failed": None}))
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


class StrykerJsExportFlowTest(RunFlowCase):
    """D3 through the client: StrykerJS's events of a run that died reach the real adapter's collect."""

    def run_stryker_js(self, features=True):
        plan = dict(PLAN, kind="mutation", adapter="stryker-js", options={}, selection={
            "targets": [], "events": {"refused": None, "dir": "reports/mutation/events"}, "workdir_prefix": ""})
        store.write_json(self.run_dir / "plan.json", plan)
        replies = default_replies()
        replies["results"] = (0, stryker_js_died_results(), b"")
        if features:
            replies["acquire"] = FEATURES
        _, report = self.run_with(FakeServer(self.clock, replies),
                                  dict(SPEC, export_paths=["repo/reports/mutation/events/*.json"]))
        return report["mutation"]

    def test_the_events_in_the_archive_give_the_report_its_mutants(self):
        mutation = self.run_stryker_js()
        self.assertEqual((mutation["source"], mutation["plan_size"], len(mutation["mutants"])), ("per-mutant", 27, 27))

    def test_a_server_without_declared_exports_leaves_the_counter(self):
        mutation = self.run_stryker_js(features=False)
        self.assertEqual((mutation["completeness"], mutation["done"], mutation["mutants"]), ("counter", 25, []))

    @unittest.skipUnless(shutil.which("git"), "the source snapshot needs git")
    def test_repartitioned_retry_uploads_only_merged_outcomes_for_its_resolved_image_and_span(self):
        project = self.home / "project"
        project.mkdir()
        git(project, "init", "-q")
        source = "let a = 1;\nlet b = 2;\nlet c = 3;\nlet d = 4;\n"
        (project / "app.js").write_text(source)
        file = self.home / "demo.toml"
        file.write_text('schema = 1\nroot = "project"\n[defaults]\nadapter = "stryker-js"\n'
                        'image = "node:22"\n[kind.mutation]\n')
        profile = load_profile(file, "mutation")
        adapter = StrykerJsAdapter()
        scope = adapter.parse_narrowing(["app.js"], profile)
        image = "sha256:" + "a" * 64

        def prepare(first, last, key):
            selection = adapter.parse_narrowing(["app.js:%d-%d" % (first, last)], profile)
            return orchestrate.prepare(self.config, profile, adapter, selection, {"resume_scope": scope, "keep": True},
                                       run_id=key)

        def checkpoint(first, last, key, resolved_image):
            path = prepare(first, last, key)
            native = path / "results" / state.RESULTS_DIR / INCREMENTAL
            native.parent.mkdir(parents=True)
            records = [
                {"id": str(line), "status": status, "mutatorName": "NumberLiteral", "replacement": "0",
                 "location": {"start": {"line": line, "column": 9}, "end": {"line": line, "column": 10}}}
                for line, status in ((first, "Killed"), (last, "Survived"))
            ]
            store.write_json(native, {"files": {"app.js": {"source": source, "mutants": records}}})
            manifest = path / "results" / state.MANIFEST_DIR / (INCREMENTAL + ".txt")
            manifest.parent.mkdir(parents=True)
            manifest.write_text("file\n")
            report = model.new_report({})
            report["stages"].append(dict(model.new_stage("test", "fail"), timeout=True))
            report["mutation"] = model.new_mutation("stryker-js", [
                model.new_mutant(r["id"], "app.js", r["mutatorName"], r["status"], int(r["id"])) for r in records
            ], model.PARTIAL, "per-mutant")
            resume.keep(report, path, store.read_json(path / "plan.json"), adapter,
                        {"results_whole": True, "resume_image": resolved_image})
            model.write_report(path / "report.json", report)
            return path / "results" / resume.DIRECTORY / INCREMENTAL

        checkpoint(1, 2, "left", image)
        checkpoint(3, 4, "right", image)
        checkpoint(2, 3, "different-image", "sha256:" + "b" * 64)
        # If read, the oversized checkpoint conflicts with the valid result on line 2, even though its
        # extra whitespace disappears when the adapter writes the merged checkpoint.
        oversized = checkpoint(2, 4, "oversized", image)
        with oversized.open("ab") as saved:
            saved.write(b" " * 2048)
        unreadable = checkpoint(1, 3, "unreadable", image)
        unreadable.rename(unreadable.with_suffix(".original"))
        unreadable.symlink_to("missing-report")
        self.run_dir = prepare(2, 3, "repartitioned")
        plan = store.read_json(self.run_dir / "plan.json")
        plan["resume"]["room"] = 1024
        store.write_json(self.run_dir / "plan.json", plan)
        replies = dict(default_replies(), image=ok(image_id=image, pulled=True))
        fake = FakeServer(self.clock, replies)

        _, report = self.run_with(fake)

        self.assertTrue(report["meta"]["resume_restored"])
        with tarfile.open(fileobj=io.BytesIO(fake.stdin["upload"]), mode="r:gz") as uploaded:
            kept = json.load(uploaded.extractfile(".progon-run/resume/" + INCREMENTAL))
        records = kept["files"]["app.js"]["mutants"]
        self.assertCountEqual([(record["id"], record["status"]) for record in records],
                              [("2", "Survived"), ("3", "Killed")])


MUTMUT = Path(__file__).parent / "fixtures" / "mutation" / "mutmut"


def mutmut_part_results(test_exit="0", own_pending=True):
    """The results of part 1 of a split mutmut run (targets `calc.core.x_sign*`): the part's own mutants, one it
    never ran (without `own_pending`, none), and a mutant of the other part, which `mutmut results --all true` lists
    as not checked too."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text("test\tstart\t\t1\ntest\tdone\t%s\t5\n" % test_exit)
        (tree / "progon" / "phase.txt").write_text("done\n")
        shutil.copytree(MUTMUT, tree / "mutmut")
        own = [l for l in (MUTMUT / "results.txt").read_text().splitlines() if ".x_sign__" in l]
        pending = ["    calc.core.x_sign__mutmut_9: not checked"] if own_pending else []
        (tree / "mutmut" / "results.txt").write_text("\n".join(own + pending
                                                               + ["    calc.core.x_clamp__mutmut_1: not checked"])
                                                    + "\n")
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


def containers_reply(*containers):
    records = [dict({"container_id": "c%d" % n, "image": "python:3.12", "state": "exited", "recorded_at": "t",
                     "removed": False}, **c) for n, c in enumerate(containers)]
    return ok(events=[], refusal_digest={"groups": [], "dropped": 0}, containers=records)


class SplitPartOomTest(RunFlowCase):
    """A part of a split mutmut run under the broker, end to end through `supervise`, without --keep."""

    def run_part(self, live, final, test_exit="0", container_exit=0, own_pending=True):
        plan = dict(PLAN, run_id="demo-g-p1", kind="mutation", adapter="mutmut", keep=False,
                    selection={"targets": ["calc.core.x_sign*"]}, selection_text="calc.core.x_sign*",
                    group={"id": "demo-g", "part": 1, "parts": 2})
        store.write_json(self.run_dir / "plan.json", plan)
        replies = default_replies()
        replies["results"] = (0, mutmut_part_results(test_exit, own_pending), b"")
        replies["diagnostics"] = [live, final]
        replies["wait"] = [ok(state="running"), ok(state="exited", exit_code=container_exit, oom_killed=False,
                                                   finished_at="f")]
        spec = dict(SPEC, runner=dict(RUNNER, broker=True, network="grant"))
        return self.run_with(FakeServer(self.clock, replies), spec)

    def test_an_oom_kill_only_a_live_read_saw_fails_the_part_and_keeps_its_results(self):
        # The container is gone from the final diagnostics (removed, or the list was cut): the live read is kept.
        code, report = self.run_part(containers_reply({"name": "mutant-worker", "exit_code": 1, "oom_killed": True}),
                                     containers_reply({"name": "run", "exit_code": 0, "oom_killed": False}))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        stage = self.failed(report)
        self.assertEqual(stage["name"], "test")
        self.assertTrue(stage["reason"].startswith("container mutant-worker was OOM-killed (exit 1)"))
        self.assertTrue(stage["log"].endswith("results/mutmut/stream.log"))
        self.assertTrue(Path(stage["log"]).is_file())
        ids = {m["id"] for m in report["mutation"]["mutants"]}
        self.assertNotIn("calc.core.x_clamp__mutmut_1", ids)  # the other part's mutant is not this part's
        self.assertIn("calc.core.x_sign__mutmut_9", ids)

    def test_a_final_diagnostics_read_refused_for_now_is_asked_once_more(self):
        plain = containers_reply({"name": "run", "exit_code": 0, "oom_killed": False})
        plan = dict(PLAN, run_id="demo-g-p1", kind="mutation", adapter="mutmut", keep=False,
                    selection={"targets": ["calc.core.x_sign*"]}, selection_text="calc.core.x_sign*")
        store.write_json(self.run_dir / "plan.json", plan)
        replies = default_replies()
        replies["results"] = (0, mutmut_part_results(own_pending=False), b"")  # complete: green, as the case needs
        replies["diagnostics"] = [plain, fail("busy", 10), plain]
        fake = FakeServer(self.clock, replies)
        code, _ = self.run_with(fake, dict(SPEC, runner=dict(RUNNER, broker=True, network="grant")))
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands().count("diagnostics"), 3)

    def test_an_oom_kill_the_release_recorded_fails_the_part(self):
        # The container ended OOM-killed after the last read during the run; the release recorded it, and the
        # diagnostics are read after the release.
        plain = containers_reply({"name": "run", "exit_code": 0, "oom_killed": False})
        after = ok(events=[], refusal_digest={"groups": [], "dropped": 0}, containers=[], containers_dropped=True,
                   oom_killed_total=1, last_oom_container="mutant-worker")
        code, report = self.run_part(plain, after)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(self.failed(report)["reason"].startswith("container mutant-worker was OOM-killed"))

    def test_a_failed_start_still_reads_the_diagnostics_and_names_an_oom_kill(self):
        replies = default_replies()
        replies["start"] = fail("start_failed", 2)
        replies["diagnostics"] = ok(events=[], refusal_digest={"groups": [], "dropped": 0}, containers=[],
                                    oom_killed_total=1, last_oom_container="buildkit")
        fake = FakeServer(self.clock, replies)
        code, report = self.run_with(fake, dict(SPEC, runner=dict(RUNNER, broker=True, network="grant")))
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        failures = [s for s in report["stages"] if s["status"] == "fail"]
        self.assertTrue(failures[0]["reason"].startswith("container buildkit was OOM-killed"))
        self.assertIn("start_failed", failures[1]["reason"])
        self.assertTrue(failures[0]["log"].endswith("server/diagnostics.json"))  # no stage log: the diagnostics
        self.assertTrue(Path(failures[0]["log"]).is_file())
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])

    def test_a_part_whose_tool_exit_is_unknown_fails_and_keeps_its_results(self):
        plain = containers_reply({"name": "run", "exit_code": 90, "oom_killed": False})
        code, report = self.run_part(plain, plain, test_exit="unknown", container_exit=90)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertTrue(self.failed(report)["reason"].startswith("the tool's exit is unknown (no exit file)"))
        self.assertTrue((self.run_dir / "results" / "mutmut" / "stream.log").is_file())

    def test_the_same_part_without_an_oom_kill_is_green_and_drops_its_results(self):
        # the other part's mutant, not checked here, does not lower the part's verdict
        plain = containers_reply({"name": "run", "exit_code": 0, "oom_killed": False},
                                  {"name": "stopped-by-a-test", "exit_code": 137, "oom_killed": False})
        code, report = self.run_part(plain, plain, own_pending=False)
        self.assertEqual(code, EXIT_GREEN)
        self.assertNotIn("calc.core.x_clamp__mutmut_1", {m["id"] for m in report["mutation"]["mutants"]})
        self.assertFalse((self.run_dir / "results").exists())

    def test_a_mutant_of_the_part_left_unmeasured_makes_it_incomplete_and_keeps_its_results(self):
        plain = containers_reply({"name": "run", "exit_code": 0, "oom_killed": False})
        code, report = self.run_part(plain, plain)
        self.assertEqual(verdict(report), (EXIT_TESTS_FAILED, "NOT GREEN (incomplete mutants)"))
        self.assertEqual(code, EXIT_TESTS_FAILED)
        self.assertIn("calc.core.x_sign__mutmut_9", {m["id"] for m in report["mutation"]["mutants"]})
        self.assertTrue((self.run_dir / "results").exists())


def died_results(stop="1700000010\trunning\n", stages="test\tstart\t\t1\n"):
    """The results of a mutation run stopped in its test stage: the stage begun, not ended, and the runner's stop.txt
    (None: none written)."""
    tree = Path(tempfile.mkdtemp())
    try:
        (tree / "progon").mkdir()
        (tree / "progon" / "stages.tsv").write_text(stages)
        if stop is not None:
            (tree / "progon" / "stop.txt").write_text(stop)
        (tree / "fake").mkdir()
        (tree / "runner.log").write_text("runner output\n")
        buffer = io.BytesIO()
        archive.pack(tree, buffer)
        return buffer.getvalue()
    finally:
        shutil.rmtree(tree)


class DeathFlowTest(RunFlowCase):
    """A mutation run that ended before its tool: the stop, the wait of 0 s after it, meta.death."""

    def run_mutation(self, replies, plan=None):
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}, **(plan or {})))
        fake = FakeServer(self.clock, replies)
        with mock.patch("progon.orchestrate.get_adapter", return_value=RecordingMutation()):
            _, report = self.run_with(fake)
        return fake, report

    def cancelled(self, wait_after_stop=None, stop=None):
        replies = default_replies()
        replies["wait"] = [ok(state="running")] + ([wait_after_stop] if wait_after_stop is not None else [])
        replies["results"] = (0, died_results(), b"")
        if stop is not None:
            replies["stop"] = stop
        return replies

    def test_a_cancel_stops_then_reads_the_container_s_end_with_a_wait_of_0(self):
        replies = self.cancelled(ok(state="exited", exit_code=143, oom_killed=False, finished_at="2026-12-01T05:00:00Z"))
        fake = FakeServer(self.clock, replies)
        fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}))
        with mock.patch("progon.orchestrate.get_adapter", return_value=RecordingMutation()):
            _, report = self.run_with(fake)
        commands = fake.commands()
        stop = commands.index("stop")
        self.assertEqual(fake.wait_seconds()[-1], "0")
        self.assertEqual(commands[stop + 1], "wait")
        # after the stop: nothing but wait, results, release and diagnostics
        self.assertLessEqual(set(commands[stop + 1:]), {"wait", "results", "release", "diagnostics"})
        died = report["meta"]["death"]
        self.assertEqual(died["cause"], "cancelled")
        self.assertEqual((died["container_exit"], died["finished_at"]), (143, "2026-12-01T05:00:00Z"))
        self.assertEqual(died["tool_exit"], "unknown")  # no exit file: apart from the container's code

    def test_a_wait_after_the_stop_that_says_running_or_gets_no_answer_leaves_the_end_unknown(self):
        for after in (ok(state="running"), (255, b"", b"ssh: connect to host h1 port 22: Connection timed out")):
            with self.subTest(after=after[1][:20]):
                self.setUp()
                replies = self.cancelled(after)
                fake = FakeServer(self.clock, replies)
                fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
                store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                                  selection={"targets": []}))
                with mock.patch("progon.orchestrate.get_adapter", return_value=RecordingMutation()):
                    _, report = self.run_with(fake)
                died = report["meta"]["death"]
                self.assertEqual((died["container_exit"], died["finished_at"]), ("unknown", "unknown"))

    def test_a_stop_the_server_did_not_make_is_not_the_cause(self):
        # `stopped: false`: the run had already ended when the stop came
        replies = self.cancelled(ok(state="exited", exit_code=1, oom_killed=False, finished_at="f"),
                                 stop=ok(stopped=False, state="exited"))
        fake = FakeServer(self.clock, replies)
        fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}))
        with mock.patch("progon.orchestrate.get_adapter", return_value=RecordingMutation()):
            _, report = self.run_with(fake)
        self.assertNotEqual(report["meta"]["death"]["cause"], "cancelled")

    def test_a_stop_without_an_answer_is_not_the_cause(self):
        replies = self.cancelled(stop=(255, b"", b"ssh: connect to host h1 port 22: Connection timed out"))
        fake = FakeServer(self.clock, replies)
        fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}))
        with mock.patch("progon.orchestrate.get_adapter", return_value=RecordingMutation()):
            _, report = self.run_with(fake)
        died = report["meta"]["death"]
        self.assertNotEqual(died["cause"], "cancelled")
        self.assertEqual(len(died["observations"]), 1)

    def test_a_broker_refusal_that_stopped_the_run_is_its_cause(self):
        replies = default_replies()
        replies["diagnostics"] = diagnostics_reply(HOST_NETWORK)
        replies["wait"] = [ok(state="running"), ok(state="exited", exit_code=143, oom_killed=False, finished_at="f")]
        replies["results"] = (0, died_results(), b"")
        _, report = self.run_mutation(replies, {"broker_refusal": "fail"})
        self.assertEqual(report["meta"]["death"]["cause"], "stopped by the broker")

    def test_a_broker_refusal_without_a_stop_is_no_cause(self):
        # broker_refusal = "warn": the refusal is reported as before and the run goes on to its end
        replies = default_replies()
        replies["diagnostics"] = diagnostics_reply(HOST_NETWORK)
        replies["results"] = (0, died_results(None, "test\tstart\t\t1\ntest\tdone\t0\t5\n"), b"")
        fake, report = self.run_mutation(replies)
        self.assertNotIn("stop", fake.commands())
        self.assertNotIn("death", report["meta"])
        self.assertEqual(report["meta"]["broker"]["refused"], 1)


# A function of more than 200 lines; the mutants change `x + 100`, on the file's line 101.
BIG = "def big(x):\n" + "".join("    v%d = x + %d\n" % (i, i) for i in range(1, 230)) + "    return v1\n"
CHANGED = (101, 12), (101, 19)  # `x + 100` in `    v100 = x + 100`


def placed_mutants():
    """The mutants a fake collect returns, each with its `_place`: a known replacement, a known deletion (the old
    `replacement` field absent) and an unknown replacement."""
    known = model.new_mutant("1", "m.py", "Arith", "Survived", 101, 12, "x - 100")
    deletion = model.new_mutant("2", "m.py", "Remove", "Survived", 101, 12)
    unknown = model.new_mutant("3", "m.py", "Other", "Survived", 101, 12)
    for mutant, replacement in ((known, "x - 100"), (deletion, ""), (unknown, None)):
        mutant["_place"] = {"start": CHANGED[0], "end": CHANGED[1], "replacement": replacement}
    return [known, deletion, unknown]


class PlacingMutation(MutationAdapter):
    """A mutation adapter whose collect leaves `_place` and whose hook builds fingerprints with the real `place`;
    `fail` makes the hook raise after it gave the first mutant one."""
    name = "fake"
    default_install = ""

    def __init__(self, fail=False):
        self.fail = fail
        self.snapshots = []

    def collect(self, report_dir, options, selection, export=None):
        return [], [], model.new_mutation("fake", placed_mutants(), model.COMPLETE, "final")

    def fingerprint(self, mutation, snapshot):
        self.snapshots.append((snapshot.root, snapshot.workdir))
        for mutant in mutation["mutants"]:
            spot = mutant["_place"]
            found = place.fingerprint(snapshot, mutant["file"], place.Span(spot["start"], spot["end"]),
                                      spot["replacement"], mutant["mutatorName"], python=True)
            if found is not None:
                mutant["fingerprint"] = found
            if self.fail:
                raise RuntimeError("the hook broke")


class UnhookedMutation(PlacingMutation):
    """The same collect, with the default hook: no fingerprint."""
    fingerprint = MutationAdapter.fingerprint


class FingerprintHookTest(RunFlowCase):
    """Rows 5 and 5a: the adapter's fingerprint hook in the run's collect, and the additive report field."""

    def run_mutation(self, adapter, replies=None, files=None, context=None):
        for name, text in (files or {"m.py": BIG}).items():
            (self.run_dir / "src" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.run_dir / "src" / name).write_text(text)
        plan = dict(PLAN, kind="mutation", adapter="fake", options={}, selection={"targets": []})
        if context is not None:
            plan["context"] = context
        store.write_json(self.run_dir / "plan.json", plan)
        replies = replies or dict(default_replies(),
                                  results=(0, died_results(None, "test\tstart\t\t1\ntest\tdone\t0\t5\n"), b""))
        with mock.patch("progon.orchestrate.get_adapter", return_value=adapter):
            code, report = self.run_with(FakeServer(self.clock, replies))
        self.assertEqual(len(report["mutation"]["mutants"]), 3)
        for mutant in report["mutation"]["mutants"]:
            self.assertNotIn("_place", mutant)
        return code, report

    def test_the_hook_reads_the_snapshot_before_it_is_removed(self):
        adapter = PlacingMutation()
        _, report = self.run_mutation(adapter)
        self.assertEqual(adapter.snapshots, [(str(self.run_dir / "src"), "")])
        self.assertFalse((self.run_dir / "src").exists())  # the run removed it afterwards
        known, deletion, unknown = report["mutation"]["mutants"]
        self.assertEqual((known["fingerprint"]["fragment"], known["fingerprint"]["replacement"]),
                         ("x + 100", "x - 100"))
        self.assertEqual(known["fingerprint"]["area"]["kind"], "function")
        self.assertEqual(deletion["fingerprint"]["replacement"], "")
        self.assertNotIn("fingerprint", unknown)

    def test_the_hook_reads_the_file_in_the_runs_working_directory(self):
        # the run's context names workdir `sub`: the mutant's `m.py` is sub/m.py, not the root's m.py of another text
        adapter = PlacingMutation()
        _, report = self.run_mutation(adapter, files={"sub/m.py": BIG, "m.py": BIG.replace("x + 100", "y * 100")},
                                      context={"format": 1, "workdir": "sub"})
        self.assertEqual(adapter.snapshots, [(str(self.run_dir / "src"), "sub")])
        known, deletion, _ = report["mutation"]["mutants"]
        self.assertEqual((known["fingerprint"]["tree"], known["fingerprint"]["fragment"]), ("sub/m.py", "x + 100"))
        self.assertEqual((deletion["fingerprint"]["tree"], deletion["fingerprint"]["fragment"]),
                         ("sub/m.py", "x + 100"))

    def test_a_failing_hook_leaves_no_fingerprint_and_the_same_verdict(self):
        code, report = self.run_mutation(PlacingMutation(fail=True))
        for mutant in report["mutation"]["mutants"]:
            self.assertNotIn("fingerprint", mutant)
        self.assertTrue(any("fingerprint" in note and "the hook broke" in note
                            for note in report["mutation"].get("notes") or []))
        self.setUp()
        plain_code, plain = self.run_mutation(UnhookedMutation())
        self.assertEqual((code, verdict(report)), (plain_code, verdict(plain)))

        class NotedMutation(PlacingMutation):
            def collect(self, report_dir, options, selection, export=None):
                return [], [], model.new_mutation("fake", placed_mutants(), model.COMPLETE, "final",
                                                  notes=["the tool's own note"])
        # the hook's failure adds its line: the notes collect gave stay
        self.setUp()
        _, noted = self.run_mutation(NotedMutation(fail=True))
        notes = noted["mutation"]["notes"]
        self.assertEqual(notes[0], "the tool's own note")
        self.assertTrue([note for note in notes[1:] if "fingerprint" in note and "the hook broke" in note], notes)

    def test_without_a_hook_no_fingerprint(self):
        _, report = self.run_mutation(UnhookedMutation())
        for mutant in report["mutation"]["mutants"]:
            self.assertNotIn("fingerprint", mutant)

    def test_a_run_that_died_keeps_no_place(self):
        replies = default_replies()
        replies["wait"] = [ok(state="running"), ok(state="exited", exit_code=143, oom_killed=False,
                                                    finished_at="2026-12-01T05:00:00Z")]
        replies["results"] = (0, died_results(), b"")
        fake = FakeServer(self.clock, replies)
        fake.on_wait = lambda: os.kill(os.getpid(), signal.SIGTERM)
        (self.run_dir / "src" / "m.py").write_text(BIG)
        store.write_json(self.run_dir / "plan.json", dict(PLAN, kind="mutation", adapter="fake", options={},
                                                          selection={"targets": []}))
        with mock.patch("progon.orchestrate.get_adapter", return_value=PlacingMutation()):
            _, report = self.run_with(fake)
        self.assertEqual(report["meta"]["death"]["cause"], "cancelled")
        self.assertEqual(len(report["mutation"]["mutants"]), 3)
        for mutant in report["mutation"]["mutants"]:
            self.assertNotIn("_place", mutant)

    def test_the_field_is_additive(self):
        _, report = self.run_mutation(PlacingMutation())
        text = (self.run_dir / "report.json").read_text()
        self.assertNotIn("v150 = x + 150", text)  # the area's text is there only as its digest
        known, deletion, unknown = report["mutation"]["mutants"]
        self.assertRegex(known["fingerprint"]["area"]["digest"], r"^sha256:[0-9a-f]{64}$")
        written = json.dumps(known["fingerprint"])
        self.assertEqual((written.count("x + 100"), written.count("x - 100")), (1, 1))
        # the known deletion: the old field keeps its meaning (absent), the fingerprint has ""
        self.assertNotIn("replacement", deletion)
        self.assertEqual(deletion["fingerprint"]["replacement"], "")
        # the old fields of every mutant are those of a run without the hook
        self.setUp()
        _, plain = self.run_mutation(UnhookedMutation())
        for hooked, unhooked in zip(report["mutation"]["mutants"], plain["mutation"]["mutants"]):
            self.assertEqual({k: v for k, v in hooked.items() if k != "fingerprint"}, unhooked)
        self.assertEqual(unknown, plain["mutation"]["mutants"][2])
        self.assertEqual(known["replacement"], "x - 100")


# ---- the client's outcome after the summary (protocol §3 `report`) ---------------------------------------------

FAILED_RESULTS = results_tar([("test", "start", "", "1"), ("test", "done", "0", "5")],
                             [{"Action": "pass", "Package": "p", "Test": "TestA", "Elapsed": 0},
                              {"Action": "fail", "Package": "p", "Test": "TestB", "Elapsed": 0},
                              {"Action": "skip", "Package": "p", "Test": "TestC", "Elapsed": 0}])
REPORT_FEATURES = ["export_paths", "token_stdin", "report", "stats"]
WITHOUT_REPORT = ["export_paths", "token_stdin"]
BASE_SPEC = dict(SPEC, owner_base="agent-base")


class RecordingThread(threading.Thread):
    """threading.Thread of progon.orchestrate, recording each thread and the timeouts its join is given."""

    made = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.joins = []
        RecordingThread.made.append(self)

    def join(self, timeout=None):
        self.joins.append(timeout)
        return super().join(timeout)


class OutcomeCase(unittest.TestCase):
    """Runs each in a home of its own (a failed release leaves a debt the next run would settle)."""

    def setUp(self):
        self.previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        self.release_blocked = threading.Event()
        self.addCleanup(self.release_blocked.set)  # a report held by a test ends with it
        self.reached = threading.Event()  # a report call reached the transport

    def replies(self, features, report=None, **overrides):
        replies = default_replies()
        replies["acquire"] = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1",
                                activation_deadline="d", features=list(features))
        if report is not None:
            replies["report"] = report
        replies.update(overrides)
        return replies

    def run_case(self, replies, spec=BASE_SPEC, hang=False, on_line=None, fake=None, hosts=("u@h1", "u@h2")):
        """(code, events, run_dir, clock): events in order, ("line", text) and ("report", host, argv, stdin, timeout)."""
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        run_dir = home / "runs" / "demo-unit-1"
        (run_dir / "src").mkdir(parents=True)
        (run_dir / "src" / "a.go").write_text("package p\n")
        store.write_json(run_dir / "plan.json", PLAN)
        store.write_json(run_dir / "run.json", spec)
        config = Config(list(hosts), ROOT, None, "agent", home, [], None, "environment")
        clock = Clock()
        fake = fake or FakeServer(clock, replies)
        fake.clock = clock
        events = []
        real = fake.run

        def run(host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
            if argv[2] == "report":
                events.append(("report", host, list(argv), stdin, timeout))
                self.reached.set()
                if hang:
                    self.release_blocked.wait(30)
            return real(host, argv, stdin, stdout, timeout, interrupt)

        fake.run = run

        def emit(line, final=False):
            line = line.replace(str(home), "<home>")  # each run has a home of its own: its paths compare as one
            line = re.sub(r"\b\d\d:\d\d:\d\d\b", "<time>", line)  # wall-clock stamps differ when runs cross a second
            events.append(("line", line))
            if on_line is not None:
                on_line(line, clock)

        code = supervise(config, run_dir, emit, transport=fake, clock=clock)
        for sig, handler in self.previous.items():
            self.assertIs(signal.getsignal(sig), handler)
        return code, events, run_dir, clock

    @staticmethod
    def lines(events):
        return [event[1] for event in events if event[0] == "line"]

    @staticmethod
    def reports(events):
        return [event for event in events if event[0] == "report"]

    @staticmethod
    def argument(argv, name):
        return argv[argv.index(name) + 1]


class OutcomeDeliveryTest(OutcomeCase):
    """The outcome goes after the summary and changes nothing of the run (US-3, INV-4, SC-009)."""

    def test_the_summary_and_the_exit_code_are_those_of_a_run_without_it_whatever_happens_to_it(self):
        long = (12, json.dumps({"ok": False, "error": {"code": "report_unrecorded", "message": "not\n\trecorded " + "x" * 300,
                                                       "details": {}}}).encode(), b"")
        behaviours = {"ok": ok(grant_id="g-1", at="t", oseq=1, changed=True),
                      "refused": fail("report_unrecorded", 12), "refused at length": long, "ssh 255": SILENT,
                      "hangs": None}
        logged = {"refused": "m", "refused at length": ("not recorded " + "x" * 300)[:200],
                  "ssh 255": "client_loop: send disconnect: Broken pipe"}
        for release in ("released", "failed"):
            release_reply = ok(state="released") if release == "released" else fail("internal_error", 12)
            control_code, control, _, _ = self.run_case(self.replies(WITHOUT_REPORT, release=release_reply))
            control_lines = self.lines(control)
            self.assertEqual(self.reports(control), [])
            clocks = []
            real_cleanup = orchestrate._cleanup

            def to_the_end_of_the_budget(*args):  # a hung report is waited for only to the budget's end
                clocks[-1].now += 9.4
                return real_cleanup(*args)

            for name, reply in behaviours.items():
                with self.subTest(release=release, report=name):
                    self.reached.clear()
                    hang = reply is None
                    with mock.patch.object(orchestrate, "_cleanup", to_the_end_of_the_budget if hang else real_cleanup):
                        code, events, run_dir, _ = self.run_case(
                            self.replies(REPORT_FEATURES, reply or ok(), release=release_reply), hang=hang,
                            on_line=lambda line, clock: clocks.append(clock))
                    self.assertTrue(self.reached.wait(5))
                    self.assertEqual((code, self.lines(events)), (control_code, control_lines))
                    [report] = self.reports(events)
                    self.assertEqual(events[-1], report)  # after the last line of the summary, and no line after it
                    if name in logged:
                        log = (run_dir / CALLS_LOG).read_text()
                        self.assertIn(" report not sent: ServerError: %s\n" % logged[name], log)
                        self.assertNotIn("tok-SECRET-1", log)

    def test_a_run_json_prepared_before_it_sends_nothing_and_runs_as_before(self):
        control_code, control, _, _ = self.run_case(self.replies(WITHOUT_REPORT), spec=SPEC)
        RecordingThread.made = []
        with mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=RecordingThread)):
            code, events, _, _ = self.run_case(self.replies(REPORT_FEATURES, ok()), spec=SPEC)
        self.assertEqual((code, self.lines(events)), (control_code, self.lines(control)))
        self.assertEqual(self.reports(events), [])
        self.assertNotIn("progon-report", [thread.name for thread in RecordingThread.made])  # no sender at all

    def test_the_verdict_is_the_summary_label_and_the_counters_those_of_the_report(self):
        cases = (("GREEN", {}), ("FAILED", {"results": (0, FAILED_RESULTS, b"")}),
                 ("INFRASTRUCTURE FAILURE", {"image": fail("image_pull_failed", 12)}))
        for label, overrides in cases:
            with self.subTest(label=label):
                code, events, run_dir, _ = self.run_case(self.replies(REPORT_FEATURES, ok(), **overrides))
                report = model.read_report(run_dir / "report.json")
                [(_, host, argv, stdin, _)] = self.reports(events)
                self.assertEqual(self.argument(argv, "--verdict"), label)
                self.assertEqual(self.argument(argv, "--waited-seconds"), "0")  # the first VM gave its grant at once
                self.assertEqual(verdict(report)[1], label)
                head = next(line for line in self.lines(events) if line.startswith("progon demo unit: "))
                self.assertEqual(head.split(": ", 1)[1].split(" (")[0], label)  # the first line of the summary
                _, overall = model.totals(report["results"]["tests"])
                for name in ("passed", "failed", "skipped", "other"):
                    self.assertEqual(int(self.argument(argv, "--" + name)), overall[name], name)
                self.assertEqual((host, self.argument(argv, "--grant"), self.argument(argv, "--base"), stdin),
                                 ("u@h1", "g-1", "agent-base", b"tok-SECRET-1\n"))
                self.assertNotIn("--token", argv)
        self.assertEqual(overall["passed"], 0)  # the image failed: no test, every counter 0

    def test_the_wait_counts_every_attempt_and_the_outcome_goes_to_the_grant_of_the_run_with_its_latest_token(self):
        busy = fail("insufficient_capacity", 10, {"kind": "transient_shortage", "retryable": True})
        replies = self.replies(REPORT_FEATURES, ok())
        replies["acquire"] = [busy, busy, SILENT, ok(grant_id="g-1", token="tok-latest", workdir=ROOT + "/runs/g-1",
                                                     activation_deadline="d", features=REPORT_FEATURES, replayed=True)]
        clock_marks = {}

        class Timed(PerHostServer):
            def run(fake, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
                command = argv[2]
                if command == "status":
                    clock_marks.setdefault("first", fake.clock.now)
                if command == "acquire":
                    fake.clock.now += 7  # each attempt takes time
                result = PerHostServer.run(fake, host, argv, stdin, stdout, timeout, interrupt)
                if command == "acquire" and host == "u@h2" and result[0] == 0:
                    clock_marks["granted"] = fake.clock.now
                return result

        fake = Timed(Clock(), replies, "u@h1", {
            "acquire": [busy, busy, SILENT, SILENT, ok(grant_id="g-orphan", token="tok-O", features=REPORT_FEATURES,
                                                        replayed=True)],
            "release": ok(state="released")})
        code, events, run_dir, _ = self.run_case(None, spec=dict(BASE_SPEC, quota_wait_seconds=600), fake=fake)
        self.assertEqual(code, EXIT_GREEN)
        [(_, host, argv, stdin, _)] = self.reports(events)
        self.assertEqual((host, self.argument(argv, "--grant"), stdin), ("u@h2", "g-1", b"tok-latest\n"))
        waited = clock_marks["granted"] - clock_marks["first"]
        self.assertGreaterEqual(waited, 2 * 10 + 8 * 7)  # two rounds of quota wait, eight attempts
        self.assertEqual(int(self.argument(argv, "--waited-seconds")), int(round(waited)))
        self.assertIn(("u@h1", "release"), fake.calls)  # the reclaimed grant: released, no outcome

    def test_the_whole_delivery_fits_the_10_s_after_the_summary_in_a_daemon_thread(self):
        _, control, _, _ = self.run_case(self.replies(WITHOUT_REPORT))
        summary = self.lines(control)[self.lines(control).index(next(
            line for line in self.lines(control) if line.startswith("progon demo unit: "))):]
        self.assertGreaterEqual(len(summary), 2)
        clocks, anchor, cleaned = [], [], threading.Event()

        def printing_takes_time(line, clock):
            clocks[:] = [clock]
            if line in summary:
                clock.now += 1.0  # each line of the summary takes a second of its own to print
                if line == summary[-1]:
                    anchor[:] = [clock.now]

        real_cleanup = orchestrate._cleanup

        def cleanup(*args):  # 9.4 s after the last line pass in the main thread, before the sender looks
            clocks[0].now += 9.4
            cleaned.set()
            return real_cleanup(*args)

        class Held(RecordingThread):
            def run(self):
                cleaned.wait(30)
                super().run()

        RecordingThread.made = []
        with mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=Held)), \
                mock.patch.object(orchestrate, "_cleanup", cleanup):
            # supervise sets signal handlers, so it runs on the main thread; the held report is let go at cleanup
            code, events, _, clock = self.run_case(self.replies(REPORT_FEATURES, ok()), hang=True,
                                                   on_line=printing_takes_time)
        self.assertEqual(len(anchor), 1)
        self.assertGreaterEqual(anchor[0], len(summary))  # the summary took managed time
        self.assertTrue(self.reached.wait(5))
        # from the last line on: 9.5 s, of which 9.4 have passed; the summary's own seconds count for nothing
        [(_, _, _, _, limit)] = self.reports(events)
        self.assertAlmostEqual(limit, anchor[0] + 9.5 - (anchor[0] + 9.4), places=6)
        [sender] = [thread for thread in RecordingThread.made if thread.name == "progon-report"]
        self.assertTrue(sender.daemon)
        self.assertEqual(len(sender.joins), 1)
        self.assertAlmostEqual(sender.joins[0], 0.1, places=6)
        self.assertEqual(orchestrate.REPORT_BUDGET_SECONDS, 9.5)

        def budget_spent(*args):  # all 9.5 s after the last line pass before the sender looks
            clocks[0].now += 9.5
            cleaned.set()
            return real_cleanup(*args)

        cleaned.clear()
        RecordingThread.made = []
        with mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=Held)), \
                mock.patch.object(orchestrate, "_cleanup", budget_spent):
            _, events, run_dir, _ = self.run_case(self.replies(REPORT_FEATURES, ok()), on_line=printing_takes_time)
        [sender] = [thread for thread in RecordingThread.made if thread.name == "progon-report"]
        sender.join(5)
        self.assertFalse(sender.is_alive())
        self.assertEqual(self.reports(events), [])
        self.assertIn(" report not sent: ServerError: no time left of the 9.5 s after the summary\n",
                      (run_dir / CALLS_LOG).read_text())

    def test_a_report_thread_that_cannot_start_changes_neither_the_output_nor_the_exit(self):
        control_code, control, _, _ = self.run_case(self.replies(WITHOUT_REPORT))

        class Unstartable(threading.Thread):  # the OS gives no thread: start raises, as when it hits its limit
            def start(self):
                if self.name == "progon-report":
                    raise RuntimeError("can't start new thread\n" + "x" * 300)
                return super().start()

        with mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=Unstartable)):
            code, events, run_dir, _ = self.run_case(self.replies(REPORT_FEATURES, ok()))
        self.assertEqual((code, self.lines(events)), (control_code, self.lines(control)))
        self.assertEqual(self.reports(events), [])
        log = (run_dir / CALLS_LOG).read_text()
        self.assertIn(" report not sent: RuntimeError: %s\n" % ("can't start new thread " + "x" * 300)[:200], log)

    def test_a_vm_that_does_not_take_it_is_not_asked(self):
        RecordingThread.made = []
        with mock.patch.object(orchestrate, "threading", SimpleNamespace(Thread=RecordingThread)):
            code, events, _, _ = self.run_case(self.replies(WITHOUT_REPORT))
        self.assertEqual((code, self.reports(events)), (EXIT_GREEN, []))
        self.assertNotIn("progon-report", [thread.name for thread in RecordingThread.made])


class PreparedBaseTest(ModeCase):
    """`prepare` keeps `Config.owner_base` in every run.json it writes, a split run's parts included, and each part
    sends its own outcome to its own grant (US-3, decision 14)."""

    HOST = "tester@vm.invalid"

    def setUp(self):
        super().setUp()
        for name in (cli.AUTO_UPDATED, cli.OWNER_WARNED, "PROGON_ENV_SCRIPT", "PROGON_OWNER") + \
                tuple(name for _, name in IDENTITY_VARIABLES):
            os.environ.pop(name, None)
        self.sample("gomutants")
        (self.repo / "shape").mkdir()
        (self.repo / "shape" / "shape.go").write_text("package shape\n\nfunc Area(w, h int) int {\n\treturn w * h\n}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "a second package")
        Path(os.environ["PROGON_CONFIG"]).write_text('[run]\nowner = "team"\nowner_env = ["MY_SESSION"]\n')
        os.environ["MY_SESSION"] = "s1"

    def prepared(self, *args):
        started = []
        with mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=object()), \
                mock.patch("progon.orchestrate.start_background",
                           side_effect=lambda config, run_dir: started.append(run_dir)):
            code, out, err = self.run_("--background", *args)
        self.assertEqual(code, 0, out + err)
        return started

    def test_a_vanished_entry_in_the_local_snapshot_check_never_reaches_a_vm(self):
        from progon import links
        fake = FakeServer(Clock(), default_replies())
        outside = links.outside
        stat = os.stat

        def vanished(path, *args, **kwargs):
            if path == "go.mod" and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError(2, "file disappeared", path)
            return stat(path, *args, **kwargs)

        def validate(root):
            with mock.patch.object(links.os, "stat", side_effect=vanished):
                return outside(root)

        with mock.patch("progon.cli.auto_update", return_value=None), \
                mock.patch("progon.server.local_transport", return_value=fake), \
                mock.patch.object(links, "outside", side_effect=validate):
            code, out, err = self.run_("--full")
        self.assertEqual(code, EXIT_INFRASTRUCTURE, out + err)
        self.assertIn("stage=snapshot", out)
        self.assertIn("go.mod", out)
        self.assertEqual(fake.commands(), [])

    def finish(self, run_dir, host, grant_id, token, results, features=None):
        """Take a prepared part to its end through supervise against one VM: its report calls. `features`: those its
        `status` names (none without). The VM's calls are kept in `self.fake`."""
        plan = store.read_json(run_dir / "plan.json")
        plan.update(adapter="go", kind="unit", selection={}, selection_text="", state={}, keep=True)
        store.write_json(run_dir / "plan.json", plan)  # its results are those of a go test run
        clock = Clock()
        replies = default_replies()
        replies.update(acquire=ok(grant_id=grant_id, token=token, workdir=ROOT + "/runs/" + grant_id,
                                  activation_deadline="d", features=REPORT_FEATURES),
                       report=ok(grant_id=grant_id, at="t", oseq=1, changed=True), results=(0, results, b""))
        if features is not None:
            replies["status"] = [ok(room={"cpu": 8, "memory_mib": 16384, "disk_mib": 100000}, active_grants=0, own=[],
                                    features=features)]
        fake = self.fake = FakeServer(clock, replies)
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        config = Config([host], ROOT, None, None, home, [], None, "environment")
        supervise(config, run_dir, lambda line, final=False: None, transport=fake, clock=clock)
        return [(record[0], record[2][record[2].index("--grant") + 1], record[3], record[2][
            record[2].index("--verdict") + 1], record[2][record[2].index("--base") + 1])
                for record in fake.records if record[1] == "report"]

    def test_a_split_run_carries_the_base_into_each_part_and_each_part_reports_to_its_own_grant(self):
        parts = self.prepared("--split", "2", "./calc", "./shape")
        self.assertEqual(len(parts), 2)
        for run_dir in parts:
            spec = json.loads((run_dir / "run.json").read_text())
            self.assertEqual((spec["owner_base"], spec["owner"]), ("team", "team/MY_SESSION=s1"))
        sent = self.finish(parts[0], "u@h1", "g-a", "tok-a", GREEN_RESULTS)
        sent += self.finish(parts[1], "u@h2", "g-b", "tok-b", FAILED_RESULTS)
        self.assertEqual(sent, [("u@h1", "g-a", b"tok-a\n", "GREEN", "team"),
                                ("u@h2", "g-b", b"tok-b\n", "FAILED", "team")])

    def test_a_prepared_run_names_its_repository_without_credentials_and_only_a_vm_that_takes_it_gets_it(self):
        git(self.repo, "remote", "add", "origin", "https://ci:t0ken@git.example.org/team/calc.git")
        for features, sent in ((None, False), (REPORT_FEATURES + ["repository"], True)):
            with self.subTest(features=features):
                [run_dir] = self.prepared("./calc")
                spec = json.loads((run_dir / "run.json").read_text())
                self.assertEqual(spec["repository"], "https://git.example.org/team/calc.git")
                self.finish(run_dir, "u@h1", "g-1", "tok-1", GREEN_RESULTS, features)
                [argv] = [record[2] for record in self.fake.records if record[1] == "acquire"]
                self.assertNotIn("t0ken", " ".join(argv))
                self.assertEqual([arg for arg in argv if arg.startswith("--repository")],
                                 ["--repository=https://git.example.org/team/calc.git"] if sent else [])

    def test_a_prepared_run_sends_the_base_of_its_config_not_its_owner(self):
        [run_dir] = self.prepared("./calc")
        self.assertEqual(json.loads((run_dir / "run.json").read_text())["owner_base"], load_config().owner_base)
        self.assertEqual(self.finish(run_dir, "u@h1", "g-1", "tok-1", GREEN_RESULTS),
                         [("u@h1", "g-1", b"tok-1\n", "GREEN", "team")])


def archive_members(data):
    """(name, type, mode, uid, gid, mtime, link text, bytes of a file) of each member of a tar.gz, in order."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return [(m.name, m.type, m.mode, m.uid, m.gid, m.mtime, m.linkname,
                 tar.extractfile(m).read() if m.isfile() else None) for m in tar]


# The members of the reference src/ (tests.test_sources.TREE) as the archive holds them.
REFERENCE_MEMBERS = [
    (".progon-run", tarfile.DIRTYPE, 0o755, 0, 0, MTIME, "", None),
    (".progon-run/history.bundle", tarfile.REGTYPE, 0o644, 0, 0, MTIME, "", b"# v2 git bundle\n"),
    (".progon-run/runner.sh", tarfile.REGTYPE, 0o700, 0, 0, MTIME, "", b"#!/bin/sh\n# runner\n"),
    (".progon-run/since.patch", tarfile.REGTYPE, 0o644, 0, 0, MTIME, "", b"--- a/a.txt\n+++ b/a.txt\n"),
    (".progon-run/state", tarfile.DIRTYPE, 0o700, 0, 0, MTIME, "", None),
    (".progon-run/state/mutants.json", tarfile.REGTYPE, 0o600, 0, 0, MTIME, "", b"{}\n"),
    ("a.txt", tarfile.REGTYPE, 0o644, 0, 0, MTIME, "", b"alpha\n"),
    ("bin", tarfile.DIRTYPE, 0o755, 0, 0, MTIME, "", None),
    ("bin/run.sh", tarfile.REGTYPE, 0o755, 0, 0, MTIME, "", b"#!/bin/sh\necho run\n"),
    (os.fsdecode(b"caf\xe9.txt"), tarfile.REGTYPE, 0o600, 0, 0, MTIME, "", b"cafe\n"),
    ("empty", tarfile.DIRTYPE, 0o700, 0, 0, MTIME, "", None),
    ("lib", tarfile.DIRTYPE, 0o755, 0, 0, MTIME, "", None),
    ("lib/copy.py", tarfile.REGTYPE, 0o644, 0, 0, MTIME, "", b"x = 1\n"),
    ("lib/util.py", tarfile.REGTYPE, 0o640, 0, 0, MTIME, "", b"x = 1\n"),
    ("link", tarfile.SYMTYPE, 0o777, 0, 0, MTIME, "a.txt", None),
    ("link-to-cafe", tarfile.SYMTYPE, 0o777, 0, 0, MTIME, os.fsdecode(b"caf\xe9.txt"), None),
]
TOKEN_LINE = b"tok-SECRET-1\n"
OP = "0123456789abcdef"


def sha256(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def store_replies(**overrides):
    """default_replies() of a server whose root offers the source store (and reads the token from stdin)."""
    replies = default_replies()
    replies["acquire"] = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1", activation_deadline="d",
                            features=["token_stdin", "source_store"], activation_seconds=900)
    replies["source-ask"] = ok(action="none", op=OP, activation_seconds=900, activation_deadline="d")
    replies["source-put"] = ok(files=9, bytes=80, sent_files=0, sent_bytes=0, activation_seconds=900,
                               activation_deadline="d")
    replies.update(overrides)
    return replies


class TimedClock(Clock):
    """A Clock that also keeps the wall time the grant's calls are sent by."""

    def time(self):
        return self.now


class StoreFake(FakeServer):
    """FakeServer whose calls may take the clock's time or be cut: `hooks[(command, n)]` (or `hooks[command]`) runs
    after the n-th call of the command was received, with its `interrupt`; it may move the clock, raise as the
    transport would (a timeout, Interrupted), or return another answer. `sent` holds (command, clock) of each call."""

    def __init__(self, clock, replies, hooks=None):
        super().__init__(clock, replies)
        self.hooks = hooks or {}
        self.sent = []
        self.counts = {}

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        command = argv[2]
        self.sent.append((command, self.clock.now))
        number = self.counts[command] = self.counts.get(command, 0) + 1
        reply = super().run(host, argv, stdin=stdin, stdout=stdout, timeout=timeout, interrupt=interrupt)
        hook = self.hooks.get((command, number)) or self.hooks.get(command)
        if hook is not None:
            replaced = hook(argv, timeout, interrupt)
            if replaced is not None:
                return replaced
        return reply

    def between(self, first, last):
        """The commands sent after `first` and before `last`."""
        commands = self.commands()
        return commands[commands.index(first) + 1:commands.index(last)]

    def body(self, command, index=-1):
        """What a call of `command` took on stdin after the token's line."""
        data = self.bodies[command][index]
        self.case.assertTrue(data.startswith(TOKEN_LINE))
        return data[len(TOKEN_LINE):]


def later(seconds, reply=None):
    """A hook: the call takes `seconds` of the clock, then answers (`reply`, or its scripted answer)."""
    def hook(argv, timeout, interrupt):
        fake = hook.fake
        fake.clock.now += seconds
        return reply
    return hook


def lost(argv, timeout, interrupt):
    """A hook: the call gets no answer within its network timeout."""
    raise subprocess.TimeoutExpired(argv, timeout)


def cancelled(argv, timeout, interrupt):
    """A hook: `progon cancel` comes during the call, which the interrupt kills."""
    os.kill(os.getpid(), signal.SIGTERM)
    if interrupt is not None and interrupt():
        raise Interrupted()


def put_contents(body):
    """(op, [(name, bytes)]) of a `source-put`'s stdin after the token."""
    op, data = body.split(b"\n", 1)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return op.decode(), [(m.name, tar.extractfile(m).read()) for m in tar]


class SourceStoreRunTest(RunFlowCase):
    """A run whose VM offers the source store (protocol §3 "Source store operations"), on the reference src/."""

    def setUp(self):
        super().setUp()
        self.clock = TimedClock()
        # the budget's clock: the same time
        patcher = mock.patch.object(sources, "monotonic", lambda: self.clock.time())
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_with(self, fake, spec=None, runner=None):
        """A run in a run directory of its own, over the reference src/: a test may compare two runs. `runner`: the
        bytes of the snapshot's runner script, .progon-run/run.sh (the reference tree has none)."""
        shutil.rmtree(self.run_dir)
        self.run_dir.mkdir(parents=True)
        make_tree(str(self.run_dir / "src"))
        if runner is not None:
            (self.run_dir / "src" / ".progon-run" / "run.sh").write_bytes(runner)
        store.write_json(self.run_dir / "plan.json", PLAN)
        store.write_json(self.run_dir / "run.json", SPEC)
        return super().run_with(fake, spec)

    def fake(self, replies, hooks=None):
        fake = StoreFake(self.clock, replies, hooks)
        fake.case = self
        for hook in (hooks or {}).values():
            hook.fake = fake
        return fake

    def upload_record(self):
        return store.read_state(self.run_dir).get("upload")

    def failed_stage(self, report):
        stage = self.failed(report)
        return stage["name"], stage["reason"]

    def test_a_file_shortened_after_its_size_was_read_fails_the_snapshot_stage(self):
        entries = archive.entries
        for checked in (False, True):
            with self.subTest(checked=checked):
                walk = 0

                def truncate(src):
                    nonlocal walk
                    walk += 1
                    for info, source in entries(src):
                        if source is not None and info.size and walk == (2 if checked else 1):
                            (Path(src) / info.name).write_bytes(b"")
                        yield info, source

                replies = store_replies(**{"source-ask": ok(action="archive", reason="miss", activation_seconds=900,
                                                           activation_deadline="d")}) if checked else default_replies()
                fake = self.fake(replies)
                with mock.patch.object(archive, "entries", side_effect=truncate):
                    code, report = self.run_with(fake)
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                self.assertEqual(self.failed_stage(report)[0], "snapshot")
                self.assertNotIn("upload", fake.commands())
                self.assertNotIn("start", fake.commands())
                self.assertEqual(fake.commands().count("release"), 1)

    def test_a_vanished_directory_entry_fails_the_snapshot_stage(self):
        fake = self.fake(default_replies())
        stat = os.stat

        def vanished(path, *args, **kwargs):
            if kwargs.get("dir_fd") is not None and path == "a.txt":
                raise FileNotFoundError(2, "file disappeared", path)
            return stat(path, *args, **kwargs)

        with mock.patch.object(archive.os, "stat", side_effect=vanished):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertEqual(self.failed_stage(report)[0], "snapshot")
        self.assertNotIn("upload", fake.commands())
        self.assertNotIn("start", fake.commands())
        self.assertEqual(fake.commands().count("release"), 1)

    def test_a_server_with_the_store_takes_the_sources_without_upload(self):
        fake = self.fake(store_replies())
        code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put"])
        self.assertEqual(self.upload_record(), {"via": "source_store", "manifest_files": 9, "sent_files": 0,
                                                "sent_bytes": 0})
        # the run's call log has each call of the way, as of every other command
        calls = [line.split(" ", 1)[1] for line in (self.run_dir / CALLS_LOG).read_text().splitlines()]
        self.assertIn("vm1 source-ask: ok", calls)
        self.assertIn("vm1 source-put: ok", calls)

    def test_a_server_that_publishes_with_the_ask_takes_one_call(self):
        acquired = ok(grant_id="g-1", token="tok-SECRET-1", workdir=ROOT + "/runs/g-1", activation_deadline="d",
                      features=["token_stdin", "source_store", "source_publish"], activation_seconds=900)
        fake = self.fake(store_replies(acquire=acquired, **{"source-ask": ok(
            action="published", op=OP, files=10, bytes=99, sent_files=1, sent_bytes=19, activation_seconds=900,
            activation_deadline="d")}))
        runner = b"#!/bin/sh\n# run demo-unit-1\n"
        code, _ = self.run_with(fake, runner=runner)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask"])
        self.assertEqual(self.upload_record(), {"via": "source_store", "manifest_files": 10, "sent_files": 1,
                                                "sent_bytes": 19})
        # after the token line, the manifest, then the runner script, which names the run, as the one offered content
        _, body = fake.stdin["source-ask"].split(b"\n", 1)
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        entries = json.loads(decompressor.decompress(body))["entries"]
        digest = sha256(runner)
        self.assertIn({"p": ".progon-run/run.sh", "t": "f", "s": len(runner), "x": False, "h": digest}, entries)
        with tarfile.open(fileobj=io.BytesIO(decompressor.unused_data), mode="r:gz") as tar:
            self.assertEqual([(member.name, tar.extractfile(member).read()) for member in tar], [(digest, runner)])

    def test_the_calls_of_the_way_take_the_runs_interrupt(self):
        given = {}

        def keep(argv, timeout, interrupt):
            given[argv[2]] = interrupt
        fake = self.fake(store_replies(), hooks={"source-ask": keep, "source-put": keep})
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(sorted(given), ["source-ask", "source-put"])
        for command, interrupt in given.items():
            with self.subTest(command):
                self.assertTrue(callable(interrupt))
                self.assertFalse(interrupt())  # no cancel came: the run's own, which a SIGTERM sets

    def test_the_switch_sends_only_upload_of_the_same_archive(self):
        fake = self.fake(store_replies())
        with mock.patch.dict(os.environ, {"PROGON_NO_SOURCE_STORE": "1"}):
            code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "upload"])
        self.assertEqual(archive_members(fake.body("upload")), REFERENCE_MEMBERS)
        self.assertEqual(self.upload_record(), {"via": "archive", "reason": "client_off"})

    def test_a_survivable_failure_goes_on_with_upload_to_the_same_verdict(self):
        plain_code, plain = self.run_with(self.fake(default_replies()))
        fake = self.fake(store_replies(**{"source-ask": fail("source_store_unavailable", 12)}))
        code, report = self.run_with(fake)
        self.assertEqual((code, verdict(report)), (plain_code, verdict(plain)))
        self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "upload"])
        self.assertEqual(archive_members(fake.body("upload")), REFERENCE_MEMBERS)
        self.assertEqual(self.upload_record(), {"via": "archive", "reason": "fallback",
                                                "code": "source_store_unavailable"})

    def test_a_fatal_code_fails_the_quota_stage_as_upload_would(self):
        plain_code, plain = self.run_with(self.fake(dict(default_replies(), upload=fail("grant_expired", 4))))
        fake = self.fake(store_replies(**{"source-ask": fail("grant_expired", 4)}))
        code, report = self.run_with(fake)
        self.assertEqual((code, verdict(report)), (plain_code, verdict(plain)))
        name, reason = self.failed_stage(report)
        self.assertEqual((name, self.failed_stage(plain)[0]), ("quota", "quota"))
        self.assertIn("grant_expired", reason)
        # the whole reason, as the run by the archive gives it: the step is `upload` (the call log keeps source-ask)
        self.assertEqual(self.failed_stage(report), self.failed_stage(plain))
        self.assertNotIn("upload", fake.commands())
        self.assertNotIn("start", fake.commands())
        self.assertIn("release", fake.commands())

    def test_the_manifest_is_ready_before_the_first_ask_and_its_time_counts(self):
        events, real = [], sources.prepare

        def prepare(*arguments, **keywords):
            self.clock.now += 80  # the manifest takes the clock's time before the first call is sent
            prepared = real(*arguments, **keywords)
            events.append("source-ask" in self.current.commands())  # whether an ask went before it was ready
            return prepared
        for image_seconds, asked in ((700, True), (701, False)):  # 900 - 700 - 80 = 120 = 60 + 60; one second less
            with self.subTest(image_seconds=image_seconds):
                events.clear()
                fake = self.current = self.fake(store_replies(), {"image": later(image_seconds)})
                with mock.patch.object(orchestrate.sources, "prepare", prepare):
                    code, _ = self.run_with(fake)
                self.assertEqual(code, EXIT_GREEN)
                self.assertEqual(events, [False])
                if asked:
                    self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put"])
                else:
                    self.assertEqual(fake.between("acquire", "start"), ["image", "upload"])
                    self.assertEqual(self.upload_record()["code"], "activation_deadline")

    def test_each_call_begins_only_with_its_timeout_and_60_s_left(self):
        # the asks give 400 s, so their deadline binds with calls that take less than their timeouts (the client's
        # 780 s from the first call do not)
        missing = fail("source_missing", 4)
        short = {"source-ask": ok(action="none", op=OP, activation_seconds=400, activation_deadline="d")}
        again = dict(short, **{"source-put": [missing, store_replies()["source-put"]]})
        cases = [
            # (label, replies, hooks, the commands between acquire and start, the span of the last refreshing call)
            ("first ask", {}, {"image": later(780)}, ["image", "source-ask", "source-put"], 900),
            ("first ask, 1 s less", {}, {"image": later(781)}, ["image", "upload"], 900),
            ("put", short, {("source-ask", 1): later(40)}, ["image", "source-ask", "source-put"], 400),
            ("put, 1 s less", short, {("source-ask", 1): later(41)}, ["image", "source-ask", "upload"], 400),
            ("second ask", again, {("source-put", 1): later(280)},
             ["image", "source-ask", "source-put", "source-ask", "source-put"], 400),
            ("second ask, 1 s less", again, {("source-put", 1): later(281)},
             ["image", "source-ask", "source-put", "upload"], 400),
            ("second put", again, {("source-ask", 2): later(40)},
             ["image", "source-ask", "source-put", "source-ask", "source-put"], 400),
            ("second put, 1 s less", again, {("source-ask", 2): later(41)},
             ["image", "source-ask", "source-put", "source-ask", "upload"], 400),
        ]
        for label, replies, hooks, between, span in cases:
            with self.subTest(label):
                fake = self.fake(store_replies(**replies), hooks)
                code, _ = self.run_with(fake)
                self.assertEqual(code, EXIT_GREEN)
                self.assertEqual(fake.between("acquire", "start"), between)
                if between[-1] == "upload":
                    self.assertEqual(self.upload_record()["code"], "activation_deadline")
                    self.assertTrue(self.upload_entry_in_time(fake, span))

    def test_the_check_after_a_lost_put_begins_only_with_its_time(self):
        # the ask gives 400 s: the check needs 60 s and 60 s for upload after the put
        for seconds, checked in ((280, True), (281, False)):
            with self.subTest(seconds=seconds):
                def put(argv, timeout, interrupt, seconds=seconds):
                    self.clock.now += seconds
                    raise subprocess.TimeoutExpired(argv, timeout)
                fake = self.fake(store_replies(**{"source-ask": [ok(
                    action="none", op=OP, activation_seconds=400, activation_deadline="d"), ok(
                    action="published", files=9, bytes=80, sent_files=0, sent_bytes=0, activation_seconds=900,
                    activation_deadline="d")]}), {"source-put": put})
                code, _ = self.run_with(fake)
                self.assertEqual(code, EXIT_GREEN)
                if checked:
                    self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put",
                                                                         "source-ask"])
                else:
                    self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put",
                                                                         "upload"])
                    self.assertEqual(self.upload_record(), {"via": "archive", "reason": "fallback",
                                                            "code": "call_timeout"})

    def upload_entry_in_time(self, fake, span=900):
        """`upload` was sent at least 60 s before the deadline its last refreshing call gave (`span` from its
        sending)."""
        refreshing = [at for command, at in fake.sent[:[c for c, _ in fake.sent].index("upload")]
                      if command in ("acquire", "image", "source-ask")]
        upload = next(at for command, at in fake.sent if command == "upload")
        return refreshing[-1] + span - upload >= 60

    def test_the_deadline_counts_from_the_sending_of_the_last_refreshing_call(self):
        # the acquire answers 300 s after it was sent, the image 500 s after: from the acquire's sending 100 s would be
        # left at the first ask (too little), from the image's 400 s
        fake = self.fake(store_replies(), {"acquire": later(300), "image": later(500)})
        self.assertEqual(self.run_with(fake)[0], EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put"])
        # a long image step: 1000 s from its sending leave nothing, though 900 s would be left from its answer
        fake = self.fake(store_replies(), {"image": later(1000)})
        self.assertEqual(self.run_with(fake)[0], EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "upload"])
        self.assertEqual(self.upload_record()["code"], "activation_deadline")

    def test_a_grant_expired_by_the_first_call_fails_as_upload_does_today(self):
        plain_code, plain = self.run_with(self.fake(dict(default_replies(), upload=fail("grant_expired", 4))))
        fake = self.fake(store_replies(upload=fail("grant_expired", 4)), {"image": later(1000)})
        code, report = self.run_with(fake)
        self.assertEqual((code, verdict(report)), (plain_code, verdict(plain)))
        self.assertEqual(self.failed_stage(report), self.failed_stage(plain))
        self.assertEqual(fake.between("acquire", "release")[:2], ["image", "upload"])

    def test_a_lost_put_whose_check_finds_it_published_goes_on_without_upload(self):
        published = ok(action="published", files=9, bytes=80, sent_files=1, sent_bytes=6, activation_seconds=900,
                       activation_deadline="d")
        need = ok(action="need", op=OP, need=[sha256(b"alpha\n")], need_bytes=6, activation_seconds=900,
                  activation_deadline="d")
        fake = self.fake(store_replies(**{"source-ask": [need, published]}), {"source-put": lost})
        code, _ = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["image", "source-ask", "source-put", "source-ask"])
        self.assertEqual(self.upload_record(), {"via": "source_store", "manifest_files": 9, "sent_files": 1,
                                                "sent_bytes": 6})

    def test_after_publication_checks_are_lost_and_upload_fails_the_way_comes_from_diagnostics(self):
        refused = fail("internal_error", 1)
        diagnostics_with = ok(events=[], refusal_digest={"groups": [], "dropped": 0},
                              uploaded={"via": "source_store", "files": 9, "bytes": 80})
        diagnostics_without = default_replies()["diagnostics"]
        for label, diagnostics, via in (("named", diagnostics_with, "source_store"),
                                        ("no field", diagnostics_without, "unknown"),
                                        ("no answer", (255, b"", b"ssh: connect to host h1 port 22: timed out"),
                                         "unknown")):
            with self.subTest(label):
                plain_code, plain = self.run_with(self.fake(dict(default_replies(), upload=refused)))
                fake = self.fake(store_replies(upload=refused, diagnostics=diagnostics),
                                 {"source-put": lost, ("source-ask", 2): lost, ("source-ask", 3): lost})
                code, report = self.run_with(fake)
                self.assertEqual((code, verdict(report)), (plain_code, verdict(plain)))
                self.assertEqual(self.failed_stage(report)[0], self.failed_stage(plain)[0])
                self.assertIn("internal_error", self.failed_stage(report)[1])
                after = fake.commands()[fake.commands().index("acquire") + 1:]
                self.assertEqual(after[:7], ["image", "source-ask", "source-put", "source-ask", "source-ask",
                                             "upload", "diagnostics"])
                self.assertEqual(self.upload_record(), {"via": via})

    def test_a_miss_takes_exactly_the_ask_and_upload(self):
        fake = self.fake(store_replies(**{"source-ask": ok(action="archive", reason="miss", activation_seconds=900,
                                                          activation_deadline="d")}))
        code, _ = self.run_with(fake, dict(SPEC, prepare_image=False))
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(fake.between("acquire", "start"), ["source-ask", "upload"])
        import gzip
        manifest = json.loads(gzip.decompress(fake.body("source-ask")))
        self.assertEqual([entry.get("p") or os.fsdecode(base64.b64decode(entry["pb"])) for entry in manifest["entries"]],
                         [os.fsdecode(path) for path, _, _, _ in TREE])
        self.assertEqual(archive_members(fake.body("upload")), REFERENCE_MEMBERS)
        self.assertEqual(self.upload_record(), {"via": "archive", "reason": "miss"})

    def test_an_interrupt_during_either_call_cancels_without_upload(self):
        need = ok(action="need", op=OP, need=[sha256(b"alpha\n")], need_bytes=6, activation_seconds=900,
                  activation_deadline="d")
        for command in ("source-ask", "source-put"):
            with self.subTest(command):
                fake = self.fake(store_replies(**{"source-ask": need}), {command: cancelled})
                code, report = self.run_with(fake)
                self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
                self.assertNotIn("upload", fake.commands())
                self.assertNotIn("start", fake.commands())
                self.assertIn("release", fake.commands())

    def test_an_interrupt_the_transport_raises_without_a_signal_cancels_too(self):
        # no SIGTERM: only the call's own Interrupted, which no fallback may take for a failure
        def interrupted(argv, timeout, interrupt):
            raise Interrupted()
        need = ok(action="need", op=OP, need=[sha256(b"alpha\n")], need_bytes=6, activation_seconds=900,
                  activation_deadline="d")
        for command in ("source-ask", "source-put"):
            with self.subTest(command):
                fake = self.fake(store_replies(**{"source-ask": need}), {command: interrupted})
                code, report = self.run_with(fake)
                self.assertEqual(verdict(report), (EXIT_INFRASTRUCTURE, "CANCELLED"))
                self.assertNotIn("upload", fake.commands())
                self.assertNotIn("start", fake.commands())
                self.assertIn("release", fake.commands())

    def test_a_second_pair_after_a_missing_content_publishes_with_its_own_counts(self):
        for code in ("source_missing", "source_mismatch"):
            with self.subTest(code):
                first = ok(action="need", op=OP, need=[sha256(b"alpha\n")], need_bytes=6, activation_seconds=900,
                           activation_deadline="d")
                second = ok(action="need", op="fedcba9876543210", need=[sha256(b"alpha\n"), sha256(b"x = 1\n")],
                            need_bytes=12, activation_seconds=900, activation_deadline="d")
                done = ok(files=9, bytes=80, sent_files=2, sent_bytes=12, activation_seconds=900,
                          activation_deadline="d")
                fake = self.fake(store_replies(**{"source-ask": [first, second],
                                                  "source-put": [fail(code, 4), done]}))
                result, report = self.run_with(fake)
                self.assertEqual(result, EXIT_GREEN)
                self.assertNotIn("upload", fake.commands())
                puts = [put_contents(fake.body("source-put", index)) for index in (0, 1)]
                self.assertEqual(puts, [(OP, [(sha256(b"alpha\n"), b"alpha\n")]),
                                        ("fedcba9876543210", [(sha256(b"alpha\n"), b"alpha\n"),
                                                              (sha256(b"x = 1\n"), b"x = 1\n")])])
                second_put = puts[1][1]
                self.assertEqual(self.upload_record(), {"via": "source_store", "manifest_files": 9,
                                                        "sent_files": len(second_put),
                                                        "sent_bytes": sum(len(data) for _, data in second_put)})


NO_SPACE = OSError(28, "No space left on device")


def live_file(text):
    return {"size": len(text), "tail_b64": base64.b64encode(text.encode()).decode()}


class ClientDiskFullTest(RunFlowCase):
    """(progon-343) The client's disk full for a while does not end the run on the VM, nor lose what it measured: the
    run's own records are dropped meanwhile, and its results wait on the VM until the disk has room again."""

    def replies(self):
        replies = default_replies()
        # the lease the VM gives: the run's timeout (60 s) and a grace of 600 s from the container's start
        replies["start"] = ok(container_id="c-1", started_at="2026-12-16T10:00:00Z",
                              lease_deadline="2026-12-16T10:11:00Z")
        replies["wait"] = [ok(state="running"), ok(state="running"),
                           ok(state="exited", exit_code=0, oom_killed=False, finished_at="f")]
        replies["live"] = ok(state={}, files={live.PHASE_FILE: live_file("test\n")})
        return replies

    def supervise_with(self, fake, emit):
        code = supervise(self.config, self.run_dir, emit, transport=fake, clock=self.clock)
        return code, model.read_report(self.run_dir / "report.json")

    def test_a_mutation_archive_lost_to_a_full_disk_can_keep_the_live_counter(self):
        for with_counter in (True, False):
            with self.subTest(with_counter=with_counter):
                run_dir = self.home / ("run-with-counter" if with_counter else "run-without-counter")
                (run_dir / "src").mkdir(parents=True)
                (run_dir / "src" / "a.go").write_text("package p\n")
                self.run_dir = run_dir
                store.write_json(run_dir / "plan.json", dict(PLAN, run_id=run_dir.name,
                                                            kind="mutation", adapter="gomutants"))
                replies = self.replies()
                if with_counter:
                    replies["live"] = ok(state={}, files={live.PHASE_FILE: live_file("test\n"),
                                                        live.MUTANTS_FILE: live_file("5\t12\t2\n")})
                fake = FakeServer(self.clock, replies)
                with mock.patch.object(archive, "unpack", side_effect=NO_SPACE), \
                        mock.patch.object(retention, "free_bytes", return_value=0):
                    code, report = self.run_with(fake, SPEC)
                self.assertEqual(code, EXIT_INFRASTRUCTURE)
                self.assertEqual(self.failed(report)["name"], "collection")
                mutation = report["mutation"]
                expected = ("counter", 5, 12) if with_counter else ("none", None, None)
                self.assertEqual((model.completeness(mutation), mutation.get("done"), mutation.get("plan_size")),
                                 expected)
                if with_counter:
                    self.assertIn("last live read", mutation["incomplete_reason"])

    def test_a_full_disk_while_the_run_goes_on_drops_its_progress_and_live_state_and_the_run_ends_green(self):
        real, update = store.write_json, store.update_state

        def write_json(path, data):
            if Path(path).name == "live-state.json":
                raise NO_SPACE
            return real(path, data)

        def emit(line, final=False):
            if not final:
                raise NO_SPACE  # a background run's progress.log
            self.lines.append(line)
        def update_state(run_dir, **fields):
            if "grant_id" in fields:  # the VM and grant `progon status` names, right after the acquire
                raise NO_SPACE
            return update(run_dir, **fields)
        fake = FakeServer(self.clock, self.replies())
        with mock.patch.object(orchestrate.store, "write_json", side_effect=write_json), \
                mock.patch.object(orchestrate.store, "update_state", side_effect=update_state):
            code, report = self.supervise_with(fake, emit)
        self.assertEqual(code, EXIT_GREEN, report["stages"])
        self.assertEqual([c for c in fake.commands() if c in ("results", "release")], ["results", "release"])
        self.assertEqual(model.totals(report["results"]["tests"])[1]["passed"], 1)
        dropped = [w for w in report["meta"].get("warnings", []) if w.startswith("the client's disk was full during")]
        self.assertEqual(len(dropped), 1, report["meta"].get("warnings"))
        self.assertRegex(dropped[0], r"^the client's disk was full during the run: [1-9]\d* of its progress lines")

    def test_results_that_find_the_disk_full_wait_on_the_vm_and_are_collected_once_it_has_room(self):
        disk = {"full": False}
        seen = []
        seen_states = []
        live_path = self.run_dir / "live-state.json"
        real_unpack, real_write, real_pause = archive.unpack, store.write_json, orchestrate.server.pause
        real_stat = os.stat

        def unpack(tar, dest):
            if disk["full"]:
                raise NO_SPACE
            return real_unpack(tar, dest)

        def write_json(path, data):
            if Path(path) == live_path:
                if disk["full"]:
                    raise NO_SPACE  # the waiting line goes over the old live state
                data = dict(data, failures=[{"reason": "old result " * 64}])
            return real_write(path, data)

        def stat(path, **kwargs):
            info = real_stat(path, **kwargs)
            if disk["full"] and isinstance(path, (str, Path)) and Path(path) == live_path:
                fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
                return SimpleNamespace(**dict(fields, st_blocks=1))
            return info

        def pause(seconds, interrupted, clock):
            # `progon status` while the results wait, then the disk gets room again
            seen.append(cli_status_text(self.run_dir))
            seen_states.append(store.read_live(live_path))
            disk["full"] = False
            free["bytes"] = 50 * 1024 * 1024
            return real_pause(seconds, interrupted, clock)
        free = {"bytes": 0}
        fake = FakeServer(self.clock, self.replies())
        fake.on_wait = lambda: disk.update(full=fake.commands().count("wait") == 3)  # full as the run ends
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=unpack), \
                mock.patch.object(orchestrate.store, "write_json", side_effect=write_json), \
                mock.patch.object(orchestrate.server, "pause", side_effect=pause), \
                mock.patch.object(os, "stat", side_effect=stat), \
                mock.patch.object(orchestrate.retention, "free_bytes", side_effect=lambda path: free["bytes"]):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN, report["stages"])
        self.assertEqual([c for c in fake.commands() if c in ("results", "release")], ["results", "results", "release"])
        self.assertEqual(model.totals(report["results"]["tests"])[1]["passed"], 1)
        self.assertEqual(len(seen), 1)
        [waiting] = seen_states
        self.assertEqual((waiting["vm"], waiting["vm_host"], waiting["grant_id"]), ("vm1", "h1", "g-1"))
        self.assertNotIn("failures", waiting)
        self.assertIn("stage test; waiting for room on the client's disk (0 KiB free on %s; they need more than "
                      % self.run_dir, seen[0])
        self.assertIn("progon cancel demo-unit-1 gives them up", seen[0])
        said = [line for line in self.lines if line.startswith("results: no room on the client's disk; they stay on "
                                                               "the VM, waiting for room")]
        self.assertEqual(len(said), 1, self.lines)
        self.assertIn("results: collected after 30s waiting for room on the client's disk", self.lines)
        self.assertIn("the client's disk was full when the results came: they stayed on the VM and were collected "
                      "after 30s", report["meta"]["warnings"])
        self.assertFalse((self.run_dir / "live-state.json").exists())  # the run has ended: nothing live to show

    def test_terminal_writes_recover_after_the_grant_was_released(self):
        fake = FakeServer(self.clock, self.replies())
        unpack = archive.unpack
        write_report = model.write_report
        seen = []

        def unpack_results(tar, dest):
            if fake.commands().count("results") == 1:
                raise NO_SPACE
            return unpack(tar, dest)

        def write(path, report):
            seen.append((fake.commands().count("release"), store.read_state(self.run_dir)["status"],
                         (self.run_dir / "src").exists()))
            if len(seen) == 1:
                raise NO_SPACE
            return write_report(path, report)

        with mock.patch.object(archive, "unpack", side_effect=unpack_results), \
                mock.patch.object(retention, "free_bytes", side_effect=[0, 0, 50 * 1024 * 1024]), \
                mock.patch.object(model, "write_report", side_effect=write):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN, report["stages"])
        self.assertEqual(seen, [(1, "running", False), (1, "running", False)])
        self.assertEqual(model.totals(report["results"]["tests"])[1]["passed"], 1)
        self.assertEqual(fake.commands().count("results"), 2)
        self.assertEqual(store.read_state(self.run_dir)["status"], "finished")

    def test_a_cancel_during_terminal_write_retry_leaves_the_completed_result(self):
        fake = FakeServer(self.clock, self.replies())
        original_handler = signal.getsignal(signal.SIGTERM)
        outside = mock.Mock()
        write = model.write_report
        self.addCleanup(signal.signal, signal.SIGTERM, original_handler)
        signal.signal(signal.SIGTERM, outside)
        self.previous[signal.SIGTERM] = outside
        failed_once = False

        def sometimes_full(path, report):
            nonlocal failed_once
            if not failed_once:
                failed_once = True
                raise NO_SPACE
            return write(path, report)

        def cancel_on_retry(seconds):
            os.kill(os.getpid(), signal.SIGTERM)
            self.clock.now += seconds

        with mock.patch.object(model, "write_report", side_effect=sometimes_full), \
                mock.patch.object(self.clock, "sleep", side_effect=cancel_on_retry):
            code, report = self.run_with(fake)
        outside.assert_not_called()
        self.assertEqual(code, EXIT_GREEN)
        self.assertEqual(model.totals(report["results"]["tests"])[1]["passed"], 1)
        self.assertEqual(fake.commands().count("acquire"), 1)
        self.assertEqual(fake.commands().count("release"), 1)

    def test_terminal_disk_full_leaves_the_run_unfinished_with_its_raw_results(self):
        fake = FakeServer(self.clock, self.replies())
        store.write_json(self.run_dir / "plan.json", dict(PLAN, keep=False))
        with mock.patch.object(model, "write_report", side_effect=NO_SPACE) as write, \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            code = supervise(self.config, self.run_dir, lambda line, final=False: self.lines.append(line),
                             transport=fake, clock=self.clock)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        self.assertGreater(write.call_count, 1)
        self.assertEqual(fake.commands().count("release"), 1)
        self.assertEqual(store.read_state(self.run_dir)["status"], "running")
        self.assertTrue((self.run_dir / "results/go/test.jsonl").is_file())
        self.assertIn(str(self.run_dir), stderr.getvalue())
        self.assertIn(retention.CLEAN_ADVICE, stderr.getvalue())

    def test_results_that_find_room_freed_before_the_disk_was_looked_at_are_fetched_again_in_a_while(self):
        # room enough came back between the failure and the look at the free space: it never grows past that floor
        fake = FakeServer(self.clock, self.replies())
        disk = {"full": True}
        real_unpack = archive.unpack
        started = []

        def unpack(tar, dest):
            if disk["full"]:
                disk["full"] = False  # freed at once, before the floor is taken
                started.append(self.clock.now)
                raise NO_SPACE
            return real_unpack(tar, dest)
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=unpack), \
                mock.patch.object(orchestrate.retention, "free_bytes", return_value=10 * 1024 * 1024):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_GREEN, report["stages"])
        self.assertEqual([c for c in fake.commands() if c in ("results", "release")], ["results", "results", "release"])
        [said] = [line for line in self.lines if line.startswith("results: collected after ")]
        self.assertRegex(said, r"^results: collected after 5m 0\ds waiting for room on the client's disk$")

    def test_a_short_lease_still_allows_a_fetch_after_room_returns(self):
        replies = self.replies()
        replies["start"] = ok(container_id="c-1", started_at="2026-12-16T10:00:00Z",
                              lease_deadline="2026-12-16T10:03:00Z")
        fake = FakeServer(self.clock, replies)
        unpack = archive.unpack

        def sometimes_full(tar, dest):
            if fake.commands().count("results") == 1:
                raise NO_SPACE
            return unpack(tar, dest)

        with mock.patch.object(archive, "unpack", side_effect=sometimes_full), \
                mock.patch.object(retention, "free_bytes", side_effect=[0, 0, 50 * 1024 * 1024]):
            code, report = self.run_with(fake, dict(SPEC, runner=dict(RUNNER, timeout_seconds=120)))
        self.assertEqual(code, EXIT_GREEN, report["stages"])
        self.assertEqual(fake.commands().count("results"), 2)

    def test_a_cancel_during_a_fetch_after_a_wait_gives_the_results_up(self):
        fake = FakeServer(self.clock, self.replies())
        real_run = fake.run
        calls = []

        def run(host, argv, **kwargs):
            if argv[2] == "results":
                calls.append(kwargs)
                if len(calls) == 2:
                    self.assertIsNotNone(kwargs.get("interrupt"))  # a fetch after a wait stops at a cancel
                    self.assertLessEqual(kwargs["timeout"], 660)  # and at the lease's end
                    raise orchestrate.server.Interrupted()
            return real_run(host, argv, **kwargs)
        fake.run = run
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=NO_SPACE), \
                mock.patch.object(orchestrate.retention, "free_bytes", side_effect=[0, 0, 50 * 1024 * 1024] * 10):
            code, report = self.run_with(fake)
        self.assertNotEqual(code, EXIT_GREEN)
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0].get("interrupt"))  # the first fetch is as it always was
        failed = self.failed(report)
        self.assertEqual(failed["name"], "collection")
        self.assertIn("; waited ", failed["reason"])
        self.assertEqual(fake.commands().count("release"), 1)

    def test_results_whose_disk_stays_full_are_given_up_at_the_grant_s_lease(self):
        fake = FakeServer(self.clock, self.replies())
        released, fetched = [], []
        real_run = fake.run

        def run(host, argv, **kwargs):
            if argv[2] == "release":
                released.append(self.clock.now)
            if argv[2] == "results":
                fetched.append((self.clock.now, kwargs.get("timeout")))
            return real_run(host, argv, **kwargs)
        fake.run = run
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=NO_SPACE), \
                mock.patch.object(orchestrate.retention, "free_bytes", return_value=0):
            started = self.clock.now
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        # the free space never grew: fetched again only every RESULTS_ROOM_RETRY, and once more RESULTS_LAST_FETCH
        # before the lease ends, with that long to fetch
        until = 660 - orchestrate.LEASE_MARGIN_SECONDS
        times = [when - started for when, _ in fetched]
        self.assertGreaterEqual(len(times), 3, times)
        for earlier, later in zip(times[:-2], times[1:-1]):
            self.assertAlmostEqual(later - earlier, orchestrate.RESULTS_ROOM_RETRY, delta=orchestrate.RESULTS_ROOM_PAUSE)
        last = until - orchestrate.RESULTS_LAST_FETCH
        self.assertGreaterEqual(times[-1], last - 1, times)
        self.assertLess(times[-1], last + orchestrate.RESULTS_ROOM_PAUSE, times)
        self.assertGreaterEqual(fetched[-1][1], orchestrate.RESULTS_LAST_FETCH - orchestrate.RESULTS_ROOM_PAUSE)
        failed = self.failed(report)
        self.assertEqual(failed["name"], "collection")
        self.assertRegex(failed["reason"], r"^results: no space left on the disk of ")
        self.assertIn("; waited ", failed["reason"])
        # held up to the last fetch before the lease (660 s from the start the VM answered) less its margin
        self.assertGreaterEqual(released[0] - started, times[-1])
        self.assertLessEqual(released[0] - started, until)

    def test_a_fetch_after_a_wait_that_fails_otherwise_still_says_the_wait(self):
        old_path = self.run_dir
        self.run_dir = old_path.parent / ("long-directory-" * 12) / old_path.name
        self.run_dir.parent.mkdir()
        old_path.rename(self.run_dir)
        fake = FakeServer(self.clock, self.replies())
        real_run = fake.run
        calls = []

        def run(host, argv, **kwargs):
            if argv[2] == "results":
                calls.append(kwargs)
                if len(calls) == 2:
                    raise orchestrate.server.ServerError("vm", "results", "transport", "the results call timed out")
            return real_run(host, argv, **kwargs)
        fake.run = run
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=NO_SPACE), \
                mock.patch.object(orchestrate.retention, "free_bytes", side_effect=[0, 0, 50 * 1024 * 1024] * 10):
            code, report = self.run_with(fake)
        self.assertNotEqual(code, EXIT_GREEN)
        failed = self.failed(report)
        self.assertEqual(failed["name"], "collection")
        self.assertIn("the results call timed out", failed["reason"])
        self.assertTrue(any("no space left" in w and "waited" in w for w in report["meta"]["warnings"]))

    def test_an_invalid_archive_after_a_wait_keeps_both_diagnostics(self):
        replies = self.replies()
        replies["results"] = [replies["results"], (0, b"not a gzip archive", b"")]
        fake = FakeServer(self.clock, replies)
        unpack = archive.unpack
        terminal_reasons = []

        def sometimes_full(tar, dest):
            if fake.commands().count("results") == 1:
                raise NO_SPACE
            try:
                return unpack(tar, dest)
            except archive.ArchiveError as exc:
                terminal_reasons.append(str(exc))
                raise

        with mock.patch.object(archive, "unpack", side_effect=sometimes_full), \
                mock.patch.object(retention, "free_bytes", side_effect=[0, 0, 50 * 1024 * 1024]):
            code, report = self.run_with(fake)
        self.assertEqual(code, EXIT_INFRASTRUCTURE)
        failed = self.failed(report)
        self.assertEqual(failed["name"], "collection")
        self.assertEqual(len(terminal_reasons), 1)
        self.assertIn(terminal_reasons[0], failed["reason"])
        self.assertTrue(any("no space left" in w and "waited" in w for w in report["meta"]["warnings"]))

    def test_a_cancel_while_the_results_wait_for_room_ends_the_wait(self):
        fake = FakeServer(self.clock, self.replies())
        self.clock = CancelInPauseClock()
        self.clock.fake = fake
        fake.clock = self.clock
        with mock.patch.object(orchestrate.archive, "unpack", side_effect=NO_SPACE), \
                mock.patch.object(orchestrate.retention, "free_bytes", return_value=0):
            code, report = self.run_with(fake)
        self.assertNotEqual(code, EXIT_GREEN)
        self.assertEqual(fake.commands().count("results"), 1)
        self.assertEqual(fake.commands()[-2:], ["release", "diagnostics"])
        self.assertLess(self.clock.now - 5000.0, 120)  # not held until the lease
        self.assertTrue(any(s["name"] == "collection" and "no space left" in s["reason"]
                            for s in report["stages"]) or
                        any("no space left" in w for w in report["meta"].get("warnings", [])), report)


def cli_status_text(run_dir):
    """What `progon status` says of a running run from its live state, as cmd_status shows it."""
    return live.status_text(store.read_live(run_dir / "live-state.json"))


if __name__ == "__main__":
    unittest.main()
