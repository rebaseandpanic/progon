"""`progon stats` (client): its arguments and window, the poll of the VMs, the pool, the output."""

import calendar
import copy
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from progon import reach, server, stats
from progon.config import Config
from progon.errors import UsageError

NOW = float(calendar.timegm((2026, 12, 8, 13, 30, 15)))


class ArgumentsTest(unittest.TestCase):
    """`--since`, `--full`, `--json` (ФТ-009, SC-005)."""

    def test_every_form_of_since_gives_its_start_in_utc_and_its_own_label(self):
        cases = {"12h": NOW - 12 * 3600, "3d": NOW - 3 * 86400, "2w": NOW - 14 * 86400, "1d": NOW - 86400,
                 "52w": NOW - 364 * 86400, "2026-12-01": float(calendar.timegm((2026, 12, 1, 0, 0, 0)))}
        for text, start in cases.items():
            with self.subTest(since=text):
                for argv in (["--since", text], ["--since=" + text]):
                    options = stats.parse_args(argv, NOW)
                    self.assertEqual((options.since, options.period), (start, text))
        self.assertEqual(stats.parse_args(["--since", "2026-12-01"], NOW).since, 1796083200.0)

    def test_without_since_the_window_is_7_days(self):
        options = stats.parse_args([], NOW)
        self.assertEqual((options.since, options.period, options.full, options.json), (NOW - 7 * 86400, "7d",
                                                                                       False, False))

    def test_any_other_since_is_a_usage_error_before_any_vm(self):
        with mock.patch("progon.server.SshTransport", side_effect=AssertionError("a VM was asked")), \
                mock.patch("progon.server.Server.call", side_effect=AssertionError("a VM was asked")):
            for text in ("0d", "-1d", "1.5d", "3m", "HEAD", "main~1", "2026-13-01", "2026-12-1", "", "2026-02-30",
                         "7 d", "d", "1D"):
                with self.subTest(since=text):
                    with self.assertRaises(UsageError):
                        stats.parse_args(["--since", text], NOW)
            for argv in (["--since"], ["--since", "1d", "--since", "2d"], ["--verbose"], ["1d"]):
                with self.subTest(argv=argv):
                    with self.assertRaises(UsageError):
                        stats.parse_args(argv, NOW)

    def test_json_wins_over_full(self):
        self.assertEqual((stats.parse_args(["--full"], NOW).full, stats.parse_args(["--full"], NOW).json),
                         (True, False))
        both = stats.parse_args(["--full", "--json"], NOW)
        self.assertEqual((both.full, both.json), (False, True))
        both = stats.parse_args(["--json", "--full", "--since", "3d"], NOW)
        self.assertEqual((both.full, both.json, both.period), (False, True, "3d"))


# ---- the poll (T013) -------------------------------------------------------------------------

ROOT = "/srv/progon"


def ok(**payload):
    return 0, json.dumps(dict(payload, ok=True)).encode(), b""


def fail(code, exit_code=12):
    return exit_code, json.dumps({"ok": False, "error": {"code": code, "message": "m", "details": {}}}).encode(), b""


SILENT = (255, b"", b"ssh: connect to host h port 22: Connection refused\n")


def distribution(values=()):
    exact = {}
    for value in values:
        exact[value] = exact.get(value, 0) + 1
    return {"n": len(values), "max": max(values) if values else None, "exact": [[k, exact[k]] for k in sorted(exact)],
            "geometric": [], "exact_limit": 20, "alpha": 0.05}


def vm_document(**overrides):
    """A VM's short `stats` document of format 1 (protocol §3), every count zero unless given."""
    document = {
        "format": 1, "window": {"since": "2026-12-01T13:30:15Z", "now": "2026-12-08T13:30:15Z"},
        "coverage": {"history": {"enabled_at": "2026-11-01T00:00:00Z", "since": "2026-11-01T00:00:00Z"},
                     "records": {"since": "2026-12-01T13:30:15Z"}, "data_since": None, "incomplete": [],
                     "skipped_lines": 0, "refusals": {"since": "2026-12-01T13:30:15Z", "incomplete_months": []}},
        "ended": 0, "live": 0, "with_outcome": 0, "verdicts": {name: 0 for name in stats.BUCKETS}, "oom": 0,
        "expired": {"activation": 0, "lease": 0}, "mine": {"confirmed": 0, "inferred": 0, "cpu_hours": 0},
        "projects": {"items": [], "rest": 0, "truncated": False},
        "wait": distribution(), "preparation": distribution(), "run": distribution(),
        "capacity": {"cpu": 14, "memory_mib": 61440, "disk_mib": 100000},
        "peaks": {"cpu": 0, "memory_mib": 0, "disk_mib": 0, "grants": 0},
    }
    document.update(overrides)
    return document


class Transport:
    """Answers (host, command) from scripted replies; a callable reply is called with (argv, timeout)."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []
        self.lock = threading.Lock()

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        with self.lock:
            self.calls.append((host, argv[2], list(argv), timeout))
        reply = self.replies[(host, argv[2])]
        return reply(argv, timeout) if callable(reply) else reply


def vms(transport, count):
    return [server.Server(transport, "u@h%d" % index, ROOT, "vm%d" % index) for index in range(1, count + 1)]


class ClassifyTest(unittest.TestCase):
    """Each VM ends in exactly one class (US-4, US-5, ФТ-010, ФТ-012, SC-006, SC-007)."""

    def classify(self, stats_reply, hello_reply=None):
        transport = Transport({("u@h1", "stats"): stats_reply, ("u@h1", "hello"): hello_reply or SILENT})
        [result] = stats.poll(vms(transport, 1), NOW - 86400, "team", False)
        return result, [command for _, command, _, _ in transport.calls]

    def test_every_outcome_of_a_vm_is_one_class(self):
        cases = [
            (SILENT, None, stats.UNREACHABLE, None, ["stats"]),
            (fail("state_corrupt"), None, stats.CORRUPT, None, ["stats"]),
            (fail("invalid_arguments", 2), ok(features=["export_paths"]), stats.TOO_OLD, None, ["stats", "hello"]),
            (fail("invalid_arguments", 2), ok(features=["report", "stats"]), stats.FAILED, "invalid_arguments",
             ["stats", "hello"]),
            (fail("internal_error"), SILENT, stats.FAILED, "internal_error", ["stats", "hello"]),
            ((0, b"not json\n", b""), None, stats.FAILED, "bad_reply", ["stats"]),
            (ok(**vm_document(extra_field={"x": 1})), None, stats.VALID, None, ["stats"]),
            (ok(**vm_document()), None, stats.VALID, None, ["stats"]),  # a window without grants: an answer
        ]
        for stats_reply, hello_reply, status, code, commands in cases:
            with self.subTest(status=status, code=code):
                result, calls = self.classify(stats_reply, hello_reply)
                self.assertEqual((result.status, result.code, calls), (status, code, commands))
                self.assertEqual(result.document is not None, status == stats.VALID)

    def test_an_answer_without_any_part_of_the_skeleton_is_bad_reply(self):
        whole = vm_document()
        removals = [(key,) for key in whole] + [
            ("window", "since"), ("coverage", "data_since"), ("coverage", "refusals"), ("verdicts", "infra"),
            ("verdicts", "other"), ("expired", "lease"), ("mine", "cpu_hours"), ("mine", "inferred"),
            ("projects", "rest"), ("projects", "truncated"), ("wait", "n"), ("run", "max"), ("preparation", "exact"),
            ("capacity", "disk_mib"), ("peaks", "grants")]
        for path in removals:
            with self.subTest(missing=".".join(path)):
                document = copy.deepcopy(whole)
                target = document
                for key in path[:-1]:
                    target = target[key]
                del target[path[-1]]
                result, _ = self.classify(ok(**document))
                self.assertEqual((result.status, result.code, result.document), (stats.FAILED, "bad_reply", None))
        for broken in ({"format": 2}, {"ended": -1}, {"verdicts": dict(whole["verdicts"], green="1")},
                       {"wait": dict(whole["wait"], n=None)}):
            with self.subTest(broken=broken):
                result, _ = self.classify(ok(**vm_document(**broken)))
                self.assertEqual((result.status, result.code), (stats.FAILED, "bad_reply"))


class GateClock:
    """One managed clock for every thread; a thread named in `gates` reads it first only once its gate opens."""

    def __init__(self):
        self.now = 0.0
        self.gates = {}

    def monotonic(self):
        gate = self.gates.get(threading.current_thread().name)
        if gate is not None:
            gate.wait(10)
        return self.now


class PollTest(unittest.TestCase):
    """VMs are polled at once, each within its own 15 s from its own start (decision 15, ОСТ-4-7)."""

    def wait_for(self, condition, what):
        for _ in range(1000):
            if condition():
                return
            threading.Event().wait(0.01)
        self.fail("never: " + what)

    def test_each_vm_has_its_own_budget_from_its_own_start_and_hello_gets_its_rest(self):
        clock = GateClock()
        clock.gates["progon-stats-vm2"] = threading.Event()
        entered, released, hellos = {}, {h: threading.Event() for h in ("u@h1", "u@h2", "u@h3")}, {}

        def held(host, reply):
            def answer(argv, timeout):
                entered[host] = clock.now
                released[host].wait(10)
                if reply == "timeout":
                    raise subprocess.TimeoutExpired(argv, timeout)
                return reply
            return answer

        def hello(host):
            def answer(argv, timeout):
                hellos[host] = timeout
                return ok(features=["export_paths", "token_stdin", "report", "stats"])
            return answer

        transport = Transport({("u@h1", "stats"): held("u@h1", fail("internal_error")),
                               ("u@h2", "stats"): held("u@h2", fail("invalid_arguments", 2)),
                               ("u@h3", "stats"): held("u@h3", "timeout"),
                               ("u@h1", "hello"): hello("u@h1"), ("u@h2", "hello"): hello("u@h2"),
                               ("u@h3", "hello"): hello("u@h3")})
        results = []
        worker = threading.Thread(target=lambda: results.append(stats.poll(vms(transport, 3), NOW, "team", False,
                                                                           clock)), daemon=True)
        worker.start()
        # vm1 and vm3 are both asked before either answers: the poll is parallel
        self.wait_for(lambda: "u@h1" in entered and "u@h3" in entered, "vm1 and vm3 asked together")
        self.assertNotIn("u@h2", entered)
        clock.now = 3.0
        released["u@h1"].set()  # vm1's error at t=3: 12 s of its budget are left for hello
        self.wait_for(lambda: "u@h1" in hellos, "vm1's hello")
        clock.now = 5.0
        clock.gates["progon-stats-vm2"].set()  # vm2 starts at t=5
        self.wait_for(lambda: "u@h2" in entered, "vm2 asked")
        clock.now = 15.0
        released["u@h3"].set()  # vm3 spent its 15 s on stats: nothing is left for hello
        clock.now = 17.0
        released["u@h2"].set()  # vm2's error at t=17: 3 s of its own budget are left
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(entered, {"u@h1": 0.0, "u@h3": 0.0, "u@h2": 5.0})
        self.assertAlmostEqual(hellos["u@h1"], 12.0, delta=1)
        self.assertAlmostEqual(hellos["u@h2"], 3.0, delta=1)
        self.assertLessEqual(hellos.get("u@h3", 0), 1)
        self.assertEqual([(r.label, r.status, r.code) for r in results[0]],
                         [("vm1", stats.FAILED, "internal_error"), ("vm2", stats.FAILED, "invalid_arguments"),
                          ("vm3", stats.FAILED, "call_timeout")])
        self.assertTrue(all(timeout == stats.POLL_SECONDS for _, command, _, timeout in transport.calls
                            if command == "stats"))

    def test_every_call_carries_the_base_of_the_config_not_the_owner_with_its_session(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        config = Config(["u@h1", "u@h2"], ROOT, None, None, home, [], None, "f.toml", run_owner="team")
        transport = Transport({(host, "stats"): ok(**vm_document()) for host in ("u@h1", "u@h2")})
        with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "s1"}):
            self.assertTrue(config.owner.startswith("team/"), config.owner)  # the owner carries the session
            for argv in ([], ["--full"], ["--json"]):
                stats.ask_pool(config, transport, stats.parse_args(argv, NOW))
        sent = [call[2] for call in transport.calls]
        self.assertEqual(len(sent), 6)
        for argv in sent:
            self.assertEqual(argv[argv.index("--base") + 1], "team")
        self.assertEqual(["--full" in argv for argv in sent], [False, False, True, True, True, True])

    def test_a_vm_the_host_memory_backs_off_is_polled_and_the_memory_is_left_as_it_was(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        memory = reach.HostMemory(home)
        memory.failed("u@h1", memory.now(), "timeout")
        self.assertIsNotNone(memory.state("u@h1"))
        files = {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}
        self.assertTrue(files)
        config = Config(["u@h1", "u@h2"], ROOT, None, "agent", home, [], None, "environment")
        transport = Transport({("u@h1", "stats"): SILENT, ("u@h2", "stats"): ok(**vm_document())})
        results = stats.ask_pool(config, transport, stats.parse_args([], NOW))
        self.assertEqual([(r.label, r.status) for r in results], [("vm1", stats.UNREACHABLE), ("vm2", stats.VALID)])
        self.assertIn("u@h1", [host for host, _, _, _ in transport.calls])
        self.assertEqual({path: path.read_bytes() for path in home.rglob("*") if path.is_file()}, files)


if __name__ == "__main__":
    unittest.main()
